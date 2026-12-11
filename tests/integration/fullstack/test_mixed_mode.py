"""api_key_or_jwt with signed approvals: callers moving from keys to tokens. Either credential is enough to call
the agent, and neither is enough to approve: a caller holding only an API key (a leaked one, say) can propose a change
but not apply it."""

import time
import uuid

import httpx
import pytest

from .helpers import artifact, audit_events, status_text

pytestmark = pytest.mark.fullstack


def probe(api, headers: dict) -> httpx.Response:
    return httpx.get(f"{api.url}/tasks/{uuid.uuid4()}", headers={"A2A-Version": "1.0", **headers}, timeout=10)


def last_request_event(api, mark: int) -> dict:
    return [e for e in audit_events(api.log()[mark:]) if e.get("phase") == "request"][-1]


def test_the_agent_card_advertises_both_schemes_as_alternatives(mixed_api):
    card = httpx.get(f"{mixed_api.url}/.well-known/agent-card.json").json()
    assert set(card["securitySchemes"]) == {"apiKeyAuth", "bearerAuth"}
    assert sorted(list(r["schemes"]) for r in card["securityRequirements"]) == [["apiKeyAuth"], ["bearerAuth"]]


def test_either_credential_is_accepted_and_neither_wrong_one(mixed_api, canaries, request_signer, forger_key):
    key, token = canaries.values["api_key"], request_signer.token()
    cases = [
        ({"x-api-key": key}, "accepted", "api_key", None),
        ({"Authorization": f"Bearer {token}"}, "accepted", "jwt", None),
        ({"x-api-key": "wrong"}, "auth_failed", "api_key", "invalid_api_key"),
        ({"Authorization": f"Bearer {request_signer.token(key=forger_key)}"}, "auth_failed", "jwt", "jwt_bad_signature"),
        ({}, "auth_failed", "none", "missing_credentials"),
        # A bad token beside a good key: the key decides (the documented either-or).
        ({"Authorization": f"Bearer {request_signer.token(key=forger_key)}", "x-api-key": key}, "accepted", "api_key", None),
    ]
    for headers, outcome, method, reason in cases:
        mark = len(mixed_api.log())
        resp = probe(mixed_api, headers)
        event = last_request_event(mixed_api, mark)
        assert (event["outcome"], event["auth_method"], event.get("reason")) == (outcome, method, reason), sorted(headers)
        if outcome == "auth_failed":
            assert resp.status_code == 401 and resp.json() == {"detail": "Invalid or missing credentials"}
            assert resp.headers.get("www-authenticate") == "Bearer"
        else:
            assert resp.status_code not in (401, 429)


def test_an_api_key_alone_cannot_approve_its_own_proposal(mixed_flows, kube):
    kube.set_replicas(1)
    try:
        task, pending, config = mixed_flows.propose_scale(2)
        assert pending, status_text(task)
        refused = mixed_flows.client.confirm(task, {"id": pending["id"]}, config)
        assert refused["status"]["state"] == "TASK_STATE_INPUT_REQUIRED" and "no approval_token" in status_text(refused)
        time.sleep(3)
        assert kube.replicas() == 1

        task, pending, config = mixed_flows.propose_scale(2)
        done = mixed_flows.approve(task, pending, config)
        assert done["status"]["state"] == "TASK_STATE_COMPLETED", status_text(done)
        assert artifact(done, "action_result")["approval"]["approver"] == mixed_flows.approvals.approver
        assert kube.replicas() == 2
    finally:
        kube.set_replicas(1)
