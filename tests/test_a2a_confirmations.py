"""Confirmations: a bare `confirm_pending_action {id}` used once, the writes switch and the task-phase audit
event, each off (today's behaviour) and on. Driven through the real app and SDK, with Temporal scripted."""

import json
from unittest.mock import MagicMock

import pytest
import structlog
from a2a.types import Task
from google.protobuf import json_format

import common.a2a_server.confirmations as confirmations_module
import common.a2a_server.executor as executor_module
from common.a2a_server.switch import WritesSwitch
from tests.a2a_security_fakes import (
    API_KEY,
    LLM_KEY,
    PENDING,
    PROMPT,
    FakeTemporal,
    headers,
    logged,
    make_client,
    pending_artifact,
    propose,
    reset_caches,
    send,
    status_text,
)

FAILED = "TASK_STATE_FAILED"
COMPLETED = "TASK_STATE_COMPLETED"
PAUSED = "TASK_STATE_INPUT_REQUIRED"
PENDING_2 = {"id": "pa2", "action": "trigger_build", "job": "deploy/checkout", "parameters": {"replicas": 6}}
SECOND_PROPOSAL = {"status": "needs_approval", "message": "one more", "pending_action": PENDING_2}


@pytest.fixture(autouse=True)
def _fresh_settings():
    yield
    reset_caches()  # after monkeypatch has put the environment back


@pytest.fixture
def temporal():
    return FakeTemporal()


def confirm(client, task: dict, action_id: str = "pa1", **extra) -> dict:
    response = send(client, {"confirm_pending_action": {"id": action_id}, **extra}, task)
    assert response.status_code == 200, response.text
    return response.json()["task"]


# --- a confirmation is a bare id -----------------------------------------------------------------------


def test_a_confirmation_is_a_bare_id_and_needs_nothing_else(monkeypatch, temporal):
    client = make_client(monkeypatch, temporal)
    task = propose(client)

    done = confirm(client, task)

    assert done["status"]["state"] == COMPLETED
    (confirmation,) = temporal.confirmations
    assert confirmation["confirmed_action"]["id"] == "pa1"
    assert set(confirmation) == {"prompt", "history", "config", "confirmed_action"}  # the workflow input is unchanged
    # Nothing is added to the artifact; the confirmation itself is on record as used (so it is not run twice).
    assert "metadata" not in pending_artifact(task) and list(done["metadata"]) == ["approval_consumed:pa1"]


def test_the_confirmed_action_is_the_stored_proposal_not_what_the_caller_sends_along(monkeypatch, temporal):
    client = make_client(monkeypatch, temporal)
    task = propose(client)

    done = confirm(client, task, pending_action={**PENDING, "parameters": {"replicas": 500}}, digest="sha256:whatever")

    assert done["status"]["state"] == COMPLETED
    (confirmation,) = temporal.confirmations
    assert confirmation["confirmed_action"]["parameters"] == PENDING["parameters"]


def still_paused(result: dict, action_id: str = "pa1", before: dict | None = None) -> bool:
    """The task is as it was before a refused confirmation: waiting, its proposal published, nothing more consumed."""
    return (
        result["status"]["state"] == PAUSED
        and pending_artifact(result, action_id)["parts"][0]["data"]["id"] == action_id
        and result.get("metadata", {}) == (before or {}).get("metadata", {})
    )


def refused(client, temporal, task, action_id="pa1") -> str:
    """Asserts the confirmation was refused without running anything and without ending the task: a request that is
    not a valid confirmation must not cost the paused task its proposal. Returns the message."""
    before = len(temporal.started)
    result = confirm(client, task, action_id)
    assert still_paused(result, action_id, task), result
    assert len(temporal.started) == before
    assert "nothing was changed" in status_text(result) and "still waiting" in status_text(result)
    return status_text(result)


@pytest.mark.parametrize("request_value", ["pa1", ["pa1"], 7, {"id": 7}, {"id": ["pa1"]}, {"token": "x"}])
def test_a_malformed_confirmation_is_refused_instead_of_crashing_and_the_task_stays_paused(monkeypatch, temporal, request_value):
    client = make_client(monkeypatch, temporal)
    task = propose(client)

    response = send(client, {"confirm_pending_action": request_value}, task)

    assert response.status_code == 200
    assert still_paused(response.json()["task"])
    assert temporal.confirmations == []


