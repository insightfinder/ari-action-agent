"""A task another API process started: what a repeat, a plain message and a cancel do to it, and what is kept of a
request. Driven through the real app and SDK on one event loop, with Temporal scripted."""

import asyncio
from pathlib import Path

import pytest
import structlog
from a2a.types import TaskState
from temporalio.service import RPCError, RPCStatusCode

import common.app_factory as app_factory
import common.a2a_server.executor as executor_module
import common.a2a_server.reconciler as reconciler_module
from common.a2a_server.publishing import _is_large
from common.a2a_server.task_store import FileTaskStore
from tests.a2a_security_fakes import (
    KEY_HEADERS,
    LLM_KEY,
    PENDING,
    FakeTemporal,
    headers,
    make_async_client,
    make_client,
    message_body,
    propose,
    reset_caches,
    status_text,
)
from tests.test_a2a_confirmations import _lose_the_api_mid_run, _task_events

WORKING = "TASK_STATE_WORKING"
PAUSED = "TASK_STATE_INPUT_REQUIRED"
COMPLETED = "TASK_STATE_COMPLETED"
CANCELED = "TASK_STATE_CANCELED"
FAILED = "TASK_STATE_FAILED"
APPLIED = {"status": "completed", "message": "applied", "action_result": {"ran": True}}
LARGE = {**APPLIED, "action_result": {"ran": True, "rows": ["x" * 1000] * 1100}}
CONFIRM = {"confirm_pending_action": {"id": "pa1"}}


@pytest.fixture(autouse=True)
def _fresh_settings():
    config = structlog.get_config()
    yield
    structlog.configure(**config)
    reset_caches()


class _RunInProgress(FakeTemporal):
    """The confirmed run goes on until `finish` is called; starting another under its id is refused, as Temporal does."""

    def __init__(self, on_cancel=None):
        super().__init__()
        self._finished = asyncio.Event()
        self._on_cancel = on_cancel
        self.finish = self._finished.set

    async def start_workflow(self, _run, workflow_input, id, task_queue):
        self.started.append(workflow_input)
        raise RuntimeError("Workflow execution already started")

    def get_workflow_handle(self, workflow_id):
        temporal = self

        class Handle:
            async def cancel(self):
                temporal.cancelled.append(workflow_id)
                if temporal._on_cancel is not None:
                    await temporal._on_cancel()

            async def result(self):
                await temporal._finished.wait()
                return APPLIED

        return Handle()


def _follow_unfinished_tasks(monkeypatch, temporal, env) -> asyncio.Task:
    """What the API starts when it comes up."""

    async def client():
        return temporal

    monkeypatch.setattr(reconciler_module, "get_temporal_client", client)
    return asyncio.create_task(reconciler_module.reconcile_unfinished_tasks(FileTaskStore(env["TASK_STORE_ROOT"])))


def _on_disk(env) -> bytes:
    return b"".join(path.read_bytes() for path in Path(env["TASK_STORE_ROOT"]).rglob("*.pb"))


async def _state(client, task) -> str:
    return (await client.get(f"/tasks/{task['id']}")).json()["status"]["state"]


async def _key_is_kept_nowhere(client, task, env) -> bool:
    shown = (await client.get(f"/tasks/{task['id']}")).text + (await client.get("/tasks?includeArtifacts=true")).text
    assert task["id"] in shown
    return LLM_KEY not in shown and LLM_KEY.encode() not in _on_disk(env)


# --- the caller's LLM key is never kept ------------------------------------------------------------------


@pytest.mark.parametrize("data", [CONFIRM, {}], ids=["repeated confirmation", "plain message"])
def test_the_llm_key_is_not_kept_when_a_message_to_a_running_task_is_followed_by_a_cancel(monkeypatch, tmp_path, data):
    task, env = _lose_the_api_mid_run(monkeypatch, tmp_path)

    async def go():
        temporal = _RunInProgress()
        async with make_async_client(monkeypatch, temporal, **env) as client:
            answer = (await client.post("/message:send", json=message_body(data, task))).json()["task"]
            assert answer["status"]["state"] == WORKING
            assert await _key_is_kept_nowhere(client, task, env)

            cancelled = await client.post(f"/tasks/{task['id']}:cancel", json={})

            assert cancelled.json()["status"]["state"] == CANCELED and temporal.cancelled == [task["id"]]
            assert await _key_is_kept_nowhere(client, task, env)
            return (await client.get(f"/tasks/{task['id']}")).json()

    stored = asyncio.run(go())
    # The request changed nothing, so its text is not in the task's conversation either.
    assert all(message["role"] == "ROLE_AGENT" for message in stored.get("history", []))


