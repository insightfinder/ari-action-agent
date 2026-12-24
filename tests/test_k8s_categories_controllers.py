"""Categories and controller-owned targets of generic operations.

Every generic operation carries a category `<verb>:<Kind>[/<subresource>]` and a proposal lists them sorted and
unique (`pending_action.categories`), for the caller's guardrail to key on like action names. An update, patch or
apply of an object a controller owns is refused as ineffective when the controller reverts it at once (a KEDA-generated
HPA; the refusal names the ScaledObject to change). Otherwise it is proposed, with a high risk naming the controller only
when the write touches a field that controller writes (a ReplicaSet's replicas, a StatefulSet pod's identity labels, an
EndpointSlice's endpoints), and a note when the object is one the controller replaces from its own template.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import k8s_coverage_fakes as cf  # noqa: E402
import k8s_fixtures as fx  # noqa: E402
from test_k8s_operations import _apply, _ops, _propose  # noqa: E402

from k8s_agent.tools import kube_read, operations, read, rollout, sealing, typed_objects, write  # noqa: E402

pytestmark = pytest.mark.asyncio
P = "shop"


def _owned(kind, name, owner_kind, owner, controller=True, **extra):
    obj = {"kind": kind, "metadata": {"name": name, "namespace": P, "uid": f"uid-{name}",
                                      "ownerReferences": [{"apiVersion": "v1", "kind": owner_kind, "name": owner, "uid": f"uid-{owner}", "controller": controller}]}}
    obj.update(extra)
    return obj


@pytest.fixture
def cluster(monkeypatch):
    pod = fx.pod("checkout-1")
    pod["metadata"]["ownerReferences"] = [{"apiVersion": "apps/v1", "kind": "ReplicaSet", "name": f"checkout-{fx.TEMPLATE_HASH}", "uid": "uid-rs", "controller": True}]
    keda = fx.hpa("keda-hpa-checkout", "checkout", owned_by_so=True)
    keda["metadata"]["ownerReferences"] = [{"apiVersion": "keda.sh/v1alpha1", "kind": "ScaledObject", "name": "checkout", "uid": "uid-so", "controller": True}]
    unowned_keda_name = fx.hpa("keda-hpa-orders", "orders")
    sts_pod = fx.pod("db-0")
    sts_pod["metadata"]["ownerReferences"] = [{"apiVersion": "apps/v1", "kind": "StatefulSet", "name": "db", "uid": "uid-sts", "controller": True}]
    operator_pod = fx.pod("cache-0")
    operator_pod["metadata"]["ownerReferences"] = [{"apiVersion": "example.io/v1", "kind": "CacheCluster", "name": "cache", "uid": "uid-cc", "controller": True}]
    fake = cf.CoverageClient({
        "Namespace": [{"kind": "Namespace", "metadata": {"name": n, "uid": f"uid-ns-{n}"}} for n in (P, "ari")],
        "Deployment": [fx.deployment("checkout")],
        "ReplicaSet": [fx.replicaset("checkout", 3, template_hash=fx.TEMPLATE_HASH, replicas=3)],
        "Pod": [pod, fx.pod("standalone"), sts_pod, operator_pod],
        "Node": [fx.node("node-a")],
        "HorizontalPodAutoscaler": [keda, unowned_keda_name, fx.hpa("web", "web")],
        "Job": [_owned("Job", "report-28890", "CronJob", "report", spec={"parallelism": 1})],
        "EndpointSlice": [_owned("EndpointSlice", "checkout-abc12", "Service", "checkout", endpoints=[])],
        "ConfigMap": [_owned("ConfigMap", "lease-info", "Deployment", "checkout", controller=False, data={"a": "1"})],
        "Secret": [],
    })
    fake.objects["Pod"][1]["metadata"].pop("ownerReferences", None)
    for module in (read, write, kube_read, typed_objects):
        monkeypatch.setattr(module, "get_client", lambda: fake)
    monkeypatch.setattr(rollout, "POLL_SECONDS", 0)
    monkeypatch.setattr(rollout, "STABILITY_SECONDS", 0)
    monkeypatch.setenv(sealing.KEY_ENV, "test-sealing-key-0123456789-abcdefghij")  # gitleaks:allow
    monkeypatch.setenv(operations.SELF_NAMESPACE_ENV, "ari")
    return fake


async def _pa(*ops):
    result, _ = await _propose("do it", _ops(*ops))
    assert "pending_action" in result, result
    return result["pending_action"]


async def _refusal(*ops):
    result, _ = await _propose("do it", _ops(*ops))
    assert "refusal" in result, result
    return result["refusal"]["reason"]


# ---------------------------------------------------------------- categories


async def test_each_operation_has_a_category_and_the_proposal_lists_them_sorted_and_unique(cluster):
    pa = await _pa(
        {"verb": "patch", "kind": "Node", "name": "node-a", "body": {"metadata": {"labels": {"a": "b"}}}},
        {"verb": "patch", "kind": "Deployment", "namespace": P, "name": "checkout", "subresource": "scale", "body": {"spec": {"replicas": 4}}},
        {"verb": "create", "kind": "ClusterRoleBinding", "name": "r", "body": {"roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "view"}, "subjects": []}},
        {"verb": "patch", "kind": "Node", "name": "node-a", "body": {"spec": {"unschedulable": True}}},
        {"verb": "exec", "namespace": P, "name": "standalone", "command": ["true"]},
        {"verb": "portforward", "namespace": P, "name": "standalone", "port": 80},
        {"verb": "apply", "kind": "ConfigMap", "namespace": P, "name": "new", "body": {"data": {}}},
        {"verb": "cp", "namespace": P, "name": "standalone", "direction": "from", "path": "/etc/hosts"},
    )
    # An apply is its own category: it creates the ConfigMap that does not exist yet.
    assert pa["categories"] == ["apply:ConfigMap", "create:ClusterRoleBinding", "exec:Pod", "patch:Deployment/scale", "patch:Node", "portforward:Pod"]
    assert [d["category"] for d in pa["operations_display"]] == [
        "patch:Node", "patch:Deployment/scale", "create:ClusterRoleBinding", "patch:Node", "exec:Pod", "portforward:Pod", "apply:ConfigMap", "exec:Pod"]
    assert fx.a2a_round_trip(pa)["categories"] == pa["categories"]


@pytest.mark.parametrize("raw, expected", [
    ({"verb": "delete", "kind": "Namespace", "name": "team-a"}, "delete:Namespace"),
    ({"verb": "deletecollection", "kind": "Pod", "namespace": P, "options": {"labelSelector": "a=b"}}, "deletecollection:Pod"),
    ({"verb": "create", "kind": "ServiceAccount", "namespace": P, "name": "default", "subresource": "token"}, "create:ServiceAccount/token"),
    ({"verb": "create", "kind": "Pod", "namespace": P, "name": "standalone", "subresource": "eviction"}, "create:Pod/eviction"),
    ({"verb": "update", "kind": "Namespace", "name": "x", "subresource": "finalize", "body": {"metadata": {"name": "x"}}}, "update:Namespace/finalize"),
    ({"verb": "create", "kind": "TokenReview", "body": {"spec": {"token": "x" * 20}}}, "create:TokenReview"),
    ({"verb": "attach", "namespace": P, "name": "standalone"}, "attach:Pod"),
    ({"verb": "proxy", "kind": "Node", "name": "node-a", "path": "/stats"}, "proxy:Node"),
    ({"verb": "patch", "patch_type": "apply", "kind": "Deployment", "namespace": P, "name": "checkout", "body": {"spec": {"replicas": 2}}}, "apply:Deployment"),
    ({"verb": "apply", "kind": "Deployment", "namespace": P, "name": "checkout", "subresource": "scale", "body": {"spec": {"replicas": 2}}}, "apply:Deployment/scale"),
])
async def test_category_format(cluster, raw, expected):
    assert operations.category(await operations.normalize(cluster, raw, 0, [])) == expected


# ---------------------------------------------------------------- controller-owned targets


@pytest.mark.parametrize("op", [
    {"verb": "patch", "kind": "HorizontalPodAutoscaler", "namespace": P, "name": "keda-hpa-checkout", "body": {"spec": {"maxReplicas": 10}}},
    {"verb": "apply", "kind": "hpa", "namespace": P, "name": "keda-hpa-checkout", "body": {"spec": {"minReplicas": 2}}},
])
async def test_a_keda_generated_hpa_is_refused_naming_its_scaledobject(cluster, op):
    reason = await _refusal(op)
    assert "ScaledObject shop/checkout" in reason and "minReplicaCount / maxReplicaCount" in reason and "KEDA" in reason
    assert cluster.patches == []


async def test_an_hpa_named_by_keda_is_refused_even_without_its_owner_reference(cluster):
    reason = await _refusal({"verb": "patch", "kind": "HorizontalPodAutoscaler", "namespace": P, "name": "keda-hpa-orders", "body": {"spec": {"maxReplicas": 9}}})
    assert "ScaledObject shop/orders" in reason


async def test_a_plain_hpa_is_changed_as_asked(cluster):
    pa = await _pa({"verb": "patch", "kind": "HorizontalPodAutoscaler", "namespace": P, "name": "web", "body": {"spec": {"maxReplicas": 9}}})
    assert pa["risk_tier"] == "medium" and not any("controller" in r["message"] for r in pa["risks"])


RS = f"checkout-{fx.TEMPLATE_HASH}"


@pytest.mark.parametrize("op, owner", [
    ({"verb": "patch", "kind": "ReplicaSet", "namespace": P, "name": RS, "body": {"spec": {"replicas": 1}}}, "Deployment/checkout"),
    ({"verb": "patch", "kind": "ReplicaSet", "namespace": P, "name": RS, "subresource": "scale", "body": {"spec": {"replicas": 1}}}, "Deployment/checkout"),
    ({"verb": "patch", "kind": "ReplicaSet", "namespace": P, "name": RS, "patch_type": "json", "body": [{"op": "replace", "path": "/spec/replicas", "value": 1}]},
     "Deployment/checkout"),
    ({"verb": "patch", "kind": "ReplicaSet", "namespace": P, "name": RS, "body": {"metadata": {"annotations": {"deployment.kubernetes.io/desired-replicas": "9"}}}},
     "Deployment/checkout"),
    ({"verb": "patch", "kind": "Pod", "namespace": P, "name": "db-0", "body": {"metadata": {"labels": {"statefulset.kubernetes.io/pod-name": "db-9"}}}}, "StatefulSet/db"),
    ({"verb": "update", "kind": "EndpointSlice", "namespace": P, "name": "checkout-abc12", "body": {"addressType": "IPv4", "endpoints": []}}, "Service/checkout"),
    ({"verb": "patch", "kind": "EndpointSlice", "namespace": P, "name": "checkout-abc12", "body": {"metadata": {"labels": {"x": "y"}}}}, "Service/checkout"),
    # A controller this agent does not know: every field outside labels and annotations counts.
    ({"verb": "patch", "kind": "Pod", "namespace": P, "name": "cache-0", "body": {"spec": {"activeDeadlineSeconds": 60}}}, "CacheCluster/cache"),
])
async def test_a_write_to_a_field_its_controller_writes_carries_a_high_risk_naming_the_controller(cluster, op, owner):
    pa = await _pa(op)
    message = f"controller {owner} will overwrite this; change {owner} to make it last"
    assert pa["risk_tier"] == "high" and any(message in r["message"] and r["level"] == "high" for r in pa["risks"]), pa["risks"]
    assert pa["operations_display"][0]["risk_tier"] == "high"


@pytest.mark.parametrize("op", [
    {"verb": "patch", "kind": "Pod", "namespace": P, "name": "standalone", "body": {"metadata": {"labels": {"x": "y"}}}},
    {"verb": "patch", "kind": "ConfigMap", "namespace": P, "name": "lease-info", "body": {"data": {"a": "2"}}},
    {"verb": "patch", "kind": "Pod", "namespace": P, "name": "checkout-1", "subresource": "resize", "patch_type": "strategic",
     "body": {"spec": {"containers": [{"name": "app", "resources": {"requests": {"cpu": "600m"}}}]}}},
    {"verb": "patch", "kind": "Pod", "namespace": P, "name": "checkout-1", "subresource": "ephemeralcontainers", "patch_type": "strategic",
     "body": {"spec": {"ephemeralContainers": [{"name": "dbg", "image": "busybox:1.36"}]}}},
    {"verb": "delete", "kind": "Pod", "namespace": P, "name": "checkout-1"},
    # Labels and annotations a controller does not write stay (checked on a kind cluster).
    {"verb": "patch", "kind": "Pod", "namespace": P, "name": "checkout-1", "body": {"metadata": {"labels": {"x": "y"}, "annotations": {"note": "z"}}}},
    {"verb": "patch", "kind": "ReplicaSet", "namespace": P, "name": RS, "body": {"metadata": {"labels": {"debug": "true"}, "annotations": {"note": "z"}}}},
    {"verb": "patch", "kind": "Pod", "namespace": P, "name": "db-0", "body": {"metadata": {"labels": {"debug": "true"}}}},
    {"verb": "patch", "kind": "Job", "namespace": P, "name": "report-28890", "body": {"metadata": {"labels": {"debug": "true"}}}},
    {"verb": "patch", "kind": "EndpointSlice", "namespace": P, "name": "checkout-abc12", "body": {"metadata": {"annotations": {"note": "z"}}}},
    {"verb": "patch", "kind": "Pod", "namespace": P, "name": "cache-0", "body": {"metadata": {"labels": {"x": "y"}}}},
])
async def test_no_controller_risk_without_a_controller_or_for_what_it_does_not_overwrite(cluster, op):
    pa = await _pa(op)
    assert not any("will overwrite this" in r["message"] for r in pa["risks"]), pa["risks"]
    assert not any("holds for this" in r["message"] for r in pa["risks"]), pa["risks"]


@pytest.mark.parametrize("op, owner", [
    ({"verb": "patch", "kind": "Job", "namespace": P, "name": "report-28890", "body": {"spec": {"parallelism": 2}}}, "CronJob/report"),
    ({"verb": "patch", "kind": "Pod", "namespace": P, "name": "checkout-1", "body": {"spec": {"activeDeadlineSeconds": 600}}}, f"ReplicaSet/{RS}"),
])
async def test_a_field_the_controller_leaves_alone_is_a_note_that_its_replacements_lack_the_change(cluster, op, owner):
    pa = await _pa(op)
    [risk] = [r for r in pa["risks"] if "holds for this" in r["message"]]
    assert f"{owner} makes the ones that replace it from its own template; change {owner} to make it last" in risk["message"]
    assert risk["level"] != "high" and not any("will overwrite this" in r["message"] for r in pa["risks"]), pa["risks"]


async def test_a_change_to_a_controller_owned_object_is_proposed_and_applied_as_asked(cluster):
    pa = await _pa({"verb": "patch", "kind": "Job", "namespace": P, "name": "report-28890", "body": {"spec": {"parallelism": 2}}})
    done = (await _apply(pa))["action_result"]
    assert done["status"] == "succeeded" and next(j for j in cluster.objects["Job"])["spec"]["parallelism"] == 2


async def test_diff_carries_the_category_and_the_controller_facts(cluster):
    out = await kube_read.kube_read({"verb": "diff", "operation": {"verb": "patch", "kind": "ReplicaSet", "namespace": P, "name": RS, "body": {"spec": {"replicas": 3}}}})
    assert out["category"] == "patch:ReplicaSet" and out["risk_tier"] == "high"
    assert "controller Deployment/checkout will overwrite this; change Deployment/checkout to make it last" in out["risks"]
    job = await kube_read.kube_read({"verb": "diff", "operation": {"verb": "patch", "kind": "Job", "namespace": P, "name": "report-28890", "body": {"spec": {"parallelism": 3}}}})
    assert job["risk_tier"] != "high" and any("holds for this Job only: CronJob/report" in r for r in job["risks"])
    keda = await kube_read.kube_read({"verb": "diff", "operation": {"verb": "patch", "kind": "hpa", "namespace": P, "name": "keda-hpa-checkout", "body": {"spec": {"maxReplicas": 3}}}})
    assert "ScaledObject shop/checkout" in keda["error"] and all(p["dry_run"] for p in cluster.patches)


async def test_controller_facts_ignore_what_is_not_an_update_or_patch():
    op = {"verb": "delete", "kind": "HorizontalPodAutoscaler", "name": "keda-hpa-x", "namespace": P, "resource": {"group": "autoscaling"}}
    assert operations.controller_facts(op, None) == {"refusal": None, "reasons": [], "notes": []}
    assert operations.controller_facts({**op, "verb": "patch", "resource": {"group": "example.io"}}, None) == {"refusal": None, "reasons": [], "notes": []}


@pytest.mark.parametrize("op, current, paths", [
    ({"verb": "patch", "body": {"metadata": {"name": "x", "uid": "u", "labels": {"a": "b", "c": None}}, "spec": {"replicas": 2, "template": {"spec": {"containers": []}}}}},
     None, [("metadata", "labels", "a"), ("metadata", "labels", "c"), ("spec", "replicas"), ("spec", "template", "spec", "containers")]),
    ({"verb": "patch", "patch_type": "json", "body": [{"op": "move", "from": "/metadata/labels/a~1b", "path": "/spec/replicas"}]},
     None, [("spec", "replicas"), ("metadata", "labels", "a/b")]),
    ({"verb": "patch", "subresource": "scale", "body": {"spec": {"replicas": 2}}}, None, [("spec", "replicas")]),
    ({"verb": "update", "body": {"kind": "X", "metadata": {"name": "x", "resourceVersion": "9", "labels": {"a": "b"}}, "spec": {"n": 1}}},
     {"kind": "X", "metadata": {"name": "x", "resourceVersion": "8", "labels": {"a": "b"}}, "spec": {"n": 2}, "status": {"s": 1}}, [("spec", "n")]),
    ({"verb": "update", "body": {"spec": {"n": 1}}}, None, None),
    ({"verb": "patch", "patch_type": "json", "body": {"not": "a list"}}, None, None),
])
async def test_the_fields_a_write_touches(op, current, paths):
    found = operations.written_paths(op, current)
    assert (sorted(found) if found is not None else None) == (sorted(paths) if paths is not None else None)
