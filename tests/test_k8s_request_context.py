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


# ---------------------------------------------------------------- the place and the kind a request states


_NO_OPERATIONS = 'OPERATIONS_JSON: {"operations": []}'


def _one_op(**op):
    return "OPERATIONS_JSON: " + json.dumps({"operations": [op]})


@pytest.mark.parametrize("prompt", [
    "restart checkout in staging", "restart staging/checkout", "restart checkout pods in staging", "restart the staging checkout", "restart staging's checkout",
    "In staging, restart checkout", "restart checkout in the staging cluster", "restart deployment checkout from staging", "restart checkout in namespace staging",
])
@pytest.mark.asyncio
async def test_a_workload_missing_from_the_namespace_the_request_names_is_not_taken_from_another(cluster, prompt):
    cluster.objects["Deployment"] += [fx.deployment("gateway", namespace="staging")]
    find_llm = ScriptedLLM()
    found, proposed = await _propose(prompt, find_llm, ScriptedLLM(_NO_OPERATIONS))
    assert found["resolution"] is None and find_llm.prompts == []
    assert "names namespace staging, but Deployment checkout is in namespace shop" in proposed["refusal"]["reason"]
    assert proposed["refusal"]["candidates"] == ["shop/checkout"] and "pending_action" not in proposed


@pytest.mark.asyncio
async def test_a_namespace_without_workloads_is_a_place_too(cluster):
    cluster.objects["Namespace"] = [{"metadata": {"name": n}} for n in ("shop", "empty")]
    found = await find_workload.run(_ctx("find_workload", "restart checkout in empty", llm=ScriptedLLM()))
    assert found["resolution"] is None and "namespace empty" in found["reasoning"]


@pytest.mark.parametrize("prompt", [
    # The place it is in, and words that are no namespace of this cluster.
    "restart checkout in shop", "restart shop/checkout", "restart checkout in production", "restart checkout in 5 minutes", "restart checkout, it is slow",
    "there is an error in it, restart checkout", "restart the slow checkout",
    # Where something else is, or what it is compared with.
    "restart checkout, the errors come from staging", "set the memory limit of checkout to 3Gi as in staging", "run checkout at the version in staging",
    # "on" stands before settings, nodes and values more often than before a namespace.
    "restart checkout on staging", "restart checkout; it is stuck on staging settings", "restart checkout in staging mode",
    # An image, and a word that only happens to be a namespace.
    "set the image of checkout to staging/checkout:2.0", "set the image of checkout to staging/checkout", "staging checkout health",
])
@pytest.mark.asyncio
async def test_a_word_that_is_no_place_does_not_move_the_target(cluster, prompt):
    cluster.objects["Deployment"] += [fx.deployment("gateway", namespace="staging"), fx.deployment("web", namespace="it")]
    found = await find_workload.run(_ctx("find_workload", prompt, llm=ScriptedLLM()))
    assert found["resolution"] == {"scope": "deployment", "namespace": "shop", "name": "checkout"}


@pytest.mark.asyncio
async def test_the_callers_namespace_does_not_stand_in_for_the_one_the_request_names(cluster):
    cluster.objects["Deployment"] += [fx.deployment("checkout", namespace="prod"), fx.deployment("gateway", namespace="staging")]
    options = {"namespace": "shop"}
    found = await find_workload.run(_ctx("find_workload", "restart checkout in staging", llm=ScriptedLLM(), options=options))
    assert found["resolution"] is None and len(found["not_there"]["workloads"]) == 2
    found = await find_workload.run(_ctx("find_workload", "restart checkout in prod", llm=ScriptedLLM(), options=options))
    assert found["resolution"]["namespace"] == "prod"


@pytest.mark.asyncio
async def test_the_models_pick_in_another_namespace_is_not_taken(cluster):
    cluster.objects["Deployment"] += [fx.deployment("e2e-api"), fx.deployment("gateway", namespace="staging")]
    found = await find_workload.run(_ctx("find_workload", "restart the api deployment in staging", llm=ScriptedLLM(_picks("e2e-api", quote="api deployment"))))
    assert found["resolution"] is None and "Deployment e2e-api is in namespace shop" in found["reasoning"]