@pytest.mark.parametrize("paused", [True, False], ids=["paused task", "new task"])
def test_the_llm_key_is_not_kept_when_the_executor_raises_before_its_first_event(monkeypatch, tmp_path, paused):
    env = {"TASK_STORE_ROOT": str(tmp_path / "tasks")}

    async def go():
        async with make_async_client(monkeypatch, FakeTemporal(), **env) as client:
            task = (await client.post("/message:send", json=message_body({}))).json()["task"] if paused else None

            def broken(context):
                raise RuntimeError("unexpected")

            monkeypatch.setattr(executor_module, "_extract_history", broken)
            assert (await client.post("/message:send", json=message_body({}, task))).status_code == 500
            (stored,) = (await client.get("/tasks")).json()["tasks"]
            assert stored["status"]["state"] == FAILED
            assert await _key_is_kept_nowhere(client, stored, env)

    asyncio.run(go())


def test_the_run_still_gets_the_configuration_and_the_prompt(monkeypatch):
    temporal = FakeTemporal()
    propose(make_client(monkeypatch, temporal))

    assert temporal.started[0]["config"]["llm"]["api_key"] == LLM_KEY
    assert temporal.started[0]["prompt"] == message_body({})["message"]["parts"][0]["text"]


# --- a data part that is not an object -------------------------------------------------------------------


@pytest.mark.parametrize("data", [[{"llm": {"api_key": LLM_KEY}}], [], "text", 5, True, None])
def test_data_that_is_not_an_object_is_a_client_error_and_touches_no_task(monkeypatch, tmp_path, data):
    env = {"TASK_STORE_ROOT": str(tmp_path / "tasks")}

    async def go():
        temporal = FakeTemporal()
        async with make_async_client(monkeypatch, temporal, **env) as client:
            task = (await client.post("/message:send", json=message_body({}))).json()["task"]
            before = _on_disk(env)

            for body in (message_body(data, task), message_body(data)):
                response = await client.post("/message:send", json=body)
                assert response.status_code == 400 and "not a JSON object" in response.text, response.text
            rpc = await client.post("/", json={"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": message_body(data, task)})
            assert rpc.json()["error"]["code"] == -32602

            assert _on_disk(env) == before and len(temporal.started) == 1
            # The proposal is still there to be confirmed.
            confirmed = await client.post("/message:send", json=message_body(CONFIRM, task))
            assert confirmed.json()["task"]["status"]["state"] == COMPLETED

    asyncio.run(go())


# --- a cancel reaches the run ----------------------------------------------------------------------------


def test_a_cancel_after_a_restart_stops_the_run_and_stays_cancelled(monkeypatch, tmp_path):
    task, env = _lose_the_api_mid_run(monkeypatch, tmp_path)

    async def go():
        temporal = _RunInProgress()
        async with make_async_client(monkeypatch, temporal, AGENT_AUDIT_LOG="true", **env) as client:
            following = _follow_unfinished_tasks(monkeypatch, temporal, env)
            await asyncio.sleep(0)
            with structlog.testing.capture_logs() as logs:
                cancelled = await client.post(f"/tasks/{task['id']}:cancel", json={})
            assert cancelled.status_code == 200 and cancelled.json()["status"]["state"] == CANCELED
            assert temporal.cancelled == [task["id"]]
            assert [(e["a2a_method"], e["outcome"], e["task_id"]) for e in _task_events(logs)] == [("tasks/cancel", "accepted", task["id"])]

            temporal.finish()  # the run had a result after all, or stopped with one
            await following
            stored = (await client.get(f"/tasks/{task['id']}")).json()
            assert stored["status"]["state"] == CANCELED
            assert [artifact["name"] for artifact in stored["artifacts"]] == ["pending_action"]

            again = await client.post(f"/tasks/{task['id']}:cancel", json={})
            assert again.status_code == 400 and temporal.cancelled == [task["id"]]

    asyncio.run(go())


