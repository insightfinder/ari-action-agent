#!/usr/bin/env python3
"""Local full stack for the k8s agent's end-to-end tests (tests/integration/fullstack, docs/DEVELOPER_GUIDE.md).

Everything runs on this machine and nothing is shared: a kind cluster with its own kubeconfig, a Temporal dev
server bound to 127.0.0.1, and the agent's worker as a pod in that cluster, built from Dockerfile.k8s. The worker
runs in the cluster on purpose: its Kubernetes client only loads in-cluster ServiceAccount credentials, and a pod is
what production runs, so no test-only seam is added to the product. The pod reaches Temporal (and the tests' fake
LLM) on the host through host.docker.internal, which Docker Desktop forwards to the host's loopback, so nothing here
listens on a LAN address.

The agent's API is not started here: the tests start one uvicorn process per entry-security configuration, since
those settings are read once at start-up.

    python scripts/local_fullstack.py up       # cluster, Temporal, worker image and pod (reuses what is already up)
    python scripts/local_fullstack.py status
    python scripts/local_fullstack.py down     # stops Temporal, deletes the cluster this script created

The worker image is tagged with a fingerprint of the tree (HEAD, uncommitted changes, new files under src/ and
configs/), so up() rebuilds and redeploys it whenever the code changed. FULLSTACK_REUSE_WORKER=1 keeps the deployed
worker instead, for iterating on the tests themselves.

State lives in FULLSTACK_DIR (default: $TMPDIR/ari-fullstack): the kubeconfig, generated keys (mode 0600, never
printed), the Temporal log and pid. Every kubectl call names that kubeconfig and the kind context explicitly; a
context that does not start with "kind-" is refused.
"""

import argparse
import base64
import hashlib
import json
import os
import platform
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
CLUSTER = os.environ.get("FULLSTACK_CLUSTER", "fullstack")
CONTEXT = f"kind-{CLUSTER}"
NODE_IMAGE = os.environ.get("FULLSTACK_NODE_IMAGE", "kindest/node:v1.37.0")
TEMPORAL_PORT = int(os.environ.get("FULLSTACK_TEMPORAL_PORT", "17233"))
TEMPORAL_NAMESPACE = "k8s-ari-agent"
TEMPORAL_TASK_QUEUE = "k8s-fullstack-queue"
AGENT_NAMESPACE = "ari-k8s-agent"
WORKER = "ari-k8s-worker"
FIXTURE_IMAGE = "busybox:1.36"
# How the worker pod reaches services on the host: Docker Desktop forwards this name to the host's loopback.
HOST_FROM_POD = os.environ.get("FULLSTACK_HOST_FROM_POD", "host.docker.internal")


def state_dir() -> Path:
    return Path(os.environ.get("FULLSTACK_DIR") or Path(tempfile.gettempdir()) / "ari-fullstack")


def _run(args: list[str], *, input: bytes | None = None, check: bool = True, timeout: float = 600, quiet: bool = False) -> subprocess.CompletedProcess:
    result = subprocess.run(args, input=input, capture_output=True, timeout=timeout)
    if check and result.returncode != 0:
        # The failing command's stderr is shown; no command here carries a key in its arguments, and one whose stdout
        # holds a key (a Secret manifest) runs quiet.
        raise RuntimeError(f"{' '.join(args[:4])} ... exited {result.returncode}: {result.stderr.decode(errors='replace')[-2000:]}")
    if not quiet and result.stdout and os.environ.get("FULLSTACK_VERBOSE"):
        print(result.stdout.decode(errors="replace"), file=sys.stderr)
    return result


