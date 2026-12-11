"""Shared pieces for the A2A entry-security tests: key pairs, token minting the way a caller
would do it, and an app wired to a scripted stand-in for Temporal."""

import base64
import json
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec, ed25519  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import common.a2a_server.executor as executor_module  # noqa: E402
from common.agent_meta import get_agent_meta  # noqa: E402
from common.app_factory import create_app  # noqa: E402
from common.settings import get_settings  # noqa: E402

API_KEY = "planted-api-key-0f3a9c"  # gitleaks:allow
LLM_KEY = "planted-llm-key-77d1"  # gitleaks:allow
PROMPT = "planted prompt: scale checkout to 5 replicas"
AUDIENCE = "https://agent.test"
ISSUER = "mcp-service"
PEER = ("203.0.113.9", 50000)

# Every entry-security setting at its default, so a developer's own .env cannot change a test.
_DEFAULTS = {
    "AGENT_KIND": "jenkins",
    "AGENT_API_KEYS": API_KEY,
    "AGENT_PUBLIC_URL": AUDIENCE,
    "ALLOW_PLAINTEXT_TEMPORAL_PAYLOADS": "true",
    "TASK_STORE_ROOT": "",
    "TRACE_SERVER_URL": "",
    "AGENT_AUTH_MODE": "api_key",
    "AGENT_API_KEYS_FILE": "",
    "AGENT_API_KEY_IDS": "false",
    "AGENT_TRUSTED_PROXY_CIDRS": "",
    "AGENT_AUTH_MAX_FAILURES": "0",
    "AGENT_AUTH_FAILURE_WINDOW_SECONDS": "60",
    "AGENT_AUTH_LOCKOUT_SECONDS": "300",
    "AGENT_JWT_PUBLIC_KEYS": "",
    "AGENT_JWT_PUBLIC_KEYS_FILE": "",
    "AGENT_JWT_ISSUERS": "",
    "AGENT_JWT_AUDIENCE": "",
    "AGENT_JWT_ALGORITHMS": "EdDSA",
    "AGENT_JWT_MAX_LIFETIME_SECONDS": "300",
    "AGENT_TOKEN_CLOCK_SKEW_SECONDS": "30",
    "AGENT_APPROVAL_PUBLIC_KEYS": "",
    "AGENT_APPROVAL_PUBLIC_KEYS_FILE": "",
    "AGENT_APPROVAL_MAX_LIFETIME_SECONDS": "300",
    "AGENT_WRITES_ENABLED": "true",
    "AGENT_WRITES_SWITCH_FILE": "",
    "AGENT_AUDIT_LOG": "false",
    "AGENT_ALLOW_UNSIGNED_APPROVALS": "false",
}


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


class KeyPair:
    def __init__(self, algorithm: str = "EdDSA"):
        self.algorithm = algorithm
        self.private = ed25519.Ed25519PrivateKey.generate() if algorithm == "EdDSA" else ec.generate_private_key(ec.SECP256R1())
        self.public_pem = self.private.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        ).decode()

    def jwk(self, kid: str) -> dict:
        raw = self.private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        return {"kty": "OKP", "crv": "Ed25519", "kid": kid, "x": b64url(raw)}

    def sign(self, claims: dict, header: dict | None = None) -> str:
        """A compact JWS, built by hand the way the docs tell a caller to."""
        head = {"alg": self.algorithm, "typ": "JWT", **(header or {})}
        signed = f"{b64url(json.dumps(head).encode())}.{b64url(json.dumps(claims).encode())}"
        if self.algorithm == "EdDSA":
            signature = self.private.sign(signed.encode())
        else:
            r, s = decode_dss_signature(self.private.sign(signed.encode(), ec.ECDSA(hashes.SHA256())))
            signature = r.to_bytes(32, "big") + s.to_bytes(32, "big")
        return f"{signed}.{b64url(signature)}"


