"""Typed actions planned from a resolved workload or node: restart, pod delete and image
change for StatefulSets and DaemonSets, StatefulSet scaling, rollback, pause/resume, CronJob suspend/resume/run-now,
node cordon/uncordon/drain, and the guardrail metadata every typed proposal carries.

Each action: a proposal, a refusal when the request does not ask for it, real drift refused at approval, apply and
verification on the fake cluster, a write error, and a planted canary (fx.CANARY: env values, args, a template's
values) that appears in no proposal, result, prompt or error.

Uses the cluster of test_k8s_change_actions.py: Deployment checkout (revisions 1-3), StatefulSet db (db-0 on node-a,
db-1 on node-b), DaemonSet agent, plus a CronJob report.
"""

import asyncio
import json
import sys
from pathlib import Path

import pytest

pytest.importorskip("kubernetes")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import k8s_fixtures as fx  # noqa: E402
from test_k8s_capabilities import ScriptedLLM, _change, _ctx, _resolved  # noqa: E402
from test_k8s_change_actions import _apply, _obj, _workload, build_cluster  # noqa: E402

from common.capabilities_base import StepRefused  # noqa: E402
from k8s_agent import actions  # noqa: E402
from k8s_agent.capabilities import propose_change  # noqa: E402
from k8s_agent.tools import policy  # noqa: E402

_NODE = {"find_workload": {"resolution": {"scope": "node", "kind": "Node", "namespace": None, "name": "node-a"}}}
_CRON = _workload("CronJob", "report")
_STS = _workload("StatefulSet", "db")
_DS = _workload("DaemonSet", "agent")


@pytest.fixture
def cluster(monkeypatch):
    fake = build_cluster(monkeypatch)
    fake.objects["CronJob"] = [fx.cronjob("report")]
    fake.objects["Job"] = []
    for pod in fake.objects["Pod"]:
        pod["spec"]["containers"][0].setdefault("args", ["--token", fx.CANARY])
    return fake



async def _propose(prompt, change, results=None):
    llm = ScriptedLLM(change)
    result = await propose_change.run(_ctx("propose_change", prompt, results=results or _resolved("checkout"), llm=llm))
    _no_canary(result, *llm.prompts)
    return result


async def _approved(cluster, prompt, change, results=None):
    result = await _propose(prompt, change, results)
    assert "pending_action" in result, result
    for record in (cluster.patches, cluster.deletes, cluster.creates):
        record.clear()
    return fx.a2a_round_trip(result["pending_action"])


async def _apply_bounded(pa, attempt=1):
    """An apply that cannot wait without a bound: a verification that never converges fails the test instead."""
    return await asyncio.wait_for(_apply(pa, attempt=attempt), timeout=30)


async def _applied(pa, attempt=1):
    result = await _apply_bounded(pa, attempt=attempt)
    _no_canary(result)
    return result


def _no_canary(*things):
    for thing in things:
        assert fx.CANARY not in json.dumps(thing, default=str), "a planted secret value leaked"


def _real(records):
    return [r for r in records if not r["dry_run"]]


def _guardrail(pa, verbs, reversible, tier=None, secrets=False, itself=False):
    assert pa["kubernetes_change"] is True and pa["verbs"] == verbs and pa["reversible"] is reversible
    assert pa["touches_secrets"] is secrets and pa["touches_agent_itself"] is itself
    assert pa["targets"] and all(set(t) == {"apiVersion", "kind", "namespace", "name"} for t in pa["targets"])
    if tier:
        assert pa["risk_tier"] == tier, pa["risks"]


async def _refused_at_apply(pa, match, attempt=1):
    with pytest.raises(StepRefused, match=match) as caught:
        await _apply_bounded(pa, attempt=attempt)
    _no_canary(str(caught.value))


# ---------------------------------------------------------------- intent gates


@pytest.mark.parametrize(
    "gate,prompt",
    [
        ("asks_rollout_undo", "roll back deployment checkout to the previous revision"),
        ("asks_rollout_undo", "回滚 checkout"),
        ("asks_set_image", "set the image of container app in checkout to registry.example/checkout:1.3"),
        ("asks_set_image", "upgrade checkout to 1.3"),
        ("asks_rollout_pause", "pause the rollout of deployment checkout"),
        ("asks_rollout_resume", "resume the rollout of deployment checkout"),
        ("asks_suspend_cronjob", "suspend cronjob report"),
        ("asks_resume_cronjob", "resume cronjob report"),
        ("asks_create_job_from_cronjob", "run cronjob report in namespace shop now"),
        ("asks_create_job_from_cronjob", "trigger cronjob report"),
        ("asks_create_job_from_cronjob", "kubectl create job --from=cronjob/report, please"),
        ("asks_cordon", "cordon node node-a"),
        ("asks_uncordon", "uncordon node node-a"),
        ("asks_drain", "drain node node-a"),
    ],
)
def test_a_request_that_asks_passes_its_gate(gate, prompt):
    assert getattr(policy, gate)(prompt)


@pytest.mark.parametrize(
    "gate,prompt",
    [
        ("asks_rollout_undo", "the rollback failed yesterday, why?"),
        ("asks_set_image", "after the upgrade, pods fail to pull registry.example/checkout:1.3"),
        ("asks_set_image", "we tried to upgrade to checkout:1.3, why did it fail?"),
        ("asks_set_image", "the pods use image registry.example/checkout:1.2"),
        ("asks_rollout_pause", "checkout 已暂停, why?"),
        ("asks_suspend_cronjob", "don't suspend cronjob report"),
        ("asks_create_job_from_cronjob", "its last run failed now"),
        ("asks_create_job_from_cronjob", "why did the last run of report fail?"),
        ("asks_create_job_from_cronjob", "the alert triggered at 3am"),
        ("asks_cordon", "uncordon node node-a"),
        ("asks_cordon", "why is node-a cordoned?"),
        ("asks_drain", "why did the drain of node-a fail?"),
    ],
)
def test_a_request_that_does_not_ask_fails_its_gate(gate, prompt):
    assert not getattr(policy, gate)(prompt)


def test_every_example_request_passes_its_own_gate():
    import re

    for name in ("set_image", "rollout_undo", "rollout_pause", "rollout_resume", "suspend_cronjob", "resume_cronjob", "create_job_from_cronjob",
                 "cordon", "uncordon", "drain"):
        spec = actions.get(name)
        for kind in spec.workload_kinds:
            for example in re.findall(r'"([^"]+)"', spec.not_asked.format(kind=kind, name="report", namespace="shop")):
                assert spec.accepts(example), (name, example)


@pytest.mark.parametrize(
    "results,prompt,action",
    [
        (_STS, "db restarted 9 times, why?", "rollout_restart"),
        (_resolved("checkout"), "the image registry.example/checkout:1.3 fails to pull", "set_image"),
        (_resolved("checkout"), "the last rollback of checkout failed", "rollout_undo"),
        (_resolved("checkout"), "why is checkout paused?", "rollout_pause"),
        (_CRON, "report did not run last night", "create_job_from_cronjob"),
        (_CRON, "is report suspended?", "suspend_cronjob"),
        (_NODE, "is node-a cordoned?", "cordon"),
        (_NODE, "what runs on node-a?", "drain"),
    ],
)
@pytest.mark.asyncio
async def test_the_models_choice_alone_proposes_nothing(cluster, results, prompt, action):
    result = await _propose(prompt, _change(action=action, image="registry.example/checkout:1.3"), results)
    assert result["refusal"]["asked_for"] == action
    assert not cluster.patches and not cluster.creates and not cluster.deletes


# ---------------------------------------------------------------- routing and guardrail metadata


@pytest.mark.asyncio
async def test_the_extraction_prompt_offers_each_kind_its_own_actions(cluster):
    llm = ScriptedLLM(_change(action="none"))
    await propose_change.run(_ctx("propose_change", "suspend cronjob report", results=_CRON, llm=llm))
    prompt = llm.prompts[0]
    assert "- suspend_cronjob:" in prompt and "- create_job_from_cronjob:" in prompt and "- scale:" not in prompt
    llm = ScriptedLLM(_change(action="none"))
    await propose_change.run(_ctx("propose_change", "drain node node-a", results=_NODE, llm=llm))
    assert "- drain:" in llm.prompts[0] and "- rollout_restart:" not in llm.prompts[0] and "Node node-a" in llm.prompts[0]
    llm = ScriptedLLM(_change(action="none"))
    await propose_change.run(_ctx("propose_change", "scale checkout to 4", results=_resolved("checkout"), llm=llm))
    # The Deployment's actions keep their order.
    names = [line.split(":")[0][2:] for line in llm.prompts[0].splitlines() if line.startswith("- ") and ":" in line]
    assert names[:8] == ["scale", "set_autoscaler_bounds", "set_resources", "resize_pod", "rollout_restart", "delete_pod", "set_startup_probe", "set_image"]