def test_a_cancel_that_cannot_reach_temporal_is_an_error_and_leaves_the_task_running(monkeypatch, tmp_path):
    task, env = _lose_the_api_mid_run(monkeypatch, tmp_path)

    async def go():
        async def unreachable():
            raise RPCError("connection refused", RPCStatusCode.UNAVAILABLE, b"")

        async with make_async_client(monkeypatch, _RunInProgress(unreachable), **env) as client:
            assert (await client.post(f"/tasks/{task['id']}:cancel", json={})).status_code == 500
            assert await _state(client, task) == WORKING

    asyncio.run(go())


def test_a_task_whose_run_temporal_no_longer_knows_can_be_cancelled(monkeypatch, tmp_path):
    task, env = _lose_the_api_mid_run(monkeypatch, tmp_path)

    async def go():
        async def forgotten():
            raise RPCError("workflow not found", RPCStatusCode.NOT_FOUND, b"")

        async with make_async_client(monkeypatch, _RunInProgress(forgotten), **env) as client:
            assert (await client.post(f"/tasks/{task['id']}:cancel", json={})).json()["status"]["state"] == CANCELED

    asyncio.run(go())


def test_a_task_whose_run_ends_while_it_is_being_cancelled_keeps_its_result(monkeypatch, tmp_path):
    """The repeat makes the SDK hold its own copy of the running task, which a cancel would otherwise write back."""
    task, env = _lose_the_api_mid_run(monkeypatch, tmp_path)

    async def go():
        async def ends_first():
            temporal.finish()
            await following

        temporal = _RunInProgress(ends_first)
        async with make_async_client(monkeypatch, temporal, **env) as client:
            following = _follow_unfinished_tasks(monkeypatch, temporal, env)
            await client.post("/message:send", json=message_body(CONFIRM, task))

            await client.post(f"/tasks/{task['id']}:cancel", json={})

            assert await _state(client, task) == COMPLETED

    asyncio.run(go())


def test_declining_a_proposal_in_the_process_that_made_it(monkeypatch):
    async def go():
        temporal = FakeTemporal()
        async with make_async_client(monkeypatch, temporal, AGENT_AUDIT_LOG="true") as client:
            task = (await client.post("/message:send", json=message_body({}))).json()["task"]
            with structlog.testing.capture_logs() as logs:
                cancelled = await client.post(f"/tasks/{task['id']}:cancel", json={})
            assert cancelled.json()["status"]["state"] == CANCELED and temporal.cancelled == [task["id"]]
            assert [e["a2a_method"] for e in _task_events(logs)] == ["tasks/cancel"]
            assert (await client.post("/tasks/no-such-task:cancel", json={})).status_code == 404 and temporal.cancelled == [task["id"]]

    asyncio.run(go())


# --- a message on a running task -------------------------------------------------------------------------


@pytest.mark.parametrize("configuration", [{}, {"returnImmediately": True}], ids=["waiting", "not waiting"])
def test_a_plain_message_on_a_running_task_leaves_it_running(monkeypatch, tmp_path, configuration):
    task, env = _lose_the_api_mid_run(monkeypatch, tmp_path)

    async def go():
        temporal = _RunInProgress()
        async with make_async_client(monkeypatch, temporal, AGENT_AUDIT_LOG="true", **env) as client:
            following = _follow_unfinished_tasks(monkeypatch, temporal, env)
            with structlog.testing.capture_logs() as logs:
                answer = (await client.post("/message:send", json=message_body({}, task, **configuration))).json()["task"]
            # The answer is the task as it is, its proposal included.
            assert answer["status"]["state"] == WORKING and answer["artifacts"][0]["parts"][0]["data"]["id"] == PENDING["id"]
            assert temporal.started == [] and await _state(client, task) == WORKING
            assert [(e["outcome"], e["confirmation"]) for e in _task_events(logs)] == [("task_running", False)]

            temporal.finish()
            await following
            assert await _state(client, task) == COMPLETED

            # Over, also for the process that still remembers it running.
            late = await client.post("/message:send", json=message_body({}, task))
            assert late.status_code == 400 and "is in terminal state: TASK_STATE_COMPLETED" in late.text
            assert temporal.started == []

    asyncio.run(go())


# --- a cancel that crosses the start of the confirmed run ------------------------------------------------