# --- single use -------------------------------------------------------------------------------------


def test_a_pending_action_is_confirmed_once(monkeypatch):
    temporal = FakeTemporal(confirmed_results=[SECOND_PROPOSAL])
    client = make_client(monkeypatch, temporal)
    task = propose(client)

    paused_again = confirm(client, task)
    assert paused_again["status"]["state"] == PAUSED  # the task takes messages again, pa1 is still among its artifacts

    assert "already been confirmed" in refused(client, temporal, paused_again)


def test_two_confirmations_of_one_action_in_one_process_run_it_once(monkeypatch):
    # The task store may not show the first confirmation's record yet when the second arrives; the process
    # remembers what it accepted. The record is moved to a key the check does not read to make that the case here.
    temporal = FakeTemporal(confirmed_results=[SECOND_PROPOSAL])
    monkeypatch.setattr(executor_module, "consumed_marker", lambda action_id: {f"not-yet-visible:{action_id}": {}})
    client = make_client(monkeypatch, temporal)
    task = propose(client)
    paused_again = confirm(client, task)
    assert paused_again["status"]["state"] == PAUSED

    message = refused(client, temporal, paused_again)

    assert "already been confirmed" in message and len(temporal.confirmations) == 1


def test_the_claim_on_a_confirmation_is_per_task_and_per_action():
    executor = executor_module.AriAgentExecutor()

    assert executor._claim("task-1", "pa1") is True
    assert executor._claim("task-1", "pa1") is False
    assert executor._claim("task-1", "pa2") is True
    assert executor._claim("task-2", "pa1") is True


def test_the_claims_a_process_remembers_stay_bounded():
    executor = executor_module.AriAgentExecutor()

    for index in range(10_050):
        assert executor._claim("task", f"pa{index}") is True

    assert len(executor._confirmed) <= 10_000
    assert executor._claim("task", "pa10049") is False  # the newest is still remembered


def test_the_second_proposal_of_a_task_is_confirmed_with_its_own_id(monkeypatch):
    temporal = FakeTemporal(confirmed_results=[SECOND_PROPOSAL])
    client = make_client(monkeypatch, temporal)
    task = propose(client)
    paused_again = confirm(client, task)

    done = confirm(client, paused_again, "pa2")

    assert done["status"]["state"] == COMPLETED
    assert [c["confirmed_action"]["id"] for c in temporal.confirmations] == ["pa1", "pa2"]
    assert {"approval_consumed:pa1", "approval_consumed:pa2"} <= set(done["metadata"])


def test_single_use_survives_an_api_restart(monkeypatch, tmp_path):
    store = tmp_path / "tasks"
    temporal = FakeTemporal(confirmed_results=[SECOND_PROPOSAL])
    client = make_client(monkeypatch, temporal, TASK_STORE_ROOT=str(store))
    task = propose(client)
    paused_again = confirm(client, task)

    # A new process: nothing in memory, the same task store on disk.
    restarted = make_client(monkeypatch, temporal, TASK_STORE_ROOT=str(store))
    assert restarted.get(f"/tasks/{task['id']}", headers=headers(**{"x-api-key": API_KEY})).json()["status"]["state"] == PAUSED

    assert "already been confirmed" in refused(restarted, temporal, paused_again)


def test_a_refused_confirmation_leaves_the_task_open_for_a_valid_one(monkeypatch, temporal):
    # A refusal changes nothing, so any caller with an API key cannot end somebody's pending action with one bad request.
    client = make_client(monkeypatch, temporal)
    task = propose(client)
    assert still_paused(confirm(client, task, "not-the-id"), before=task) and temporal.confirmations == []

    retry = send(client, {"confirm_pending_action": {"id": "pa1"}}, task)

    assert retry.status_code == 200 and retry.json()["task"]["status"]["state"] == COMPLETED and len(temporal.confirmations) == 1