def request_claims(**overrides) -> dict:
    now = int(time.time())
    claims = {"iss": ISSUER, "sub": "mcp-service/prod", "aud": AUDIENCE, "iat": now, "exp": now + 60, "jti": uuid.uuid4().hex}
    claims.update(overrides)
    return {name: value for name, value in claims.items() if value is not None}


def approval_claims(task_id: str, pending_action_id: str, digest: str, **overrides) -> dict:
    now = int(time.time())
    claims = {
        "task_id": task_id,
        "pending_action_id": pending_action_id,
        "digest": digest,
        "approver": "alice@example.com",
        "iat": now,
        "exp": now + 120,
        "jti": uuid.uuid4().hex,
    }
    claims.update(overrides)
    return {name: value for name, value in claims.items() if value is not None}


PENDING = {
    "id": "pa1",
    "action": "trigger_build",
    "job": "deploy/checkout",
    "parameters": {"replicas": 5, "ratio": 0.5, "note": "café"},
}


class _Handle:
    def __init__(self, result: dict):
        self._result = result

    async def result(self) -> dict:
        return self._result


class FakeTemporal:
    """Each started workflow gets the next scripted result; by default a proposal first, then a
    completed change for every confirmation."""

    def __init__(self, confirmed_results: list[dict] | None = None):
        self.started: list[dict] = []
        self._confirmed_results = list(confirmed_results or [])

    async def start_workflow(self, _run, workflow_input, id, task_queue):  # noqa: A002 - Temporal's own name
        self.started.append(workflow_input)
        if workflow_input.get("confirmed_action"):
            if self._confirmed_results:
                return _Handle(self._confirmed_results.pop(0))
            return _Handle({"status": "completed", "message": "applied", "action_result": {"ran": True}})
        return _Handle({"status": "needs_approval", "message": "please approve", "pending_action": dict(PENDING)})

    @property
    def confirmations(self) -> list[dict]:
        return [started for started in self.started if started.get("confirmed_action")]


def reset_caches() -> None:
    """Both are cached per process, and both follow the environment these tests change."""
    get_settings.cache_clear()
    get_agent_meta.cache_clear()


def make_client(monkeypatch, temporal: FakeTemporal | None = None, peer=PEER, **env) -> TestClient:
    for name, value in {**_DEFAULTS, **env}.items():
        monkeypatch.setenv(name, str(value))
    reset_caches()
    if temporal is not None:

        async def client():
            return temporal

        monkeypatch.setattr(executor_module, "get_temporal_client", client)
    # No `with`: the lifespan's task reconciler would try to reach Temporal.
    return TestClient(create_app(), raise_server_exceptions=False, client=peer)


def headers(**extra) -> dict:
    return {"A2A-Version": "1.0", **extra}


KEY_HEADERS = headers(**{"x-api-key": API_KEY})


def send(client: TestClient, data: dict, task: dict | None = None, auth: dict | None = None):
    message = {
        "role": "ROLE_USER",
        "messageId": uuid.uuid4().hex,
        "parts": [{"text": PROMPT}, {"data": {"llm": {"provider": "anthropic", "api_key": LLM_KEY}, **data}}],
    }
    if task:
        message["taskId"] = task["id"]
        message["contextId"] = task["contextId"]
    return client.post("/message:send", json={"message": message}, headers=auth or KEY_HEADERS)


def propose(client: TestClient, auth: dict | None = None) -> dict:
    """A task paused on PENDING, as the wire shows it."""
    response = send(client, {}, auth=auth)
    assert response.status_code == 200, response.text
    task = response.json()["task"]
    assert task["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
    return task


def pending_artifact(task: dict, action_id: str = "pa1") -> dict:
    for artifact in task["artifacts"]:
        for part in artifact["parts"]:
            if part.get("data", {}).get("id") == action_id:
                return artifact
    raise AssertionError(f"no pending action {action_id}")


def status_text(task: dict) -> str:
    return " ".join(part.get("text", "") for part in task["status"]["message"]["parts"])


def logged(entries: list[dict]) -> str:
    return json.dumps(entries, default=str)
