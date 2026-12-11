"""What the full-stack tests share: signing keys and tokens, an A2A client, the agent's API as a process, and
canaries with a leak scanner.

The signing and digest code is written from docs/K8S_AGENT_INTERFACE.md section 3, not imported from the agent: these
tests hold the agent to the contract a caller (mcp-service) implements, so a drift between the two shows up here.
"""

import base64
import hashlib
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

REPO = Path(__file__).resolve().parents[3]
WAITING = ("TASK_STATE_SUBMITTED", "TASK_STATE_WORKING")
POLL_SECONDS = 0.5


# ---------------------------------------------------------------- keys and tokens


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


@dataclass(repr=False)
class KeyPair:
    private: Ed25519PrivateKey

    def __repr__(self) -> str:
        return "KeyPair(<private>)"

    @classmethod
    def generate(cls) -> "KeyPair":
        return cls(Ed25519PrivateKey.generate())

    @property
    def public_pem(self) -> str:
        return self.private.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo).decode()

    def write_public(self, path: Path) -> Path:
        path.write_text(self.public_pem)
        return path


def sign(key: KeyPair, claims: dict, header: dict | None = None) -> str:
    """A compact JWS signed with EdDSA, as section 11 shows a caller minting one."""
    head = header if header is not None else {"alg": "EdDSA", "typ": "JWT"}
    signed = b64url(json.dumps(head).encode()) + "." + b64url(json.dumps(claims).encode())
    return signed + "." + b64url(key.private.sign(signed.encode()))


def claims_of(token: str) -> dict:
    """The claims of a compact JWS, unverified (the tests read what they themselves signed)."""
    return json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "=" * (-len(token.split(".")[1]) % 4)))


def unsigned(claims: dict) -> str:
    """alg "none": a token with no signature at all."""
    return b64url(json.dumps({"alg": "none", "typ": "JWT"}).encode()) + "." + b64url(json.dumps(claims).encode()) + "."


def normalize(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, float) and value.is_integer() and abs(value) < 2**53:
        return int(value)
    if isinstance(value, dict):
        return {key: normalize(item) for key, item in value.items()}
    if isinstance(value, list):
        return [normalize(item) for item in value]
    return value