class _RecordingTemporal(FakeTemporal):
    """Notes what the task store holds on disk at the moment a confirmed workflow would start."""

    def __init__(self, store, **kwargs):
        super().__init__(**kwargs)
        self._store = store
        self.stored_metadata: dict | None = None

    async def start_workflow(self, _run, workflow_input, id, task_queue):
        if workflow_input.get("confirmed_action"):
            for path in self._store.rglob("*.pb"):
                stored = Task.FromString(path.read_bytes())
                if stored.id == id:
                    self.stored_metadata = json_format.MessageToDict(stored.metadata)
        return await super().start_workflow(_run, workflow_input, id, task_queue)


def test_the_confirmation_is_on_disk_as_spent_before_the_change_starts(monkeypatch, tmp_path):
    store = tmp_path / "tasks"
    temporal = _RecordingTemporal(store)
    client = make_client(monkeypatch, temporal, TASK_STORE_ROOT=str(store))
    task = propose(client)

    confirm(client, task)

    marker = temporal.stored_metadata["approval_consumed:pa1"]
    assert marker["pending_action_id"] == "pa1" and marker["consumed_at"] and set(marker) == {"pending_action_id", "consumed_at"}


def test_a_confirmation_that_cannot_be_recorded_is_refused(monkeypatch, temporal):
    client = make_client(monkeypatch, temporal)
    task = propose(client)

    async def never(self, context, marker):
        return False

    monkeypatch.setattr(executor_module.AriAgentExecutor, "_approval_recorded", never)

    # A confirmation that could not be put on record: unlike a request that is no valid confirmation, this one ends
    # the task (the record may or may not have been written, so the proposal is not left open to a second use).
    result = confirm(client, task)
    assert result["status"]["state"] == FAILED and "could not be recorded as used" in status_text(result) and temporal.confirmations == []


@pytest.mark.asyncio
async def test_waiting_for_the_record_reads_the_task_store(monkeypatch):
    monkeypatch.setattr(executor_module, "_MARKER_WAIT_STEPS", 3)
    monkeypatch.setattr(executor_module, "_MARKER_WAIT_SECONDS", 0)
    marker = {"approval_consumed:pa1": {"pending_action_id": "pa1"}}
    with_marker = Task(id="t1")
    with_marker.metadata.update(marker)
    reads = []

    class Store:
        def __init__(self, results):
            self._results = results

        async def get(self, task_id, context):
            reads.append(task_id)
            return self._results.pop(0) if self._results else None

    context = MagicMock(task_id="t1")
    late = executor_module.AriAgentExecutor(task_store=Store([None, Task(id="t1"), with_marker]))
    assert await late._approval_recorded(context, marker) is True and reads == ["t1"] * 3
    assert await executor_module.AriAgentExecutor(task_store=Store([Task(id="t1")] * 5))._approval_recorded(context, marker) is False
    assert await executor_module.AriAgentExecutor()._approval_recorded(context, marker) is True  # no store to wait on


def test_the_llm_key_is_not_kept_with_the_task(monkeypatch, temporal, tmp_path):
    store = tmp_path / "tasks"
    client = make_client(monkeypatch, temporal, TASK_STORE_ROOT=str(store))
    task = propose(client)
    refused_task = propose(client)

    confirm(client, task)
    confirm(client, refused_task, "not-the-id")

    on_disk = b"".join(path.read_bytes() for path in store.rglob("*.pb"))
    for shown in (task, refused_task):
        body = client.get(f"/tasks/{shown['id']}", headers=headers(**{"x-api-key": API_KEY})).text
        assert LLM_KEY not in body and LLM_KEY.encode() not in on_disk


# --- the writes switch ------------------------------------------------------------------------------


def test_with_writes_off_every_confirmation_is_refused_and_proposals_still_work(monkeypatch, temporal):
    client = make_client(monkeypatch, temporal, AGENT_WRITES_ENABLED="false")
    task = propose(client)  # reading and proposing are untouched

    result = confirm(client, task)

    # Refused, and the proposal keeps waiting: it can be confirmed once changes are enabled again.
    assert still_paused(result)
    assert "disabled on this agent by its operator" in status_text(result)
    assert temporal.confirmations == []


