"""AriAgentExecutor — bridges the A2A protocol's Task lifecycle to our
existing Temporal workflow (`AriAgentWorkflow`), which does all the
actual work (planning, opencode, GitHub MCP, ...) completely unchanged.
Every request becomes exactly one Temporal workflow execution and exactly
one A2A Task: `context.task_id` == the Temporal workflow ID, one
identifier end to end, same convention as before this integration.

This is also what retires the old `/v1/chat` vs. `/v1/tasks` split — both
collapse onto this one `execute()`, with no branching in it at all:
- A caller that blocks on `message/send` (the default) gets this Task's
  final result inline once it reaches a terminal state — this is what the
  old synchronous "chat" endpoint was.
- A caller that sets `configuration.blocking: false` gets a response as
  soon as the first status update below is published (`submit()`), then
  polls `tasks/get` and/or receives a webhook if it registered a
  `pushNotificationConfig` on the request — this is what the old
  `/v1/tasks` + polling/callback was. The SDK's own
  `BasePushNotificationSender` (wired in `main.py`) delivers that webhook
  automatically whenever a status update is published for a task with a
  registered config; this module never POSTs a callback itself.

A run that stops at an approval gate (a step returning
`status: "needs_approval"`, e.g. oncall's `propose_pr`) ends in
`TASK_STATE_INPUT_REQUIRED` with the proposal as a `pending_action`
artifact. The caller resumes it on the same task id with a
`confirm_pending_action` DataPart, or cancels it with `tasks/{id}:cancel`;
see `_find_pending_action` and docs/DEVELOPER_GUIDE.md.

A confirmation is the one request that makes an agent change something, so
it is where the operator's controls sit (docs/DEVELOPER_GUIDE.md §11): the
writes switch (switch.py) refuses every confirmation, and a confirmation is
used once (confirmations.py). A refused confirmation starts no workflow, and
a task paused on a proposal stays paused.

Deliberately out of scope (documented, not an oversight): no fine-grained
per-capability progress (e.g. "now running verify") as separate status
updates — Temporal's own workflow history already has that detail; this
executor reports SUBMITTED → WORKING → one terminal state.
"""

import asyncio
import threading
import time
from collections import OrderedDict
from weakref import WeakValueDictionary

from google.protobuf import json_format
from temporalio.client import WorkflowExecutionStatus
from temporalio.service import RPCError, RPCStatusCode

from a2a.server.agent_execution import AgentExecutor, RequestContext, SimpleRequestContextBuilder
from a2a.server.events import EventQueue
from a2a.server.tasks import TaskStore, TaskUpdater
from a2a.types import Part, Role, SendMessageRequest, Task, TaskState, TaskStatus
from a2a.utils.errors import InvalidParamsError, UnsupportedOperationError

from common import tracing
from common.a2a_server.audit import AuditLog
from common.a2a_server.confirmations import (
    CONSUMED_PREFIX,
    NOT_STARTED,
    confirmation_never_started,
    consumed_at,
    consumed_marker,
    last_confirmed_action_id,
)
from common.a2a_server.publishing import Publishing
from common.a2a_server.switch import WritesSwitch
from common.a2a_server.task_store import TERMINAL_STATES, UNFINISHED_STATES, FileTaskStore
from common.agent_meta import get_agent_meta
from common.orchestration.temporal_client import get_temporal_client
from common.orchestration.workflow import AriAgentWorkflow
from common.settings import get_settings

# How long a confirmation's record may take to show up in the task store before the confirmation is
# refused instead (see `_approval_recorded`): 250 x 20 ms.
_MARKER_WAIT_STEPS = 250
_MARKER_WAIT_SECONDS = 0.02
# How old the latest single-use record must be before a repeat confirmation checks whether its run was ever
# started (see `_confirmed_run_lost`): far longer than the API takes from the record to starting the workflow.
_LOST_RUN_AFTER_SECONDS = 60
# How long a published result may take to reach the task store before it is waited for no longer (see
# `_until_stored`): 500 x 10 ms.
_STORED_WAIT_STEPS = 500
_STORED_WAIT_SECONDS = 0.01

