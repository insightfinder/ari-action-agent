"""Signed request tokens (AGENT_AUTH_MODE=jwt): what the agent accepts and refuses at its entry, end to end through
the real API process. Every refusal is the same 401 to the caller; the reason is asserted from the audit log."""

import time
import uuid

import httpx
import pytest

from .conftest import JWT_AUDIENCE
from .helpers import audit_events, sign, unsigned

pytestmark = pytest.mark.fullstack


def probe(api, headers: dict) -> httpx.Response:
    """An authenticated-only operation with no side effect: tasks/get of a task that does not exist. Anything but a
    401/429 means the credential was accepted."""
    return httpx.get(f"{api.url}/tasks/{uuid.uuid4()}", headers={"A2A-Version": "1.0", **headers}, timeout=10)


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def reasons_since(api, mark: int) -> list[str]:
    return [e.get("reason") for e in audit_events(api.log()[mark:]) if e.get("phase") == "request" and e.get("outcome") == "auth_failed"]


def test_a_valid_token_is_accepted_and_audited_with_its_subject(jwt_api, request_signer):
    mark = len(jwt_api.log())
    resp = probe(jwt_api, bearer(request_signer.token()))
    assert resp.status_code not in (401, 429)
    accepted = [e for e in audit_events(jwt_api.log()[mark:]) if e.get("outcome") == "accepted" and e.get("phase") == "request"]
    assert accepted and accepted[-1]["caller"] == request_signer.subject and accepted[-1]["auth_method"] == "jwt"


def _now() -> int:
    return int(time.time())


CASES = {
    # exp more than the 30 s clock skew in the past, lifetime still within 300 s.
    "expired": (lambda s, k: s.token(iat=_now() - 200, exp=_now() - 60), "jwt_expired"),
    "wrong_audience": (lambda s, k: s.token(aud="https://another-agent.fullstack.test"), "jwt_wrong_audience"),
    "audience_of_the_public_default": (lambda s, k: s.token(aud="http://localhost:8000"), "jwt_wrong_audience"),
    "wrong_issuer": (lambda s, k: s.token(iss="someone-else"), "jwt_wrong_issuer"),
    "forged_by_an_unknown_key": (lambda s, k: s.token(key=k["forger"]), "jwt_bad_signature"),
    "signed_with_the_approval_key": (lambda s, k: s.token(key=k["approval"]), "jwt_bad_signature"),
    "lifetime_over_300s": (lambda s, k: s.token(iat=_now(), exp=_now() + 301), "jwt_lifetime_too_long"),
    "issued_in_the_future": (lambda s, k: s.token(iat=_now() + 120, exp=_now() + 180), "jwt_issued_in_future"),
    "not_yet_valid": (lambda s, k: s.token(nbf=_now() + 120), "jwt_not_yet_valid"),
    "no_jti": (lambda s, k: s.token(jti=None), "jwt_missing_jti"),
    "no_sub": (lambda s, k: s.token(sub=None), "jwt_missing_sub"),
    # An empty signature part is not even a JWS; with a signature appended, "none" is still not an algorithm.
    "alg_none": (lambda s, k: unsigned(s.claims()), "jwt_malformed"),
    "alg_none_with_a_signature": (lambda s, k: unsigned(s.claims()) + "c2ln", "jwt_algorithm_not_allowed"),
    "alg_hs256": (lambda s, k: sign(s.key, s.claims(), {"alg": "HS256", "typ": "JWT"}), "jwt_algorithm_not_allowed"),
    "crit_header": (lambda s, k: sign(s.key, s.claims(), {"alg": "EdDSA", "crit": ["exp"]}), "jwt_unsupported_header"),
    "garbage": (lambda s, k: "not.a.token", "jwt_malformed"),
}


@pytest.mark.parametrize("case", sorted(CASES))
def test_a_bad_token_is_a_uniform_401_with_its_reason_in_the_audit_log(case, jwt_api, request_signer, forger_key, approval_key):
    make, reason = CASES[case]
    token = make(request_signer, {"forger": forger_key, "approval": approval_key})
    mark = len(jwt_api.log())
    resp = probe(jwt_api, bearer(token))
    assert resp.status_code == 401
    assert resp.json() == {"detail": "Invalid or missing credentials"}
    assert resp.headers.get("www-authenticate") == "Bearer"
    assert reasons_since(jwt_api, mark) == [reason]


def test_a_token_is_accepted_once(jwt_api, request_signer):
    token = request_signer.token()
    assert probe(jwt_api, bearer(token)).status_code not in (401, 429)
    mark = len(jwt_api.log())
    again = probe(jwt_api, bearer(token))
    assert again.status_code == 401
    assert reasons_since(jwt_api, mark) == ["jwt_replayed"]


def test_a_refused_token_does_not_use_up_its_jti(jwt_api, request_signer):
    jti = uuid.uuid4().hex
    assert probe(jwt_api, bearer(request_signer.token(jti=jti, aud="https://wrong.fullstack.test"))).status_code == 401
    assert probe(jwt_api, bearer(request_signer.token(jti=jti))).status_code not in (401, 429)


def test_no_credential_and_api_keys_are_refused_in_jwt_mode(jwt_api, canaries):
    mark = len(jwt_api.log())
    none = probe(jwt_api, {})
    key = probe(jwt_api, {"x-api-key": canaries.values["api_key"]})
    dev = probe(jwt_api, {"x-api-key": "change-me-dev-key"})
    assert [r.status_code for r in (none, key, dev)] == [401, 401, 401]
    assert none.json() == key.json() == dev.json() == {"detail": "Invalid or missing credentials"}
    assert reasons_since(jwt_api, mark) == ["missing_credentials"] * 3


def test_every_a2a_route_needs_a_token(jwt_api):
    task = str(uuid.uuid4())
    routes = [
        ("POST", "/message:send", {"message": {"message_id": "m", "role": "ROLE_USER", "parts": [{"text": "x"}]}}),
        ("GET", f"/tasks/{task}", None),
        ("POST", f"/tasks/{task}:cancel", None),
        ("GET", "/tasks", None),
        ("POST", "/", {"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {}}),
    ]
    for method, path, body in routes:
        resp = httpx.request(method, jwt_api.url + path, json=body, headers={"A2A-Version": "1.0"}, timeout=10)
        assert resp.status_code == 401, f"{method} {path} answered {resp.status_code}"
    assert httpx.get(f"{jwt_api.url}/healthz").status_code == 200
    assert httpx.get(f"{jwt_api.url}/.well-known/agent-card.json").status_code == 200


def test_the_agent_card_advertises_only_bearer_with_the_audience(jwt_api):
    card = httpx.get(f"{jwt_api.url}/.well-known/agent-card.json").json()
    schemes = card["securitySchemes"]
    assert set(schemes) == {"bearerAuth"}
    bearer_scheme = schemes["bearerAuth"]["httpAuthSecurityScheme"]
    assert bearer_scheme["scheme"] == "Bearer" and bearer_scheme["bearerFormat"] == "JWT"
    assert JWT_AUDIENCE in bearer_scheme["description"]
    assert [list(r["schemes"]) for r in card["securityRequirements"]] == [["bearerAuth"]]