class _SlowTemporal(FakeTemporal):
    """The server has a confirmed run some time after its start was sent, and answers later still."""

    def __init__(self, reachable: bool = True):
        super().__init__()
        self.sent, self.running, self.reachable = asyncio.Event(), False, reachable
        self._end = asyncio.Event()

    async def start_workflow(self, _run, workflow_input, id, task_queue):
        if not workflow_input.get("confirmed_action"):
            return await super().start_workflow(_run, workflow_input, id=id, task_queue=task_queue)
        temporal = self

        async def server():
            await asyncio.sleep(0.05)
            temporal.running = True
            temporal.started.append(workflow_input)

        class Handle:
            async def result(self):
                await temporal._end.wait()
                return APPLIED

        self.sent.set()
        # The request is with the server: a caller that goes away does not take it back.
        await asyncio.shield(asyncio.create_task(server()))
        await asyncio.sleep(0.05)
        return Handle()

    def finish(self):
        self.running = False
        self._end.set()

    def get_workflow_handle(self, workflow_id):
        temporal = self

        class Handle:
            async def cancel(self):
                if not temporal.reachable:
                    raise RPCError("connection refused", RPCStatusCode.UNAVAILABLE, b"")
                if not temporal.running:
                    raise RPCError("workflow execution already completed", RPCStatusCode.NOT_FOUND, b"")
                temporal.running = False
                temporal.cancelled.append(workflow_id)

        return Handle()


async def _confirm_until_sent(client, temporal) -> tuple[dict, asyncio.Task]:
    task = (await client.post("/message:send", json=message_body({}))).json()["task"]
    confirming = asyncio.create_task(client.post("/message:send", json=message_body(CONFIRM, task)))
    await temporal.sent.wait()
    return task, confirming


def test_a_cancel_while_the_confirmed_run_is_being_started_stops_that_run(monkeypatch, tmp_path):
    async def go():
        temporal = _SlowTemporal()
        async with make_async_client(monkeypatch, temporal, TASK_STORE_ROOT=str(tmp_path / "tasks")) as client:
            task, confirming = await _confirm_until_sent(client, temporal)
            cancelled = await client.post(f"/tasks/{task['id']}:cancel", json={})
            await confirming
            await asyncio.sleep(0.1)
            assert cancelled.json()["status"]["state"] == CANCELED and await _state(client, task) == CANCELED
            assert temporal.cancelled == [task["id"]] and not temporal.running

    asyncio.run(go())


def test_a_run_that_was_being_started_and_cannot_be_stopped_leaves_the_task_running(monkeypatch, tmp_path):
    async def go():
        temporal = _SlowTemporal(reachable=False)
        async with make_async_client(monkeypatch, temporal, TASK_STORE_ROOT=str(tmp_path / "tasks")) as client:
            task, confirming = await _confirm_until_sent(client, temporal)
            assert (await client.post(f"/tasks/{task['id']}:cancel", json={})).status_code == 500
            assert temporal.running and await _state(client, task) == WORKING
            # The run is still followed, so what it did is what the task says in the end.
            temporal.finish()
            assert (await confirming).json()["task"]["status"]["state"] == COMPLETED

    asyncio.run(go())


def test_a_confirmed_run_that_was_about_to_start_does_not_start_once_the_task_is_being_cancelled(monkeypatch, tmp_path):
    async def go():
        temporal = _SlowTemporal()
        asked, answer = asyncio.Event(), asyncio.Event()

        class Handle:
            async def cancel(self):
                asked.set()
                await answer.wait()
                raise RPCError("workflow execution already completed", RPCStatusCode.NOT_FOUND, b"")

        monkeypatch.setattr(temporal, "get_workflow_handle", lambda workflow_id: Handle())
        async with make_async_client(monkeypatch, temporal, TASK_STORE_ROOT=str(tmp_path / "tasks")) as client:
            task = (await client.post("/message:send", json=message_body({}))).json()["task"]
            cancelling = asyncio.create_task(client.post(f"/tasks/{task['id']}:cancel", json={}))
            await asked.wait()  # Temporal has looked for a run and found none
            confirming = asyncio.create_task(client.post("/message:send", json=message_body(CONFIRM, task)))
            await asyncio.sleep(0.2)
            answer.set()
            assert (await cancelling).json()["status"]["state"] == CANCELED
            await confirming
            assert temporal.confirmations == [] and not temporal.sent.is_set()
            assert await _state(client, task) == CANCELED

    asyncio.run(go())


# --- what stays in memory --------------------------------------------------------------------------------