_TERMINAL_STATE_BY_STATUS = {
    "completed": TaskState.TASK_STATE_COMPLETED,
    "no_action": TaskState.TASK_STATE_COMPLETED,
    "failed": TaskState.TASK_STATE_FAILED,
    # Produced when a step pauses for a person, e.g. propose_pr.
    "needs_approval": TaskState.TASK_STATE_INPUT_REQUIRED,
}


def _extract_config(context: RequestContext | SendMessageRequest) -> dict:
    """The prompt travels as a plain TextPart (`context.get_user_input()`
    already joins those); this agent's repo/LLM/options config travels
    alongside it as a DataPart on the same Message — see
    docs/DEVELOPER_GUIDE.md for the exact shape a caller sends."""
    message = context.message
    if message is None:
        raise ValueError("no message on this request")
    for part in message.parts:
        if part.HasField("data"):
            return json_format.MessageToDict(part.data)
    raise ValueError(
        "no config DataPart found on the message — this agent needs a "
        "DataPart carrying repo/llm config alongside the prompt's TextPart"
    )


NO_DATA_PART = (
    "this agent needs a data part on the message, beside the prompt's text part, carrying the request's configuration "
    "(llm, and repo or options as the agent kind takes them)"
)


class AgentRequestContext(RequestContext):
    """A request whose configuration was taken off its message: `config` is what the data part held, and
    `message` has no data part any more."""

    def __init__(self, config: dict, **kwargs) -> None:
        super().__init__(**kwargs)
        self.config = config


class ConfigRequiredContextBuilder(SimpleRequestContextBuilder):
    """Takes the configuration off the message, before any task is created or touched.

    The configuration holds the caller's LLM key and repository credentials. The SDK adds a request's message to the
    task's history, which is stored and returned to every caller, whenever the executor's first event is not a Task:
    on an early return, when a cancel or an exception comes first. A message without the data part has nothing to
    leak there, whichever way a request ends.

    A message without a data part, or whose data is not a JSON object, is refused: the caller gets an invalid-params
    error (HTTP 400 on REST), not a failed task. Raised from `execute` it would be an internal error, and on a paused
    task it would end the task."""

    async def build(self, context, params=None, task_id=None, context_id=None, task=None):
        if params is None:
            return await super().build(context, params, task_id, context_id, task)
        if not any(part.HasField("data") for part in params.message.parts):
            raise InvalidParamsError(message=f"No data part on the message: {NO_DATA_PART}.")
        config = _extract_config(params)
        if not isinstance(config, dict):
            raise InvalidParamsError(message=f"The data part of the message is not a JSON object: {NO_DATA_PART}.")
        request = SendMessageRequest()
        request.CopyFrom(params)
        request.message.ClearField("parts")
        request.message.parts.extend(part for part in params.message.parts if not part.HasField("data"))
        return AgentRequestContext(
            config, call_context=context, request=request, task_id=task_id, context_id=context_id, task=task
        )


# What a refused confirmation says when the proposal it named is left as it was.
STILL_WAITING = " The proposal is unchanged and still waiting for approval."
ASK_AGAIN = " Ask again and a fresh proposal is made."


def _extract_history(context: RequestContext) -> list[dict]:
    """Reconstructs prior turns from the Task's own accumulated history,
    when this message continues an existing task/context. This agent
    still stores nothing itself (no database) — whatever history exists
    here is only what the SDK's own TaskStore accumulated for this task's
    lifetime (in-memory by default; see main.py), not a durable record."""
    task = context.current_task
    if not task:
        return []
    history = []
    for message in task.history:
        text = "\n".join(part.text for part in message.parts if part.text)
        if text:
            history.append({"role": "agent" if message.role == Role.ROLE_AGENT else "user", "content": text})
    return history


def _dict_to_part(data: dict) -> Part:
    part = Part()
    json_format.ParseDict(data, part.data)  # into the part itself: a large result is not built twice
    return part


