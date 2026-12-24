"""The k8s kind through the real workflow and real activities.

Temporal's time-skipping environment runs `AriAgentWorkflow` with the
production activities (`plan_task`, `execute_step`, `resolve_artifacts`)
and AGENT_KIND=k8s, so registry loading, the planner, the step policy, the
confirmation bypass, payload round-trips and artifact resolution are all
the real code. Only the LLM and the Kubernetes API are fakes.
"""

import json
import sys
import uuid
from pathlib import Path

import pytest

# The k8s kind's worker extra (pip install -e ".[k8s]"); skipped without it, like the CLI tests.
pytest.importorskip("kubernetes")
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import k8s_fixtures as fx  # noqa: E402
import test_k8s_capabilities as k8s_tests  # noqa: E402

_TASK_QUEUE = "test-k8s-queue"


@pytest.fixture
def k8s_kind(monkeypatch, tmp_path):
    import common.agent_meta as agent_meta
    import common.capabilities_registry as capabilities_registry
    import common.settings as settings
    import common.tools_registry as tools_registry

    def clear():
        settings.get_settings.cache_clear()
        capabilities_registry._load_specs.cache_clear()
        tools_registry._load_specs.cache_clear()
        agent_meta.get_agent_meta.cache_clear()

    monkeypatch.setenv("AGENT_KIND", "k8s")
    monkeypatch.setenv("SANDBOX_ROOT", str(tmp_path))
    clear()
    yield
    monkeypatch.delenv("AGENT_KIND")
    clear()


class _LLM:
    """Answers the planner, propose_change and respond by system prompt."""

    def __init__(self, plan: dict, change: dict):
        self.plan, self.change = plan, change
        self.prompts: list[str] = []

    async def __call__(self, llm, system, user):
        self.prompts.append(system + user)
        if "planning stage" in system:
            return json.dumps(self.plan)
        if "report exactly what it asks for" in system:
            return "CHANGE_JSON: " + json.dumps(self.change)
        return "Final answer."


async def _run(request: dict) -> dict:
    from common.orchestration.activities import (
        cleanup_workspace,
        execute_step,
        plan_task,
        prepare_workspace,
        resolve_artifacts,
    )
    from common.orchestration.workflow import AriAgentWorkflow

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue=_TASK_QUEUE,
            workflows=[AriAgentWorkflow],
            activities=[prepare_workspace, plan_task, execute_step, cleanup_workspace, resolve_artifacts],
        ):
            return await env.client.execute_workflow(
                AriAgentWorkflow.run, request, id=f"k8s-{uuid.uuid4()}", task_queue=_TASK_QUEUE
            )


@pytest.mark.asyncio
async def test_propose_pauses_then_the_confirmed_proposal_is_applied(k8s_kind, monkeypatch):
    import common.llm.client as llm_client
    import common.planner as planner
    from k8s_agent.tools import read, rollout, write

    fake = fx.FakeClient(k8s_tests._cluster())
    fake.auto_rollout = True
    monkeypatch.setattr(read, "get_client", lambda: fake)
    monkeypatch.setattr(write, "get_client", lambda: fake)
    monkeypatch.setattr(rollout, "POLL_SECONDS", 0)
    monkeypatch.setattr(rollout, "STABILITY_SECONDS", 0)

    # The planner tries to sneak in the mutating step; the step policy must drop it.
    llm = _LLM(
        plan={"steps": [{"capability": "propose_change"}, {"capability": "apply_approved_change"}], "rationale": "scale"},
        change={"action": "scale", "replicas": 5, "replicas_quote": "to 5 replicas"},
    )
    monkeypatch.setattr(planner, "complete", llm)
    monkeypatch.setattr(llm_client, "complete", llm)

    config = {"llm": {"provider": "openai", "api_key": "sk-test", "model": "gpt-x"}, "options": {}}
    first = await _run({"prompt": "scale checkout to 5 replicas", "history": [], "config": config, "confirmed_action": None})

    assert first["status"] == "needs_approval"
    assert list(first["data"]) == ["find_workload", "propose_change"]
    pending = first["pending_action"]
    assert pending["action"] == "scale" and pending["replicas"] == 5
    assert [p["dry_run"] for p in fake.patches] == [True]

    # What the A2A executor hands back after the artifact round-trip.
    confirmed = fx.a2a_round_trip(pending)
    second = await _run({"prompt": "approved", "history": [], "config": config, "confirmed_action": confirmed})

    assert second["status"] == "completed"
    assert list(second["data"]) == ["apply_approved_change"]
    assert second["action_result"]["status"] == "succeeded"
    fx.a2a_round_trip(second["action_result"])
    assert [p["dry_run"] for p in fake.patches] == [True, False]
    dep = next(d for d in fake.objects["Deployment"] if d["metadata"]["name"] == "checkout")
    assert dep["spec"]["replicas"] == 5
    assert fx.CANARY not in json.dumps(first) + json.dumps(second) + "".join(llm.prompts)