def _sdk_tasks(monkeypatch) -> dict:
    """The tasks the SDK holds in memory, by id."""
    from a2a.server.agent_execution.active_task_registry import ActiveTaskRegistry

    held: dict = {}
    made = ActiveTaskRegistry.__init__

    def init(self, *args, **kwargs):
        made(self, *args, **kwargs)
        self._active_tasks = held

    monkeypatch.setattr(ActiveTaskRegistry, "__init__", init)
    return held


def test_a_paused_task_leaves_memory_and_is_still_confirmed_exactly_once(monkeypatch, tmp_path):
    monkeypatch.setattr(app_factory, "_PAUSED_TASK_IN_MEMORY_SECONDS", 0.05)
    held = _sdk_tasks(monkeypatch)

    async def go():
        temporal = FakeTemporal([{"status": "needs_approval", "message": "and this?", "pending_action": {**PENDING, "id": "pa2"}}])
        async with make_async_client(monkeypatch, temporal, TASK_STORE_ROOT=str(tmp_path / "tasks")) as client:

            async def send(data, task=None):
                return await client.post("/message:send", json=message_body(data, task))

            async def released():
                for _ in range(200):
                    if not held:
                        return
                    await asyncio.sleep(0.01)
                raise AssertionError(f"still in memory: {list(held)}")

            task = (await send({})).json()["task"]
            assert list(held) == [task["id"]]
            await released()
            assert await _state(client, task) == PAUSED

            confirmed = (await send(CONFIRM, task)).json()["task"]
            assert confirmed["status"]["state"] == PAUSED and len(temporal.confirmations) == 1
            assert temporal.confirmations[0]["confirmed_action"]["id"] == "pa1"

            await released()
            again = (await send(CONFIRM, task)).json()["task"]
            assert "already been confirmed once" in status_text(again) and len(temporal.confirmations) == 1

    asyncio.run(go())


def test_large_results_are_published_one_at_a_time(monkeypatch, tmp_path):
    """Each until the task store has it: a large result needs many times its size in memory on the way there."""
    env = {"TASK_STORE_ROOT": str(tmp_path / "tasks")}
    built, most = set(), 0
    publish, save = executor_module._publish_result, FileTaskStore.save

    async def publishing(updater, result):
        nonlocal most
        built.add(updater.task_id)
        most = max(most, len(built))
        await publish(updater, result)

    async def saving(self, task, context):
        await save(self, task, context)
        if task.status.state == TaskState.TASK_STATE_COMPLETED:
            built.discard(task.id)

    monkeypatch.setattr(executor_module, "_publish_result", publishing)
    monkeypatch.setattr(FileTaskStore, "save", saving)

    class Finished(FakeTemporal):
        async def start_workflow(self, _run, workflow_input, id, task_queue):
            class Handle:
                async def result(self):
                    return {**LARGE, "data": {"step": {"ran": True}}}

            return Handle()

    async def go():
        async with make_async_client(monkeypatch, Finished(), **env) as client:
            answers = await asyncio.gather(*(client.post("/message:send", json=message_body({})) for _ in range(5)))
            assert [answer.json()["task"]["status"]["state"] for answer in answers] == [COMPLETED] * 5
            assert all([a["name"] for a in answer.json()["task"]["artifacts"]] == ["action_result"] for answer in answers)

    asyncio.run(go())
    assert most == 1 and not built


@pytest.mark.parametrize("value,large", [
    ({}, False), ({"rows": [{"name": "web", "ready": 1}] * 1000}, False), ({"text": "x" * 900_000}, False), ({"text": "x" * 1_000_000}, True),
    ({"rows": [{"name": "web", "ready": 1}] * 20_000}, True), ({"counts": list(range(60_000))}, True), ({"a": {"b": [["x" * 1_000_000]]}}, True),
])
def test_what_counts_as_a_large_result(value, large):
    assert _is_large({**APPLIED, "action_result": value}) is large


# --- a run that has finished, and whose result is not on the task yet ------------------------------------