def _port_open(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket() as sock:
        sock.settimeout(0.5)
        return sock.connect_ex((host, port)) == 0


class Stack:
    """The cluster, Temporal and the worker pod. Safe to call up() on a stack that is already (partly) up."""

    def __init__(self, directory: Path | None = None):
        self.dir = (directory or state_dir()).resolve()
        self.kubeconfig = self.dir / "kubeconfig"
        self.state_file = self.dir / "state.json"

    # ------------------------------------------------------------------ state

    def _state(self) -> dict:
        try:
            return json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            return {}

    def _save(self, **changes) -> None:
        state = {**self._state(), **changes}
        self.state_file.write_text(json.dumps(state, indent=2))

    def _secret_file(self, name: str, nbytes: int) -> Path:
        """A generated key in the state directory (mode 0600), made once per stack and never printed."""
        path = self.dir / name
        if not path.exists():
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as handle:
                handle.write(base64.b64encode(secrets.token_bytes(nbytes)).decode())
        return path

    @property
    def payload_key_file(self) -> Path:
        return self._secret_file("temporal-payload.key", 32)

    @property
    def sealing_key_file(self) -> Path:
        return self._secret_file("sealing.key", 48)

    @property
    def temporal_address(self) -> str:
        return f"127.0.0.1:{TEMPORAL_PORT}"

    temporal_namespace = TEMPORAL_NAMESPACE
    task_queue = TEMPORAL_TASK_QUEUE
    context = CONTEXT
    agent_namespace = AGENT_NAMESPACE

    # ------------------------------------------------------------------ kubectl

    def kubectl(self, *args: str, input: bytes | None = None, check: bool = True, timeout: float = 120, quiet: bool = False) -> subprocess.CompletedProcess:
        """kubectl against this stack's cluster only: its own kubeconfig and the kind context, never the current one.
        `quiet` keeps the command's output out of FULLSTACK_VERBOSE's echo."""
        return _run(["kubectl", "--kubeconfig", str(self.kubeconfig), "--context", CONTEXT, *args], input=input, check=check, timeout=timeout, quiet=quiet)

    def apply(self, manifest: str | dict | list) -> None:
        if not isinstance(manifest, str):
            items = manifest if isinstance(manifest, list) else [manifest]
            manifest = json.dumps({"apiVersion": "v1", "kind": "List", "items": items})
        self.kubectl("apply", "-f", "-", input=manifest.encode())

    # ------------------------------------------------------------------ cluster

    def cluster_exists(self) -> bool:
        out = _run(["kind", "get", "clusters"], check=False).stdout.decode().split()
        return CLUSTER in out

    def ensure_cluster(self) -> None:
        if self.cluster_exists():
            if not self.kubeconfig.exists():
                # A cluster of that name this stack did not make (or whose kubeconfig is gone): not ours to use.
                raise SystemExit(f"kind cluster {CLUSTER!r} exists but {self.kubeconfig} does not; pick another FULLSTACK_CLUSTER")
            return
        _run(["kind", "create", "cluster", "--name", CLUSTER, "--kubeconfig", str(self.kubeconfig), "--image", NODE_IMAGE, "--wait", "180s"], timeout=600)
        self._save(cluster_created=True)

    def node(self) -> str:
        return f"{CLUSTER}-control-plane"

    def load_image(self, image: str) -> None:
        """Puts a local image into the kind node. "kind load docker-image" fails on Docker Desktop's containerd image
        store for multi-platform images (content digest not found), so the one platform the node runs is imported."""
        arch = {"x86_64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(platform.machine().lower(), "amd64")
        save = subprocess.Popen(["docker", "save", "--platform", f"linux/{arch}", image], stdout=subprocess.PIPE)
        try:
            _run(["docker", "exec", "-i", self.node(), "ctr", "--namespace=k8s.io", "images", "import", "--digests", "--snapshotter=overlayfs", "-"],
                 input=save.stdout.read(), timeout=600)
        finally:
            save.wait()

    def node_has_image(self, image: str) -> bool:
        ref = image if "/" in image.split(":")[0] else f"docker.io/library/{image}"
        out = _run(["docker", "exec", self.node(), "crictl", "images", "-o", "json"], check=False).stdout
        try:
            return any(ref in (tag or "") for img in json.loads(out or b"{}").get("images", []) for tag in img.get("repoTags") or [])
        except ValueError:
            return False

    # ------------------------------------------------------------------ Temporal

    def _own_temporal(self) -> bool:
        """Whether the dev server this script started (the pid in state.json) is still the process on the Temporal port."""
        pid = self._state().get("temporal_pid")
        if not pid:
            return False
        command = _run(["ps", "-p", str(pid), "-o", "command="], check=False, quiet=True).stdout.decode(errors="replace")
        return "temporal" in command and "start-dev" in command and str(TEMPORAL_PORT) in command

    def ensure_temporal(self) -> None:
        if _port_open(TEMPORAL_PORT):
            if not self._own_temporal():
                # Something else answers on the port (a port-forward to a shared Temporal, another dev server): the worker
                # pod would connect to it through host.docker.internal.
                raise SystemExit(f"127.0.0.1:{TEMPORAL_PORT} is in use by something this script did not start; "
                                 "free it or set FULLSTACK_TEMPORAL_PORT")
            return
        if not shutil.which("temporal"):
            raise SystemExit("the temporal CLI is needed (brew install temporal)")
        log = open(self.dir / "temporal.log", "ab")
        # Bound to loopback: an unauthenticated dev server must not be reachable from the LAN. The pod reaches it
        # through host.docker.internal, which Docker Desktop forwards to this loopback address.
        process = subprocess.Popen(
            ["temporal", "server", "start-dev", "--ip", "127.0.0.1", "--port", str(TEMPORAL_PORT),
             "--namespace", TEMPORAL_NAMESPACE, "--headless", "--log-level", "warn"],
            stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True,
        )
        self._save(temporal_pid=process.pid)
        deadline = time.monotonic() + 60
        while not _port_open(TEMPORAL_PORT):
            if process.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError(f"Temporal dev server did not start; see {self.dir / 'temporal.log'}")
            time.sleep(0.5)
        # The frontend port opens before the namespace is registered.
        deadline = time.monotonic() + 60
        while _run(["temporal", "operator", "namespace", "describe", "--address", self.temporal_address, "--namespace", TEMPORAL_NAMESPACE], check=False).returncode:
            if time.monotonic() > deadline:
                raise RuntimeError("Temporal namespace did not appear")
            time.sleep(1)

    def stop_temporal(self) -> None:
        pid = self._state().get("temporal_pid")
        if not pid:
            return
        try:
            os.killpg(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        self._save(temporal_pid=None)

    # ------------------------------------------------------------------ worker image

    def fingerprint(self) -> str:
        """Identifies the worker's source as it is in this working tree right now (HEAD, uncommitted changes and new
        files under what Dockerfile.k8s copies), so a test run knows whether the pod runs the code it tests."""
        paths = ["src", "configs", "pyproject.toml", "Dockerfile.k8s"]
        digest = hashlib.sha256()
        digest.update(_run(["git", "-C", str(REPO), "rev-parse", "HEAD"]).stdout)
        digest.update(_run(["git", "-C", str(REPO), "diff", "HEAD", "--binary", "--", *paths]).stdout)
        untracked = _run(["git", "-C", str(REPO), "ls-files", "--others", "--exclude-standard", "-z", "--", *paths]).stdout.split(b"\0")
        for name in sorted(n for n in untracked if n):
            digest.update(name)
            try:
                digest.update((REPO / name.decode()).read_bytes())
            except OSError:
                pass
        return digest.hexdigest()[:12]

    def image(self) -> str:
        return f"ari-k8s-worker:fs-{self.fingerprint()}"

    def ensure_image(self, image: str) -> None:
        if _run(["docker", "image", "inspect", image], check=False, quiet=True).returncode:
            arch = {"x86_64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(platform.machine().lower(), "amd64")
            # One platform and no provenance attestation: an image the node can import as it is.
            _run(["docker", "build", "--platform", f"linux/{arch}", "--provenance=false", "-f", str(REPO / "Dockerfile.k8s"), "-t", image, str(REPO)],
                 timeout=1800)
        if not self.node_has_image(image):
            self.load_image(image)

    # ------------------------------------------------------------------ worker

    def _secret(self, name: str, key: str, path: Path) -> None:
        # --from-file keeps the value out of every command line; quiet keeps the manifest, which holds it, out of the verbose echo.
        manifest = self.kubectl("-n", AGENT_NAMESPACE, "create", "secret", "generic", name, f"--from-file={key}={path}",
                                "--dry-run=client", "-o", "json", quiet=True).stdout
        self.kubectl("apply", "-f", "-", input=manifest)

    def deploy_worker(self, image: str) -> None:
        self.apply({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": AGENT_NAMESPACE}})
        self.kubectl("apply", "-f", str(REPO / "docs/examples/k8s-rbac.yaml"))
        self._secret("ari-k8s-agent-env", "TEMPORAL_PAYLOAD_ENCRYPTION_KEY", self.payload_key_file)
        self._secret("ari-k8s-agent-sealing", "key", self.sealing_key_file)
        env = [
            {"name": "AGENT_KIND", "value": "k8s"},
            {"name": "AGENT_NAME", "value": "ARI Kubernetes Agent (fullstack)"},
            {"name": "TEMPORAL_HOST", "value": f"{HOST_FROM_POD}:{TEMPORAL_PORT}"},
            {"name": "TEMPORAL_NAMESPACE", "value": TEMPORAL_NAMESPACE},
            {"name": "TEMPORAL_TASK_QUEUE", "value": TEMPORAL_TASK_QUEUE},
            {"name": "SANDBOX_ROOT", "value": "/tmp/ari-agent-sandbox"},
            {"name": "LOG_LEVEL", "value": "info"},
            {"name": "K8S_AGENT_SEALING_KEY", "valueFrom": {"secretKeyRef": {"name": "ari-k8s-agent-sealing", "key": "key"}}},
            {"name": "K8S_AGENT_SELF_NAMESPACE", "value": AGENT_NAMESPACE},
            {"name": "K8S_AGENT_SELF_NAMES", "value": f"{WORKER},ari-k8s-agent,ari-k8s-agent-env,ari-k8s-agent-sealing"},
        ]
        # The same pod security as deploy/k8s-agent-e2e/agent.yaml and the chart.
        self.apply({
            "apiVersion": "apps/v1", "kind": "Deployment",
            "metadata": {"name": WORKER, "namespace": AGENT_NAMESPACE},
            "spec": {
                "replicas": 1,
                "selector": {"matchLabels": {"app": WORKER}},
                "template": {
                    "metadata": {"labels": {"app": WORKER}},
                    "spec": {
                        "serviceAccountName": "ari-k8s-agent",
                        "automountServiceAccountToken": True,
                        "securityContext": {"runAsNonRoot": True, "runAsUser": 10001, "seccompProfile": {"type": "RuntimeDefault"}},
                        "containers": [{
                            "name": "worker", "image": image, "imagePullPolicy": "Never", "env": env,
                            "envFrom": [{"secretRef": {"name": "ari-k8s-agent-env"}}],
                            "securityContext": {"readOnlyRootFilesystem": True, "allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}},
                            "volumeMounts": [{"name": "tmp", "mountPath": "/tmp"}],
                            "resources": {"requests": {"cpu": "100m", "memory": "256Mi"}, "limits": {"cpu": "1", "memory": "768Mi"}},
                        }],
                        "volumes": [{"name": "tmp", "emptyDir": {}}],
                    },
                },
            },
        })
        self.kubectl("-n", AGENT_NAMESPACE, "rollout", "status", f"deployment/{WORKER}", "--timeout=180s", timeout=200)
        deadline = time.monotonic() + 90
        while "worker_starting" not in self.worker_logs():
            if time.monotonic() > deadline:
                raise RuntimeError("the worker pod is running but never logged worker_starting (Temporal unreachable?)")
            time.sleep(2)

    def worker_image(self) -> str | None:
        out = self.kubectl("-n", AGENT_NAMESPACE, "get", "deployment", WORKER, "-o", "jsonpath={.spec.template.spec.containers[0].image}", check=False)
        return out.stdout.decode().strip() or None if out.returncode == 0 else None

    def worker_logs(self, since: str | None = None) -> str:
        args = ["-n", AGENT_NAMESPACE, "logs", f"deployment/{WORKER}", "--all-containers", "--tail=-1"]
        if since:
            args.append(f"--since-time={since}")
        out = self.kubectl(*args, check=False, timeout=60)
        return out.stdout.decode(errors="replace")

    def ensure_fixture_image(self) -> None:
        if not self.node_has_image(FIXTURE_IMAGE):
            if _run(["docker", "image", "inspect", FIXTURE_IMAGE], check=False, quiet=True).returncode:
                _run(["docker", "pull", FIXTURE_IMAGE], timeout=600)
            self.load_image(FIXTURE_IMAGE)

    # ------------------------------------------------------------------ lifecycle

    def up(self) -> dict:
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        started = time.monotonic()
        self.ensure_cluster()
        self.ensure_temporal()
        self.ensure_fixture_image()
        deployed = self.worker_image()
        if os.environ.get("FULLSTACK_REUSE_WORKER") == "1" and deployed and "worker_starting" in self.worker_logs():
            # While iterating on tests only: keep the worker that is running even if the tree has moved on (a full
            # build takes minutes). The run records that its worker may not match the tree.
            image = deployed
        else:
            image = self.image()
            self.ensure_image(image)
            if deployed != image or "worker_starting" not in self.worker_logs():
                self.deploy_worker(image)
        self._save(image=image)
        # The build copies the tree a few seconds after it was fingerprinted; if the tree moved meanwhile, which
        # tree the image holds is not certain, and the run says so.
        return {"image": image, "fingerprint_after_build": self.fingerprint(), "seconds": round(time.monotonic() - started, 1), **self.describe()}

    def describe(self) -> dict:
        return {
            "dir": str(self.dir),
            "kubeconfig": str(self.kubeconfig),
            "context": CONTEXT,
            "temporal": self.temporal_address,
            "temporal_namespace": TEMPORAL_NAMESPACE,
            "task_queue": TEMPORAL_TASK_QUEUE,
            "worker_image": self.worker_image(),
        }

    def healthy(self) -> bool:
        return self.cluster_exists() and self.kubeconfig.exists() and _port_open(TEMPORAL_PORT) and self.worker_image() is not None

    def down(self) -> None:
        self.stop_temporal()
        if self._state().get("cluster_created") and self.cluster_exists():
            _run(["kind", "delete", "cluster", "--name", CLUSTER, "--kubeconfig", str(self.kubeconfig)], timeout=300)
        for name in ("temporal-payload.key", "sealing.key", "kubeconfig", "state.json"):
            (self.dir / name).unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=["up", "down", "status"])
    args = parser.parse_args()
    stack = Stack()
    if args.command == "up":
        print(json.dumps(stack.up(), indent=2))
    elif args.command == "down":
        stack.down()
        print(f"stopped; {stack.dir} cleaned")
    else:
        print(json.dumps({"healthy": stack.healthy(), **(stack.describe() if stack.kubeconfig.exists() else {})}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
