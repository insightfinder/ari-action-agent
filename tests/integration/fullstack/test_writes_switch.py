"""The operator's writes switch (AGENT_WRITES_SWITCH_FILE, AGENT_WRITES_ENABLED) through the real API: off refuses
every confirmation, including one for a proposal made while it was on; reads and new proposals keep working; flipping
the file back takes effect on the next confirmation without a restart."""

import time

import pytest

from .conftest import NS
from .helpers import A2AClient, artifact, audit_events, status_text

pytestmark = pytest.mark.fullstack

DISABLED = "Changes are disabled on this agent by its operator"


@pytest.fixture
def switch(jwt_dir):
    path = jwt_dir / "switch" / "writes"
    path.write_text("true\n")
    yield path
    path.write_text("true\n")


@pytest.fixture(autouse=True)
def one_replica(kube):
    kube.set_replicas(1)
    yield
    kube.set_replicas(1)


def writes_disabled_reasons(api, mark: int) -> list[str]:
    return [e.get("reason") for e in audit_events(api.log()[mark:]) if e.get("phase") == "task" and e.get("outcome") == "writes_disabled"]


def test_the_kill_switch_refuses_a_pending_approval_and_flipping_it_back_needs_no_restart(jwt_api, jwt_flows, kube, switch):
    pid = jwt_api.pid
    pending_task, pending, config = jwt_flows.propose_scale(2)
    assert pending, status_text(pending_task)

    switch.write_text("false\n")
    # Reads and proposals keep working while changes are off.
    listing = jwt_flows.query(f"list the pods in namespace {NS}", {"kind": "Pod", "namespace": NS, "filters": [], "sort": [], "columns": None, "limit": None})
    assert listing["status"]["state"] == "TASK_STATE_COMPLETED" and artifact(listing, "query_result"), status_text(listing)
    second_task, second, second_config = jwt_flows.propose_scale(2)
    assert second_task["status"]["state"] == "TASK_STATE_INPUT_REQUIRED" and second, status_text(second_task)

    mark = len(jwt_api.log())
    refused = jwt_flows.approve(pending_task, pending, config)
    assert refused["status"]["state"] == "TASK_STATE_INPUT_REQUIRED" and DISABLED in status_text(refused)
    time.sleep(3)
    assert kube.replicas() == 1
    assert writes_disabled_reasons(jwt_api, mark) == ["disabled_by_switch_file"]

    switch.write_text("true\n")
    done = jwt_flows.approve(second_task, second, second_config)
    assert done["status"]["state"] == "TASK_STATE_COMPLETED", status_text(done)
    assert kube.replicas() == 2
    assert jwt_api.pid == pid and jwt_api.process.poll() is None, "the API restarted"


@pytest.mark.parametrize("content, reason", [("maybe\n", "switch_file_invalid"), (None, "switch_file_unreadable")])
def test_a_switch_file_that_is_not_a_clear_yes_means_off(jwt_api, jwt_flows, kube, switch, content, reason):
    task, pending, config = jwt_flows.propose_scale(2)
    assert pending, status_text(task)
    if content is None:
        switch.unlink()
    else:
        switch.write_text(content)
    mark = len(jwt_api.log())
    refused = jwt_flows.approve(task, pending, config)
    assert refused["status"]["state"] == "TASK_STATE_INPUT_REQUIRED" and DISABLED in status_text(refused)
    assert writes_disabled_reasons(jwt_api, mark) == [reason]
    time.sleep(2)
    assert kube.replicas() == 1


def test_writes_disabled_by_setting(apis, canaries, fake_llm, scenario, kube, task_log):
    from .conftest import Flows

    api = apis.make("writes-off", {"AGENT_API_KEYS": canaries.values["api_key"], "AGENT_WRITES_ENABLED": "false", "AGENT_AUDIT_LOG": "true", "AGENT_ALLOW_UNSIGNED_APPROVALS": "true"}).start()
    try:
        flows = Flows(A2AClient(api, lambda: {"x-api-key": canaries.values["api_key"]}, task_log=task_log), fake_llm, scenario, canaries)
        task, pending, config = flows.propose_scale(2)
        assert pending, status_text(task)
        mark = len(api.log())
        refused = flows.approve(task, pending, config)
        assert refused["status"]["state"] == "TASK_STATE_INPUT_REQUIRED" and DISABLED in status_text(refused)
        assert writes_disabled_reasons(api, mark) == ["disabled_by_setting"]
        time.sleep(2)
        assert kube.replicas() == 1
    finally:
        api.stop()
