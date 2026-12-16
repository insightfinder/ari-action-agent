"""The sections a coordinator appends to a request are facts beside it: what they name or say is never the target, the
value or the verb of a change, and a read does not follow them away from what the request names."""

import json
import sys
from pathlib import Path

import pytest

pytest.importorskip("kubernetes")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import k8s_fixtures as fx  # noqa: E402
import test_k8s_capabilities as base  # noqa: E402
from test_k8s_capabilities import ScriptedLLM, _change, _ctx  # noqa: E402

from common.models.plan import Plan  # noqa: E402
from k8s_agent.capabilities import find_workload, propose_change, query_resources  # noqa: E402
from k8s_agent.meta import META  # noqa: E402
from k8s_agent.stepkit import request_only, request_text, split_request, whole_text  # noqa: E402

cluster = base.cluster

TIME = (
    "\n\n## Current time\n- Now: 2026-12-15 10:00:00 US/Eastern (epoch ms 1797346800000), when this call was made.\n"
    "- The incident was detected 20 minutes ago."
)


def _with_context(request: str, context: str | None) -> str:
    return (f"{request}\n\n## Context from previous steps\n{context}" if context else request) + TIME


def _picks(name, namespace="shop", quote=None, **more):
    return "RESOLUTION_JSON: " + json.dumps({"scope": "deployment", "namespace": namespace, "name": name, "quote": quote, "confident": True, **more})


async def _propose(prompt, find_llm, change_llm):
    found = await find_workload.run(_ctx("find_workload", prompt, llm=find_llm))
    return found, await propose_change.run(_ctx("propose_change", prompt, results={"find_workload": found}, llm=change_llm))


def test_the_request_ends_where_an_appended_section_starts():
    request, background = split_request(_with_context("Restart checkout.", "Pod worker-1 died"))
    assert request == "Restart checkout."
    assert background.startswith("## Context from previous steps\nPod worker-1 died") and "## Current time" in background
    assert split_request("Restart checkout.") == ("Restart checkout.", "")
    assert split_request(None) == ("", "")
    # The words inside a sentence, or in another heading, are the request's own.
    for text in ("What is the current time in pod x?", "Create a ConfigMap with key a:\n## Current timezone\nUTC"):
        assert split_request(text) == (text, "")
    # Nothing before the section says what is asked: it is the request.
    only = "## Current time\nrestart checkout"
    assert split_request(only) == (only, "")


def test_a_model_is_given_the_background_marked_as_such():
    ctx = request_only(_ctx("propose_change", _with_context("Restart checkout.", "Pod worker-1 died")))
    assert ctx.prompt == "Restart checkout." and request_only(ctx) is ctx
    text = request_text(ctx)
    assert text.startswith("Request:\nRestart checkout.\n\nBackground sent with the request") and "Pod worker-1 died" in text
    assert "Pod worker-1 died" in whole_text(ctx)
    plain = request_only(_ctx("propose_change", "Restart checkout."))
    assert request_text(plain) == "Request:\nRestart checkout.\n\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("context", [f"Pod worker-{fx.TEMPLATE_HASH}-x2k4q was OOMKilled at 09:41", "worker consumes from the api queue", None])
async def test_a_workload_in_the_context_is_not_the_target_of_a_change(cluster, context):
    cluster.objects["Deployment"] += [fx.deployment("e2e-api", namespace="shop"), fx.deployment("worker", namespace="shop")]
    found, proposed = await _propose(
        _with_context("Restart the api deployment in namespace shop.", context),
        ScriptedLLM(_picks("e2e-api", quote="api deployment")), ScriptedLLM(_change(action="rollout_restart")),
    )
    assert found["resolution"]["name"] == "e2e-api" and found["named_by"] == "model"
    assert proposed["pending_action"]["target"]["name"] == "e2e-api"


@pytest.mark.asyncio
async def test_a_context_does_not_settle_an_ambiguous_target(cluster):
    cluster.objects["Deployment"] += [fx.deployment("e2e-api", namespace="shop"), fx.deployment("e2e-api-gateway", namespace="shop")]
    _, proposed = await _propose(
        _with_context("Scale the api deployment in namespace shop to 2 replicas.", "e2e-api-gateway returned 5xx for 10 minutes"),
        ScriptedLLM(_picks("e2e-api-gateway", quote="api deployment")), ScriptedLLM(_change(action="scale", replicas=2, replicas_quote="to 2 replicas")),
    )
    assert "pending_action" not in proposed
    assert {"shop/e2e-api", "shop/e2e-api-gateway"} <= set(proposed["refusal"]["candidates"])


