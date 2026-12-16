"""Shared pieces for the A2A entry-security tests: an app wired to a scripted stand-in for Temporal."""

import json
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import common.a2a_server.executor as executor_module  # noqa: E402
from common.agent_meta import get_agent_meta  # noqa: E402
from common.app_factory import create_app  # noqa: E402
from common.settings import get_settings  # noqa: E402

API_KEY = "planted-api-key-0f3a9c"  # gitleaks:allow
LLM_KEY = "planted-llm-key-77d1"  # gitleaks:allow
PROMPT = "planted prompt: scale checkout to 5 replicas"
PEER = ("203.0.113.9", 50000)

# Every entry-security setting at its default, so a developer's own .env cannot change a test.
_DEFAULTS = {
    "AGENT_KIND": "jenkins",
    "AGENT_API_KEYS": API_KEY,
    "AGENT_PUBLIC_URL": "https://agent.test",
    "ALLOW_PLAINTEXT_TEMPORAL_PAYLOADS": "true",
    "TASK_STORE_ROOT": "",
    "TRACE_SERVER_URL": "",
    "AGENT_API_KEYS_FILE": "",
    "AGENT_API_KEY_IDS": "false",
    "AGENT_TRUSTED_PROXY_CIDRS": "",
    "AGENT_AUTH_MAX_FAILURES": "0",
    "AGENT_AUTH_FAILURE_WINDOW_SECONDS": "60",
    "AGENT_AUTH_LOCKOUT_SECONDS": "300",
    "AGENT_WRITES_ENABLED": "true",
    "AGENT_WRITES_SWITCH_FILE": "",
    "AGENT_AUDIT_LOG": "false",
}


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


class _RunHandle:
    """A run looked up by its id, as an API process that did not start it does."""

    def __init__(self, temporal: "FakeTemporal", workflow_id: str):
        self._temporal, self._id = temporal, workflow_id

    async def cancel(self) -> None:
        self._temporal.cancelled.append(self._id)


class FakeTemporal:
    """Each started workflow gets the next scripted result; by default a proposal first, then a
    completed change for every confirmation."""

    def __init__(self, confirmed_results: list[dict] | None = None):
        self.started: list[dict] = []
        self.cancelled: list[str] = []
        self._confirmed_results = list(confirmed_results or [])

    async def start_workflow(self, _run, workflow_input, id, task_queue):  # noqa: A002 - Temporal's own name
        self.started.append(workflow_input)
        if workflow_input.get("confirmed_action"):
            if self._confirmed_results:
                return _Handle(self._confirmed_results.pop(0))
            return _Handle({"status": "completed", "message": "applied", "action_result": {"ran": True}})
        return _Handle({"status": "needs_approval", "message": "please approve", "pending_action": dict(PENDING)})

    def get_workflow_handle(self, workflow_id):
        return _RunHandle(self, workflow_id)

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


def make_async_client(monkeypatch, temporal: FakeTemporal, **env) -> httpx.AsyncClient:
    """The same app on the test's own event loop, as under uvicorn: a task stays with the SDK from one request to the
    next. (`TestClient` runs each request on a loop of its own, which ends whatever the request left running.)"""
    app = make_client(monkeypatch, temporal, **env).app
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False, client=PEER)
    return httpx.AsyncClient(transport=transport, base_url="http://agent.test", headers=KEY_HEADERS, timeout=20)


def headers(**extra) -> dict:
    return {"A2A-Version": "1.0", **extra}


KEY_HEADERS = headers(**{"x-api-key": API_KEY})


def message_body(data, task: dict | None = None, **configuration) -> dict:
    """The body of a send. `data` is the data part; an object also gets the caller's `llm` block."""
    if isinstance(data, dict):
        data = {"llm": {"provider": "anthropic", "api_key": LLM_KEY}, **data}
    message = {
        "role": "ROLE_USER",
        "messageId": uuid.uuid4().hex,
        "parts": [{"text": PROMPT}, {"data": data}],
    }
    if task:
        message["taskId"] = task["id"]
        message["contextId"] = task["contextId"]
    return {"message": message, **({"configuration": configuration} if configuration else {})}


def send(client: TestClient, data: dict, task: dict | None = None, auth: dict | None = None):
    return client.post("/message:send", json=message_body(data, task), headers=auth or KEY_HEADERS)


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
