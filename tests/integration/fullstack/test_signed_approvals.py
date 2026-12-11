"""Signed approvals end to end (jwt configuration): propose -> a person approves -> applied on the kind cluster ->
verified with kubectl, and every way a confirmation without a valid approval must change nothing.

A refused confirmation fails the task, so each refusal case makes its own fresh proposal. The proposal is a typed
scale of fs-plain from 1 to 2 replicas; "nothing changed" is read back from the cluster a few seconds after the
refusal, when a run that had wrongly started would have written."""

import copy
import time

import pytest

from .conftest import SCALE_ACTIONS
from .helpers import artifact, audit_events, claims_of, content_digest, status_text

pytestmark = pytest.mark.fullstack


@pytest.fixture(autouse=True)
def one_replica(kube):
    kube.set_replicas(1)
    yield
    kube.set_replicas(1)


def task_events(api, mark: int) -> list[dict]:
    return [e for e in audit_events(api.log()[mark:]) if e.get("phase") == "task"]


def assert_refused(kube, done: dict, wording: str) -> None:
    # Refused, and the task keeps waiting on its proposal: a request that is not a valid confirmation ends nothing.
    assert done["status"]["state"] == "TASK_STATE_INPUT_REQUIRED", status_text(done)
    assert wording in status_text(done)
    assert "This confirmation was refused and nothing was changed" in status_text(done)
    assert artifact(done, "action_result") is None
    time.sleep(3)
    assert kube.replicas() == 1, "a refused confirmation changed the cluster"


def test_a_signed_approval_applies_exactly_the_approved_change(jwt_api, jwt_flows, approval_signer, request_signer, kube):
    task, pending, config = jwt_flows.propose_scale(2)
    assert task["status"]["state"] == "TASK_STATE_INPUT_REQUIRED" and pending, status_text(task)
    assert pending["action"] in SCALE_ACTIONS and pending["before"] == {"replicas": 1} and pending["after"] == {"replicas": 2}
    published = next(a for a in task["artifacts"] if a["name"] == "pending_action")
    # The digest the agent will compare against is published so a signer can check its own computation.
    assert published["metadata"]["digest"] == content_digest(pending)
    assert kube.replicas() == 1, "a proposal changed the cluster"

    mark = len(jwt_api.log())
    token = approval_signer.token(task["id"], pending)
    done = jwt_flows.client.confirm(task, {"id": pending["id"], "approval_token": token}, config)
    assert done["status"]["state"] == "TASK_STATE_COMPLETED", status_text(done)
    result = artifact(done, "action_result")
    assert result["status"] == "succeeded" and result["proposal_id"] == pending["id"]
    assert result["approval"]["approver"] == approval_signer.approver
    assert result["approval"]["approval_id"] == claims_of(token)["jti"]
    assert kube.replicas() == 2
    assert len(kube.pods()) == 2

    accepted = [e for e in task_events(jwt_api, mark) if e.get("outcome") == "accepted" and e.get("confirmation") == "True"]
    assert len(accepted) == 1
    event = accepted[0]
    assert event["approver"] == approval_signer.approver and event["digest"] == content_digest(pending)
    assert event["pending_action_id"] == pending["id"] and event["approval_id"] == claims_of(token)["jti"]
    assert event["caller"] == request_signer.subject and event["auth_method"] == "jwt"


def _refusal(jwt_api, jwt_flows, kube, confirmation, wording: str, reason: str, *, before=None):
    task, pending, config = jwt_flows.propose_scale(2)
    assert pending, status_text(task)
    extra = before(task, pending) if before else None
    mark = len(jwt_api.log())
    done = jwt_flows.client.confirm(task, confirmation(task, pending, extra), config)
    assert_refused(kube, done, wording)
    reasons = [e.get("reason") for e in task_events(jwt_api, mark) if e.get("outcome") == "approval_invalid"]
    assert reasons == [reason]
    return task, pending


def test_no_token_is_refused(jwt_api, jwt_flows, kube):
    _refusal(jwt_api, jwt_flows, kube, lambda t, p, _: {"id": p["id"]}, "it carries no approval_token", "approval_token_missing")


def test_a_token_over_other_content_is_refused(jwt_api, jwt_flows, kube, approval_signer):
    def tampered(task, pending, _):
        other = copy.deepcopy(pending)
        other["after"] = {"replicas": 20}
        return {"id": pending["id"], "approval_token": approval_signer.token(task["id"], pending, digest=content_digest(other))}

    _refusal(jwt_api, jwt_flows, kube, tampered, "does not match the content of the proposal", "wrong_digest")