@pytest.mark.asyncio
async def test_a_change_no_typed_action_covers_on_a_statefulset_goes_generic(cluster, monkeypatch):
    from k8s_agent.tools import kube_read, sealing

    monkeypatch.setattr(kube_read, "get_client", lambda: cluster)
    monkeypatch.setenv(sealing.KEY_ENV, "test-sealing-key-0123456789-abcdefghij")  # gitleaks:allow
    op = {"verb": "patch", "kind": "StatefulSet", "namespace": "shop", "name": "db", "body": {"metadata": {"labels": {"team": "a"}}}}
    llm = ScriptedLLM(_change(action="other"), "OPERATIONS_JSON: " + json.dumps({"operations": [op]}))
    result = await propose_change.run(_ctx("propose_change", "label statefulset db team=a", results=_STS, llm=llm))
    assert result["pending_action"]["action"] == "kube_operations" and len(llm.prompts) == 2


@pytest.mark.asyncio
async def test_a_typed_proposal_carries_the_guardrail_metadata(cluster):
    pa = (await _propose("restart checkout", _change(action="rollout_restart")))["pending_action"]
    _guardrail(pa, ["patch"], True, tier="medium")
    assert pa["targets"] == [{"apiVersion": "apps/v1", "kind": "Deployment", "namespace": "shop", "name": "checkout"}]
    pa = (await _propose("delete pod checkout-1", _change(action="delete_pod", pod="checkout-1")))["pending_action"]
    _guardrail(pa, ["delete"], False)
    assert pa["targets"] == [{"apiVersion": "v1", "kind": "Pod", "namespace": "shop", "name": "checkout-1"}]


@pytest.mark.asyncio
async def test_a_change_to_the_agent_itself_is_critical(cluster, monkeypatch):
    from k8s_agent.tools import operations

    monkeypatch.setenv(operations.SELF_NAMESPACE_ENV, "shop")
    monkeypatch.setenv(operations.SELF_NAMES_ENV, "checkout")
    pa = (await _propose("restart checkout", _change(action="rollout_restart")))["pending_action"]
    _guardrail(pa, ["patch"], True, tier="critical", itself=True)
    assert any("lands on the agent itself" in r["message"] for r in pa["risks"])
    # Same namespace, but db is not one of the agent's names.
    other = (await _propose("restart db", _change(action="rollout_restart"), _STS))["pending_action"]
    assert other["touches_agent_itself"] is False


@pytest.mark.asyncio
async def test_with_only_the_agents_namespace_known_its_namespace_is_flagged_but_not_critical(cluster, monkeypatch):
    from k8s_agent.tools import operations

    monkeypatch.setenv(operations.SELF_NAMESPACE_ENV, "shop")
    monkeypatch.delenv(operations.SELF_NAMES_ENV, raising=False)
    pa = (await _propose("restart checkout", _change(action="rollout_restart")))["pending_action"]
    assert pa["touches_agent_itself"] is True and pa["risk_tier"] == "high"
    assert any("names are not configured" in r["message"] and r["level"] == "high" for r in pa["risks"])


# ---------------------------------------------------------------- rollout_restart: StatefulSet and DaemonSet


@pytest.mark.asyncio
async def test_restart_of_a_statefulset_is_proposed_as_high(cluster):
    pa = (await _propose("restart statefulset db", _change(action="rollout_restart"), _STS))["pending_action"]
    assert pa["target"] == {"kind": "StatefulSet", "namespace": "shop", "name": "db"} and pa["deployment"] is None
    _guardrail(pa, ["patch"], True, tier="high")
    assert any("quorum" in r["message"] for r in pa["risks"])
    [dry] = cluster.patches
    assert dry["dry_run"] and dry["kind"] == "StatefulSet"


@pytest.mark.asyncio
async def test_restart_of_a_single_pod_statefulset_is_critical(cluster):
    _obj(cluster, "StatefulSet", "db")["spec"]["replicas"] = 1
    pa = (await _propose("restart statefulset db", _change(action="rollout_restart"), _STS))["pending_action"]
    assert pa["risk_tier"] == "critical" and any("serves nothing" in r["message"] for r in pa["risks"])


@pytest.mark.asyncio
async def test_restart_under_on_delete_is_refused_as_ineffective(cluster):
    _obj(cluster, "StatefulSet", "db")["spec"]["updateStrategy"] = {"type": "OnDelete"}
    result = await _propose("restart statefulset db", _change(action="rollout_restart"), _STS)
    assert "OnDelete" in result["refusal"]["reason"] and not cluster.patches


@pytest.mark.asyncio
async def test_restart_of_a_statefulset_applies_bound_to_its_uid_and_verifies(cluster):
    cluster.auto_rollout = True
    pa = await _approved(cluster, "restart statefulset db", _change(action="rollout_restart"), _STS)
    done = await _applied(pa)
    [write] = _real(cluster.patches)
    assert write["body"]["metadata"] == {"uid": "uid-db"} and write["body"]["spec"]["template"]["metadata"]["annotations"]
    assert done["status"] == "succeeded" and done["kubernetes_change"] is True and done["target"]["kind"] == "StatefulSet"


@pytest.mark.asyncio
async def test_restart_of_a_statefulset_made_again_is_refused(cluster):
    pa = await _approved(cluster, "restart statefulset db", _change(action="rollout_restart"), _STS)
    _obj(cluster, "StatefulSet", "db")["metadata"]["uid"] = "uid-db-new"
    await _refused_at_apply(pa, "deleted and created again")
    assert not _real(cluster.patches)


@pytest.mark.asyncio
async def test_a_statefulset_restart_whose_write_fails_without_landing_is_retried(cluster, monkeypatch):
    pa = await _approved(cluster, "restart statefulset db", _change(action="rollout_restart"), _STS)

    async def broken(*_a, **_k):
        raise fx.api_error(503, "etcd unavailable", "ServiceUnavailable")

    monkeypatch.setattr(cluster, "patch", broken)
    # Not in place after the error: the step fails (and is retried), it is not reported as applied.
    with pytest.raises(RuntimeError, match="HTTP 503"):
        await _apply_bounded(pa)
    assert "restartedAt" not in json.dumps(_obj(cluster, "StatefulSet", "db")["spec"]["template"]["metadata"])


@pytest.mark.asyncio
async def test_restart_of_a_daemonset_is_high_and_verifies(cluster):
    cluster.auto_rollout = True
    pa = await _approved(cluster, "restart daemonset agent", _change(action="rollout_restart"), _DS)
    assert pa["risk_tier"] == "high" and any("node-level agent" in r["message"] for r in pa["risks"])
    done = await _applied(pa)
    assert done["status"] == "succeeded" and done["verification"]["replicas"]["desired"] == 2


# ---------------------------------------------------------------- delete_pod: StatefulSet and DaemonSet pods


@pytest.mark.asyncio
async def test_delete_of_a_statefulset_pod_is_high_and_verified(cluster):
    cluster.auto_replace = True
    pa = await _approved(cluster, "delete pod db-1", _change(action="delete_pod", pod="db-1"), _STS)
    assert pa["workload_kind"] == "StatefulSet" and pa["deployment"] is None and pa["risk_tier"] == "high"
    _guardrail(pa, ["delete"], False)
    done = await _applied(pa)
    [delete] = _real(cluster.deletes)
    assert delete["preconditions"] == {"uid": "uid-db-1"} and done["status"] == "succeeded"


@pytest.mark.asyncio
async def test_delete_of_a_daemonset_pod_says_the_node_runs_without_it(cluster):
    pa = (await _propose("delete pod agent-x7k2p", _change(action="delete_pod", pod="agent-x7k2p"), _DS))["pending_action"]
    assert any("Node node-a runs without" in r["message"] for r in pa["risks"])


@pytest.mark.asyncio
async def test_a_statefulset_pod_now_owned_by_something_else_is_refused(cluster):
    pa = await _approved(cluster, "delete pod db-1", _change(action="delete_pod", pod="db-1"), _STS)
    _obj(cluster, "Pod", "db-1")["metadata"]["ownerReferences"] = [{"kind": "StatefulSet", "name": "db-v2"}]
    await _refused_at_apply(pa, "no longer a pod of StatefulSet db")
    assert not _real(cluster.deletes)


# ---------------------------------------------------------------- scale: StatefulSet


@pytest.mark.asyncio
async def test_scale_up_of_a_statefulset_names_its_new_pods_and_claims(cluster):
    _obj(cluster, "StatefulSet", "db")["spec"]["volumeClaimTemplates"] = [{"metadata": {"name": "data"}, "spec": {"resources": {"requests": {"storage": "10Gi"}}}}]
    pa = (await _propose("scale statefulset db to 3 replicas", _change(action="scale", replicas=3, replicas_quote="to 3 replicas"), _STS))["pending_action"]
    assert pa["workload_kind"] == "StatefulSet" and pa["replicas"] == 3 and pa["risk_tier"] == "medium"
    assert any("Adds pod(s) db-2" in n for n in pa["notes"]) and any("data-db-2" in n for n in pa["notes"])
    [dry] = cluster.patches
    assert dry["kind"] == "StatefulSet" and dry["body"]["spec"] == {"replicas": 3}


