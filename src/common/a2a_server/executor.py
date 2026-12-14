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
it is where the operator's controls sit, each off until its setting is set
(docs/DEVELOPER_GUIDE.md §11): the writes switch (switch.py) refuses every
confirmation, and signed approvals (approval_token.py) accept one only with
a token from the approving service that names this task, this pending
action and the digest of the proposal as stored here. A refused
confirmation starts no workflow, and a task paused on a proposal stays paused.

Deliberately out of scope (documented, not an oversight): no fine-grained
per-capability progress (e.g. "now running verify") as separate status
updates — Temporal's own workflow history already has that detail; this
executor reports SUBMITTED → WORKING → one terminal state.
"""

import asyncio
import time

from google.protobuf import json_format
from google.protobuf.struct_pb2 import Value
from temporalio.client import WorkflowExecutionStatus

from a2a.server.agent_execution import AgentExecutor, RequestContext, SimpleRequestContextBuilder
from a2a.server.events import EventQueue
from a2a.server.tasks import TaskStore, TaskUpdater
from a2a.types import Part, Role, Task, TaskState, TaskStatus
from a2a.utils.errors import InvalidParamsError

from common import tracing
from common.a2a_server.approval_token import (
    CONSUMED_PREFIX,
    NOT_STARTED,
    VERIFIED_APPROVAL_KEY,
    ApprovalVerifier,
    bare_marker,
    confirmation_never_started,
    consumed_at,
    content_digest,
    last_confirmed_action_id,
    refusal_text,
)
from common.a2a_server.audit import AuditLog
from common.a2a_server.jws import TokenError
from common.a2a_server.switch import WritesSwitch
from common.agent_meta import get_agent_meta
from common.orchestration.temporal_client import get_temporal_client
from common.orchestration.workflow import AriAgentWorkflow
from common.settings import get_settings

# How long a verified approval may take to show up in the task store before the confirmation is
# refused instead (see `_approval_recorded`): 250 x 20 ms.
_MARKER_WAIT_STEPS = 250
_MARKER_WAIT_SECONDS = 0.02
# How old the latest single-use record must be before a repeat confirmation checks whether its run was ever
# started (see `_confirmed_run_lost`): far longer than the API takes from the record to starting the workflow.
_LOST_RUN_AFTER_SECONDS = 60

_TERMINAL_STATE_BY_STATUS = {
    "completed": TaskState.TASK_STATE_COMPLETED,
    "no_action": TaskState.TASK_STATE_COMPLETED,
    "failed": TaskState.TASK_STATE_FAILED,
    # Produced when a step pauses for a person, e.g. propose_pr.
    "needs_approval": TaskState.TASK_STATE_INPUT_REQUIRED,
}


def _extract_config(context: RequestContext) -> dict:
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


class ConfigRequiredContextBuilder(SimpleRequestContextBuilder):
    """Refuses a message without a data part before any task is created or touched: the caller gets an
    invalid-params error (HTTP 400 on REST), not a failed task. Raised from `execute` it would be an internal error,
    and on a paused task it would end the task."""

    async def build(self, context, params=None, task_id=None, context_id=None, task=None):
        if params is not None and not any(part.HasField("data") for part in params.message.parts):
            raise InvalidParamsError(message=f"No data part on the message: {NO_DATA_PART}.")
        return await super().build(context, params, task_id, context_id, task)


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
    value = Value()
    json_format.ParseDict(data, value)
    return Part(data=value)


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
    #
    # With signed approvals on, each artifact also carries the digest this
    # agent will compare an approval against (`metadata.digest`), computed
    # from the part as published: something for the approving service to
    # check its own computation against, not to copy into a token unread.
    with_digest = get_settings().approvals_required
    for name in get_agent_meta().artifacts:
        value = result.get(name)
        if value:
            part = _dict_to_part(value)
            if with_digest:
                digest = content_digest(json_format.MessageToDict(part.data))
                await updater.add_artifact([part], name=name, metadata={"digest": digest})
            else:
                await updater.add_artifact([part], name=name)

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
        approvals: ApprovalVerifier | None = None,
        writes: WritesSwitch | None = None,
        audit: AuditLog | None = None,
        task_store: TaskStore | None = None,
    ) -> None:
        self._approvals = approvals
        self._writes = writes or WritesSwitch()
        self._audit = audit or AuditLog(False)
        self._task_store = task_store

    async def _approval_recorded(self, context: RequestContext, marker: dict) -> bool:
        """Waits until the task store holds the consumed-approval marker. Status updates are
        applied to the stored task by the SDK's own consumer, some time after they are enqueued
        (measured: not yet when the workflow would start), and a change must not begin before
        its approval is on record as spent: a crash in between would leave a paused task whose
        approval could be used again."""
        if self._task_store is None:
            return True
        (key,) = marker
        for _ in range(_MARKER_WAIT_STEPS):
            task = await self._task_store.get(context.task_id, context.call_context)
            if task is not None and key in task.metadata:
                return True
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
        with a credential could end somebody's pending approval by sending a wrong id or a bad token. A request
        on no paused task has nothing to keep and ends as a failed task."""
        task = context.current_task
        if task is not None and task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED:
            # The Task event changes nothing on a task that exists; it is what keeps the SDK from adding this
            # request's message (its data part holds the caller's LLM key and the refused token) to the task's history.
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

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        prompt = context.get_user_input()
        # A message without a data part never gets here (`ConfigRequiredContextBuilder`).
        config = _extract_config(context)
        history = _extract_history(context)

        updater = TaskUpdater(event_queue, context.task_id, context.context_id)

        # A structured, non-conversational confirmation of a prior
        # pending_action — e.g. jenkins_agent's trigger_build proposal —
        # rather than the planner inferring one from a plain-text "yes".
        # See docs/design.md §5b: resolved deterministically against this
        # same task's own previously published artifacts, never an LLM.
        confirm_request = config.pop("confirm_pending_action", None)
        # Reserved for an approval this executor verified (below): a capability must be able to
        # trust it, so whatever a caller put under that key never reaches one.
        config.pop(VERIFIED_APPROVAL_KEY, None)
        confirmed_action = None
        approval = None
        marker = None
        audit_fields: dict = {"confirmation": bool(confirm_request)}
        if confirm_request:
            # Everything about a confirmation is decided before anything is published on the task: a request
            # that is refused leaves a paused task exactly as it was.
            action_id = confirm_request.get("id", "") if isinstance(confirm_request, dict) else ""
            action_id = action_id if isinstance(action_id, str) else ""
            audit_fields["pending_action_id"] = action_id
            task = context.current_task
            metadata = json_format.MessageToDict(task.metadata) if task is not None else {}
            # A confirmation that arrives while the task is running (another API process, or this one before a
            # restart, started the confirmed change): the first one counts and this one changes nothing. It is not
            # run again, and the task is not failed, so the result of the run in flight is still published on it.
            used = bool(action_id) and CONSUMED_PREFIX + action_id in metadata
            if task is not None and task.status.state in (TaskState.TASK_STATE_WORKING, TaskState.TASK_STATE_SUBMITTED):
                if await self._confirmed_run_lost(task):
                    self._audit_task(context, "message/send", "confirmation_not_started", **audit_fields)
                    await self._begin(context, event_queue, updater)
                    await self._refuse(updater, NOT_STARTED)
                    return
                self._audit_task(context, "message/send", "duplicate_confirmation", **audit_fields)
                return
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
            if used and not (self._approvals is not None and self._approvals.required):
                # The task is waiting again (the confirmed run ended in another proposal): this one was used.
                self._audit_task(context, "message/send", "already_confirmed", **audit_fields)
                await self._refuse_confirmation(
                    context, event_queue, updater,
                    "This confirmation was refused and nothing was changed: this pending action has already been confirmed once.",
                )
                return
            if self._approvals is not None and self._approvals.required:
                try:
                    approval = self._approvals.verify(
                        confirm_request.get("approval_token"),
                        context.task_id,
                        action_id,
                        confirmed_action,
                        metadata,
                    )
                except TokenError as exc:
                    self._audit_task(context, "message/send", "approval_invalid", reason=exc.reason, **audit_fields)
                    await self._refuse_confirmation(context, event_queue, updater, refusal_text(exc.reason))
                    return
                audit_fields.update(approver=approval.approver, digest=approval.digest, approval_id=approval.token_id)
                marker = approval.marker()
                config[VERIFIED_APPROVAL_KEY] = approval.as_config()
            else:
                marker = bare_marker(action_id)

        await self._begin(context, event_queue, updater)
        if marker is not None:
            # Recorded on the task itself before the change starts, with signed approvals or without, so the
            # same pending action (or token) is not run a second time after an API restart either.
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
            handle = await client.start_workflow(
                AriAgentWorkflow.run,
                workflow_input,
                id=context.task_id,
                task_queue=settings.task_queue_for(config),
            )
            result = await handle.result()
        except Exception as exc:
            _record_task_error(target, config, exc)
            await updater.failed(message=updater.new_agent_message([Part(text=f"Internal error: {exc}")]))
            return

        await _publish_result(updater, result)

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        self._audit_task(context, "tasks/cancel", "accepted")
        client = await get_temporal_client()
        handle = client.get_workflow_handle(context.task_id)
        await handle.cancel()

        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        await updater.cancel()
