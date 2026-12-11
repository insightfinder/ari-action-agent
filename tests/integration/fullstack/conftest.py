"""Fixtures of the local full-stack tests (FULLSTACK=1; see docs/DEVELOPER_GUIDE.md, "Local full-stack tests").

The stack (kind cluster, Temporal, the worker pod) comes from scripts/local_fullstack.py and is shared by the whole
session; it is reused when already up with a worker image built from this exact tree, and torn down at the end when
this session started it (FULLSTACK_KEEP=1 keeps it). Each entry-security configuration is its own API process,
started on first use. Nothing here runs at import time, so without FULLSTACK=1 the tests are skipped at no cost.
"""

import importlib.util
import json
import os
import re
import subprocess
import time
from pathlib import Path

import pytest

from .fake_llm import FakeLLM
from .helpers import (
    REPO,
    A2AClient,
    AgentApi,
    ApprovalSigner,
    Canaries,
    KeyPair,
    RequestSigner,
    artifact,
)

ENABLED = os.environ.get("FULLSTACK") == "1"
NS = "fs-e2e"
PLAIN = "fs-plain"
SECRET = "fs-secret"
JWT_ISSUER = "fullstack-mcp"
JWT_AUDIENCE = "https://ari-k8s.fullstack.test"


def pytest_collection_modifyitems(config, items):
    skip = pytest.mark.skip(reason="local full-stack test: set FULLSTACK=1 (docs/DEVELOPER_GUIDE.md)")
    for item in items:
        if "fullstack" in item.keywords and not ENABLED:
            item.add_marker(skip)