@pytest.mark.asyncio
async def test_a_refusal_completes_without_changing_anything(k8s_kind, monkeypatch):
    import common.llm.client as llm_client
    import common.planner as planner
    from k8s_agent.tools import read, write

    fake = fx.FakeClient(k8s_tests._cluster())
    monkeypatch.setattr(read, "get_client", lambda: fake)
    monkeypatch.setattr(write, "get_client", lambda: fake)
    llm = _LLM(
        plan={"steps": [{"capability": "find_workload"}, {"capability": "propose_change"}]},
        change={"action": "scale", "replicas": 4, "replicas_quote": "to 4"},
    )
    monkeypatch.setattr(planner, "complete", llm)
    monkeypatch.setattr(llm_client, "complete", llm)
    config = {"llm": {"provider": "openai", "api_key": "sk-test", "model": "gpt-x"}, "options": {}}

    result = await _run({"prompt": "scale worker to 4", "history": [], "config": config, "confirmed_action": None})

    assert result["status"] == "completed"
    assert "ScaledObject" in result["refusal"]["reason"]
    fx.a2a_round_trip(result["refusal"])
    assert fake.patches == []



async def _propose_then_approve(monkeypatch, apply_run) -> tuple[dict, "_LLM"]:
    """A real proposal for checkout, then its approval with `apply_approved_change.run` replaced."""
    import common.llm.client as llm_client
    import common.planner as planner
    from k8s_agent.capabilities import apply_approved_change
    from k8s_agent.tools import read, write

    fake = fx.FakeClient(k8s_tests._cluster())
    monkeypatch.setattr(read, "get_client", lambda: fake)
    monkeypatch.setattr(write, "get_client", lambda: fake)
    llm = _LLM(
        plan={"steps": [{"capability": "propose_change"}], "rationale": "scale"},
        change={"action": "scale", "replicas": 5, "replicas_quote": "to 5 replicas"},
    )
    monkeypatch.setattr(planner, "complete", llm)
    monkeypatch.setattr(llm_client, "complete", llm)
    config = {"llm": {"provider": "openai", "api_key": "sk-test", "model": "gpt-x"}, "options": {}}
    first = await _run({"prompt": "scale checkout to 5 replicas", "history": [], "config": config, "confirmed_action": None})

    monkeypatch.setattr(apply_approved_change, "run", apply_run)
    confirmed = fx.a2a_round_trip(first["pending_action"])
    second = await _run({"prompt": "approved", "history": [], "config": config, "confirmed_action": confirmed})
    return second, llm


@pytest.mark.asyncio
async def test_an_approved_apply_cut_off_by_its_timeout_is_not_reported_as_nothing_executed(k8s_kind, monkeypatch):
    """The step outlives its time (what a lost worker looks like to the workflow). An attempt may
    have patched the cluster, so the response must not be told that nothing was executed."""
    import asyncio

    from common.capabilities_registry import get_capability

    async def hangs(ctx):
        await asyncio.sleep(3600)

    # Each attempt gets 1s instead of 900s; Temporal times both out (the retry backoff is skipped).
    monkeypatch.setattr(get_capability("apply_approved_change"), "timeout_seconds", 1)
    second, llm = await _propose_then_approve(monkeypatch, hangs)

    assert second["status"] == "failed"
    assert second["data"]["apply_approved_change"]["status"] == "interrupted"
    assert "NOTHING WAS EXECUTED" not in llm.prompts[-1]
    assert "may already have changed the target system" in llm.prompts[-1]