def _find_pending_action(task: Task | None, action_id: str) -> dict | None:
    """Deterministic, non-LLM lookup for resuming a paused
    TASK_STATE_INPUT_REQUIRED task: scans this Task's own previously
    published artifacts (via `_publish_result`'s `updater.add_artifact`
    below) for one whose data carries this exact id. Real and persisted —
    verified against the installed a2a-sdk (1.1.2): a second message/send
    for the same non-terminal task_id re-enters `execute()` with
    `context.current_task.artifacts` reflecting everything an earlier
    call on this task published, via `InMemoryTaskStore`. No inference:
    either the id matches something this agent itself proposed, or it
    doesn't."""
    if task is None:
        return None
    for artifact in task.artifacts:
        for part in artifact.parts:
            if part.HasField("data"):
                data = json_format.MessageToDict(part.data)
                if data.get("id") == action_id:
                    return data
    return None


async def _publish_result(updater: TaskUpdater, result: dict) -> None:
    # Every artifact this agent kind declares (agent_meta.artifacts) that
    # `workflow.py` found present on this run — published under that same
    # name, so oncall keeps publishing "root_cause"/"pull_request" exactly
    # as documented (docs/DEVELOPER_GUIDE.md) and a different agent kind
    # publishes whatever it declared, with zero agent-specific code here.
    for name in get_agent_meta().artifacts:
        if result.get(name):
            await updater.add_artifact([_dict_to_part(result[name])], name=name)

    final_message = updater.new_agent_message([Part(text=result["message"])])
    state = _TERMINAL_STATE_BY_STATUS.get(result["status"], TaskState.TASK_STATE_COMPLETED)
    await updater.update_status(state, message=final_message)


def _open_task_span(target, agent_kind: str, context: RequestContext, prompt: str,
                    confirmed_action: dict | None) -> str | None:
    """Records this task's root span under the caller's and returns its
    traceparent.

    Ended at once, the way mcp-service's own durable tasks do it: the
    workflow outlives any one API pod, so a span held open across
    `handle.result()` would be lost — orphaning every activity span under
    it — whenever this pod restarts mid-run. The outcome is recorded by the
    worker, from the `respond` step (orchestration/activities.py), so it
    survives that restart too."""
    try:
        with tracing.span(
            f"a2a-task:{agent_kind}",
            target=target,
            traceparent=target.traceparent,
            attributes={
                "trace.entity": "agent-task",
                "agent.kind": agent_kind,
                "a2a.task_id": context.task_id,
                "a2a.context_id": context.context_id,
                "agent.query": tracing.truncate(prompt),
                "agent.confirmed_action": (confirmed_action or {}).get("id"),
            },
        ) as span:
            return tracing.traceparent_of(span)
    except Exception:  # noqa: BLE001 - tracing must never fail a request
        return None


def _record_task_error(target, config: dict, error: Exception) -> None:
    """The one outcome the worker cannot record: the workflow never produced
    a result at all. Never raises."""
    if target is None:
        return
    try:
        with tracing.span(
            "a2a-task-result",
            target=target,
            traceparent=config["trace"].get("traceparent"),
            attributes={"trace.entity": "agent-task-result", "agent.status": "failed"},
        ) as span:
            tracing.mark_failed(span, error)
    except Exception:  # noqa: BLE001 - tracing must never fail a request
        pass


def _caller_of(context: RequestContext) -> dict:
    """Who sent this request, as auth.py left it on the call context. Empty for a context that
    did not come through it."""
    try:
        caller = context.call_context.state.get("caller")
    except Exception:  # noqa: BLE001 - audit detail only
        return {}
    return caller if isinstance(caller, dict) else {}