def test_the_switch_file_is_read_on_every_confirmation(monkeypatch, temporal, tmp_path):
    switch = tmp_path / "writes-enabled"
    switch.write_text("true\n")
    client = make_client(monkeypatch, temporal, AGENT_WRITES_SWITCH_FILE=str(switch))

    assert confirm(client, propose(client))["status"]["state"] == COMPLETED

    switch.write_text("false\n")  # flipped while running: no restart
    refused_task = confirm(client, propose(client))
    assert still_paused(refused_task)
    assert "disabled on this agent by its operator" in status_text(refused_task)
    assert len(temporal.confirmations) == 1

    switch.write_text("true\n")
    # The proposal that was refused while changes were off is confirmed once they are on again.
    assert confirm(client, refused_task)["status"]["state"] == COMPLETED


def test_the_switch_comes_before_the_look_up_of_the_pending_action(monkeypatch, temporal):
    client = make_client(monkeypatch, temporal, AGENT_WRITES_ENABLED="false")
    task = propose(client)

    result = confirm(client, task, "not-the-id")

    assert "disabled on this agent by its operator" in status_text(result) and temporal.confirmations == []


def test_a_switch_file_that_cannot_be_trusted_counts_as_off(tmp_path):
    path = tmp_path / "writes-enabled"

    assert WritesSwitch(True, "").state() == (True, "")
    assert WritesSwitch(False, "").state() == (False, "disabled_by_setting")
    assert WritesSwitch(True, str(path)).state() == (False, "switch_file_unreadable")
    for text, expected in [
        ("true", (True, "")),
        (" ON \n", (True, "")),
        ("1", (True, "")),
        ("false", (False, "disabled_by_switch_file")),
        ("off", (False, "disabled_by_switch_file")),
        ("", (False, "switch_file_invalid")),
        ("maybe", (False, "switch_file_invalid")),
    ]:
        path.write_text(text)
        assert WritesSwitch(True, str(path)).state() == expected
    path.write_text("true")
    assert WritesSwitch(False, str(path)).state() == (False, "disabled_by_setting")  # both must allow


# --- audit log, task phase ----------------------------------------------------------------------------


def _task_events(logs: list[dict]) -> list[dict]:
    return [entry for entry in logs if entry["event"] == "a2a_audit" and entry["phase"] == "task"]


def test_a_confirmation_is_audited_with_its_caller_and_no_secret(monkeypatch, temporal):
    client = make_client(monkeypatch, temporal, AGENT_AUDIT_LOG="true", AGENT_API_KEY_IDS="true", AGENT_API_KEYS=f"mcp:{API_KEY}")

    with structlog.testing.capture_logs() as logs:
        task = propose(client)
        confirm(client, task)
        refused_task = propose(client)
        confirm(client, refused_task, "no-such-id")
        declined = propose(client)
        client.post(f"/tasks/{declined['id']}:cancel", headers=headers(**{"x-api-key": API_KEY}))

    events = _task_events(logs)
    summary = [(e["a2a_method"], e["outcome"], e.get("confirmation"), e.get("pending_action_id")) for e in events]
    assert summary == [
        ("message/send", "accepted", False, None),
        ("message/send", "accepted", True, "pa1"),
        ("message/send", "accepted", False, None),
        ("message/send", "pending_action_not_found", True, "no-such-id"),
        ("message/send", "accepted", False, None),
        ("tasks/cancel", "accepted", None, None),
    ]
    assert events[-1]["task_id"] == declined["id"]  # declining a proposal is a decision of its own
    confirmed = events[1]
    assert confirmed["task_id"] == task["id"]
    assert not {"approver", "digest", "approval_id"} & set(confirmed)
    assert all(e["caller"] == "mcp" and e["auth_method"] == "api_key" and e["client_ip"] == "203.0.113.9" for e in events)
    # Every HTTP request also got its request-phase event.
    requests = [e for e in logs if e["event"] == "a2a_audit" and e["phase"] == "request"]
    assert len(requests) == 6
    assert (requests[-1]["http_method"], requests[-1]["path"]) == ("POST", f"/tasks/{declined['id']}:cancel")

    everything = logged(logs)
    # The pending action's note, as written and as `logged` escapes it; a shorter needle such as "caf" also matches
    # the hex of a random task id.
    note = PENDING["parameters"]["note"]
    for secret in (API_KEY, LLM_KEY, PROMPT, note, json.dumps(note)[1:-1]):
        assert secret not in everything


