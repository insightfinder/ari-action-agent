"""scripts/local_fullstack.py: what it prints, and what it will and will not reuse on this machine."""

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _script():
    spec = importlib.util.spec_from_file_location("local_fullstack", ROOT / "scripts" / "local_fullstack.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


lf = _script()
KEY = "U0VDUkVULVZBTFVF"


def _done(stdout=b"", returncode=0):
    return subprocess.CompletedProcess([], returncode, stdout, b"")


def test_a_verbose_run_echoes_a_commands_output_unless_the_command_is_quiet(monkeypatch, capfd):
    monkeypatch.setenv("FULLSTACK_VERBOSE", "1")
    lf._run(["printf", "%s", "plain output"])
    lf._run(["printf", "%s", KEY], quiet=True)
    err = capfd.readouterr().err
    assert "plain output" in err and KEY not in err


def test_the_secret_manifest_that_holds_a_key_never_reaches_the_verbose_echo(monkeypatch, tmp_path, capfd):
    """`kubectl create secret --dry-run=client -o json` prints the Secret with its data: it runs quiet, so a verbose run does not echo it."""
    monkeypatch.setenv("FULLSTACK_VERBOSE", "1")
    stack = lf.Stack(tmp_path)
    ran = []

    def fake_subprocess(args, input=None, capture_output=True, timeout=None):
        ran.append(args)
        if "--dry-run=client" in args:
            return _done(json.dumps({"kind": "Secret", "data": {"key": KEY}}).encode())
        return _done(b"secret/name configured")

    monkeypatch.setattr(lf.subprocess, "run", fake_subprocess)
    key_file = tmp_path / "k"
    key_file.write_text("x")
    stack._secret("name", "key", key_file)
    assert len(ran) == 2 and "apply" in ran[1]
    err = capfd.readouterr().err
    assert KEY not in err and "secret/name configured" in err


def test_kubectl_passes_quiet_through_and_always_names_its_own_kubeconfig_and_context(monkeypatch, tmp_path):
    stack = lf.Stack(tmp_path)
    seen = []
    monkeypatch.setattr(lf, "_run", lambda args, **kwargs: seen.append((args, kwargs)) or _done())
    stack.kubectl("get", "pods", quiet=True)
    args, kwargs = seen[0]
    assert args[:5] == ["kubectl", "--kubeconfig", str(stack.kubeconfig), "--context", lf.CONTEXT] and kwargs["quiet"] is True


def _temporal(monkeypatch, tmp_path, *, listening=True, pid=None, command=""):
    stack = lf.Stack(tmp_path)
    if pid:
        stack._save(temporal_pid=pid)
    monkeypatch.setattr(lf, "_port_open", lambda port, host="127.0.0.1": listening)
    monkeypatch.setattr(lf, "_run", lambda args, **kwargs: _done(command.encode()) if args[0] == "ps" else pytest.fail(f"unexpected {args}"))
    return stack


def test_a_listener_on_the_temporal_port_that_this_script_did_not_start_is_refused(monkeypatch, tmp_path):
    stack = _temporal(monkeypatch, tmp_path, pid=None)
    with pytest.raises(SystemExit, match="did not start"):
        stack.ensure_temporal()


def test_a_listener_started_under_another_command_is_refused_even_with_a_recorded_pid(monkeypatch, tmp_path):
    stack = _temporal(monkeypatch, tmp_path, pid=4242, command="kubectl port-forward svc/temporal-frontend 17233:7233")
    with pytest.raises(SystemExit, match="did not start"):
        stack.ensure_temporal()


def test_the_dev_server_this_script_started_is_reused(monkeypatch, tmp_path):
    command = f"temporal server start-dev --ip 127.0.0.1 --port {lf.TEMPORAL_PORT} --namespace k8s-ari-agent"
    stack = _temporal(monkeypatch, tmp_path, pid=4242, command=command)
    stack.ensure_temporal()  # returns: nothing is started and nothing is refused


def test_a_stack_names_only_its_own_kind_context():
    assert lf.CONTEXT == f"kind-{lf.CLUSTER}"
    assert "startswith" not in (ROOT / "scripts" / "local_fullstack.py").read_text()