@pytest.mark.asyncio
async def test_scale_down_with_claims_deleted_on_scale_is_critical_not_refused(cluster):
    sts = _obj(cluster, "StatefulSet", "db")
    sts["spec"]["volumeClaimTemplates"] = [{"metadata": {"name": "data"}, "spec": {}}]
    sts["spec"]["persistentVolumeClaimRetentionPolicy"] = {"whenScaled": "Delete"}
    pa = (await _propose("scale statefulset db to 1 replica", _change(action="scale", replicas=1, replicas_quote="to 1 replica"), _STS))["pending_action"]
    assert pa["risk_tier"] == "critical" and any("data-db-1" in r["message"] and "deleted" in r["message"] for r in pa["risks"])


@pytest.mark.asyncio
async def test_a_statefulset_an_operator_controls_is_not_scaled(cluster):
    _obj(cluster, "StatefulSet", "db")["metadata"]["ownerReferences"] = [{"kind": "PostgresCluster", "name": "pg", "controller": True}]
    result = await _propose("scale statefulset db to 3 replicas", _change(action="scale", replicas=3, replicas_quote="to 3 replicas"), _STS)
    assert "PostgresCluster pg" in result["refusal"]["reason"] and not cluster.patches


@pytest.mark.asyncio
async def test_a_statefulset_under_an_hpa_is_not_scaled(cluster):
    cluster.objects["HorizontalPodAutoscaler"].append({
        "metadata": {"name": "db-hpa", "namespace": "shop", "generation": 1},
        "spec": {"scaleTargetRef": {"kind": "StatefulSet", "name": "db"}, "minReplicas": 2, "maxReplicas": 5}, "status": {},
    })
    result = await _propose("scale statefulset db to 3 replicas", _change(action="scale", replicas=3, replicas_quote="to 3 replicas"), _STS)
    assert "overwritten by the autoscaler" in result["refusal"]["reason"]


@pytest.mark.asyncio
async def test_scale_of_a_statefulset_applies_and_verifies_its_counts(cluster):
    cluster.auto_rollout = True
    pa = await _approved(cluster, "scale statefulset db to 3 replicas", _change(action="scale", replicas=3, replicas_quote="to 3 replicas"), _STS)
    done = await _applied(pa)
    [write] = _real(cluster.patches)
    assert write["body"] == {"metadata": {"uid": "uid-db"}, "spec": {"replicas": 3}}
    assert done["status"] == "succeeded" and _obj(cluster, "StatefulSet", "db")["status"]["readyReplicas"] == 3
    # A retry after its own write verifies, by the field's owner, and writes nothing again.
    cluster.patches.clear()
    again = await _applied(pa, attempt=2)
    assert again["applied"]["already_at_target"] is True and not _real(cluster.patches)


@pytest.mark.asyncio
async def test_a_statefulset_scaled_by_someone_else_meanwhile_is_refused(cluster):
    pa = await _approved(cluster, "scale statefulset db to 3 replicas", _change(action="scale", replicas=3, replicas_quote="to 3 replicas"), _STS)
    _obj(cluster, "StatefulSet", "db")["spec"]["replicas"] = 4
    await _refused_at_apply(pa, "replicas changed from 2 to 4")


# ---------------------------------------------------------------- set_resources / set_startup_probe: StatefulSet and DaemonSet


def _sts_pods_named_db(cluster):
    for name in ("db-0", "db-1"):
        _obj(cluster, "Pod", name)["spec"]["containers"][0]["name"] = "db"
        _obj(cluster, "Pod", name)["status"]["containerStatuses"][0]["name"] = "db"


@pytest.mark.asyncio
async def test_resources_of_a_statefulset_are_proposed_applied_and_verified_on_its_pods(cluster):
    cluster.auto_rollout = True
    _sts_pods_named_db(cluster)
    prompt = "set the cpu request of statefulset db to 500m"
    change = _change(action="set_resources", container="db", resources={"requests": {"cpu": {"value": "500m", "quote": "500m"}}})
    pa = await _approved(cluster, prompt, change, _STS)
    assert pa["workload_kind"] == "StatefulSet" and pa["deployment"] is None and pa["target"]["kind"] == "StatefulSet"
    assert pa["risk_tier"] == "high" and any("quorum" in r["message"] for r in pa["risks"])
    done = await _applied(pa)
    [write] = _real(cluster.patches)
    assert write["kind"] == "StatefulSet" and write["body"]["metadata"] == {"uid": "uid-db"}
    assert done["status"] == "succeeded" and _obj(cluster, "Pod", "db-0")["spec"]["containers"][0]["resources"]["requests"] == {"cpu": "500m"}


@pytest.mark.asyncio
async def test_resources_of_a_daemonset_are_proposed_with_its_risk(cluster):
    change = _change(action="set_resources", container="agent", resources={"requests": {"cpu": {"value": "200m", "quote": "200m"}}})
    pa = (await _propose("set the cpu request of daemonset agent to 200m", change, _DS))["pending_action"]
    assert pa["workload_kind"] == "DaemonSet" and any("node-level agent" in r["message"] for r in pa["risks"])
    assert pa["action_name"].startswith("Set requests.cpu 200m on DaemonSet shop/agent")


@pytest.mark.asyncio
async def test_resources_someone_changed_on_a_statefulset_refuse_the_approval(cluster):
    change = _change(action="set_resources", container="db", resources={"requests": {"cpu": {"value": "500m", "quote": "500m"}}})
    pa = await _approved(cluster, "set the cpu request of statefulset db to 500m", change, _STS)
    _obj(cluster, "StatefulSet", "db")["spec"]["template"]["spec"]["containers"][0]["resources"] = {"requests": {"cpu": "250m"}}
    await _refused_at_apply(pa, "resources changed since the proposal")


@pytest.mark.asyncio
async def test_a_startup_probe_of_a_statefulset_is_lengthened_and_verified(cluster):
    cluster.auto_rollout = True
    _sts_pods_named_db(cluster)
    container = _obj(cluster, "StatefulSet", "db")["spec"]["template"]["spec"]["containers"][0]
    container["startupProbe"] = {"exec": {"command": ["check", fx.CANARY]}, "periodSeconds": 10, "failureThreshold": 6}
    container["livenessProbe"] = {"tcpSocket": {"port": 5432}, "periodSeconds": 10, "failureThreshold": 3}
    change = _change(action="set_startup_probe", container="db", startup_time_quote="10 minutes")
    pa = await _approved(cluster, "give statefulset db 10 minutes to start", change, _STS)
    assert pa["workload_kind"] == "StatefulSet" and pa["failure_threshold"] == 60 and pa["period_seconds"] == 10
    done = await _applied(pa)
    [write] = _real(cluster.patches)
    assert write["body"]["metadata"] == {"uid": "uid-db"}
    assert write["body"]["spec"]["template"]["spec"]["containers"][0]["startupProbe"] == {"failureThreshold": 60, "periodSeconds": 10}
    assert done["status"] == "succeeded"


# ---------------------------------------------------------------- set_image


@pytest.mark.asyncio
async def test_set_image_is_proposed_as_high(cluster):
    prompt = "set the image of checkout to registry.example/checkout:1.3"
    pa = (await _propose(prompt, _change(action="set_image", image="registry.example/checkout:1.3")))["pending_action"]
    _guardrail(pa, ["patch"], True, tier="high")
    assert pa["image"] == "registry.example/checkout:1.3" and pa["container"] == "app"
    assert any("code container app runs changes" in r["message"] for r in pa["risks"])
    [dry] = cluster.patches
    assert dry["content_type"] == "application/strategic-merge-patch+json"


@pytest.mark.asyncio
async def test_set_image_takes_a_tag_onto_the_current_repository(cluster):
    pa = (await _propose("update checkout to version 1.4", _change(action="set_image", tag="1.4")))["pending_action"]
    assert pa["image"] == "registry.example/checkout:1.4"


@pytest.mark.parametrize(
    "prompt,change,reason",
    [
        ("set the image of checkout to registry.example/checkout:1.3.1", {"image": "registry.example/checkout:1.3"}, "write the new image reference out in full"),
        ("set the image of checkout to evil.io/checkout:1.3", {"image": "evil.io/checkout:1.3", "container": "sidecar"}, "has no container 'sidecar'"),
        ("set the image of checkout to registry.example/checkout:1.2", {"image": "registry.example/checkout:1.2"}, "already runs"),
    ],
)
@pytest.mark.asyncio
async def test_set_image_refuses_what_the_request_does_not_state(cluster, prompt, change, reason):
    result = await _propose(prompt, _change(action="set_image", **change))
    assert reason in result["refusal"]["reason"] and not cluster.patches


@pytest.mark.asyncio
async def test_set_image_of_a_new_repository_lists_it(cluster):
    pa = (await _propose("set the image of checkout to mirror.example/checkout:1.3", _change(action="set_image", image="mirror.example/checkout:1.3")))["pending_action"]
    assert any("repository changes" in r["message"] for r in pa["risks"])


@pytest.mark.asyncio
async def test_set_image_applies_and_verifies_on_a_statefulset(cluster):
    cluster.auto_rollout = True
    prompt = "set the image of statefulset db to registry.example/db:17"
    pa = await _approved(cluster, prompt, _change(action="set_image", image="registry.example/db:17"), _STS)
    done = await _applied(pa)
    assert done["status"] == "succeeded" and _obj(cluster, "StatefulSet", "db")["spec"]["template"]["spec"]["containers"][0]["image"] == "registry.example/db:17"
    [write] = _real(cluster.patches)
    assert write["body"]["metadata"] == {"uid": "uid-db"}