@pytest.mark.asyncio
async def test_something_else_of_that_name_in_the_stated_namespace_is_still_proposed(cluster, monkeypatch):
    from k8s_agent.tools import kube_read, sealing, typed_objects

    for module in (kube_read, typed_objects):
        monkeypatch.setattr(module, "get_client", lambda: cluster)
    monkeypatch.setenv(sealing.KEY_ENV, "test-sealing-key-0123456789-abcdefghij")  # gitleaks:allow
    cluster.objects["Deployment"] += [fx.deployment("gateway", namespace="staging")]
    create = _change(action="create_configmap", params={"name": "checkout", "namespace": "staging", "data": [{"key": "mode", "value": "on"}]})
    _, proposed = await _propose("create configmap checkout in staging with mode=on", ScriptedLLM(), ScriptedLLM(create))
    assert "pending_action" in proposed, proposed
    assert proposed["pending_action"]["target"]["namespace"] == "staging"
    # Operations on the workload the words do not fit are not proposed.
    patch = _one_op(verb="patch", kind="Deployment", namespace="shop", name="checkout", body={"metadata": {"labels": {"mode": "on"}}})
    _, proposed = await _propose("label checkout in staging mode=on", ScriptedLLM(), ScriptedLLM(_change(action="other"), patch))
    assert "pending_action" not in proposed and "is in namespace shop" in proposed["refusal"]["reason"]


@pytest.fixture
def two_checkouts(cluster):
    """Beside the cluster's own (checkout, web and worker in shop): checkout and api in staging, payments in prod, prometheus in monitoring."""
    cluster.objects["Deployment"] += [
        fx.deployment(name, namespace=ns)
        for name, ns in (("checkout", "staging"), ("api", "staging"), ("payments", "prod"), ("prometheus", "monitoring"))
    ]
    cluster.objects["StatefulSet"] = [fx.statefulset("redis")]
    return cluster


async def _found(prompt, default="shop"):
    options = {"namespace": default} if default else {}
    found = await find_workload.run(_ctx("find_workload", prompt, llm=ScriptedLLM(_picks(None)), options=options))
    return found, (f"{found['resolution']['namespace']}/{found['resolution']['name']}" if found["resolution"] else None)


@pytest.mark.parametrize("prompt", [
    "restart checkout but leave the one in staging alone", "scale checkout to 5. Do not touch checkout in staging.", "restart checkout, but not the one in staging",
    "restart checkout, not the staging checkout", "is checkout healthy? The one in staging is.", "restart checkout. In staging it works fine.",
    "restart checkout; checkout in staging was restarted already", "restart checkout instead of checkout in staging",
])
@pytest.mark.asyncio
async def test_a_place_the_request_leaves_alone_is_not_the_target(two_checkouts, prompt):
    assert (await _found(prompt))[1] == "shop/checkout"


@pytest.mark.parametrize("prompt", [
    "restart checkout in staging", "restart the staging checkout", "restart staging/checkout", "restart staging's checkout", "in staging, restart checkout",
    "scale checkout up in staging by 2", "scale checkout to 5 in staging", "scale checkout to 5, in staging", "set the memory limit of checkout to 3Gi in staging",
    "set the memory limit of container app in deployment checkout in staging to 3Gi", "restart the failing checkout in staging", "restart checkout that runs in staging",
    "restart checkout in staging. The one in shop is fine.", "restart checkout in staging, not in shop", "checkout in staging is down, restart it", "is checkout in staging healthy?",
    "why does checkout crash in staging?", "restart checkout, the one in staging", "can't you restart checkout in staging?", "restart checkout in staging because shop depends on it",
])
@pytest.mark.asyncio
async def test_a_place_attached_to_the_name_is_the_target(two_checkouts, prompt):
    found, target = await _found(prompt)
    assert target == "staging/checkout", found["reasoning"]


@pytest.mark.parametrize("prompt,target", [
    # Both names are in the caller's namespace: the model chooses.
    ("Please restart the web deployment. It lost its connection to checkout in staging.", None),
    ("restart web, it can't reach the api in staging", "shop/web"),
    ("restart web, it can't reach the api in namespace staging", "shop/web"),
    ("Restart payments. Prometheus in monitoring says it is down.", None),
])
@pytest.mark.parametrize("default", ["shop", None])
@pytest.mark.asyncio
async def test_the_place_of_one_name_does_not_choose_it_over_another(two_checkouts, prompt, target, default):
    # Without the caller's namespace the model chooses among the names.
    assert (await _found(prompt, default))[1] == (target if default else None)