@pytest.mark.asyncio
async def test_an_approved_apply_that_refuses_is_still_nothing_executed(k8s_kind, monkeypatch):
    """A capability that raises has decided, e.g. the drift refusal ("Nothing was changed"); that is
    not an interruption."""

    async def refuses(ctx):
        raise RuntimeError("the Deployment changed since the proposal. Nothing was changed. Ask again.")

    second, llm = await _propose_then_approve(monkeypatch, refuses)

    assert second["status"] == "failed"
    assert "apply_approved_change" not in second["data"]
    assert "NOTHING WAS EXECUTED" in llm.prompts[-1]


@pytest.mark.asyncio
async def test_a_refusal_is_not_retried(k8s_kind, monkeypatch):
    """The step allows 2 attempts, but a refusal is final: a second look 10 s later could find a state the first
    one ruled out (a sibling pod ready again) and act on it."""
    from common.capabilities_base import StepRefused

    calls = []

    async def refuses(ctx):
        calls.append(ctx.attempt)
        raise StepRefused("apply_approved_change: the cluster changed after this proposal was made (x). Nothing was changed.")

    second, llm = await _propose_then_approve(monkeypatch, refuses)

    assert calls == [1]
    assert second["status"] == "failed" and "apply_approved_change" not in second["data"]
    assert "the cluster changed after this proposal was made (x)" in llm.prompts[-1]
    assert "NOTHING WAS EXECUTED" in llm.prompts[-1]


@pytest.mark.asyncio
async def test_any_other_failure_is_still_retried(k8s_kind, monkeypatch):
    calls = []

    async def fails(ctx):
        calls.append(ctx.attempt)
        raise RuntimeError("read timed out")

    second, _llm = await _propose_then_approve(monkeypatch, fails)

    assert calls == [1, 2] and second["status"] == "failed"


@pytest.mark.asyncio
async def test_a_pod_someone_else_deleted_before_the_approval_is_reported_as_not_deleted(k8s_kind, monkeypatch):
    """The real apply step through the real worker: the approved pod is gone before the approval, so the task
    fails as refused (not `already_at_target`), the step runs once, and nothing is deleted."""
    import common.llm.client as llm_client
    import common.planner as planner
    from k8s_agent.actions.delete_pod import DeletePod
    from k8s_agent.tools import read, write

    fake = fx.FakeClient(k8s_tests._cluster())
    monkeypatch.setattr(read, "get_client", lambda: fake)
    monkeypatch.setattr(write, "get_client", lambda: fake)
    llm = _LLM(plan={"steps": [{"capability": "propose_change"}], "rationale": "delete"}, change={"action": "delete_pod", "pod": "checkout-1"})
    monkeypatch.setattr(planner, "complete", llm)
    monkeypatch.setattr(llm_client, "complete", llm)
    config = {"llm": {"provider": "openai", "api_key": "sk-test", "model": "gpt-x"}, "options": {}}
    first = await _run({"prompt": "delete pod checkout-1 of deployment checkout", "history": [], "config": config, "confirmed_action": None})
    assert first["status"] == "needs_approval" and first["pending_action"]["action"] == "delete_pod", first.get("refusal") or first["data"]

    checks = []
    real_drift = DeletePod.drift
    monkeypatch.setattr(DeletePod, "drift", lambda self, proposal, state: checks.append(1) or real_drift(self, proposal, state))
    fake.objects["Pod"] = [p for p in fake.objects["Pod"] if p["metadata"]["name"] != "checkout-1"]
    second = await _run({"prompt": "approved", "history": [], "config": config, "confirmed_action": fx.a2a_round_trip(first["pending_action"])})

    assert second["status"] == "failed" and "action_result" not in second
    assert checks == [1]
    assert not [d for d in fake.deletes if not d["dry_run"]]
    assert "pod checkout-1 no longer exists" in llm.prompts[-1]