def content_digest(data: dict) -> str:
    canonical = json.dumps(normalize(data), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass
class RequestSigner:
    """Mints request JWTs (one per request) the way mcp-service is told to."""

    key: KeyPair = field(repr=False)
    issuer: str
    audience: str
    subject: str = "mcp-service/fullstack"
    minted: list[str] = field(default_factory=list, repr=False)

    def claims(self, **overrides) -> dict:
        now = int(time.time())
        claims = {"iss": self.issuer, "sub": self.subject, "aud": self.audience, "iat": now, "exp": now + 60, "jti": uuid.uuid4().hex}
        claims.update(overrides)
        return {k: v for k, v in claims.items() if v is not None}

    def token(self, key: KeyPair | None = None, header: dict | None = None, **overrides) -> str:
        token = sign(key or self.key, self.claims(**overrides), header)
        self.minted.append(token)
        return token


@dataclass
class ApprovalSigner:
    """Mints approval tokens the way the approving service is told to: over the digest of the pending_action data as
    received, never over the agent's own metadata.digest."""

    key: KeyPair = field(repr=False)
    approver: str = "approver@fullstack.test"
    minted: list[str] = field(default_factory=list, repr=False)

    def token(self, task_id: str, pending: dict, *, key: KeyPair | None = None, **overrides) -> str:
        now = int(time.time())
        claims = {
            "task_id": task_id,
            "pending_action_id": pending["id"],
            "digest": content_digest(pending),
            "approver": self.approver,
            "iat": now,
            "exp": now + 120,
            "jti": uuid.uuid4().hex,
        }
        claims.update(overrides)
        token = sign(key or self.key, {k: v for k, v in claims.items() if v is not None})
        self.minted.append(token)
        return token


# ---------------------------------------------------------------- canaries


class Hidden(str):
    """A canary's value: an ordinary string everywhere (headers, JSON, files), except in its repr, which is what
    pytest prints for a failing assertion or a fixture in a traceback."""

    def __new__(cls, value: str, label: str):
        obj = super().__new__(cls, value)
        obj.label = label
        return obj

    def __repr__(self) -> str:
        return f"<{self.label}>"


@dataclass(repr=False)
class Canaries:
    """Values that must never appear where they do not belong, each under a label. A finding names the label and
    where it was found, never the value, so a failing assertion does not print what it protects."""

    values: dict[str, str] = field(default_factory=dict)

    def __repr__(self) -> str:
        return f"Canaries({sorted(self.values)})"

    def add(self, label: str, value: str | None = None) -> str:
        value = Hidden(value or f"fs{label.replace('_', '')[:8]}{secrets.token_hex(12)}", label)
        self.values[label] = value
        return value

    @staticmethod
    def forms(value: str) -> list[str]:
        raw = value.encode()
        encoded = base64.b64encode(raw).decode()
        return list(dict.fromkeys([value, encoded, encoded.rstrip("="), base64.urlsafe_b64encode(raw).decode().rstrip("=")]))

    def find(self, text: str, labels: list[str] | None = None) -> list[str]:
        found = []
        for label, value in self.values.items():
            if labels is not None and label not in labels:
                continue
            if any(form in text for form in self.forms(value)):
                found.append(label)
        return found


def find_tokens(text: str, tokens: list[str]) -> int:
    """How many of the given tokens (or their signature part) appear in text."""
    return sum(1 for token in tokens if token and (token in text or token.rsplit(".", 1)[-1] in text))


# ---------------------------------------------------------------- the agent's API as a process


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class AgentApi:
    """One uvicorn process of the agent's API (api.main:app, AGENT_KIND=k8s) with one entry-security configuration.

    Started from the working tree with a whitelisted environment and a working directory outside the repository, so
    neither the developer's shell nor the repository's .env (which pydantic-settings reads from the working
    directory) changes what is tested. uvicorn runs with --no-proxy-headers unless asked otherwise: in a pod the peer
    is the ingress, never loopback, so uvicorn's default trust of X-Forwarded-For from 127.0.0.1 never applies there;
    locally every peer is loopback and it would."""

    def __init__(self, name: str, stack, run_dir: Path, env: dict[str, str], *, proxy_headers: bool = False):
        self.name = name
        self.stack = stack
        self.run_dir = run_dir / name
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = self.run_dir / "api.log"
        self.env = env
        self.proxy_headers = proxy_headers
        self.port = free_port()
        self.process: subprocess.Popen | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _environment(self) -> dict[str, str]:
        base = {name: os.environ[name] for name in ("PATH", "HOME", "LANG", "TMPDIR", "SSL_CERT_FILE") if name in os.environ}
        return {
            **base,
            "PYTHONPATH": str(REPO / "src"),
            "PYTHONUNBUFFERED": "1",
            "AGENT_KIND": "k8s",
            "AGENT_NAME": f"ARI Kubernetes Agent ({self.name})",
            "TEMPORAL_HOST": self.stack.temporal_address,
            "TEMPORAL_NAMESPACE": self.stack.temporal_namespace,
            "TEMPORAL_TASK_QUEUE": self.stack.task_queue,
            "TEMPORAL_PAYLOAD_ENCRYPTION_KEY": self.stack.payload_key_file.read_text().strip(),
            "LOG_LEVEL": "info",
            **self.env,
        }

    def _spawn(self) -> subprocess.Popen:
        args = [sys.executable, "-m", "uvicorn", "api.main:app", "--host", "127.0.0.1", "--port", str(self.port)]
        if not self.proxy_headers:
            args.append("--no-proxy-headers")
        log = open(self.log_path, "ab")
        return subprocess.Popen(args, cwd=self.run_dir, env=self._environment(), stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)

    def start(self, timeout: float = 45) -> "AgentApi":
        self.process = self._spawn()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError(f"API {self.name} exited {self.process.returncode} at start-up; log: {self.log_path}")
            try:
                if httpx.get(f"{self.url}/healthz", timeout=1).status_code == 200:
                    return self
            except httpx.HTTPError:
                pass
            time.sleep(0.2)
        raise RuntimeError(f"API {self.name} did not answer /healthz in {timeout}s; log: {self.log_path}")

    def start_expecting_refusal(self, timeout: float = 45) -> tuple[int | None, str]:
        """Starts the process and waits for it to exit on its own; (exit code or None if it served, log text)."""
        self.process = self._spawn()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                return self.process.returncode, self.log()
            try:
                if httpx.get(f"{self.url}/healthz", timeout=1).status_code == 200:
                    return None, self.log()
            except httpx.HTTPError:
                pass
            time.sleep(0.2)
        return None, self.log()

    @property
    def pid(self) -> int | None:
        return self.process.pid if self.process else None

    def log(self) -> str:
        try:
            return self.log_path.read_text(errors="replace")
        except OSError:
            return ""

    def stop(self) -> None:
        if self.process and self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
            try:
                self.process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)