@pytest.mark.parametrize("prompt", [
    "restart checkout in shop and staging", "restart checkout in the shop and staging namespaces", "restart checkout in shop, staging", "restart checkout in shop and in staging",
    "is checkout healthy in shop and staging?", "restart checkout in both shop and staging", "In shop and staging, restart checkout",
])
@pytest.mark.asyncio
async def test_one_of_several_places_is_not_picked(two_checkouts, prompt):
    found, target = await _found(prompt)
    assert target is None
    llm = ScriptedLLM(_change(action="rollout_restart"), _NO_OPERATIONS)
    result = await propose_change.run(_ctx("propose_change", prompt, results={"find_workload": found}, llm=llm, options={"namespace": "shop"}))
    assert "pending_action" not in result


@pytest.mark.parametrize("prompt,target", [
    ("restart web; it is stuck on default settings", "shop/web"), ("restart web stuck in default settings", "shop/web"), ("restart web, it was fine in staging", "shop/web"),
    ("restart payments, alerts are firing in monitoring", "prod/payments"), ("is web healthy? its alerts in monitoring are firing", "shop/web"),
    ("restart web because of the errors in monitoring", "shop/web"), ("restart payments in response to the incident in shop", "prod/payments"),
    ("since the last deployment redis is crashing, restart redis", "shop/redis"), ("after yesterday's deployment redis keeps crashing, please restart redis in shop", "shop/redis"),
])
@pytest.mark.asyncio
async def test_a_passing_place_or_kind_does_not_refuse(two_checkouts, prompt, target):
    two_checkouts.objects["Deployment"] += [fx.deployment("frontend", namespace="default")]
    found, got = await _found(prompt, None)
    assert got == target and "not_there" not in found and "other_kind" not in found


@pytest.mark.asyncio
async def test_the_kind_is_read_for_the_models_choice_too(cluster):
    cluster.objects["Deployment"] += [fx.deployment("e2e-api")]
    picks = _picks("e2e-api", quote="api statefulset")
    assert "other_kind" in await find_workload.run(_ctx("find_workload", "restart the api statefulset", llm=ScriptedLLM(picks)))
    picks = _picks("e2e-api", quote="api")
    assert "other_kind" not in await find_workload.run(_ctx("find_workload", "restart the api", llm=ScriptedLLM(picks)))


@pytest.mark.asyncio
async def test_the_context_never_supplies_a_place(two_checkouts):
    _, proposed = await _propose(_with_context("Restart deployment web.", "web in staging and api in prod fail"), ScriptedLLM(), ScriptedLLM(_change(action="rollout_restart")))
    assert proposed["pending_action"]["target"]["namespace"] == "shop"


@pytest.mark.parametrize("prompt", ["restart statefulset checkout", "restart the checkout statefulset in shop", "restart sts/checkout", "restart cronjob checkout"])
@pytest.mark.asyncio
async def test_a_workload_of_another_kind_than_stated_is_not_changed(cluster, prompt):
    found, proposed = await _propose(prompt, ScriptedLLM(), ScriptedLLM(_NO_OPERATIONS, _change(action="rollout_restart")))
    # A read still finds it.
    assert found["resolution"]["name"] == "checkout"
    assert "shop/checkout is a Deployment" in proposed["refusal"]["reason"] and proposed["refusal"]["candidates"] == ["shop/checkout"]


@pytest.mark.parametrize("prompt", [
    "restart checkout", "restart deployment checkout", "restart deployment.apps/checkout", "restart the checkout app", "restart the checkout service in shop",
    "restart the checkout workload", "restart checkout; statefulset storage is fine", "restart deploy/checkout", "the checkout and api deployments need a restart",
])
@pytest.mark.asyncio
async def test_the_right_kind_or_none_changes_the_workload(cluster, prompt):
    found, proposed = await _propose(prompt, ScriptedLLM(), ScriptedLLM(_change(action="rollout_restart")))
    assert "other_kind" not in found and proposed["pending_action"]["target"]["name"] == "checkout"


