"""The API-key configuration (x-api-key only, key ids, writes switch file, audit log on), through the real API process."""

import uuid

import httpx
import pytest

from .conftest import NS
from .helpers import artifact, audit_events, status_text

pytestmark = pytest.mark.fullstack

UNAUTHORIZED = {"detail": "Invalid or missing x-api-key"}


def probe(api, headers: dict) -> httpx.Response:
    return httpx.get(f"{api.url}/tasks/{uuid.uuid4()}", headers={"A2A-Version": "1.0", **headers}, timeout=10)


def request_events(api, mark: int) -> list[dict]:
    return [e for e in audit_events(api.log()[mark:]) if e.get("phase") == "request"]


def test_the_agent_card_advertises_only_the_api_key_scheme(api_key_api):
    card = httpx.get(f"{api_key_api.url}/.well-known/agent-card.json").json()
    assert set(card["securitySchemes"]) == {"apiKeyAuth"}
    scheme = card["securitySchemes"]["apiKeyAuth"]["apiKeySecurityScheme"]
    assert scheme["location"] == "header" and scheme["name"] == "x-api-key"
    assert [list(r["schemes"]) for r in card["securityRequirements"]] == [["apiKeyAuth"]]


def test_missing_and_wrong_keys_all_get_the_same_401(api_key_api, canaries):
    """One answer for every wrong key, whatever its length or how close it is to a real one. The comparison itself is
    constant-time in code (hmac.compare_digest over SHA-256 digests, every key, no early exit; unit-tested); its
    timing is not measured here, where loopback HTTP jitter would swamp it."""
    key = canaries.values["api_key"]
    variants = {
        "missing": None,
        "empty": "",
        "short": "x",
        "long": "y" * 4096,
        "near_miss": key[:-1] + ("0" if key[-1] != "0" else "1"),
        "prefix": key[:-4],
        "extended": key + "0",
        "upper_case": key.upper(),
        "dev_key": "change-me-dev-key",
        "key_id_instead_of_key": "fullstack-a",
    }
    mark = len(api_key_api.log())
    answers = {}
    for label, value in variants.items():
        resp = probe(api_key_api, {} if value is None else {"x-api-key": value})
        answers[label] = (resp.status_code, resp.json(), sorted(h for h in resp.headers if h != "date"))
    assert {label: a[0] for label, a in answers.items()} == {label: 401 for label in variants}
    assert all(a[1] == UNAUTHORIZED for a in answers.values())
    assert len({tuple(a[2]) for a in answers.values()}) == 1, "the 401s differ in their headers"
    reasons = [e.get("reason") for e in request_events(api_key_api, mark)]
    assert reasons == ["missing_credentials", "missing_credentials"] + ["invalid_api_key"] * (len(variants) - 2)
    log = api_key_api.log()
    assert not canaries.find(log, ["api_key", "api_key_other"])
    assert key[:-1] not in log, "a presented key reached the log"


def test_every_key_is_accepted_and_audited_under_its_id(api_key_api, canaries):
    mark = len(api_key_api.log())
    for label in ("api_key", "api_key_other"):
        assert probe(api_key_api, {"x-api-key": canaries.values[label]}).status_code not in (401, 429)
    callers = [(e["caller"], e["auth_method"]) for e in request_events(api_key_api, mark) if e.get("outcome") == "accepted"]
    assert callers == [("fullstack-a", "api_key"), ("fullstack-b", "api_key")]


def test_every_a2a_route_needs_a_key(api_key_api):
    task = str(uuid.uuid4())
    for method, path in (("POST", "/message:send"), ("GET", f"/tasks/{task}"), ("POST", f"/tasks/{task}:cancel"), ("POST", "/")):
        resp = httpx.request(method, api_key_api.url + path, json={}, headers={"A2A-Version": "1.0"}, timeout=10)
        assert resp.status_code == 401, f"{method} {path} answered {resp.status_code}"
    assert httpx.get(f"{api_key_api.url}/healthz").status_code == 200


def test_a_bare_confirmation_applies_the_change_and_is_audited_without_an_approver(api_key_api, key_flows, kube):
    kube.set_replicas(1)
    try:
        task, pending, config = key_flows.propose_scale(2)
        assert pending, status_text(task)
        published = next(a for a in task["artifacts"] if a["name"] == "pending_action")
        assert not (published.get("metadata") or {}).get("digest"), "no digest is published"
        mark = len(api_key_api.log())
        done = key_flows.approve(task, pending, config)
        assert done["status"]["state"] == "TASK_STATE_COMPLETED", status_text(done)
        result = artifact(done, "action_result")
        assert result["status"] == "succeeded" and "approval" not in result
        assert kube.replicas() == 2
        confirmed = [e for e in audit_events(api_key_api.log()[mark:]) if e.get("phase") == "task" and e.get("confirmation") == "True"]
        assert [(e["outcome"], e["caller"], e["pending_action_id"]) for e in confirmed] == [("accepted", "fullstack-a", pending["id"])]
        assert not {"approver", "digest", "approval_id"} & set(confirmed[0])
    finally:
        kube.set_replicas(1)


def test_the_audit_log_has_one_event_per_request_and_no_credential_or_prompt(api_key_api, key_flows, canaries):
    mark = len(api_key_api.log())
    before = key_flows.client.requests
    marker = canaries.values["prompt_marker"]
    task = key_flows.query(f"list the pods in namespace {NS} for ticket {marker}",
                           {"kind": "Pod", "namespace": NS, "filters": [], "sort": [], "columns": None, "limit": None})
    assert task["status"]["state"] == "TASK_STATE_COMPLETED", status_text(task)
    sent = key_flows.client.requests - before
    events = audit_events(api_key_api.log()[mark:])
    requests = [e for e in events if e.get("phase") == "request"]
    assert len(requests) == sent and all(e["outcome"] == "accepted" and e["caller"] == "fullstack-a" for e in requests)
    assert {e["http_method"] for e in requests} == {"POST", "GET"}
    decisions = [e for e in events if e.get("phase") == "task"]
    assert [(e["outcome"], e["a2a_method"], e["confirmation"]) for e in decisions] == [("accepted", "message/send", "False")]
    assert decisions[0]["task_id"] == task["id"]
    for event in requests + decisions:
        assert event.get("time") and event.get("client_ip") == "127.0.0.1"
    log = api_key_api.log()
    assert not canaries.find(log, ["api_key", "api_key_other", "llm_key", "prompt_marker", "secret_value"])
