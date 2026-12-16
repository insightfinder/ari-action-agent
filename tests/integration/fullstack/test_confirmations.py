"""Confirmations end to end through the real API process: propose -> a bare `confirm_pending_action {id}` -> applied on the
kind cluster -> verified with kubectl, and every way a confirmation must change nothing. The proposal is a typed scale
of fs-plain from 1 to 2 replicas; "nothing changed" is read back from the cluster a few seconds after the refusal, when
a run that had wrongly started would have written."""

import time

import pytest

from .conftest import SCALE_ACTIONS
from .helpers import artifact, audit_events, status_text

pytestmark = pytest.mark.fullstack


@pytest.fixture(autouse=True)
def one_replica(kube):
    kube.set_replicas(1)
    yield
    kube.set_replicas(1)


def task_events(api, mark: int) -> list[dict]:
    return [e for e in audit_events(api.log()[mark:]) if e.get("phase") == "task"]


def test_a_confirmation_applies_exactly_the_proposed_change(api_key_api, key_flows, kube):
    task, pending, config = key_flows.propose_scale(2)
    assert task["status"]["state"] == "TASK_STATE_INPUT_REQUIRED" and pending, status_text(task)
    assert pending["action"] in SCALE_ACTIONS and pending["before"] == {"replicas": 1} and pending["after"] == {"replicas": 2}
    assert kube.replicas() == 1, "a proposal changed the cluster"

    mark = len(api_key_api.log())
    done = key_flows.approve(task, pending, config)
    assert done["status"]["state"] == "TASK_STATE_COMPLETED", status_text(done)
    result = artifact(done, "action_result")
    assert result["status"] == "succeeded" and result["proposal_id"] == pending["id"] and "approval" not in result
    assert kube.replicas() == 2
    assert len(kube.pods()) == 2

    accepted = [e for e in task_events(api_key_api, mark) if e.get("outcome") == "accepted" and e.get("confirmation") == "True"]
    assert [(e["pending_action_id"], e["caller"], e["auth_method"]) for e in accepted] == [(pending["id"], "fullstack-a", "api_key")]


def test_a_confirmation_naming_another_id_is_refused_and_the_task_keeps_waiting(api_key_api, key_flows, kube):
    task, pending, config = key_flows.propose_scale(2)
    assert pending, status_text(task)
    mark = len(api_key_api.log())

    done = key_flows.client.confirm(task, {"id": "00000000-0000-4000-8000-000000000000"}, config)

    assert done["status"]["state"] == "TASK_STATE_INPUT_REQUIRED", status_text(done)
    assert "Could not find a pending action" in status_text(done) and "nothing was changed" in status_text(done)
    assert artifact(done, "action_result") is None
    assert [e.get("outcome") for e in task_events(api_key_api, mark) if e.get("confirmation") == "True"] == ["pending_action_not_found"]
    time.sleep(3)
    assert kube.replicas() == 1, "a refused confirmation changed the cluster"

    # The proposal is still there to be confirmed with its own id.
    applied = key_flows.approve(task, pending, config)
    assert applied["status"]["state"] == "TASK_STATE_COMPLETED", status_text(applied)
    assert kube.replicas() == 2


def test_a_second_confirmation_of_an_applied_proposal_changes_nothing(key_flows, kube):
    task, pending, config = key_flows.propose_scale(2)
    done = key_flows.approve(task, pending, config)
    assert done["status"]["state"] == "TASK_STATE_COMPLETED", status_text(done)
    assert kube.replicas() == 2
    kube.set_replicas(1)

    resp = key_flows.client.send_raw("approved", {**config, "confirm_pending_action": {"id": pending["id"]}}, task_id=task["id"], context_id=task.get("contextId") or "")

    # The A2A layer refuses any message to a finished task, before the executor reads it.
    assert resp.status_code == 400 and "terminal state" in resp.text
    time.sleep(3)
    assert kube.replicas() == 1, "a second confirmation of an applied proposal changed the cluster"


def test_a_cancelled_proposal_cannot_be_confirmed(key_flows, kube):
    task, pending, config = key_flows.propose_scale(2)
    key_flows.client.cancel(task["id"])

    resp = key_flows.client.send_raw("approved", {**config, "confirm_pending_action": {"id": pending["id"]}}, task_id=task["id"], context_id=task.get("contextId") or "")

    assert resp.status_code == 400 and "terminal state" in resp.text
    time.sleep(3)
    assert kube.replicas() == 1
