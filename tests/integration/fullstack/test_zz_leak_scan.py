"""The session's leak scan, run last (pytest runs this directory's modules in name order): no credential, Secret value
or prompt may have reached any log, task, Temporal history or model prompt it does not belong in, across everything
the other modules did. Findings name the canary and where it was found, never the value."""

import json
import subprocess

import pytest

from .helpers import agent_output, find_tokens

pytestmark = pytest.mark.fullstack

CREDENTIALS = ["api_key", "api_key_other", "llm_key"]
SECRETS = ["secret_value", "request_secret"]


def temporal_histories(stack) -> str:
    """Every workflow history in the stack's Temporal namespace, as JSON text. Payloads are encrypted by the agent's
    codec, so a canary found here was written somewhere the codec does not reach (a failure message, a memo, a
    search attribute, a workflow id)."""
    base = ["temporal", "--address", stack.temporal_address, "--namespace", stack.temporal_namespace]
    listed = subprocess.run([*base, "workflow", "list", "--limit", "5000", "-o", "json"], capture_output=True, text=True, timeout=120)
    assert listed.returncode == 0, "temporal workflow list failed"
    runs = json.loads(listed.stdout or "[]")
    texts = [listed.stdout]
    for run in runs:
        execution = run.get("execution") or {}
        shown = subprocess.run([*base, "workflow", "show", "-w", execution.get("workflowId", ""), "-r", execution.get("runId", ""), "-o", "json"],
                               capture_output=True, text=True, timeout=60)
        assert shown.returncode == 0, "temporal workflow show failed"
        texts.append(shown.stdout)
    return {(run.get("execution") or {}).get("workflowId") for run in runs}, "\n".join(texts)


def test_no_credential_secret_or_prompt_leaked(stack, apis, fake_llm, task_log, canaries, request_signer, approval_signer, run_dir):
    sources = {f"API log ({name})": log for name, log in apis.logs().items()}
    sources["worker log"] = stack.worker_logs()
    workflows, sources["Temporal histories"] = temporal_histories(stack)
    sources["tasks as returned"] = "\n".join(agent_output(task) for task in task_log)
    (run_dir / "leak-scan-sources.txt").write_text("\n".join(f"{name}: {len(text)} chars" for name, text in sources.items()))

    # The scan reads this session's traffic, not empty or stale sources: every task the session saw ran as a
    # workflow whose history was read, and the worker log names them.
    task_ids = {task["id"] for task in task_log}
    assert task_ids and fake_llm.calls, "nothing to scan: the scan must run after the other modules"
    assert task_ids <= workflows, f"{len(task_ids - workflows)} of this session's tasks have no Temporal history"
    assert any(task_id in sources["worker log"] for task_id in task_ids), "the worker log holds none of this session's tasks"

    findings = []
    for where, text in sources.items():
        findings += [(where, label) for label in canaries.find(text, CREDENTIALS + SECRETS)]
        for kind, tokens in (("request token", request_signer.minted), ("approval token", approval_signer.minted)):
            if find_tokens(text, tokens):
                findings.append((where, kind))
    # Prompts are the caller's: the API's audit log must never carry one.
    findings += [(where, label) for where, text in sources.items() if where.startswith("API log") for label in canaries.find(text, ["prompt_marker"])]
    # What the model is sent: no credential and no Secret value read from the cluster. A value the request itself
    # carries (request_secret) is in the request's own words and so in the planner's prompt by design.
    for call in fake_llm.calls:
        text = call.instructions + call.prompt
        findings += [(f"LLM prompt ({call.step})", label) for label in canaries.find(text, CREDENTIALS + ["secret_value"])]
        if find_tokens(text, request_signer.minted + approval_signer.minted):
            findings.append((f"LLM prompt ({call.step})", "token"))
    assert not sorted(set(findings)), f"leaks: {sorted(set(findings))}"

    # tasks/get is open to every authenticated caller (section 11), so a task must not hand back the credentials a
    # request carried, not even in the caller's own messages: another caller could read them.
    full = "\n".join(json.dumps(task) for task in task_log)
    assert not canaries.find(full, CREDENTIALS), f"a task, caller messages included, holds {canaries.find(full, CREDENTIALS)}"
    assert not find_tokens(full, request_signer.minted + approval_signer.minted), "a task, caller messages included, holds a token"

    # The scan looked at real traffic: the request's LLM key did reach the model endpoint as its bearer credential,
    # and a value a request carried in its own words is found in the prompts (so the prompt scan can see one).
    assert any(call.bearer == canaries.values["llm_key"] for call in fake_llm.calls)
    if "request_secret" in canaries.values:
        assert any(canaries.find(call.prompt, ["request_secret"]) for call in fake_llm.calls)