class _FinishedRuns(FakeTemporal):
    """Every confirmed run is over at once with the next of `results`; Temporal answers a cancel as for a finished run."""

    def __init__(self, *results, delivered: asyncio.Event | None = None):
        super().__init__()
        self._next, self._delivered = iter(results), delivered

    async def start_workflow(self, _run, workflow_input, id, task_queue):
        if not workflow_input.get("confirmed_action"):
            return await super().start_workflow(_run, workflow_input, id=id, task_queue=task_queue)
        self.started.append(workflow_input)
        result, delivered = dict(next(self._next)), self._delivered

        class Handle:
            async def result(self):
                if delivered is not None:
                    await delivered.wait()
                return result

        return Handle()

    def get_workflow_handle(self, workflow_id):
        class Handle:
            async def cancel(self):
                raise RPCError("workflow execution already completed", RPCStatusCode.NOT_FOUND, b"")

        return Handle()


def _hold_publishing(monkeypatch, message: str) -> tuple[asyncio.Event, asyncio.Event]:
    """Stops the result that says `message` on its way to the task: (it is on its way, let it go on)."""
    publish, on_its_way, go_on = executor_module._publish_result, asyncio.Event(), asyncio.Event()

    async def publishing(updater, result):
        if result["message"] == message:
            on_its_way.set()
            await asyncio.wait_for(go_on.wait(), 5)
        await publish(updater, result)

    monkeypatch.setattr(executor_module, "_publish_result", publishing)
    return on_its_way, go_on


async def _propose_and_confirm(client) -> tuple[dict, asyncio.Task]:
    task = (await client.post("/message:send", json=message_body({}))).json()["task"]
    return task, asyncio.create_task(client.post("/message:send", json=message_body(CONFIRM, task)))


async def _assert_the_cancel_waits(cancelling) -> None:
    await asyncio.sleep(0.2)
    assert not cancelling.done()


def test_a_cancel_does_not_take_the_result_of_a_finished_run_that_waits_for_another(monkeypatch, tmp_path):
    async def go():
        temporal = _FinishedRuns({**LARGE, "message": "first"}, LARGE)
        on_its_way, go_on = _hold_publishing(monkeypatch, "first")
        async with make_async_client(monkeypatch, temporal, TASK_STORE_ROOT=str(tmp_path / "tasks")) as client:
            _, first = await _propose_and_confirm(client)
            await on_its_way.wait()
            task, second = await _propose_and_confirm(client)
            while len(temporal.confirmations) < 2:
                await asyncio.sleep(0.01)
            cancelling = asyncio.create_task(client.post(f"/tasks/{task['id']}:cancel", json={}))
            await _assert_the_cancel_waits(cancelling)

            go_on.set()
            refused = await cancelling

            assert refused.status_code == 400 and "TASK_NOT_CANCELABLE" in refused.text
            for answer in (await first, await second):
                ended = answer.json()["task"]
                assert ended["status"]["state"] == COMPLETED and ended["artifacts"][-1]["name"] == "action_result"
            assert await _state(client, task) == COMPLETED

    asyncio.run(go())


def test_a_cancel_waits_for_the_result_temporal_is_still_delivering(monkeypatch, tmp_path):
    async def go():
        delivered = asyncio.Event()
        temporal = _FinishedRuns(APPLIED, delivered=delivered)
        async with make_async_client(monkeypatch, temporal, TASK_STORE_ROOT=str(tmp_path / "tasks")) as client:
            task, confirming = await _propose_and_confirm(client)
            while not temporal.confirmations:
                await asyncio.sleep(0.01)
            cancelling = asyncio.create_task(client.post(f"/tasks/{task['id']}:cancel", json={}))
            await _assert_the_cancel_waits(cancelling)
            delivered.set()
            assert (await cancelling).status_code == 400
            assert (await confirming).json()["task"]["status"]["state"] == COMPLETED

    asyncio.run(go())


def test_a_proposal_cancelled_on_its_way_to_the_task_is_declined(monkeypatch, tmp_path):
    async def go():
        another = {"status": "needs_approval", "message": "and this?", "pending_action": {**PENDING, "id": "pa2"}}
        on_its_way, go_on = _hold_publishing(monkeypatch, "and this?")
        async with make_async_client(monkeypatch, _FinishedRuns(another), TASK_STORE_ROOT=str(tmp_path / "tasks")) as client:
            task, confirming = await _propose_and_confirm(client)
            await on_its_way.wait()
            cancelling = asyncio.create_task(client.post(f"/tasks/{task['id']}:cancel", json={}))
            await _assert_the_cancel_waits(cancelling)
            go_on.set()
            assert (await cancelling).json()["status"]["state"] == CANCELED
            await confirming
            assert await _state(client, task) == CANCELED

    asyncio.run(go())