def test_refusals_by_the_switch_and_for_an_unknown_id_are_audited(monkeypatch, temporal, tmp_path):
    switch = tmp_path / "writes-enabled"
    switch.write_text("true")
    client = make_client(monkeypatch, temporal, AGENT_AUDIT_LOG="true", AGENT_WRITES_SWITCH_FILE=str(switch))

    with structlog.testing.capture_logs() as logs:
        send(client, {"confirm_pending_action": {"id": "no-such-id"}}, propose(client))
        switch.write_text("false")
        confirm(client, propose(client))

    outcomes = [(e["outcome"], e.get("reason")) for e in _task_events(logs) if e["confirmation"]]
    assert outcomes == [("pending_action_not_found", None), ("writes_disabled", "disabled_by_switch_file")]


def test_a_repeated_confirmation_is_audited_as_already_confirmed(monkeypatch):
    temporal = FakeTemporal(confirmed_results=[SECOND_PROPOSAL])
    client = make_client(monkeypatch, temporal, AGENT_AUDIT_LOG="true")
    paused_again = confirm(client, propose(client))

    with structlog.testing.capture_logs() as logs:
        confirm(client, paused_again)

    assert [e["outcome"] for e in _task_events(logs) if e["confirmation"]] == ["already_confirmed"]


def test_without_the_audit_setting_the_executor_logs_no_audit_event(monkeypatch, temporal):
    client = make_client(monkeypatch, temporal)

    with structlog.testing.capture_logs() as logs:
        confirm(client, propose(client))

    assert [entry for entry in logs if entry["event"] == "a2a_audit"] == []


# --- a request that is not a valid confirmation does not end the task ---------------------------------


def test_a_wrong_id_leaves_the_task_paused_and_confirmable(monkeypatch, temporal):
    client = make_client(monkeypatch, temporal)
    task = propose(client)

    result = confirm(client, task, action_id="not-the-id")

    assert result["status"]["state"] == PAUSED and "Could not find a pending action" in status_text(result)
    assert pending_artifact(result)["parts"][0]["data"] == pending_artifact(task)["parts"][0]["data"]
    assert temporal.confirmations == []
    stored = client.get(f"/tasks/{task['id']}", headers=headers(**{"x-api-key": API_KEY})).json()
    assert stored["status"]["state"] == PAUSED and not stored.get("metadata")
    assert confirm(client, task)["status"]["state"] == COMPLETED and len(temporal.confirmations) == 1


def test_a_confirmation_of_a_task_that_never_paused_still_fails_it(monkeypatch, temporal):
    """With no proposal to keep, there is nothing to leave waiting: the request ends as a failed task, as before."""
    client = make_client(monkeypatch, temporal)

    response = send(client, {"confirm_pending_action": {"id": "pa1"}})

    assert response.json()["task"]["status"]["state"] == FAILED and temporal.started == []


# --- one confirmation, one run ------------------------------------------------------------------------


class _LostMidRun(FakeTemporal):
    """The API process is lost while the confirmed change runs: the workflow was started, its result never collected."""

    async def start_workflow(self, _run, workflow_input, id, task_queue):
        handle = await super().start_workflow(_run, workflow_input, id, task_queue)
        if workflow_input.get("confirmed_action"):
            import asyncio

            raise asyncio.CancelledError()
        return handle


def _lose_the_api_mid_run(monkeypatch, tmp_path):
    """A task whose confirmed change was started by an API process that is gone, as the next process finds it in the
    task store (nothing reconciled it): (task as the wire shows it, env of the next process)."""
    env = {"TASK_STORE_ROOT": str(tmp_path / "tasks")}
    lost = _LostMidRun()
    client = make_client(monkeypatch, lost, **env)
    task = propose(client)
    send(client, {"confirm_pending_action": {"id": "pa1"}}, task)
    assert len(lost.confirmations) == 1
    return task, env