@pytest.mark.asyncio
async def test_deploy_before_a_name_is_a_verb_not_a_kind(cluster):
    cluster.objects["StatefulSet"] = [fx.statefulset("db")]
    for prompt in ("deploy db with image postgres:17", "the db deploy failed, restart db", "rollout restart sts/db"):
        assert "other_kind" not in await find_workload.run(_ctx("find_workload", prompt, llm=ScriptedLLM()))
    assert "other_kind" in await find_workload.run(_ctx("find_workload", "rollout restart deploy/db", llm=ScriptedLLM()))


@pytest.mark.parametrize("prompt,kind", [("restart statefulset api", "StatefulSet"), ("restart the api deployment", None), ("restart api/statefulset api", "StatefulSet")])
@pytest.mark.asyncio
async def test_the_stated_kind_picks_among_workloads_of_one_name(cluster, prompt, kind):
    cluster.objects["Deployment"] += [fx.deployment("api")]
    cluster.objects["StatefulSet"] = [fx.statefulset("api")]
    found = await find_workload.run(_ctx("find_workload", prompt, llm=ScriptedLLM()))
    assert found["resolution"]["name"] == "api" and found["resolution"].get("kind") == kind


async def _restarted(prompt, default="shop"):
    options = {"namespace": default} if default else {}
    found = await find_workload.run(_ctx("find_workload", prompt, llm=ScriptedLLM(_picks(None)), options=options))
    proposed = await propose_change.run(_ctx("propose_change", prompt, results={"find_workload": found}, llm=ScriptedLLM(_change(action="rollout_restart"), _NO_OPERATIONS), options=options))
    target = (proposed.get("pending_action") or {}).get("target") or {}
    return found, f"{target['namespace']}/{target['name']}" if target else None, (proposed.get("refusal") or {}).get("reason", "")


@pytest.mark.parametrize("prompt,target", [
    # Attached to the name, in its own sentence or clause as well.
    ("Restart checkout (in staging)", "staging/checkout"), ("Restart checkout. It runs in staging.", "staging/checkout"), ("Restart checkout. It is in namespace staging.", "staging/checkout"),
    ("Namespace: staging. Restart checkout", "staging/checkout"), ("restart checkout --namespace=staging", "staging/checkout"), ("restart checkout without downtime in staging", "staging/checkout"),
    ("checkout isn't responding in staging. Restart it.", "staging/checkout"), ("restart checkout in namespace staging, not in shop", "staging/checkout"),
    ("restart checkout in staging, shop is fine", "staging/checkout"), ("重启 staging 命名空间的 checkout", "staging/checkout"),
    # Left alone, compared with, or where another thing is: with the word namespace as without it.
    ("restart checkout but keep the one in the staging namespace", "shop/checkout"), ("restart checkout but keep the one in namespace staging", "shop/checkout"),
    ("restart checkout, not the one in namespace staging", "shop/checkout"), ("restart checkout. In the staging namespace it works fine.", "shop/checkout"),
    ("restart web; the api in namespace staging times out calling it", "shop/web"), ("restart web, it can't reach the api in the staging namespace", "shop/web"),
    # Only one namespace has it: where the alert came from does not matter.
    ("restart payments, the alert came from namespace monitoring", "prod/payments"), ("restart worker, it uses the queue in the default namespace", "shop/worker"),
    # The namespace that is not clearly the workload's is the one it is found in anyway.
    ("restart checkout for the team in shop", "shop/checkout"),
])
@pytest.mark.asyncio
async def test_a_restart_is_proposed_where_the_request_says(two_checkouts, prompt, target):
    two_checkouts.objects["Namespace"] = [{"metadata": {"name": n}} for n in ("shop", "staging", "prod", "monitoring", "default")]
    _, got, reason = await _restarted(prompt)
    assert got == target, reason


@pytest.mark.parametrize("prompt", [
    "restart checkout for the team in staging", "restart checkout staging", "Restart checkout, staging", "restart checkout, but only in staging", "restart checkout, which was moved from shop to staging",
    "We have an incident in staging: restart checkout",
])
@pytest.mark.asyncio
async def test_a_namespace_that_may_or_may_not_be_meant_stops_a_change_only(two_checkouts, prompt):
    found, got, reason = await _restarted(prompt)
    assert found["resolution"]["namespace"] == "shop"  # a read goes on
    assert got is None and "staging" in reason and "in namespace <name>" in reason