def test_after_a_restart_a_cancel_does_not_take_the_result_of_a_finished_run_either(monkeypatch, tmp_path):
    task, env = _lose_the_api_mid_run(monkeypatch, tmp_path)

    async def go():
        async def already_over():
            raise RPCError("workflow execution already completed", RPCStatusCode.NOT_FOUND, b"")

        temporal = _RunInProgress(already_over)

        async def client_of_temporal():
            return temporal

        monkeypatch.setattr(reconciler_module, "get_temporal_client", client_of_temporal)
        # The API starts as it does in production, so that the cancel and the reconciler share what they share there.
        async with make_async_client(monkeypatch, temporal, **env) as client:
            async with client._transport.app.router.lifespan_context(client._transport.app):
                await asyncio.sleep(0.05)
                cancelling = asyncio.create_task(client.post(f"/tasks/{task['id']}:cancel", json={}))
                await _assert_the_cancel_waits(cancelling)
                temporal.finish()
                assert (await cancelling).status_code == 400
                assert await _state(client, task) == COMPLETED

    asyncio.run(go())


def test_a_small_result_does_not_wait_for_a_large_one(monkeypatch, tmp_path):
    async def go():
        temporal = _FinishedRuns({**LARGE, "message": "large"}, APPLIED)
        on_its_way, go_on = _hold_publishing(monkeypatch, "large")
        async with make_async_client(monkeypatch, temporal, TASK_STORE_ROOT=str(tmp_path / "tasks")) as client:
            _, large = await _propose_and_confirm(client)
            await on_its_way.wait()

            async def small():
                _, confirming = await _propose_and_confirm(client)
                return await confirming

            answering = asyncio.create_task(small())
            done, _ = await asyncio.wait({answering, large}, return_when=asyncio.FIRST_COMPLETED)
            go_on.set()
            assert done == {answering}
            for answer in (await answering, await large):
                assert answer.json()["task"]["status"]["state"] == COMPLETED

    asyncio.run(go())


# --- a confirmation whose record did not reach the disk --------------------------------------------------


def test_a_confirmation_whose_record_cannot_be_written_is_refused_and_runs_once_at_most(monkeypatch, tmp_path):
    env = {"TASK_STORE_ROOT": str(tmp_path / "tasks")}
    temporal = FakeTemporal()
    client = make_client(monkeypatch, temporal, **env)
    task = propose(client)

    def full(self, owner, stored):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as broken:
        broken.setattr(FileTaskStore, "_write", full)
        refused = client.post("/message:send", json=message_body(CONFIRM, task), headers=KEY_HEADERS).json()["task"]
    assert refused["status"]["state"] == FAILED and "could not be recorded as used" in status_text(refused)
    assert temporal.confirmations == []

    # The next process finds the proposal unused, because it is: this is its first run, and its last.
    client = make_client(monkeypatch, temporal, **env)
    assert client.post("/message:send", json=message_body(CONFIRM, task), headers=KEY_HEADERS).json()["task"]["status"]["state"] == COMPLETED
    assert len(temporal.confirmations) == 1
    assert client.post("/message:send", json=message_body(CONFIRM, task), headers=KEY_HEADERS).status_code == 400
    assert len(temporal.confirmations) == 1


# --- the audit log does not follow LOG_LEVEL -------------------------------------------------------------


@pytest.mark.parametrize("level", ["warning", "error", "critical"])
def test_audit_lines_are_written_whatever_the_log_level(monkeypatch, level):
    client = make_client(monkeypatch, FakeTemporal(), AGENT_AUDIT_LOG="true", LOG_LEVEL=level)

    with structlog.testing.capture_logs() as logs:
        propose(client)
        client.get("/tasks", headers=headers(**{"x-api-key": "wrong"}))
        structlog.get_logger().info("an ordinary line")

    assert [(e["phase"], e["outcome"]) for e in logs] == [("request", "accepted"), ("task", "accepted"), ("request", "auth_failed")]


def test_without_the_audit_setting_no_level_writes_it(monkeypatch):
    client = make_client(monkeypatch, FakeTemporal(), LOG_LEVEL="debug")

    with structlog.testing.capture_logs() as logs:
        propose(client)

    assert [e for e in logs if e["event"] == "a2a_audit"] == []