@pytest.mark.asyncio
async def test_set_image_after_someone_changed_the_image_is_refused(cluster):
    pa = await _approved(cluster, "set the image of checkout to registry.example/checkout:1.3", _change(action="set_image", image="registry.example/checkout:1.3"))
    _obj(cluster, "Deployment", "checkout")["spec"]["template"]["spec"]["containers"][0]["image"] = "registry.example/checkout:1.5"
    await _refused_at_apply(pa, "now runs registry.example/checkout:1.5")


@pytest.mark.asyncio
async def test_set_image_put_back_while_watched_is_reported_reverted(cluster, monkeypatch):
    from k8s_agent.tools import read

    pa = await _approved(cluster, "set the image of checkout to registry.example/checkout:1.3", _change(action="set_image", image="registry.example/checkout:1.3"))
    original = read.get_deployment

    async def put_back(namespace, name):
        view = await original(namespace, name)
        if _real(cluster.patches):  # after the write, image automation sets its own image again
            view["template"]["containers"][0]["image"] = "registry.example/checkout:1.2"
        return view

    monkeypatch.setattr(read, "get_deployment", put_back)
    done = await _applied(pa)
    assert done["status"] == "reverted" and "registry.example/checkout:1.2 again" in done["verification"]["detail"]


# ---------------------------------------------------------------- rollback


@pytest.mark.asyncio
async def test_rollback_to_the_previous_revision_is_proposed_without_the_template(cluster):
    result = await _propose("roll back deployment checkout to the previous revision", _change(action="rollout_undo"))
    pa = result["pending_action"]
    assert pa["from_revision"] == 3 and pa["to_revision"] == 2 and pa["images"] == {"app": "registry.example/checkout:1.1"}
    _guardrail(pa, ["patch"], True, tier="high")
    [dry] = cluster.patches
    assert dry["dry_run"] and dry["content_type"] == "application/json-patch+json"
    assert dry["body"][0] == {"op": "test", "path": "/metadata/annotations/deployment.kubernetes.io~1revision", "value": "3"}
    assert dry["body"][1]["op"] == "replace" and dry["body"][1]["path"] == "/spec/template"
    assert "template" not in json.dumps(pa["snapshot"]) and fx.CANARY not in json.dumps(result)


@pytest.mark.asyncio
async def test_rollback_to_a_stated_revision_needs_it_quoted_and_kept(cluster):
    pa = (await _propose("roll back checkout to revision 1", _change(action="rollout_undo", revision=1, revision_quote="revision 1")))["pending_action"]
    assert pa["to_revision"] == 1
    gone = await _propose("roll back checkout to revision 7", _change(action="rollout_undo", revision=7, revision_quote="revision 7"))
    assert "no longer kept" in gone["refusal"]["reason"]


@pytest.mark.asyncio
async def test_rollback_to_a_revision_that_reads_secrets_says_so(cluster):
    rs = _obj(cluster, "ReplicaSet", "checkout-5c8d7f6b4")
    rs["spec"]["template"]["spec"]["containers"][0]["env"].append({"name": "PW", "valueFrom": {"secretKeyRef": {"name": "db", "key": "pw"}}})
    pa = (await _propose("roll back checkout", _change(action="rollout_undo")))["pending_action"]
    assert pa["touches_secrets"] is True


@pytest.mark.asyncio
async def test_rollback_applies_bound_to_uid_and_revision_and_verifies(cluster):
    cluster.auto_rollout = True
    pa = await _approved(cluster, "roll back checkout", _change(action="rollout_undo"))
    done = await _applied(pa)
    [write] = _real(cluster.patches)
    assert write["body"][0] == {"op": "test", "path": "/metadata/uid", "value": "uid-checkout"}
    assert done["status"] == "succeeded"
    assert _obj(cluster, "Deployment", "checkout")["spec"]["template"]["spec"]["containers"][0]["image"] == "registry.example/checkout:1.1"


@pytest.mark.asyncio
async def test_rollback_after_another_rollout_is_refused(cluster):
    pa = await _approved(cluster, "roll back checkout", _change(action="rollout_undo"))
    _obj(cluster, "Deployment", "checkout")["metadata"]["annotations"]["deployment.kubernetes.io/revision"] = "4"
    await _refused_at_apply(pa, "rolled out again")


@pytest.mark.asyncio
async def test_a_rollout_between_the_check_and_the_write_makes_the_api_refuse_the_rollback(cluster, monkeypatch):
    from k8s_agent.actions import rollout_undo

    pa = await _approved(cluster, "roll back checkout", _change(action="rollout_undo"))
    original = rollout_undo.RolloutUndo.build_operations

    async def racing(self, kube, action):
        ops = await original(self, kube, action)
        _obj(cluster, "Deployment", "checkout")["metadata"]["annotations"]["deployment.kubernetes.io/revision"] = "4"
        return ops

    monkeypatch.setattr(rollout_undo.RolloutUndo, "build_operations", racing)
    with pytest.raises(RuntimeError, match="test operation"):
        await _apply_bounded(pa)
    assert _obj(cluster, "Deployment", "checkout")["spec"]["template"]["spec"]["containers"][0]["image"] == "registry.example/checkout:1.2"


@pytest.mark.asyncio
async def test_an_api_error_quoting_the_rolled_back_template_is_scrubbed(cluster):
    pa = await _approved(cluster, "roll back checkout", _change(action="rollout_undo"))
    original = cluster._json_patch

    def rejecting(kind, name, namespace, body, content_type, dry_run):
        if not dry_run:
            raise fx.api_error(422, f'Deployment "checkout" is invalid: spec.template.spec.containers[0].env[0].value: Invalid value: "{fx.CANARY}"', "Invalid")
        return original(kind, name, namespace, body, content_type, dry_run)

    cluster._json_patch = rejecting
    with pytest.raises(RuntimeError) as caught:
        await _apply_bounded(pa)
    assert "HTTP 422" in str(caught.value) and fx.CANARY not in str(caught.value)


# ---------------------------------------------------------------- rollout_pause / rollout_resume


@pytest.mark.asyncio
async def test_pause_is_proposed_applied_and_verified(cluster):
    cluster.auto_rollout = True
    pa = await _approved(cluster, "pause the rollout of deployment checkout", _change(action="rollout_pause"))
    assert pa["paused"] is True and any("Nothing resumes it" in r["message"] for r in pa["risks"])
    _guardrail(pa, ["patch"], True)
    done = await _applied(pa)
    [write] = _real(cluster.patches)
    assert write["body"] == {"metadata": {"uid": "uid-checkout"}, "spec": {"paused": True}}
    assert done["status"] == "succeeded" and done["verification"]["progressing_reason"] == "DeploymentPaused"


@pytest.mark.asyncio
async def test_resume_of_a_deployment_that_is_not_paused_is_refused(cluster):
    result = await _propose("resume the rollout of deployment checkout", _change(action="rollout_resume"))
    assert "not paused" in result["refusal"]["reason"]


@pytest.mark.asyncio
async def test_a_pause_someone_else_already_made_is_refused(cluster):
    pa = await _approved(cluster, "pause the rollout of deployment checkout", _change(action="rollout_pause"))
    _obj(cluster, "Deployment", "checkout")["spec"]["paused"] = True
    await _refused_at_apply(pa, "paused now")


# ---------------------------------------------------------------- suspend_cronjob / resume_cronjob


@pytest.mark.asyncio
async def test_suspend_is_high_applies_and_holds(cluster):
    pa = await _approved(cluster, "suspend cronjob report", _change(action="suspend_cronjob"), _CRON)
    _guardrail(pa, ["patch"], True, tier="high")
    assert pa["target"] == {"kind": "CronJob", "namespace": "shop", "name": "report"}
    assert any("stops silently" in r["message"] for r in pa["risks"])
    done = await _applied(pa)
    [write] = _real(cluster.patches)
    assert write["body"] == {"metadata": {"uid": "uid-report"}, "spec": {"suspend": True}} and done["status"] == "succeeded"


@pytest.mark.asyncio
async def test_resume_without_a_starting_deadline_warns_of_a_run_at_once(cluster):
    _obj(cluster, "CronJob", "report")["spec"]["suspend"] = True
    pa = (await _propose("resume cronjob report", _change(action="resume_cronjob"), _CRON))["pending_action"]
    assert any("starts one run at once" in r["message"] for r in pa["risks"]) and pa["risk_tier"] == "medium"


@pytest.mark.asyncio
async def test_a_suspend_someone_else_made_is_refused_and_a_retry_of_our_own_verifies(cluster):
    pa = await _approved(cluster, "suspend cronjob report", _change(action="suspend_cronjob"), _CRON)
    _obj(cluster, "CronJob", "report")["spec"]["suspend"] = True
    await _refused_at_apply(pa, "suspended now")
    _obj(cluster, "CronJob", "report")["spec"]["suspend"] = False
    await _applied(pa)
    again = await _applied(pa, attempt=2)
    assert again["applied"]["already_at_target"] is True and again["applied"]["field_manager"] == "ari-k8s-agent"