def test_a_second_confirmation_after_a_restart_does_not_run_the_change_again(monkeypatch, tmp_path):
    task, env = _lose_the_api_mid_run(monkeypatch, tmp_path)
    temporal = FakeTemporal()
    client = make_client(monkeypatch, temporal, **env)  # the next process: same store, nothing in memory
    stored = client.get(f"/tasks/{task['id']}", headers=headers(**{"x-api-key": API_KEY})).json()
    # The first confirmation is on record as used.
    assert stored["status"]["state"] == "TASK_STATE_WORKING" and "approval_consumed:pa1" in stored["metadata"]

    again = confirm(client, task)

    # Not run again, and not failed either: the first run's result can still be published on this task.
    assert temporal.started == []
    assert again["status"]["state"] == "TASK_STATE_WORKING" and "approval_consumed:pa1" in again["metadata"]
    assert pending_artifact(again)["parts"][0]["data"]["id"] == "pa1"


def test_a_confirmation_is_on_record_before_the_change_starts(monkeypatch, temporal):
    client = make_client(monkeypatch, temporal)
    task = propose(client)

    done = confirm(client, task)

    marker = done["metadata"]["approval_consumed:pa1"]
    assert marker["pending_action_id"] == "pa1" and marker["consumed_at"] and "approver" not in marker


def test_a_stale_confirmation_does_not_cost_the_next_proposal(monkeypatch):
    """The confirmed run ended in another proposal on the same task. A repeat of the first confirmation is not a
    confirmation of the second, and must not end the task the second is waiting on."""
    temporal = FakeTemporal(confirmed_results=[SECOND_PROPOSAL])
    client = make_client(monkeypatch, temporal)
    task = propose(client)
    waiting = confirm(client, task)
    assert waiting["status"]["state"] == PAUSED and pending_artifact(waiting, "pa2")

    repeated = confirm(client, waiting)

    assert repeated["status"]["state"] == PAUSED and len(temporal.confirmations) == 1
    assert confirm(client, waiting, action_id="pa2")["status"]["state"] == COMPLETED


# --- a request the agent cannot read ------------------------------------------------------------------