def _load_stack_module():
    spec = importlib.util.spec_from_file_location("local_fullstack", REPO / "scripts" / "local_fullstack.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------- the stack


@pytest.fixture(scope="session")
def stack():
    module = _load_stack_module()
    stack = module.Stack()
    started_here = not stack.healthy()
    info = stack.up()
    stack.session_info = {"started_here": started_here, **info}
    try:
        yield stack
    finally:
        if started_here and os.environ.get("FULLSTACK_KEEP") != "1":
            stack.down()


@pytest.fixture(scope="session")
def run_dir(stack) -> Path:
    path = stack.dir / "runs" / time.strftime("%Y%m%d-%H%M%S")
    path.mkdir(parents=True, exist_ok=True)
    return path


@pytest.fixture(scope="session", autouse=True)
def tree_state(request):
    """Records which tree the run tested: the worker image, the tree's fingerprint and git diff --shortstat at the
    start and at the end, written to the run directory and printed with the session's output. The API runs from the
    working tree as it is; the worker runs the image, so image_matches_tree false or tree_changed_during_run true
    means the run must be repeated before its result counts for the current tree."""
    if not ENABLED:
        yield None
        return
    stack = request.getfixturevalue("stack")
    run_dir = request.getfixturevalue("run_dir")
    stat = lambda: subprocess.run(["git", "-C", str(REPO), "diff", "HEAD", "--shortstat"], capture_output=True, text=True).stdout.strip()
    image = stack.session_info["image"]
    start = stack.fingerprint()
    state = {
        "image": image,
        "fingerprint_after_build": stack.session_info.get("fingerprint_after_build"),
        "start_fingerprint": start,
        "image_matches_tree": image.endswith(f"fs-{start}") and stack.session_info.get("fingerprint_after_build") == start,
        "start_diff": stat(),
        "started": time.time(),
    }
    yield state
    end = stack.fingerprint()
    state.update(end_fingerprint=end, tree_changed_during_run=end != start, end_diff=stat(), seconds=round(time.time() - state["started"], 1))
    (run_dir / "tree-state.json").write_text(json.dumps(state, indent=2))
    print(f"\nfullstack tree state: {json.dumps(state)}")


class Kube:
    """kubectl on the stack's kind cluster, for fixtures and for checking what the agent did."""

    def __init__(self, stack):
        self.stack = stack

    def run(self, *args, input: str | None = None, check: bool = True) -> str:
        out = self.stack.kubectl(*args, input=input.encode() if input else None, check=check)
        return out.stdout.decode(errors="replace")

    def json(self, *args) -> dict | None:
        out = self.stack.kubectl(*args, "-o", "json", check=False)
        return json.loads(out.stdout) if out.returncode == 0 else None

    def obj(self, kind: str, name: str, namespace: str | None = NS) -> dict | None:
        return self.json(*(["-n", namespace] if namespace else []), "get", kind, name)

    def apply(self, manifest: dict | list) -> None:
        self.stack.apply(manifest)

    def replicas(self, name: str = PLAIN) -> int:
        return int((self.obj("deployment", name) or {}).get("spec", {}).get("replicas", -1))

    def set_replicas(self, value: int, name: str = PLAIN) -> None:
        self.run("-n", NS, "scale", f"deployment/{name}", f"--replicas={value}")
        self.run("-n", NS, "rollout", "status", f"deployment/{name}", "--timeout=120s")

    def pods(self, app: str = PLAIN) -> list[dict]:
        items = (self.json("-n", NS, "get", "pods", "-l", f"app={app}") or {}).get("items", [])
        return [p for p in items if p["status"].get("phase") == "Running" and not p["metadata"].get("deletionTimestamp")]

    def wait(self, predicate, timeout: float = 90, every: float = 1.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(every)
        return predicate()


@pytest.fixture(scope="session")
def canaries() -> Canaries:
    c = Canaries()
    for label in ("api_key", "api_key_other", "llm_key", "secret_value", "prompt_marker"):
        c.add(label)
    return c


@pytest.fixture(scope="session")
def kube(stack, canaries) -> Kube:
    """The fixture namespace: a Deployment to scale and exec into, and a Secret whose value is a canary."""
    kube = Kube(stack)
    container = {
        "name": "app", "image": "busybox:1.36", "imagePullPolicy": "Never",
        "command": ["sh", "-c", "trap 'exit 0' TERM; while true; do sleep 1; done"],
        "resources": {"requests": {"cpu": "10m", "memory": "16Mi"}, "limits": {"cpu": "100m", "memory": "64Mi"}},
    }
    kube.apply([
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": NS}},
        {
            "apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": PLAIN, "namespace": NS},
            "spec": {"replicas": 1, "selector": {"matchLabels": {"app": PLAIN}},
                     "template": {"metadata": {"labels": {"app": PLAIN}}, "spec": {"terminationGracePeriodSeconds": 2, "containers": [container]}}},
        },
        {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": SECRET, "namespace": NS}, "type": "Opaque",
         "stringData": {"password": canaries.values["secret_value"]}},
    ])
    kube.set_replicas(1)
    return kube


# ---------------------------------------------------------------- fake LLM


@pytest.fixture(scope="session")
def fake_llm(stack):
    module = _load_stack_module()
    llm = FakeLLM(module.HOST_FROM_POD).start()
    yield llm
    llm.stop()


@pytest.fixture
def scenario(request, fake_llm):
    """Registers scripts for this test's scenarios and fails the test if the agent asked the model anything the
    scripts do not answer."""
    names = []

    def make(suffix: str = "", **steps) -> str:
        base = re.sub(r"[^A-Za-z0-9]+", "-", request.node.name).strip("-")[-60:]
        name = f"{base}-{suffix or len(names)}-{os.urandom(3).hex()}"
        fake_llm.script(name, **steps)
        names.append(name)
        return name

    yield make
    missed = [(s, step) for s, step in fake_llm.unscripted if s in names]
    assert not missed, f"the agent asked the model for steps no script answers: {missed}"


# ---------------------------------------------------------------- keys


@pytest.fixture(scope="session")
def request_key() -> KeyPair:
    return KeyPair.generate()


@pytest.fixture(scope="session")
def approval_key() -> KeyPair:
    return KeyPair.generate()


@pytest.fixture(scope="session")
def forger_key() -> KeyPair:
    """A key the agent was never given."""
    return KeyPair.generate()


@pytest.fixture(scope="session")
def request_signer(request_key) -> RequestSigner:
    return RequestSigner(request_key, JWT_ISSUER, JWT_AUDIENCE)


@pytest.fixture(scope="session")
def approval_signer(approval_key) -> ApprovalSigner:
    return ApprovalSigner(approval_key)


# ---------------------------------------------------------------- API processes


class Apis:
    """Every API process the session started, so the leak scan can read every log and teardown stops them all."""

    def __init__(self, stack, run_dir):
        self.stack, self.run_dir = stack, run_dir
        self.started: list[AgentApi] = []

    def make(self, name: str, env: dict, **kwargs) -> AgentApi:
        api = AgentApi(name, self.stack, self.run_dir, env, **kwargs)
        self.started.append(api)
        return api

    def logs(self) -> dict[str, str]:
        return {api.name: api.log() for api in self.started}


@pytest.fixture(scope="session")
def apis(stack, run_dir):
    registry = Apis(stack, run_dir)
    yield registry
    for api in registry.started:
        api.stop()


@pytest.fixture(scope="session")
def api_key_api(apis, canaries, kube):
    """x-api-key only, key ids, audit log on; approvals off (a bare confirmation applies)."""
    env = {
        "AGENT_API_KEYS": f"fullstack-a:{canaries.values['api_key']},fullstack-b:{canaries.values['api_key_other']}",
        "AGENT_API_KEY_IDS": "true",
        "AGENT_AUDIT_LOG": "true",
        "AGENT_PUBLIC_URL": "http://ari-k8s.fullstack.test",
        "AGENT_ALLOW_UNSIGNED_APPROVALS": "true",
    }
    return apis.make("api-key", env).start()


@pytest.fixture(scope="session")
def jwt_dir(run_dir, request_key, approval_key) -> Path:
    path = run_dir / "jwt-keys"
    path.mkdir(exist_ok=True)
    request_key.write_public(path / "request.pem")
    approval_key.write_public(path / "approval.pem")
    (path / "switch").mkdir(exist_ok=True)
    (path / "switch" / "writes").write_text("true\n")
    return path


@pytest.fixture(scope="session")
def jwt_api(apis, jwt_dir, kube):
    """Signed request tokens only, signed approvals, the writes switch file, the audit log: what the chart turns on."""
    env = {
        "AGENT_AUTH_MODE": "jwt",
        "AGENT_JWT_PUBLIC_KEYS_FILE": str(jwt_dir / "request.pem"),
        "AGENT_JWT_ISSUERS": JWT_ISSUER,
        "AGENT_JWT_AUDIENCE": JWT_AUDIENCE,
        "AGENT_APPROVAL_PUBLIC_KEYS_FILE": str(jwt_dir / "approval.pem"),
        "AGENT_WRITES_SWITCH_FILE": str(jwt_dir / "switch" / "writes"),
        "AGENT_AUDIT_LOG": "true",
    }
    return apis.make("jwt", env).start()


@pytest.fixture(scope="session")
def mixed_api(apis, jwt_dir, canaries, kube):
    """api_key_or_jwt with signed approvals: callers moving from keys to tokens, approvals already required."""
    env = {
        "AGENT_AUTH_MODE": "api_key_or_jwt",
        "AGENT_API_KEYS": canaries.values["api_key"],
        "AGENT_JWT_PUBLIC_KEYS_FILE": str(jwt_dir / "request.pem"),
        "AGENT_JWT_ISSUERS": JWT_ISSUER,
        "AGENT_JWT_AUDIENCE": JWT_AUDIENCE,
        "AGENT_APPROVAL_PUBLIC_KEYS_FILE": str(jwt_dir / "approval.pem"),
        "AGENT_AUDIT_LOG": "true",
    }
    return apis.make("mixed", env).start()


# ---------------------------------------------------------------- clients and flows


@pytest.fixture(scope="session")
def task_log() -> list:
    """Every task state any client read this session (the leak scan reads them all)."""
    return []


@pytest.fixture
def key_client(api_key_api, canaries, task_log) -> A2AClient:
    return A2AClient(api_key_api, lambda: {"x-api-key": canaries.values["api_key"]}, task_log=task_log)


@pytest.fixture
def jwt_client(jwt_api, request_signer, task_log) -> A2AClient:
    return A2AClient(jwt_api, lambda: {"Authorization": f"Bearer {request_signer.token()}"}, task_log=task_log)


@pytest.fixture
def mixed_key_client(mixed_api, canaries, task_log) -> A2AClient:
    return A2AClient(mixed_api, lambda: {"x-api-key": canaries.values["api_key"]}, task_log=task_log)


SCALE_ACTIONS = ("scale",)
NO_WORKLOAD = {"scope": None, "kind": None, "namespace": None, "name": None, "confident": False, "candidates": [], "reasoning": "no workload"}


class Flows:
    """The request shapes the tests send, with the fake model's script for each."""

    def __init__(self, client: A2AClient, fake_llm: FakeLLM, scenario, canaries: Canaries, approvals: ApprovalSigner | None = None):
        self.client, self.llm, self.scenario, self.canaries, self.approvals = client, fake_llm, scenario, canaries, approvals

    def approve(self, task: dict, pending: dict, config: dict, budget: float = 300) -> dict:
        """Confirms a proposal the way this configuration requires: with a signed approval when approvals are on."""
        confirmation = {"id": pending["id"]}
        if self.approvals is not None:
            confirmation["approval_token"] = self.approvals.token(task["id"], pending)
        return self.client.confirm(task, confirmation, config, budget)

    def config(self, name: str, **options) -> dict:
        return {"llm": self.llm.config(name, self.canaries.values["llm_key"]), "options": {"namespace": NS, **options}}

    PROPOSE_PLAN = {"steps": [{"capability": "find_workload", "params": {"namespace": NS}}, {"capability": "propose_change", "params": {}}], "rationale": "a change"}

    def propose_scale(self, replicas: int, name: str = PLAIN) -> tuple[dict, dict | None, dict]:
        """'scale deployment X to N replicas': a typed scale proposal. (task, pending_action, config)"""
        body = {"action": "scale", "replicas": replicas, "replicas_quote": f"{replicas} replicas", "reasoning": "scale"}
        scenario = self.scenario(f"scale{replicas}", plan=self.PROPOSE_PLAN, change=body)
        config = self.config(scenario)
        task = self.client.run(f"scale deployment {name} in namespace {NS} to {replicas} replicas", config)
        return task, artifact(task, "pending_action"), config

    def propose_operations(self, prompt: str, operations: list[dict]) -> tuple[dict, dict | None, dict]:
        """The generic path (kube_operations): the model writes these operations. Many of these prompts pass a
        request-level gate (create configmap, create secret, delete ...), so the agent first asks which typed action the
        request is; every such question (CHANGE_JSON) is answered "other", which is what sends a request the generic way."""
        scenario = self.scenario(
            "ops",
            plan=self.PROPOSE_PLAN,
            resolve=NO_WORKLOAD,
            change={"action": "other", "params": {}, "reasoning": "not a typed action"},
            operations={"operations": operations},
        )
        config = self.config(scenario)
        task = self.client.run(prompt, config)
        return task, artifact(task, "pending_action"), config

    def propose_typed(self, prompt: str, action: str, params: dict) -> tuple[dict, dict | None, dict]:
        """A request-level typed action (delete, create_*): the model names `action` and copies out `params`; the agent
        checks them against the request and builds the operations itself. No OPERATIONS_JSON step may be asked."""
        scenario = self.scenario(
            action,
            plan=self.PROPOSE_PLAN,
            resolve=NO_WORKLOAD,
            change={"action": action, "params": params, "reasoning": "the request names it"},
        )
        config = self.config(scenario)
        task = self.client.run(prompt, config)
        return task, artifact(task, "pending_action"), config

    def read(self, prompt: str, reads: list[dict]) -> dict:
        scenario = self.scenario("read", plan={"steps": [{"capability": "read_resources", "params": {"namespace": NS}}], "rationale": "read"},
                                 reads={"reads": reads})
        return self.client.run(prompt, self.config(scenario))

    def query(self, prompt: str, query: dict) -> dict:
        scenario = self.scenario("query", plan={"steps": [{"capability": "query_resources", "params": {"namespace": NS}}], "rationale": "list"},
                                 query=query)
        return self.client.run(prompt, self.config(scenario))


@pytest.fixture
def key_flows(key_client, fake_llm, scenario, canaries) -> Flows:
    return Flows(key_client, fake_llm, scenario, canaries)


@pytest.fixture
def jwt_flows(jwt_client, fake_llm, scenario, canaries, approval_signer) -> Flows:
    return Flows(jwt_client, fake_llm, scenario, canaries, approval_signer)


@pytest.fixture
def mixed_flows(mixed_key_client, fake_llm, scenario, canaries, approval_signer) -> Flows:
    return Flows(mixed_key_client, fake_llm, scenario, canaries, approval_signer)