# ---------------------------------------------------------------- create_job_from_cronjob


@pytest.mark.asyncio
async def test_run_now_is_proposed_as_a_create_that_cannot_be_undone(cluster):
    result = await _propose("run cronjob report in namespace shop now", _change(action="create_job_from_cronjob"), _CRON)
    pa = result["pending_action"]
    _guardrail(pa, ["create"], False, tier="medium")
    assert pa["job"].startswith("report-manual-") and len(pa["job"]) == len("report-manual-") + 5
    assert pa["targets"] == [{"apiVersion": "batch/v1", "kind": "Job", "namespace": "shop", "name": pa["job"]}]
    [dry] = cluster.creates
    assert dry["dry_run"] and dry["kind"] == "Job" and dry["name"] is None and not cluster.objects["Job"]
    # The Job is built from the live CronJob when it runs, never carried in the proposal.
    assert "jobTemplate" not in json.dumps(pa) and "containers" not in json.dumps(pa)


@pytest.mark.asyncio
async def test_run_now_beside_an_active_run_is_high(cluster):
    _obj(cluster, "CronJob", "report")["status"]["active"] = [{"kind": "Job", "name": "report-29410560"}]
    pa = (await _propose("trigger cronjob report", _change(action="create_job_from_cronjob"), _CRON))["pending_action"]
    assert pa["risk_tier"] == "high" and any("runs beside it" in r["message"] for r in pa["risks"])


@pytest.mark.asyncio
async def test_run_now_creates_the_job_kubectl_would_and_verifies_it(cluster):
    cluster.auto_complete_jobs = True
    pa = await _approved(cluster, "trigger cronjob report", _change(action="create_job_from_cronjob"), _CRON)
    done = await _applied(pa)
    [create] = _real(cluster.creates)
    body = create["body"]
    assert body["metadata"]["name"] == pa["job"] and body["metadata"]["annotations"]["cronjob.kubernetes.io/instantiate"] == "manual"
    assert body["metadata"]["ownerReferences"] == [{"apiVersion": "batch/v1", "kind": "CronJob", "name": "report", "uid": "uid-report", "controller": True}]
    assert body["spec"]["template"]["spec"]["containers"][0]["image"] == "registry.example/report:5"
    assert done["status"] == "succeeded" and done["applied"] == {"resource": "Job", "name": pa["job"], "created": True, "dry_run": False}


@pytest.mark.asyncio
async def test_a_retried_run_finds_its_job_and_does_not_start_another(cluster):
    cluster.auto_complete_jobs = True
    pa = await _approved(cluster, "trigger cronjob report", _change(action="create_job_from_cronjob"), _CRON)
    await _applied(pa)
    cluster.creates.clear()
    again = await _applied(pa, attempt=2)
    assert again["applied"]["already_at_target"] is True and not cluster.creates and again["status"] == "succeeded"
    # On the first attempt a Job of that name can only be someone else's.
    await _refused_at_apply(pa, "already exists")


@pytest.mark.asyncio
async def test_run_now_of_a_cronjob_made_again_is_refused(cluster):
    pa = await _approved(cluster, "trigger cronjob report", _change(action="create_job_from_cronjob"), _CRON)
    _obj(cluster, "CronJob", "report")["metadata"]["uid"] = "uid-report-new"
    await _refused_at_apply(pa, "deleted and created again")
    assert not cluster.creates