@pytest.mark.parametrize("prompt", ["restart checkout in staging, then in shop", "restart checkout in namespace staging, then in namespace shop", "restart checkout in shop and then in staging"])
@pytest.mark.asyncio
async def test_a_change_asked_for_in_two_places_is_not_made_in_one(two_checkouts, prompt):
    assert (await _restarted(prompt))[1] is None


@pytest.mark.parametrize("prompt,target", [
    # A place that heads the request.
    ("staging: restart checkout", "staging/checkout"), ("staging - restart checkout", "staging/checkout"), ("staging：重启 checkout", "staging/checkout"),
    # Beside Chinese text, with or without spaces.
    ("重启 staging 里的 checkout", "staging/checkout"), ("重启 checkout，在 staging 环境", "staging/checkout"), ("重启staging的checkout", "staging/checkout"),
    ("在 staging 集群重启 checkout", "staging/checkout"), ("重启 staging 命名空间下的 deployment checkout", "staging/checkout"), ("checkout 在 staging 挂了，重启它", "staging/checkout"),
    # Set aside, or where another thing is.
    ("重启 checkout，不要动 staging 的", "shop/checkout"), ("重启 checkout，别动 staging 里的 checkout", "shop/checkout"), ("重启 checkout，除了 staging", "shop/checkout"),
    ("重启 checkout，保留 staging 的", "shop/checkout"), ("重启checkout，staging的不要动", "shop/checkout"), ("重启 web，它连不上 staging 的 api", "shop/web"),
    ("重启checkout", "shop/checkout"),
    # Two places, or not clear.
    ("重启 staging 和 shop 的 checkout", None), ("staging 环境报警了，重启 checkout", None), ("重启 checkout，它连不上 staging 环境", None), ("不要停机地重启 staging 的 checkout", None),
    ("重启 checkout staging", None),
])
@pytest.mark.asyncio
async def test_a_place_that_heads_the_request_or_stands_in_chinese_text(two_checkouts, prompt, target):
    _, got, reason = await _restarted(prompt)
    assert got == target, reason


@pytest.mark.parametrize("prompt", ["We have an incident in staging: restart checkout", "In staging, we need more capacity. Restart checkout.", "staging 环境报警了，重启 checkout"])
@pytest.mark.parametrize("picked,target", [
    (_picks("checkout", "staging"), "staging/checkout"), (_picks("checkout", "shop"), None), (_picks("checkout", "staging", confident=False), None), (_picks(None), None),
    (_picks("api", "staging"), None), ("no answer", None),
])
@pytest.mark.asyncio
async def test_the_one_namespace_mentioned_is_used_when_the_model_reads_it_too(two_checkouts, prompt, picked, target):
    options, llm = {"namespace": "shop"}, ScriptedLLM(picked)
    found = await find_workload.run(_ctx("find_workload", prompt, llm=llm, options=options))
    assert len(llm.prompts) == 1 and "staging/checkout" in llm.prompts[0]
    assert found["resolution"]["namespace"] == ("staging" if target else "shop")
    proposed = await propose_change.run(_ctx("propose_change", prompt, results={"find_workload": found}, llm=ScriptedLLM(_change(action="rollout_restart"), _NO_OPERATIONS), options=options))
    if target:
        assert proposed["pending_action"]["target"]["namespace"] == "staging"
    else:
        assert "pending_action" not in proposed and "in namespace <name>" in proposed["refusal"]["reason"]


@pytest.mark.asyncio
async def test_the_model_does_not_choose_between_two_namespaces_mentioned(two_checkouts):
    two_checkouts.objects["Deployment"] += [fx.deployment("checkout", namespace="prod")]
    llm = ScriptedLLM(_picks("checkout", "staging"))
    found = await find_workload.run(_ctx("find_workload", "Incidents in staging today and for the team in prod. Restart checkout", llm=llm, options={"namespace": "shop"}))
    assert llm.prompts == [] and found["resolution"]["namespace"] == "shop" and found["unclear_namespace"]