@pytest.mark.asyncio
async def test_a_read_is_about_what_the_request_names(cluster):
    cluster.objects["Deployment"] += [fx.deployment("e2e-api", namespace="shop"), fx.deployment("worker", namespace="shop")]
    llm = ScriptedLLM(_picks("e2e-api", quote="api deployment"))
    found = await find_workload.run(_ctx("find_workload", _with_context("Check the health of the api deployment in namespace shop.", "worker was scaled to 5 earlier"), llm=llm))
    assert found["resolution"]["name"] == "e2e-api"
    # The model still sees the context, and the workloads it names among the candidates.
    assert "worker was scaled to 5 earlier" in llm.prompts[0] and "shop/worker" in llm.prompts[0]


@pytest.mark.asyncio
async def test_a_namespace_in_the_context_places_a_read_but_not_a_change(cluster):
    cluster.objects["Deployment"] += [fx.deployment("checkout", namespace="staging")]
    found, proposed = await _propose(
        _with_context("Restart deployment checkout.", "System: s; Namespace: staging; 5xx"), ScriptedLLM(), ScriptedLLM(_change(action="rollout_restart"))
    )
    assert found["resolution"] == {"scope": "deployment", "namespace": "staging", "name": "checkout"}
    assert set(proposed["refusal"]["candidates"]) == {"shop/checkout", "staging/checkout"}


@pytest.mark.asyncio
@pytest.mark.parametrize("context", ["Namespace: staging; its checkout is fine", "Namespace: payments; payments-api 5xx; it calls checkout"])
async def test_another_namespace_in_the_context_does_not_refuse_the_request(cluster, context):
    cluster.objects["Deployment"] += [fx.deployment("checkout", namespace="staging")]
    _, proposed = await _propose(
        _with_context("Restart deployment checkout in namespace shop.", context), ScriptedLLM(), ScriptedLLM(_change(action="rollout_restart"))
    )
    assert proposed["pending_action"]["target"]["namespace"] == "shop"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "request_text_, context, size",
    [
        ("pvc data-db-0 in namespace shop is almost full, please expand it.", "The backup bucket holds 55GiB of dumps", None),
        ("Expand pvc data-db-0 in namespace shop to 20Gi.", "Disk usage of data-db-0 is 9.4Gi of 10Gi", "20Gi"),
        ("Expand pvc data-db-0 in namespace shop to 20Gi.", "Pod db-0: memory normal, 2 replicas; disk almost full", "20Gi"),
    ],
)
async def test_a_disk_size_comes_from_the_request_alone(cluster, request_text_, context, size):
    cluster.objects["PersistentVolumeClaim"] = [fx.pvc("data-db-0")]
    cluster.objects["StorageClass"] = [fx.storageclass()]
    found, proposed = await _propose(_with_context(request_text_, context), ScriptedLLM(_picks(None)), ScriptedLLM())
    assert found["resolution"]["name"] == "data-db-0"
    if size is None:
        assert "names no size" in proposed["refusal"]["reason"]
    else:
        assert f"to {size}" in proposed["pending_action"]["action_name"]


@pytest.mark.asyncio
async def test_a_word_in_the_context_does_not_switch_the_action(cluster):
    prompt = _with_context(
        "Set the memory limit of container app in deployment checkout in namespace shop to 3Gi.", "checkout-3 was OOMKilled; memory was raised in place on one pod"
    )
    change = _change(action="set_resources", container="app", resources={"limits": {"memory": {"value": "3Gi", "quote": "memory limit of container app in deployment checkout in namespace shop to 3Gi"}}})
    _, proposed = await _propose(prompt, ScriptedLLM(), ScriptedLLM(change))
    assert proposed["pending_action"]["action"] == "set_resources"


def test_the_plan_is_kept_to_what_the_request_asks():
    plan = Plan.model_validate({"steps": [{"capability": "query_resources", "params": {}}], "rationale": ""})
    steps = META.default_step_policy(plan, {}, _with_context("List the pods in namespace shop.", "Earlier step: show the top pods by memory"))
    assert [s.capability for s in steps] == ["query_resources"]


@pytest.mark.asyncio
async def test_a_listing_may_take_its_namespace_from_the_context(cluster):
    cluster.objects["Namespace"] = [{"metadata": {"name": "shop"}, "status": {"phase": "Active"}}]
    llm = ScriptedLLM('QUERY_JSON: {"kind": "Deployment", "namespace": "shop"}')
    result = await query_resources.run(_ctx("query_resources", _with_context("List the deployments.", "Namespace: shop"), llm=llm))
    assert result["table"]["query"]["namespace"] == "shop" and not result["table"]["ignored"]