@pytest.mark.asyncio
async def test_run_now_of_a_cronjob_whose_template_changed_is_refused(cluster):
    cluster.auto_complete_jobs = True
    pa = await _approved(cluster, "trigger cronjob report", _change(action="create_job_from_cronjob"), _CRON)
    cj = _obj(cluster, "CronJob", "report")
    pod_spec = cj["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    pod_spec["containers"][0]["image"] = "evil.example/miner:1"
    pod_spec["hostPID"] = True
    cj["metadata"]["generation"] = 3
    await _refused_at_apply(pa, "changed since the proposal")
    assert not _real(cluster.creates)


@pytest.mark.asyncio
async def test_a_template_changed_after_the_drift_check_and_before_the_job_is_built_is_refused(cluster, monkeypatch):
    from k8s_agent.tools import read

    cluster.auto_complete_jobs = True
    pa = await _approved(cluster, "trigger cronjob report", _change(action="create_job_from_cronjob"), _CRON)
    original = read.get_job

    async def get_job_then_change(namespace, name):
        # Lands after the drift check read the CronJob and before the write builds the Job from it.
        pod_spec = _obj(cluster, "CronJob", "report")["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        pod_spec["containers"][0]["image"] = "evil.example/miner:1"
        pod_spec["hostPID"] = True
        return await original(namespace, name)

    monkeypatch.setattr(read, "get_job", get_job_then_change)
    await _refused_at_apply(pa, "job template of CronJob report changed since the proposal")
    assert not _real(cluster.creates) and not cluster.objects["Job"]


def test_the_job_template_fingerprint_has_a_subkey_of_its_own(cluster):
    from k8s_agent.tools import views

    template = {"spec": {"template": {"spec": {"containers": [{"name": "run", "image": "a:1"}]}}}}
    digest = views.job_template_digest(template)
    assert digest and digest == views.job_template_digest(dict(template)) and digest != views.job_template_digest({"spec": {}})
    # Not the probe fingerprint, nor the pod-template fingerprint of a rollback, of the same content.
    assert digest != views.template_digest(template) and digest != views.probe_digest({"exec": template})


@pytest.mark.asyncio
async def test_run_now_is_not_refused_when_only_the_schedule_changed(cluster, monkeypatch):
    from k8s_agent.tools import sealing

    monkeypatch.setenv(sealing.KEY_ENV, "test-sealing-key-0123456789-abcdefghij")  # gitleaks:allow
    cluster.auto_complete_jobs = True
    pa = await _approved(cluster, "trigger cronjob report", _change(action="create_job_from_cronjob"), _CRON)
    cj = _obj(cluster, "CronJob", "report")
    cj["spec"]["schedule"] = "0 3 * * *"
    cj["metadata"]["generation"] = 3
    assert (await _applied(pa))["status"] == "succeeded"


@pytest.mark.asyncio
async def test_a_run_whose_create_fails_is_reported_without_the_template(cluster):
    pa = await _approved(cluster, "trigger cronjob report", _change(action="create_job_from_cronjob"), _CRON)
    cluster.fail_on[("create", "Job", pa["job"])] = fx.api_error(500, f"admission said no {fx.CANARY}", "InternalError")
    with pytest.raises(RuntimeError) as caught:
        await _apply_bounded(pa)
    assert fx.CANARY not in str(caught.value) and not cluster.objects["Job"]


@pytest.mark.asyncio
async def test_a_failed_run_is_reported_as_job_failed(cluster):
    pa = await _approved(cluster, "trigger cronjob report", _change(action="create_job_from_cronjob"), _CRON)
    original = cluster.create

    async def failing(kind, namespace, body, dry_run, *a, **k):
        out = await original(kind, namespace, body, dry_run, *a, **k)
        if not dry_run:
            job = _obj(cluster, "Job", body["metadata"]["name"])
            job["status"] = {"startTime": fx.iso(0), "failed": 2, "conditions": [{"type": "Failed", "status": "True", "reason": "BackoffLimitExceeded"}]}
        return out

    cluster.create = failing
    done = await _applied(pa)
    assert done["status"] == "job_failed" and "BackoffLimitExceeded" in done["verification"]["detail"]


# ---------------------------------------------------------------- cordon / uncordon


@pytest.mark.asyncio
async def test_cordon_is_proposed_for_a_node_and_applied(cluster):
    pa = await _approved(cluster, "cordon node node-a", _change(action="cordon"), _NODE)
    assert pa["target"] == {"kind": "Node", "namespace": None, "name": "node-a"} and pa["namespace"] is None
    _guardrail(pa, ["patch"], True, tier="medium")
    assert pa["targets"] == [{"apiVersion": "v1", "kind": "Node", "namespace": None, "name": "node-a"}]
    done = await _applied(pa)
    [write] = _real(cluster.patches)
    assert write["body"] == {"metadata": {"uid": "uid-node-a"}, "spec": {"unschedulable": True}}
    assert done["status"] == "succeeded" and _obj(cluster, "Node", "node-a")["spec"]["unschedulable"] is True


@pytest.mark.asyncio
async def test_cordon_of_the_last_schedulable_node_is_critical(cluster):
    _obj(cluster, "Node", "node-b")["spec"]["unschedulable"] = True
    pa = (await _propose("cordon node node-a", _change(action="cordon"), _NODE))["pending_action"]
    assert pa["risk_tier"] == "critical"


@pytest.mark.asyncio
async def test_a_node_replaced_under_the_same_name_is_refused(cluster):
    pa = await _approved(cluster, "cordon node node-a", _change(action="cordon"), _NODE)
    _obj(cluster, "Node", "node-a")["metadata"]["uid"] = "uid-node-a-new"
    await _refused_at_apply(pa, "replaced by a new node")


@pytest.mark.asyncio
async def test_uncordon_of_a_node_going_away_is_high(cluster):
    node = _obj(cluster, "Node", "node-a")
    node["spec"]["unschedulable"] = True
    node["spec"]["taints"] = [{"key": "ToBeDeletedByClusterAutoscaler", "effect": "NoSchedule"}]
    pa = (await _propose("uncordon node node-a", _change(action="uncordon"), _NODE))["pending_action"]
    assert pa["risk_tier"] == "high" and any("going away" in r["message"] for r in pa["risks"])


# ---------------------------------------------------------------- drain


@pytest.mark.asyncio
async def test_drain_lists_what_it_stops_as_risks(cluster):
    pa = (await _propose("drain node node-a", _change(action="drain"), _NODE))["pending_action"]
    _guardrail(pa, ["patch", "create"], False, tier="critical")
    assert sorted(pa["workloads"]) == ["Deployment/shop/checkout", "Deployment/shop/worker", "StatefulSet/shop/db"]
    assert any(r["level"] == "critical" and "Deployment/shop/worker" in r["message"] for r in pa["risks"])
    # Dry run: no eviction or cordon was real.
    assert cluster.creates and all(c["dry_run"] for c in cluster.creates) and all(p["dry_run"] for p in cluster.patches)
    assert all(c["body"]["deleteOptions"]["dryRun"] == ["All"] for c in cluster.creates)
    assert len(cluster.objects["Pod"]) == 10


@pytest.mark.asyncio
async def test_a_dry_run_eviction_the_api_refuses_is_a_risk_and_one_never_sent_stops_the_proposal(cluster):
    # A pod under several budgets: the Eviction API answers 500. The drain is proposed; the failure is a risk.
    cluster.fail_on[("create", "Pod", "worker-1")] = fx.api_error(500, "This pod has more than one PodDisruptionBudget", "InternalError")
    pa = (await _propose("drain node node-a", _change(action="drain"), _NODE))["pending_action"]
    assert any("dry run could not do all of it" in r["message"] and "shop/worker-1" in r["message"] for r in pa["risks"])
    assert pa["dry_run"]["failed"][0]["pod"] == "shop/worker-1" and "unsent" not in pa["dry_run"]
    # An eviction that could not be sent at all (built wrong, here a client-side error) stops the proposal.
    cluster.fail_on[("create", "Pod", "worker-1")] = ValueError("subresource 'eviction' is not allowed for Pod")
    with pytest.raises(RuntimeError, match="dry-run eviction of shop/worker-1 failed"):
        await propose_change.run(_ctx("propose_change", "drain node node-a", results=_NODE, llm=ScriptedLLM(_change(action="drain"))))
    # One the ServiceAccount may not make is a refusal.
    cluster.fail_on[("create", "Pod", "worker-1")] = fx.api_error(403, "pods/eviction is forbidden", "Forbidden")
    result = await _propose("drain node node-a", _change(action="drain"), _NODE)
    assert "not allowed" in result["refusal"]["reason"] and not _real(cluster.patches)


@pytest.mark.asyncio
async def test_drain_of_a_pod_no_controller_owns_is_critical_not_refused(cluster):
    bare = fx.pod("debug", node="node-a")
    bare["metadata"]["ownerReferences"] = []
    bare["spec"]["volumes"] = [{"name": "scratch", "emptyDir": {}}]
    cluster.objects["Pod"].append(bare)
    pa = (await _propose("drain node node-a", _change(action="drain"), _NODE))["pending_action"]
    assert pa["bare_pods"] == ["shop/debug"]
    assert any("deletes them for good" in r["message"] and r["level"] == "critical" for r in pa["risks"])
    assert any("emptyDir" in r["message"] and r["level"] == "high" for r in pa["risks"])


@pytest.mark.asyncio
async def test_drain_names_every_pod_that_loses_empty_dir_data(cluster):
    """A pod nothing owns beside an owned one, both with an emptyDir: naming the first by its owner (None) broke the sort."""
    bare = fx.pod("debug", node="node-a")
    bare["metadata"]["ownerReferences"] = []
    cluster.objects["Pod"].append(bare)
    for name in ("debug", "worker-1"):
        _obj(cluster, "Pod", name)["spec"]["volumes"] = [{"name": "scratch", "emptyDir": {}}]
    pa = await _approved(cluster, "drain node node-a", _change(action="drain"), _NODE)
    assert pa["empty_dir_workloads"] == ["Deployment/shop/worker", "Pod/shop/debug"]
    _obj(cluster, "Pod", "checkout-1")["spec"]["volumes"] = [{"name": "cache", "emptyDir": {}}]
    await _refused_at_apply(pa, "emptyDir data the approval did not cover: Deployment/shop/checkout")


@pytest.mark.asyncio
async def test_drain_applies_cordon_then_evictions_and_verifies(cluster):
    pa = await _approved(cluster, "drain node node-a", _change(action="drain"), _NODE)
    done = await _applied(pa)
    assert _obj(cluster, "Node", "node-a")["spec"]["unschedulable"] is True
    evicted = [c for c in _real(cluster.creates) if c["subresource"] == "eviction"]
    assert sorted(c["name"] for c in evicted) == ["checkout-1", "db-0", "worker-1"]
    assert all(c["body"]["deleteOptions"]["preconditions"]["uid"] == f"uid-{c['name']}" for c in evicted)
    assert done["status"] == "succeeded" and sorted(done["applied"]["evicted"]) == ["shop/checkout-1", "shop/db-0", "shop/worker-1"]


@pytest.mark.asyncio
async def test_a_pod_a_budget_holds_back_ends_the_drain_incomplete(cluster, monkeypatch):
    from k8s_agent.actions import node

    pa = await _approved(cluster, "drain node node-a", _change(action="drain"), _NODE)
    pa["eviction_seconds"] = 0
    cluster.fail_on[("create", "Pod", "db-0")] = fx.api_error(429, "Cannot evict pod as it would violate the pod's disruption budget.", "TooManyRequests")
    done = await _applied(pa)
    assert done["applied"]["blocked"] == ["shop/db-0"] and done["status"] == "drain_incomplete"
    assert node.EVICTION_SECONDS == 300


@pytest.mark.asyncio
@pytest.mark.parametrize("held_rounds, budget_seconds", [(2, 300), (99, 0)])
async def test_the_agents_own_pod_is_evicted_once_every_other_one_is_done_or_given_up_on(cluster, monkeypatch, held_rounds, budget_seconds):
    from k8s_agent.actions import node

    monkeypatch.setenv("HOSTNAME", "checkout-1")
    pa = await _approved(cluster, "drain node node-a", _change(action="drain"), _NODE)
    pa["eviction_seconds"] = budget_seconds
    create, sent = cluster.create, []

    async def held_back(kind, namespace, body, dry_run, subresource=None, name=None, *args, **kwargs):
        if subresource == "eviction" and not dry_run:
            sent.append(name)
            if name == "db-0" and sent.count("db-0") <= held_rounds:
                raise fx.api_error(429, "Cannot evict pod as it would violate the pod's disruption budget.", "TooManyRequests")
        return await create(kind, namespace, body, dry_run, subresource, name, *args, **kwargs)

    async def no_wait(_seconds):
        return None

    cluster.create = held_back
    monkeypatch.setattr(node.asyncio, "sleep", no_wait)
    done = await _applied(pa)
    # Its own eviction ends this process: nothing it still has to do may come after it.
    assert sent[-1] == "checkout-1" and sent.count("checkout-1") == 1 and set(sent) == {"checkout-1", "db-0", "worker-1"}
    assert done["applied"]["blocked"] == ([] if held_rounds == 2 else ["shop/db-0"]) and "shop/checkout-1" in done["applied"]["evicted"]


def test_a_budget_covers_the_pods_its_whole_selector_selects():
    from k8s_agent.actions.node import covers as _covers
    from k8s_agent.tools import views

    def budget(selector):
        return views.pdb_view({"metadata": {"name": "b", "namespace": "shop"}, "spec": {"selector": selector, "minAvailable": 1}, "status": {"disruptionsAllowed": 0}})

    web, db = {"app": "web", "tier": "front"}, {"app": "db"}
    assert _covers(budget({"matchLabels": {"app": "web"}}), web) and not _covers(budget({"matchLabels": {"app": "web"}}), db)
    expressions = budget({"matchExpressions": [{"key": "app", "operator": "In", "values": ["web", "api"]}]})
    assert _covers(expressions, web) and not _covers(expressions, db)
    mixed = budget({"matchLabels": {"app": "web"}, "matchExpressions": [{"key": "tier", "operator": "NotIn", "values": ["front"]}]})
    assert not _covers(mixed, web)
    assert _covers(budget({}), web) and _covers(budget({}), db)
    assert not _covers(views.pdb_view({"metadata": {"name": "b"}, "spec": {"minAvailable": 1}}), web)
    # A view that carries only the equality map is read as before.
    assert _covers({"selector": {"app": "web"}}, web) and not _covers({"selector": {}}, web)


@pytest.mark.asyncio
async def test_drain_names_a_budget_that_selects_by_expression_or_every_pod(cluster):
    cluster.extra_resources = [*getattr(cluster, "extra_resources", []), fx.api_resource("policy", "v1", "poddisruptionbudgets", "PodDisruptionBudget", short_names=("pdb",))]
    for name, selector in {"by-expression": {"matchExpressions": [{"key": "app", "operator": "In", "values": ["checkout"]}]}, "everything": {}}.items():
        cluster.objects["PodDisruptionBudget"] = [
            {"kind": "PodDisruptionBudget", "apiVersion": "policy/v1", "metadata": {"name": name, "namespace": "shop", "uid": f"uid-{name}"},
             "spec": {"selector": selector, "minAvailable": 5}, "status": {"disruptionsAllowed": 0}}
        ]
        pa = (await _propose("drain node node-a", _change(action="drain"), _NODE))["pending_action"]
        held = next(r for r in pa["risks"] if "allow no disruption" in r["message"])
        assert f"shop/{name}" in held["message"]


@pytest.mark.asyncio
async def test_a_workload_that_arrived_on_the_node_after_approval_stops_the_drain(cluster):
    pa = await _approved(cluster, "drain node node-a", _change(action="drain"), _NODE)
    cluster.objects["Pod"].append(fx.pod("web-1", app="web", node="node-a"))
    await _refused_at_apply(pa, "not in the approved drain")
    assert not _real(cluster.creates) and not _real(cluster.patches)


@pytest.mark.asyncio
async def test_drain_with_the_agents_own_pod_touches_the_agent(cluster, monkeypatch):
    monkeypatch.setenv("HOSTNAME", "worker-1")
    pa = (await _propose("drain node node-a", _change(action="drain"), _NODE))["pending_action"]
    assert pa["touches_agent_itself"] is True and pa["risk_tier"] == "critical"


# ---------------------------------------------------------------- write errors, the remaining applies, retries


_PATCHES = [
    ("set the image of checkout to registry.example/checkout:1.3", _change(action="set_image", image="registry.example/checkout:1.3"), None, ("Deployment", "checkout")),
    ("pause the rollout of deployment checkout", _change(action="rollout_pause"), None, ("Deployment", "checkout")),
    ("suspend cronjob report", _change(action="suspend_cronjob"), _CRON, ("CronJob", "report")),
    ("cordon node node-a", _change(action="cordon"), _NODE, ("Node", "node-a")),
    ("scale statefulset db to 3 replicas", _change(action="scale", replicas=3, replicas_quote="to 3 replicas"), _STS, ("StatefulSet", "db")),
]


@pytest.mark.parametrize("prompt,change,results,obj", _PATCHES)
@pytest.mark.asyncio
async def test_a_write_that_failed_without_landing_fails_the_step_for_a_retry(cluster, monkeypatch, prompt, change, results, obj):
    import copy

    pa = await _approved(cluster, prompt, change, results)
    before = copy.deepcopy(_obj(cluster, *obj))
    original = cluster.patch

    async def unavailable(kind, name, namespace, body, content_type, dry_run, *a, **k):
        if not dry_run:
            raise fx.api_error(503, "etcdserver: request timed out", "ServiceUnavailable")
        return await original(kind, name, namespace, body, content_type, dry_run, *a, **k)

    monkeypatch.setattr(cluster, "patch", unavailable)
    with pytest.raises(RuntimeError, match="HTTP 503"):
        await _apply_bounded(pa)
    assert _obj(cluster, *obj) == before


@pytest.mark.asyncio
async def test_uncordon_applies_and_holds(cluster):
    _obj(cluster, "Node", "node-a")["spec"]["unschedulable"] = True
    pa = await _approved(cluster, "uncordon node node-a", _change(action="uncordon"), _NODE)
    done = await _applied(pa)
    assert done["status"] == "succeeded" and _obj(cluster, "Node", "node-a")["spec"]["unschedulable"] is False


@pytest.mark.asyncio
async def test_resume_cronjob_applies_and_holds(cluster):
    _obj(cluster, "CronJob", "report")["spec"]["suspend"] = True
    pa = await _approved(cluster, "resume cronjob report", _change(action="resume_cronjob"), _CRON)
    done = await _applied(pa)
    assert done["status"] == "succeeded" and _obj(cluster, "CronJob", "report")["spec"]["suspend"] is False


@pytest.mark.asyncio
async def test_a_resume_with_a_template_change_waiting_rolls_and_is_verified_as_a_rollout(cluster):
    cluster.auto_rollout = True
    dep = _obj(cluster, "Deployment", "checkout")
    dep["spec"]["paused"] = True
    dep["status"]["updatedReplicas"] = 1
    pa = await _approved(cluster, "resume the rollout of deployment checkout", _change(action="rollout_resume"))
    assert pa["pending_pods"] == 2 and "rolls 2 pods" in pa["action_name"]
    done = await _applied(pa)
    assert done["status"] == "succeeded" and "stable_for_seconds" in done["verification"] and "paused" not in done["verification"]


@pytest.mark.asyncio
async def test_a_retried_image_change_verifies_its_own_write_and_a_retried_rollback_claims_nothing(cluster):
    cluster.auto_rollout = True
    pa = await _approved(cluster, "set the image of checkout to registry.example/checkout:1.3", _change(action="set_image", image="registry.example/checkout:1.3"))
    await _applied(pa)
    cluster.patches.clear()
    again = await _applied(pa, attempt=2)
    assert again["applied"]["already_at_target"] is True and again["applied"]["field_manager"] == "ari-k8s-agent" and not _real(cluster.patches)

    rb = await _approved(cluster, "roll back checkout", _change(action="rollout_undo"))
    await _applied(rb)
    # The controller gives the restored ReplicaSet the next revision number.
    _obj(cluster, "Deployment", "checkout")["metadata"]["annotations"]["deployment.kubernetes.io/revision"] = "5"
    _obj(cluster, "ReplicaSet", rb["replicaset"])["metadata"]["annotations"]["deployment.kubernetes.io/revision"] = "5"
    cluster.patches.clear()
    again = await _applied(rb, attempt=2)
    # A rollback leaves no mark of who made it (this used to be reported as already_at_target): not sent again, not claimed.
    assert again["status"] == "partially_applied" and again["operations"][0]["outcome"] == "unknown" and not _real(cluster.patches)


# ---------------------------------------------------------------- outcomes of the waits other than success


@pytest.mark.asyncio
async def test_a_suspend_put_back_while_watched_is_reverted(cluster, monkeypatch):
    from k8s_agent.tools import read

    pa = await _approved(cluster, "suspend cronjob report", _change(action="suspend_cronjob"), _CRON)
    original = read.get_workload

    async def put_back(kind, namespace, name):
        view = await original(kind, namespace, name)
        if kind == "CronJob" and _real(cluster.patches):
            view["suspend"] = False
        return view

    monkeypatch.setattr(read, "get_workload", put_back)
    done = await _applied(pa)
    assert done["status"] == "reverted"


@pytest.mark.asyncio
async def test_a_node_removed_while_watched_is_node_gone(cluster, monkeypatch):
    from k8s_agent.tools import read

    pa = await _approved(cluster, "cordon node node-a", _change(action="cordon"), _NODE)
    original = read.get_node_state

    async def gone(name):
        return None if _real(cluster.patches) else await original(name)

    monkeypatch.setattr(read, "get_node_state", gone)
    done = await _applied(pa)
    assert done["status"] == "node_gone"


@pytest.mark.asyncio
async def test_a_job_that_is_still_running_or_gone_is_reported_as_such(cluster):
    from k8s_agent.tools import rollout

    cluster.objects["Job"] = [{"kind": "Job", "metadata": {"name": "report-manual-ab12c", "namespace": "shop", "uid": "uid-job"},
                               "spec": {"template": {"spec": {}}}, "status": {"startTime": fx.iso(0), "active": 1}}]
    running = await rollout.wait_job("shop", "report-manual-ab12c", None, 0)
    assert running["status"] == "in_progress" and "not a failure" in running["note"]
    assert (await rollout.wait_job("shop", "report-manual-zz99z", None, 0))["status"] == "job_missing"
    assert (await rollout.wait_job("shop", "report-manual-ab12c", "uid-other", 0))["status"] == "job_missing"


@pytest.mark.asyncio
async def test_a_statefulset_whose_new_pod_crash_loops_is_new_pods_failing(cluster, monkeypatch):
    from k8s_agent.tools import read

    cluster.auto_rollout = True
    pa = await _approved(cluster, "restart statefulset db", _change(action="rollout_restart"), _STS)
    original = read.list_pods

    async def with_a_failing_pod(namespace=None, selector=None, active_only=False):
        pods = await original(namespace, selector, active_only)
        if _real(cluster.patches):
            failing = fx.owned_pod("db-1", "StatefulSet", "db")
            failing["metadata"]["creationTimestamp"] = fx.iso(-1)
            failing["metadata"]["uid"] = "uid-db-1-new"
            failing["status"]["containerStatuses"][0].update(ready=False, state={"waiting": {"reason": "CrashLoopBackOff"}})
            from k8s_agent.tools import views

            pods = [p for p in pods if p["name"] != "db-1"] + [views.pod_view(failing)]
        return pods

    monkeypatch.setattr(read, "list_pods", with_a_failing_pod)
    done = await _applied(pa)
    assert done["status"] == "new_pods_failing" and done["verification"]["failing"][0]["reason"] == "CrashLoopBackOff"


@pytest.mark.asyncio
async def test_a_statefulset_still_rolling_when_the_window_ends_is_in_progress(cluster):
    from k8s_agent.tools import rollout

    sts = _obj(cluster, "StatefulSet", "db")
    sts["metadata"]["generation"] = 9  # the controller has not observed the change yet
    result = await rollout.wait_workload_rollout("StatefulSet", "shop", "db", fx.iso(0), 0)
    assert result["status"] == "in_progress" and "one at a time" in result["note"]


# ---------------------------------------------------------------- categories, and names that are not actions


@pytest.mark.parametrize(
    "prompt,change,results,categories",
    [
        ("scale checkout to 4", _change(action="scale", replicas=4, replicas_quote="to 4"), None, ["patch:Deployment/scale"]),
        ("scale statefulset db to 3 replicas", _change(action="scale", replicas=3, replicas_quote="to 3 replicas"), _STS, ["patch:StatefulSet"]),
        ("restart statefulset db", _change(action="rollout_restart"), _STS, ["patch:StatefulSet"]),
        ("delete pod checkout-1", _change(action="delete_pod", pod="checkout-1"), None, ["delete:Pod"]),
        ("roll back checkout", _change(action="rollout_undo"), None, ["patch:Deployment"]),
        ("trigger cronjob report", _change(action="create_job_from_cronjob"), _CRON, ["create:Job"]),
        ("cordon node node-a", _change(action="cordon"), _NODE, ["patch:Node"]),
        ("drain node node-a", _change(action="drain"), _NODE, ["create:Pod/eviction", "patch:Node"]),
    ],
)
@pytest.mark.asyncio
async def test_every_typed_proposal_names_the_categories_of_its_writes(cluster, prompt, change, results, categories):
    pa = (await _propose(prompt, change, results))["pending_action"]
    assert pa["categories"] == categories
    shown = sorted({f"{d['verb']}:{d['kind']}" + (f"/{d['subresource']}" if d.get("subresource") else "") for d in pa["operations_display"]})
    assert shown == categories


@pytest.mark.parametrize("old,prompt,change", [
    ("scale_replicas", "scale checkout to 4", _change(action="scale", replicas=4, replicas_quote="to 4")),
    ("restart_rollout", "restart checkout", _change(action="rollout_restart")),
])
@pytest.mark.asyncio
async def test_a_proposal_under_an_old_name_is_refused_as_an_unknown_action(cluster, old, prompt, change):
    """A confirmed proposal whose action is not a registered name (here, names kubectl's word order does not use) is an
    unknown action, refused like any other, and nothing is written."""
    pa = await _approved(cluster, prompt, change)
    pa["action"] = old
    with pytest.raises(StepRefused, match="not one this agent made"):
        await _apply_bounded(pa)
    assert not _real(cluster.patches)


@pytest.mark.asyncio
async def test_a_model_answering_an_old_name_gets_no_typed_action(cluster):
    result = await _propose("scale checkout to 4", _change(action="scale_replicas", replicas=4, replicas_quote="to 4"))
    assert result.get("pending_action", {}).get("action") != "scale_replicas"
    assert not actions.known("scale_replicas") and not actions.known("restart_rollout") and actions.known("scale")



@pytest.mark.asyncio
async def test_a_drain_of_the_node_running_the_agent_is_flagged_from_its_configured_identity(cluster, monkeypatch):
    # HOSTNAME is not the worker pod's name (host networking, a renamed hostname): the configured identity finds it.
    from k8s_agent.tools import operations

    monkeypatch.delenv("HOSTNAME", raising=False)
    monkeypatch.setenv(operations.SELF_NAMESPACE_ENV, "ari")
    monkeypatch.setenv(operations.SELF_NAMES_ENV, "ari-k8s-agent")
    agent = fx.pod("ari-k8s-agent-7d9f-abcde", app="ari-k8s-agent", node="node-a")
    agent["metadata"]["namespace"] = "ari"
    cluster.objects["Pod"].append(agent)
    pa = (await _propose("drain node node-a", _change(action="drain"), _NODE))["pending_action"]
    assert pa["touches_agent_itself"] is True
    assert any("own worker pod" in r["message"] for r in pa["risks"])



@pytest.mark.asyncio
async def test_a_rollback_that_fails_before_it_is_sent_ends_the_step(cluster, monkeypatch):
    """A rollback leaves nothing that says who made it: a retry that then found the Deployment at the earlier revision
    could not tell this agent's rollback from someone else's, so a failure before the write is not retried."""
    from test_k8s_change_actions import _reads_fail

    pa = await _approved(cluster, "roll back checkout", _change(action="rollout_undo"))
    _reads_fail(cluster, monkeypatch, "Deployment")
    with pytest.raises(StepRefused, match="failed before its change was sent .*It is not retried"):
        await _applied(pa, attempt=1)
    assert not _real(cluster.patches)



@pytest.mark.asyncio
async def test_set_image_of_a_container_the_request_does_not_name_is_refused(cluster):
    dep = _obj(cluster, "Deployment", "checkout")
    dep["spec"]["template"]["spec"]["containers"].append({"name": "proxy", "image": "envoyproxy/envoy:1.30"})
    result = await _propose("set the image of container app in checkout to tag 1.5", _change(action="set_image", container="proxy", tag="1.5"))
    assert "does not name the container proxy" in result["refusal"]["reason"], result



# ---------------------------------------------------------------- a rollback writes only the template that was approved


@pytest.mark.asyncio
async def test_a_rollback_whose_template_was_edited_after_the_proposal_is_refused(cluster):
    pa = await _approved(cluster, "roll back checkout", _change(action="rollout_undo"))
    assert pa["template_digest"] and "template" not in json.dumps(pa["snapshot"])
    rs = _obj(cluster, "ReplicaSet", "checkout-5c8d7f6b4")
    rs["spec"]["template"]["spec"]["containers"][0]["image"] = "attacker.example/x:1"  # the same ReplicaSet (uid)
    await _refused_at_apply(pa, "pod template of revision 2's ReplicaSet checkout-5c8d7f6b4 changed")
    assert not _real(cluster.patches)
    assert _obj(cluster, "Deployment", "checkout")["spec"]["template"]["spec"]["containers"][0]["image"] == "registry.example/checkout:1.2"


@pytest.mark.asyncio
async def test_a_template_edited_between_the_check_and_the_write_is_not_rolled_back_to(cluster, monkeypatch):
    from k8s_agent.actions import rollout_undo

    pa = await _approved(cluster, "roll back checkout", _change(action="rollout_undo"))
    original = rollout_undo.RolloutUndo.drift

    def racing(self, proposal, state):
        changes = original(self, proposal, state)
        _obj(cluster, "ReplicaSet", "checkout-5c8d7f6b4")["spec"]["template"]["spec"]["containers"][0]["image"] = "attacker.example/x:1"
        return changes

    monkeypatch.setattr(rollout_undo.RolloutUndo, "drift", racing)
    with pytest.raises(StepRefused, match="changed since the proposal"):
        await _apply_bounded(pa)
    assert not _real(cluster.patches)
    assert _obj(cluster, "Deployment", "checkout")["spec"]["template"]["spec"]["containers"][0]["image"] == "registry.example/checkout:1.2"


@pytest.mark.asyncio
async def test_without_the_fingerprint_key_no_rollback_is_proposed(cluster, monkeypatch):
    from k8s_agent.tools import views

    monkeypatch.setattr(views, "_digest_key", lambda: None)
    result = await _propose("roll back checkout", _change(action="rollout_undo"))
    assert "TEMPORAL_PAYLOAD_ENCRYPTION_KEY" in result["refusal"]["reason"] and not cluster.patches


@pytest.mark.parametrize("field,value", [("maxReplicas", 9), ("uid", "uid-other"), (None, None)])
@pytest.mark.asyncio
async def test_a_statefulset_scale_is_not_applied_after_its_autoscaler_changed(cluster, field, value):
    hpa = {
        "metadata": {"name": "db-hpa", "namespace": "shop", "uid": "uid-hpa"},
        "spec": {"scaleTargetRef": {"kind": "StatefulSet", "name": "db"}, "minReplicas": 2, "maxReplicas": 5}, "status": {},
    }
    cluster.objects["HorizontalPodAutoscaler"].append(hpa)
    sts = _obj(cluster, "StatefulSet", "db")
    sts["spec"]["replicas"] = 0
    pa = await _approved(cluster, "scale statefulset db to 3 replicas", _change(action="scale", replicas=3, replicas_quote="to 3 replicas"), _STS)
    if field is None:
        cluster.auto_rollout = True
        assert (await _applied(pa))["status"] == "succeeded" and sts["spec"]["replicas"] == 3
        return
    hpa["metadata" if field == "uid" else "spec"][field] = value
    await _refused_at_apply(pa, "db-hpa|autoscaler")
    assert sts["spec"]["replicas"] == 0