def test_an_approval_of_another_task_is_refused(jwt_api, jwt_flows, kube, approval_signer):
    def other_task(task, pending):
        other, other_pending, _ = jwt_flows.propose_scale(2)
        jwt_flows.client.cancel(other["id"])
        return other, other_pending

    def confirmation(task, pending, extra):
        other, other_pending = extra
        # A valid approval of the other proposal, presented on this task.
        return {"id": pending["id"], "approval_token": approval_signer.token(other["id"], other_pending)}

    _refusal(jwt_api, jwt_flows, kube, confirmation, "issued for a different task", "wrong_task", before=other_task)


def test_an_approval_of_another_pending_action_is_refused(jwt_api, jwt_flows, kube, approval_signer):
    def confirmation(task, pending, _):
        other = {**pending, "id": "00000000-0000-4000-8000-000000000000"}
        return {"id": pending["id"], "approval_token": approval_signer.token(task["id"], other, digest=content_digest(pending))}

    _refusal(jwt_api, jwt_flows, kube, confirmation, "issued for a different pending action", "wrong_pending_action")


def test_an_approval_signed_with_the_request_key_is_refused(jwt_api, jwt_flows, kube, approval_signer, request_key):
    _refusal(jwt_api, jwt_flows, kube,
             lambda t, p, _: {"id": p["id"], "approval_token": approval_signer.token(t["id"], p, key=request_key)},
             "signed with the request-signing key", "signed_with_request_key")


def test_an_approval_signed_with_an_unknown_key_is_refused(jwt_api, jwt_flows, kube, approval_signer, forger_key):
    _refusal(jwt_api, jwt_flows, kube,
             lambda t, p, _: {"id": p["id"], "approval_token": approval_signer.token(t["id"], p, key=forger_key)},
             "its approval token is not valid", "bad_signature")


def test_an_expired_approval_is_refused(jwt_api, jwt_flows, kube, approval_signer):
    now = int(time.time())
    _refusal(jwt_api, jwt_flows, kube,
             lambda t, p, _: {"id": p["id"], "approval_token": approval_signer.token(t["id"], p, iat=now - 200, exp=now - 60)},
             "has expired", "expired")


def test_an_approval_valid_for_too_long_is_refused(jwt_api, jwt_flows, kube, approval_signer):
    now = int(time.time())
    _refusal(jwt_api, jwt_flows, kube,
             lambda t, p, _: {"id": p["id"], "approval_token": approval_signer.token(t["id"], p, iat=now, exp=now + 3000)},
             "valid for longer than this agent accepts", "lifetime_too_long")


def test_an_approval_for_another_agent_audience_is_refused(jwt_api, jwt_flows, kube, approval_signer):
    _refusal(jwt_api, jwt_flows, kube,
             lambda t, p, _: {"id": p["id"], "approval_token": approval_signer.token(t["id"], p, aud="https://another-agent.fullstack.test")},
             "its approval token is not valid", "wrong_audience")


def test_a_reused_jti_and_a_second_confirmation_are_refused(jwt_api, jwt_flows, kube, approval_signer):
    task, pending, config = jwt_flows.propose_scale(2)
    token = approval_signer.token(task["id"], pending)
    jti = claims_of(token)["jti"]
    done = jwt_flows.client.confirm(task, {"id": pending["id"], "approval_token": token}, config)
    assert done["status"]["state"] == "TASK_STATE_COMPLETED", status_text(done)
    assert kube.replicas() == 2
    kube.set_replicas(1)

    # The same task again, with a fresh valid token for the pending action it already applied.
    resp = jwt_flows.client.send_raw(
        "approved", {**config, "confirm_pending_action": {"id": pending["id"], "approval_token": approval_signer.token(task["id"], pending)}},
        task_id=task["id"], context_id=task.get("contextId") or "",
    )
    # The A2A layer refuses any message to a finished task, before the executor reads it.
    assert resp.status_code == 400 and "terminal state" in resp.text
    time.sleep(3)
    assert kube.replicas() == 1, "a second confirmation of an applied proposal changed the cluster"

    # A new proposal approved with a token reusing the first token's jti.
    _refusal(jwt_api, jwt_flows, kube,
             lambda t, p, _: {"id": p["id"], "approval_token": approval_signer.token(t["id"], p, jti=jti)},
             "has already been used", "replayed")


def test_a_cancelled_proposal_cannot_be_approved(jwt_flows, kube, approval_signer):
    task, pending, config = jwt_flows.propose_scale(2)
    jwt_flows.client.cancel(task["id"])
    resp = jwt_flows.client.send_raw(
        "approved", {**config, "confirm_pending_action": {"id": pending["id"], "approval_token": approval_signer.token(task["id"], pending)}},
        task_id=task["id"], context_id=task.get("contextId") or "",
    )
    assert resp.status_code == 400 and "terminal state" in resp.text
    time.sleep(3)
    assert kube.replicas() == 1