# ---------------------------------------------------------------- audit log


_FIELD = re.compile(r"(\w+)=('(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"|\S+)")


def audit_events(log: str) -> list[dict]:
    """The a2a_audit events in a structlog console log, as dicts of their key=value fields."""
    events = []
    for line in log.splitlines():
        if "a2a_audit" not in line:
            continue
        fields = {}
        for key, value in _FIELD.findall(line.split("a2a_audit", 1)[1]):
            if value[:1] in "'\"" and value[-1:] == value[:1]:
                value = value[1:-1]
            fields[key] = value
        events.append(fields)
    return events


# ---------------------------------------------------------------- A2A client


class A2AClient:
    """The REST binding of section 3: message:send (non-blocking) and polling tasks/{id}. `auth` returns the
    credential headers of one request (a new JWT each time in a JWT mode)."""

    def __init__(self, api: AgentApi, auth, *, task_log: list | None = None, forwarded_for: str | None = None):
        self.api = api
        self.auth = auth
        self.forwarded_for = forwarded_for
        # Every task state this client read, for the session's leak scan.
        self.tasks: list[dict] = task_log if task_log is not None else []
        # HTTP requests sent, each of which must leave exactly one request-phase audit event.
        self.requests = 0

    def headers(self) -> dict:
        self.requests += 1
        headers = {"A2A-Version": "1.0", "Content-Type": "application/json", **self.auth()}
        if self.forwarded_for:
            headers["X-Forwarded-For"] = self.forwarded_for
        return headers

    def send_raw(self, prompt: str, config: dict, *, task_id: str = "", context_id: str = "", headers: dict | None = None) -> httpx.Response:
        message = {"message_id": str(uuid.uuid4()), "role": "ROLE_USER", "parts": [{"text": prompt}, {"data": config}]}
        if task_id:
            message["task_id"] = task_id
        if context_id:
            message["context_id"] = context_id
        return httpx.post(
            f"{self.api.url}/message:send",
            headers=headers if headers is not None else self.headers(),
            json={"message": message, "configuration": {"return_immediately": True}},
            timeout=60,
        )

    def send(self, prompt: str, config: dict, **kwargs) -> dict:
        resp = self.send_raw(prompt, config, **kwargs)
        assert resp.status_code == 200, f"message:send answered {resp.status_code}"
        return resp.json()["task"]

    def get(self, task_id: str) -> dict:
        resp = httpx.get(f"{self.api.url}/tasks/{task_id}", headers=self.headers(), timeout=30)
        assert resp.status_code == 200, f"tasks/get answered {resp.status_code}"
        task = resp.json()
        self.tasks.append(task)
        return task

    def wait(self, task_id: str, budget: float = 240) -> dict:
        started = time.monotonic()
        while True:
            task = self.get(task_id)
            if task["status"]["state"] not in WAITING:
                return task
            if time.monotonic() - started > budget:
                raise TimeoutError(f"task still {task['status']['state']} after {budget:.0f}s")
            time.sleep(POLL_SECONDS)

    def run(self, prompt: str, config: dict, budget: float = 240) -> dict:
        return self.wait(self.send(prompt, config)["id"], budget)

    def confirm(self, task: dict, confirmation: dict, config: dict, budget: float = 300) -> dict:
        config = {**config, "confirm_pending_action": confirmation}
        sent = self.send("approved", config, task_id=task["id"], context_id=task.get("contextId") or "")
        return self.wait(sent["id"], budget)

    def cancel(self, task_id: str) -> None:
        httpx.post(f"{self.api.url}/tasks/{task_id}:cancel", headers=self.headers(), timeout=30)


def artifact(task: dict, name: str) -> dict | None:
    for item in task.get("artifacts") or []:
        if item.get("name") == name:
            for part in item.get("parts") or []:
                if isinstance(part, dict) and isinstance(part.get("data"), dict):
                    return part["data"]
    return None


def status_text(task: dict) -> str:
    message = (task.get("status") or {}).get("message") or {}
    return " ".join(part.get("text", "") for part in message.get("parts") or [] if isinstance(part, dict))


def agent_output(task: dict) -> str:
    """Everything of a task the agent wrote, as JSON: the caller's own messages are left out (a request may carry a
    value on purpose; what matters is whether the agent repeats it)."""
    shown = {k: v for k, v in task.items() if k != "history"}
    shown["history"] = [m for m in task.get("history") or [] if m.get("role") != "ROLE_USER"]
    return json.dumps(shown)