def test_a_message_without_a_data_part_is_a_client_error(monkeypatch, temporal):
    client = make_client(monkeypatch, temporal)
    task = propose(client)
    message = {"role": "ROLE_USER", "messageId": "m-no-data", "parts": [{"text": "hello"}]}

    fresh = client.post("/message:send", json={"message": message}, headers=headers(**{"x-api-key": API_KEY}))
    on_task = client.post("/message:send", json={"message": {**message, "messageId": "m2", "taskId": task["id"], "contextId": task["contextId"]}},
                          headers=headers(**{"x-api-key": API_KEY}))
    rpc = client.post("/", json={"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {"message": message}}, headers=headers(**{"x-api-key": API_KEY}))

    for response in (fresh, on_task):
        assert response.status_code == 400, response.text
        assert "data part" in response.text
    assert rpc.status_code == 200 and rpc.json()["error"]["code"] == -32602 and "data part" in rpc.json()["error"]["message"]
    # Nothing was started, and the paused task was not touched.
    assert len(temporal.started) == 1
    assert client.get(f"/tasks/{task['id']}", headers=headers(**{"x-api-key": API_KEY})).json()["status"]["state"] == PAUSED


# --- a confirmation recorded as used whose run was never started ---------------------------------


class _LostBeforeStart(FakeTemporal):
    """The API process stops after the confirmation is recorded as used and before its workflow is started."""

    async def start_workflow(self, _run, workflow_input, id, task_queue):
        if workflow_input.get("confirmed_action"):
            import asyncio

            raise asyncio.CancelledError()
        return await super().start_workflow(_run, workflow_input, id, task_queue)


class _LatestRun:
    def __init__(self, status, result: dict):
        self._status, self._result = status, result

    async def describe(self):
        return MagicMock(status=self._status)

    async def result(self) -> dict:
        return self._result


class _TemporalWithLatestRun(FakeTemporal):
    """Answers for the latest run of every workflow id with the given status and result."""

    def __init__(self, status, result: dict):
        super().__init__()
        self.latest = _LatestRun(status, result)

    def get_workflow_handle(self, workflow_id):
        return self.latest


THE_PROPOSAL_RUN = {"status": "needs_approval", "message": "please approve", "pending_action": dict(PENDING)}


def _lose_the_api_before_the_run(monkeypatch, tmp_path):
    env = {"TASK_STORE_ROOT": str(tmp_path / "tasks")}
    client = make_client(monkeypatch, _LostBeforeStart(), **env)
    task = propose(client)
    send(client, {"confirm_pending_action": {"id": "pa1"}}, task)
    return task, env


def _stored(client, task: dict) -> dict:
    return client.get(f"/tasks/{task['id']}", headers=headers(**{"x-api-key": API_KEY})).json()


def test_a_repeat_fails_a_confirmation_whose_run_was_never_started(monkeypatch, tmp_path):
    task, env = _lose_the_api_before_the_run(monkeypatch, tmp_path)
    monkeypatch.setattr(executor_module, "_LOST_RUN_AFTER_SECONDS", 0)
    from temporalio.client import WorkflowExecutionStatus

    temporal = _TemporalWithLatestRun(WorkflowExecutionStatus.COMPLETED, THE_PROPOSAL_RUN)
    client = make_client(monkeypatch, temporal, **env)
    assert _stored(client, task)["status"]["state"] == "TASK_STATE_WORKING"

    again = confirm(client, task)

    assert temporal.started == []
    assert again["status"]["state"] == FAILED and status_text(again) == confirmations_module.NOT_STARTED
    assert _stored(client, task)["status"]["state"] == FAILED


@pytest.mark.parametrize("latest", ["running", "the confirmed run", "too recent"])
def test_a_repeat_while_the_confirmed_run_exists_is_still_a_duplicate(monkeypatch, tmp_path, latest):
    from temporalio.client import WorkflowExecutionStatus

    task, env = _lose_the_api_before_the_run(monkeypatch, tmp_path)
    if latest != "too recent":
        monkeypatch.setattr(executor_module, "_LOST_RUN_AFTER_SECONDS", 0)
    status = WorkflowExecutionStatus.RUNNING if latest == "running" else WorkflowExecutionStatus.COMPLETED
    result = THE_PROPOSAL_RUN if latest != "the confirmed run" else {"status": "completed", "message": "applied"}
    client = make_client(monkeypatch, _TemporalWithLatestRun(status, result), **env)

    again = confirm(client, task)

    assert again["status"]["state"] == "TASK_STATE_WORKING"


@pytest.mark.asyncio
async def test_the_reconciler_fails_a_confirmation_whose_run_was_never_started(monkeypatch, tmp_path):
    import common.a2a_server.reconciler as reconciler_module
    from common.a2a_server.task_store import build_task_store

    task, env = _lose_the_api_before_the_run(monkeypatch, tmp_path)
    temporal = _TemporalWithLatestRun(None, THE_PROPOSAL_RUN)

    async def client():
        return temporal

    monkeypatch.setattr(reconciler_module, "get_temporal_client", client)
    await reconciler_module.reconcile_unfinished_tasks(build_task_store(env["TASK_STORE_ROOT"]))

    stored = _stored(make_client(monkeypatch, FakeTemporal(), **env), task)
    assert stored["status"]["state"] == FAILED and status_text(stored) == confirmations_module.NOT_STARTED
    assert "approval_consumed:pa1" in stored["metadata"]


@pytest.mark.asyncio
async def test_the_reconciler_publishes_a_confirmed_run_that_did_start(monkeypatch, tmp_path):
    import common.a2a_server.reconciler as reconciler_module
    from common.a2a_server.task_store import build_task_store

    task, env = _lose_the_api_before_the_run(monkeypatch, tmp_path)
    temporal = _TemporalWithLatestRun(None, SECOND_PROPOSAL)  # the confirmed run ran and proposed pa2

    async def client():
        return temporal

    monkeypatch.setattr(reconciler_module, "get_temporal_client", client)
    await reconciler_module.reconcile_unfinished_tasks(build_task_store(env["TASK_STORE_ROOT"]))

    stored = _stored(make_client(monkeypatch, FakeTemporal(), **env), task)
    assert stored["status"]["state"] == PAUSED and pending_artifact(stored, "pa2")