@pytest.mark.asyncio
async def test_a_request_about_no_workload_is_proposed_and_applied_as_generic_operations(k8s_kind, monkeypatch):
    """A request to "create namespace team-a" resolves to no workload, still reaches propose_change (the step policy
    puts find_workload first, which returns no resolution without refusing), pauses with a kube_operations
    proposal that has no namespace, and the confirmed proposal runs from its sealed operations."""
    import common.llm.client as llm_client
    import common.planner as planner
    from k8s_agent.tools import kube_read, read, rollout, sealing, typed_objects, write

    fake = fx.FakeClient({**k8s_tests._cluster(), "Namespace": [{"kind": "Namespace", "metadata": {"name": "shop", "uid": "uid-ns-shop"}}]})
    for module in (read, write, kube_read, typed_objects):
        monkeypatch.setattr(module, "get_client", lambda: fake)
    monkeypatch.setattr(rollout, "POLL_SECONDS", 0)
    monkeypatch.setenv(sealing.KEY_ENV, "test-sealing-key-0123456789-abcdefghij")  # gitleaks:allow
    operations = [
        {"verb": "create", "kind": "Namespace", "name": "team-a", "body": {}},
        {"verb": "create", "kind": "Secret", "namespace": "team-a", "name": "api", "body": {"stringData": {"password": "p4ss-LITERAL-77"}}},
    ]

    class LLM(_LLM):
        async def __call__(self, llm, system, user):
            self.prompts.append(system + user)
            if "planning stage" in system:
                return json.dumps(self.plan)
            if "exact Kubernetes API operations" in system:
                return "OPERATIONS_JSON: " + json.dumps({"operations": operations})
            if "workloads" in system and "RESOLUTION_JSON" in user:
                return 'RESOLUTION_JSON: {"scope": null, "confident": false, "candidates": []}'
            return "Final answer."

    llm = LLM(plan={"steps": [{"capability": "propose_change"}], "rationale": "create"}, change={})
    monkeypatch.setattr(planner, "complete", llm)
    monkeypatch.setattr(llm_client, "complete", llm)
    config = {"llm": {"provider": "openai", "api_key": "sk-test", "model": "gpt-x"}, "options": {}}

    first = await _run({"prompt": "create namespace team-a with a secret api, password p4ss-LITERAL-77", "history": [], "config": config, "confirmed_action": None})
    assert first["status"] == "needs_approval" and list(first["data"]) == ["find_workload", "propose_change"]
    assert first["data"]["find_workload"]["resolution"] is None
    pending = first["pending_action"]
    assert pending["action"] == "kube_operations" and pending["namespace"] is None and pending["risk_tier"] == "high"
    assert [t["kind"] for t in pending["targets"]] == ["Namespace", "Secret"] and [r["status"] for r in pending["dry_run"]] == ["ok", "not_dry_runnable"]  # a Secret's data is never dry-run
    assert "p4ss-LITERAL-77" not in json.dumps(first["data"]["propose_change"]) and not fake.objects.get("Secret")
    # The response model is given neither the ciphertext nor its digest.
    respond = llm.prompts[-1]
    assert pending["sealed_operations"] not in respond and pending["operations_digest"] not in respond and "operations_display" in respond

    second = await _run({"prompt": "approved", "history": [], "config": config, "confirmed_action": fx.a2a_round_trip(pending)})
    assert second["status"] == "completed" and list(second["data"]) == ["apply_approved_change"]
    result = second["action_result"]
    assert result["status"] == "succeeded" and result["applied"]["done"] == 2 and result["kubernetes_change"] is True
    fx.a2a_round_trip(result)
    assert [n["metadata"]["name"] for n in fake.objects["Namespace"]] == ["shop", "team-a"]
    import base64

    assert base64.b64decode(fake.objects["Secret"][0]["data"]["password"]).decode() == "p4ss-LITERAL-77"
    assert "p4ss-LITERAL-77" not in json.dumps(second)