class AriAgentExecutor(AgentExecutor):
    def __init__(
        self,
        writes: WritesSwitch | None = None,
        audit: AuditLog | None = None,
        task_store: TaskStore | None = None,
        publishing: Publishing | None = None,
    ) -> None:
        # Confirmations accepted by this process, for two racing inside it before either is in the task store.
        self._confirmed: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._confirmed_lock = threading.Lock()
        self._writes = writes or WritesSwitch()
        self._audit = audit or AuditLog(False)
        self._task_store = task_store
        self.publishing = publishing or Publishing()
        # One lock per task, for as long as someone holds or waits for it (see `run_lock`).
        self._run_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    def run_lock(self, task_id: str) -> asyncio.Lock:
        """Held while the task's workflow is being started and while the task is being cancelled. Without it a cancel
        could look for the run just before Temporal has it, find nothing to stop, and end the task as cancelled while
        the run goes on."""
        return self._run_locks.setdefault(task_id, asyncio.Lock())

    async def _publish(self, updater: TaskUpdater, context: RequestContext, result: dict) -> None:
        """Publishes a run's result, in its turn, which lasts until the task store has it."""
        async with self.publishing.turn(result):
            await _publish_result(updater, result)
            await self._until_stored(context)

    async def _until_stored(self, context: RequestContext) -> None:
        """Waits until the stored task shows that its run ended: the SDK applies the events some time after they are
        enqueued."""
        store = self._task_store
        if not isinstance(store, FileTaskStore):
            return
        for _ in range(_STORED_WAIT_STEPS):
            state = store.state(context.task_id, context.call_context)
            if state is not None and state not in UNFINISHED_STATES:
                return
            await asyncio.sleep(_STORED_WAIT_SECONDS)

    def _claim(self, task_id: str, action_id: str) -> bool:
        """Whether this is the first confirmation of `action_id` on `task_id` this process accepted."""
        with self._confirmed_lock:
            if (task_id, action_id) in self._confirmed:
                return False
            self._confirmed[(task_id, action_id)] = None
            while len(self._confirmed) > 10_000:
                self._confirmed.popitem(last=False)
            return True

    async def _approval_recorded(self, context: RequestContext, marker: dict) -> bool:
        """Waits until the task store holds the consumed-confirmation marker, on disk when it is a store that outlives
        the process: one only in memory would be forgotten by a restart. Status updates are
        applied to the stored task by the SDK's own consumer, some time after they are enqueued
        (measured: not yet when the workflow would start), and a change must not begin before
        its confirmation is on record as spent: a crash in between would leave a paused task whose
        confirmation could be used again."""
        if self._task_store is None:
            return True
        (key,) = marker
        for _ in range(_MARKER_WAIT_STEPS):
            task = await self._task_store.get(context.task_id, context.call_context)
            if task is not None and key in task.metadata:
                store = self._task_store
                return not isinstance(store, FileTaskStore) or store.on_disk(context.task_id, context.call_context)
            await asyncio.sleep(_MARKER_WAIT_SECONDS)
        return False

    @staticmethod
    async def _confirmed_run_lost(task: Task) -> bool:
        """Whether the latest confirmation recorded on this running task never got its workflow run: its record is
        older than `_LOST_RUN_AFTER_SECONDS` and the latest run of the task's workflow is a completed one that
        proposed the confirmed action. False whenever that cannot be told."""
        action_id = last_confirmed_action_id(task)
        recorded = consumed_at(task, action_id) if action_id else None
        if recorded is None or time.time() - recorded < _LOST_RUN_AFTER_SECONDS:
            return False
        try:
            handle = (await get_temporal_client()).get_workflow_handle(task.id)
            if (await handle.describe()).status != WorkflowExecutionStatus.COMPLETED:
                return False
            return confirmation_never_started(task, await handle.result())
        except Exception:  # noqa: BLE001 - when it cannot be told, the repeat is a duplicate
            return False

    def _audit_task(self, context: RequestContext, method: str, outcome: str, **fields) -> None:
        caller = _caller_of(context)
        self._audit.emit(
            "task",
            outcome,
            caller=caller.get("identity", "unknown"),
            auth_method=caller.get("auth_method"),
            client_ip=caller.get("client_ip"),
            a2a_method=method,
            task_id=context.task_id,
            **fields,
        )

    async def _refuse(self, updater: TaskUpdater, text: str) -> None:
        await updater.failed(message=updater.new_agent_message([Part(text=text)]))

    async def _refuse_confirmation(self, context: RequestContext, event_queue: EventQueue, updater: TaskUpdater, text: str) -> None:
        """Answers a request that is not a valid confirmation. A task paused on a proposal stays paused, with its
        proposal and nothing recorded as used: only the status message changes, to say why. Otherwise any caller
        with a credential could end somebody's pending approval by sending a wrong id. A request
        on no paused task has nothing to keep and ends as a failed task."""
        task = context.current_task
        if task is not None and task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED:
            # The Task event changes nothing on a task that exists; it is what keeps the SDK from adding this
            # request's message to the task's history.
            await event_queue.enqueue_event(Task(id=context.task_id, context_id=context.context_id, status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED)))
            await updater.requires_input(message=updater.new_agent_message([Part(text=text + STILL_WAITING)]))
            return
        await self._begin(context, event_queue, updater)
        await self._refuse(updater, text + ASK_AGAIN)

    @staticmethod
    async def _begin(context: RequestContext, event_queue: EventQueue, updater: TaskUpdater) -> None:
        # The framework requires the actual Task object as the first
        # event — a bare TaskStatusUpdateEvent (e.g. from
        # `updater.submit()`) alone isn't accepted as the first event and
        # errors with "Agent should enqueue Task before
        # TaskStatusUpdateEvent event" (found by calling the endpoint, not
        # documented). This first `enqueue_event` is also what lets a
        # non-blocking caller's message/send response return immediately,
        # well before the underlying Temporal workflow (started below)
        # finishes.
        await event_queue.enqueue_event(
            Task(
                id=context.task_id,
                context_id=context.context_id,
                status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
            )
        )
        await updater.start_work()

    @staticmethod
    async def _leave_as_it_is(task: Task, event_queue: EventQueue) -> None:
        """Answers a request with the task unchanged. The SDK ignores a Task event for a task that exists, except that
        it then does not add the request's message to the history; a caller that asked not to wait, or that streams, is
        answered with this event, so it carries the task's real state."""
        unchanged = Task()
        unchanged.CopyFrom(task)
        await event_queue.enqueue_event(unchanged)

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task = context.current_task
        if task is not None and task.status.state in TERMINAL_STATES:
            # The SDK refuses this itself, with these words, unless it still holds the task from a message that came
            # while the task was running and the reconciler has ended it since.
            raise UnsupportedOperationError(message=f"Task {task.id} is in terminal state: {TaskState.Name(task.status.state)}")
        prompt = context.get_user_input()
        # A message without a data part never gets here (`ConfigRequiredContextBuilder`).
        config = context.config if isinstance(context, AgentRequestContext) else _extract_config(context)
        history = _extract_history(context)

        updater = TaskUpdater(event_queue, context.task_id, context.context_id)

        # A structured, non-conversational confirmation of a prior
        # pending_action — e.g. jenkins_agent's trigger_build proposal —
        # rather than the planner inferring one from a plain-text "yes".
        # See docs/design.md §5b: resolved deterministically against this
        # same task's own previously published artifacts, never an LLM.
        confirm_request = config.pop("confirm_pending_action", None)
        confirmed_action = None
        marker = None
        audit_fields: dict = {"confirmation": bool(confirm_request)}
        if confirm_request:
            # Everything about a confirmation is decided before anything is published on the task: a request
            # that is refused leaves a paused task exactly as it was.
            action_id = confirm_request.get("id", "") if isinstance(confirm_request, dict) else ""
            action_id = action_id if isinstance(action_id, str) else ""
            audit_fields["pending_action_id"] = action_id
        if task is not None and task.status.state in UNFINISHED_STATES:
            # A message that arrives while the task is running (another API process, or this one before a restart,
            # started the run) changes nothing. For a confirmation, the first one counts. Nothing is run again, and
            # the task is not failed, so the result of the run in flight is still published on it.
            if confirm_request and await self._confirmed_run_lost(task):
                self._audit_task(context, "message/send", "confirmation_not_started", **audit_fields)
                await self._begin(context, event_queue, updater)
                await self._refuse(updater, NOT_STARTED)
                return
            outcome = "duplicate_confirmation" if confirm_request else "task_running"
            self._audit_task(context, "message/send", outcome, **audit_fields)
            await self._leave_as_it_is(task, event_queue)
            return
        if confirm_request:
            metadata = json_format.MessageToDict(task.metadata) if task is not None else {}
            used = bool(action_id) and CONSUMED_PREFIX + action_id in metadata
            # The operator's switch comes first: with writes off, nothing about the confirmation
            # is even looked at.
            writes_allowed, why_not = self._writes.state()
            if not writes_allowed:
                self._audit_task(context, "message/send", "writes_disabled", reason=why_not, **audit_fields)
                await self._refuse_confirmation(
                    context, event_queue, updater,
                    "Changes are disabled on this agent by its operator, so this confirmation was refused and "
                    "nothing was changed. Reading and proposing still work.",
                )
                return
            confirmed_action = _find_pending_action(task, action_id)
            if confirmed_action is None:
                self._audit_task(context, "message/send", "pending_action_not_found", **audit_fields)
                await self._refuse_confirmation(
                    context, event_queue, updater,
                    f"Could not find a pending action with id "
                    f"{action_id!r} to confirm in this conversation — "
                    "it may be stale, already handled, or this isn't the right "
                    "conversation; nothing was changed.",
                )
                return
            # The task is waiting again (the confirmed run ended in another proposal), or a confirmation of the same
            # action was accepted by this process a moment ago: this one was used.
            if used or not self._claim(context.task_id, action_id):
                self._audit_task(context, "message/send", "already_confirmed", **audit_fields)
                await self._refuse_confirmation(
                    context, event_queue, updater,
                    "This confirmation was refused and nothing was changed: this pending action has already been confirmed once.",
                )
                return
            marker = consumed_marker(action_id)

        await self._begin(context, event_queue, updater)
        if marker is not None:
            # Recorded on the task itself before the change starts, so the same pending action is not run a second
            # time after an API restart either.
            await updater.update_status(TaskState.TASK_STATE_WORKING, metadata=marker)
            if not await self._approval_recorded(context, marker):
                self._audit_task(context, "message/send", "approval_not_recorded", **audit_fields)
                await self._refuse(
                    updater,
                    "This confirmation was refused and nothing was changed: it could not be "
                    "recorded as used. Ask again and a fresh proposal is made.",
                )
                return
        self._audit_task(context, "message/send", "accepted", **audit_fields)

        settings = get_settings()
        target = tracing.target_for(config)
        if target is not None:
            # Every activity re-roots its spans on this task's own span, so
            # the traceparent the workflow carries is ours, not the caller's.
            config["trace"]["traceparent"] = _open_task_span(
                target, settings.agent_kind, context, prompt, confirmed_action
            ) or target.traceparent
        workflow_input = {
            "prompt": prompt,
            "history": history,
            "config": config,
            "confirmed_action": confirmed_action,
        }

        try:
            client = await get_temporal_client()
            async with self.run_lock(context.task_id):
                handle = await client.start_workflow(
                    AriAgentWorkflow.run,
                    workflow_input,
                    id=context.task_id,
                    task_queue=settings.task_queue_for(config),
                )
        except Exception as exc:
            await self._fail(updater, context, target, config, exc)
            return
        # Nothing is awaited between giving up the lock and this, so a cancel that waited for the lock finds the run followed.
        with self.publishing.following(context.task_id):
            try:
                result = await handle.result()
            except Exception as exc:
                await self._fail(updater, context, target, config, exc)
                return
            # Every step's result once more, for whoever reads the run in Temporal. Nothing of it is published, and a
            # large one would otherwise stay in memory until this result's turn comes.
            result.pop("data", None)
            await self._publish(updater, context, result)

    async def _fail(self, updater: TaskUpdater, context: RequestContext, target, config: dict, error: Exception) -> None:
        """Ends the task of a run that could not be started or ended without a result."""
        _record_task_error(target, config, error)
        await updater.failed(message=updater.new_agent_message([Part(text=f"Internal error: {error}")]))
        await self._until_stored(context)

    async def stop_run(self, context: RequestContext) -> bool:
        """Cancels the task's Temporal workflow, whichever process started it, and returns whether there was one to
        stop. Called with `run_lock` held. A workflow that has finished (a task paused on a proposal) is no error, nor is
        one Temporal no longer knows."""
        self._audit_task(context, "tasks/cancel", "accepted")
        client = await get_temporal_client()
        try:
            await client.get_workflow_handle(context.task_id).cancel()
        except RPCError as exc:
            if exc.status != RPCStatusCode.NOT_FOUND:
                raise
            return False
        return True

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        # Called only for a task this process is following; its workflow is already stopped (request_handler.py).
        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        await updater.cancel()
