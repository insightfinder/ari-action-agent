"""How generic operations are rated for the caller's guardrail where a typed action plans the same write: an
ephemeral container, a certificate approval, a token request, a proxied request to a node's kubelet, a server-side
apply that creates an RBAC object, and a cluster-scoped delete by selector that matches the agent itself.
"""

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import k8s_fixtures as fx  # noqa: E402
from test_k8s_categories_controllers import _apply, _pa, cluster  # noqa: E402
from test_k8s_request_actions import _crb, _csr  # noqa: E402

from common.capabilities_base import StepRefused  # noqa: E402
from k8s_agent.actions import kube_operations  # noqa: E402
from k8s_agent.tools import operations  # noqa: E402

# The coverage cluster of test_k8s_categories_controllers, used here as this module's `cluster` fixture.
_FIXTURES = (cluster,)
pytestmark = pytest.mark.asyncio
P = "shop"


def _ephemeral(**container):
    return {"verb": "patch", "kind": "Pod", "namespace": P, "name": "checkout-1", "subresource": "ephemeralcontainers", "patch_type": "strategic",
            "body": {"spec": {"ephemeralContainers": [{"name": "dbg", "image": "busybox:1.36", "command": ["sh"], **container}]}}}


async def test_an_ephemeral_container_is_rated_like_exec(cluster):
    pa = await _pa(_ephemeral())
    shown = pa["operations_display"][0]
    assert pa["categories"] == ["patch:Pod/ephemeralcontainers"]
    assert (pa["risk_tier"], pa["reversible"], pa["touches_secrets"]) == ("high", False, False)
    assert (shown["risk_tier"], shown["reversible"]) == ("high", False)
    assert any("ephemeral container runs a command inside a running pod" in r["message"] for r in pa["risks"])


async def test_an_ephemeral_container_that_shares_processes_touches_secrets(cluster):
    targeted = await _pa(_ephemeral(targetContainerName="app"))
    assert (targeted["risk_tier"], targeted["reversible"], targeted["touches_secrets"]) == ("high", False, True)
    assert any("whose environment and mounted Secrets it can read" in r["message"] for r in targeted["risks"])
    next(p for p in cluster.objects["Pod"] if p["metadata"]["name"] == "checkout-1")["spec"]["shareProcessNamespace"] = True
    shared = await _pa(_ephemeral())
    assert shared["touches_secrets"] is True and shared["operations_display"][0]["touches_secrets"] is True


async def test_a_token_request_touches_secrets(cluster):
    pa = await _pa({"verb": "create", "kind": "ServiceAccount", "namespace": P, "name": "default", "subresource": "token"})
    assert pa["categories"] == ["create:ServiceAccount/token"] and pa["touches_secrets"] is True and pa["risk_tier"] == "high"


async def test_a_generic_certificate_approval_is_rated_by_the_certificate_rules(cluster):
    cluster.objects["CertificateSigningRequest"] = [_csr("csr-plain", "jane"), _csr("csr-system", "system:kube-scheduler"), _csr("csr-ops", "bob", ["ops-admins"])]
    cluster.objects["ClusterRoleBinding"] = [_crb("admins", "cluster-admin", ["ops-admins"])]

    def approve(name):
        return {"verb": "patch", "kind": "CertificateSigningRequest", "name": name, "subresource": "approval", "patch_type": "merge",
                "body": {"status": {"conditions": [{"type": "Approved", "status": "True", "reason": "ByHand", "message": "ok"}]}}}

    plain = await _pa(approve("csr-plain"))
    assert plain["risk_tier"] == "high" and plain["touches_secrets"] is True and plain["categories"] == ["patch:CertificateSigningRequest/approval"]
    system = await _pa(approve("csr-system"))
    assert system["risk_tier"] == "critical" and system["touches_secrets"] is True and system["operations_display"][0]["risk_tier"] == "critical"
    assert any(r["level"] == "critical" and "system:kube-scheduler" in r["message"] for r in system["risks"])
    ops = await _pa(approve("csr-ops"))
    assert ops["risk_tier"] == "critical" and any("ops-admins" in r["message"] for r in ops["risks"] if r["level"] == "critical")
    # A deny approves nothing: no certificate is signed.
    deny = approve("csr-plain")
    deny["body"]["status"]["conditions"][0]["type"] = "Denied"
    denied = await _pa(deny)
    assert denied["touches_secrets"] is False and denied["risk_tier"] == "high"


@pytest.mark.parametrize("path, method, tier", [
    ("/logs/syslog", "GET", "high"), ("/pods", "GET", "high"), ("/configz", "GET", "high"), ("/debug/pprof/heap", "GET", "high"),
    ("/stats/summary", "GET", "medium"), ("/healthz", "HEAD", "medium"), ("/metrics/resource", "GET", "medium"), ("/metrics/cadvisor/", "GET", "medium"),
    ("/healthz", "POST", "high"),
])
async def test_a_proxied_request_to_a_node_is_high_outside_the_safe_kubelet_paths(cluster, path, method, tier):
    pa = await _pa({"verb": "proxy", "kind": "Node", "name": "node-a", "path": path, "method": method})
    assert pa["risk_tier"] == tier and pa["reversible"] is False
    assert any("kubelet API" in r["message"] for r in pa["risks"]) is (tier == "high")


async def test_a_proxied_get_to_a_pod_stays_medium(cluster):
    pa = await _pa({"verb": "proxy", "kind": "Pod", "namespace": P, "name": "checkout-1", "port": 8080, "path": "/logs/x"})
    assert pa["risk_tier"] == "medium"


RB = {"roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "cluster-admin"},
      "subjects": [{"kind": "User", "apiGroup": "rbac.authorization.k8s.io", "name": "bob"}]}


@pytest.mark.parametrize("op, message", [
    ({"verb": "apply", "kind": "RoleBinding", "namespace": P, "name": "bob-admin", "body": RB}, "It binds cluster-admin"),
    ({"verb": "apply", "kind": "Role", "namespace": P, "name": "god", "body": {"rules": [{"apiGroups": ["*"], "resources": ["*"], "verbs": ["*"]}]}}, "grants a wildcard"),
    ({"verb": "apply", "kind": "RoleBinding", "namespace": P, "name": "all-view",
      "body": {"roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "view"},
               "subjects": [{"kind": "Group", "apiGroup": "rbac.authorization.k8s.io", "name": "system:authenticated"}]}}, "to everyone"),
])
async def test_a_server_side_apply_that_creates_an_rbac_object_is_rated_on_its_body(cluster, op, message):
    pa = await _pa(op)
    assert pa["categories"] == [f"apply:{op['kind']}"] and pa["risk_tier"] == "critical", pa["risks"]
    assert any(message in r["message"] and r["level"] == "critical" for r in pa["risks"])
    assert not any("could not be read" in r["message"] for r in pa["risks"])


async def test_an_rbac_apply_whose_object_cannot_be_read_keeps_the_fallback(cluster, monkeypatch):
    real = cluster.get_clean

    async def broken(kind, name, namespace=None, *args, **kwargs):
        if getattr(kind, "name", kind) == "RoleBinding":
            raise fx.api_error(403, "rolebindings is forbidden", "Forbidden")
        return await real(kind, name, namespace, *args, **kwargs)

    monkeypatch.setattr(cluster, "get_clean", broken)
    from k8s_agent.actions import kube_operations

    checked = {"operations": [{"verb": "patch", "patch_type": "apply", "kind": "RoleBinding", "apiVersion": "rbac.authorization.k8s.io/v1",
                               "namespace": P, "name": "bob-admin", "body": RB,
                               "resource": {"group": "rbac.authorization.k8s.io", "version": "v1", "plural": "rolebindings", "namespaced": True}}],
               "risks": [], "risk_tier": "medium", "operations_display": [{"index": 0}]}

    class Ctx:
        def tool(self, name):
            from k8s_agent.tools import kube_read
            return kube_read.kube_read

    await kube_operations._rate_rbac(Ctx(), checked)
    assert checked["risk_tier"] == "high" and any("could not be read" in r["message"] for r in checked["risks"])


def _namespace(name, **labels):
    return {"kind": "Namespace", "metadata": {"name": name, "uid": f"uid-ns-{name}", "labels": labels}}


async def test_a_cluster_scoped_delete_by_selector_that_matches_the_agent_touches_it(cluster, monkeypatch):
    cluster.objects["Namespace"] = [_namespace(P), _namespace("ari", scope="all"), _namespace("x1", scope="all", team="a"), _namespace("x2", scope="all", team="a")]
    whole = await _pa({"verb": "deletecollection", "kind": "Namespace", "options": {"labelSelector": "scope=all"}})
    assert whole["touches_agent_itself"] is True and whole["risk_tier"] == "critical"
    others = await _pa({"verb": "deletecollection", "kind": "Namespace", "options": {"labelSelector": "team=a"}})
    assert others["touches_agent_itself"] is False
    # More matches than are listed by name: what the rest holds cannot be told.
    monkeypatch.setattr(operations, "MAX_MATCHED", 1)
    unlisted = await _pa({"verb": "deletecollection", "kind": "Namespace", "options": {"labelSelector": "team=a"}})
    assert unlisted["touches_agent_itself"] is True


async def test_collection_touches_self_by_name_and_outside_the_agent_namespace():
    me = {"namespace": "ari", "names": ["ari-k8s-agent"]}
    op = {"verb": "deletecollection", "kind": "ClusterRole", "resource": {"group": "rbac.authorization.k8s.io", "namespaced": False}}
    assert operations.collection_touches_self(op, {"matched": [{"name": "ari-k8s-agent"}], "count": 1}, me)
    assert operations.collection_touches_self(op, {"matched": [{"name": "ari-k8s-agent-reader"}], "count": 1}, me)
    assert not operations.collection_touches_self(op, {"matched": [{"name": "view"}], "count": 1}, me)
    assert not operations.collection_touches_self(op, {"matched": [{"name": "ari-k8s-agent"}], "count": 1}, {"namespace": None, "names": []})
    namespaced = {**op, "kind": "Role", "resource": {"group": "rbac.authorization.k8s.io", "namespaced": True}}
    assert not operations.collection_touches_self(namespaced, {"matched": [], "count": 5}, me)


# ---------------------------------------------------------------- a delete by selector deletes what was approved


def _cm(name, uid=None, **labels):
    return {"kind": "ConfigMap", "metadata": {"name": name, "namespace": P, "uid": uid or f"uid-cm-{name}", "labels": labels}, "data": {"a": "1"}}


DELETE_X = {"verb": "deletecollection", "kind": "ConfigMap", "namespace": P, "options": {"labelSelector": "app=x", "propagationPolicy": "Background"}}


async def test_a_delete_by_selector_deletes_only_the_objects_that_were_approved(cluster):
    cluster.objects["ConfigMap"] = [_cm("c1", app="x"), _cm("c2", app="x"), _cm("keep", app="y")]
    pa = await _pa(DELETE_X)
    real = cluster.delete_clean

    async def racing(kind, name, namespace, dry_run, options=None, scrub=()):
        if not dry_run and name == "c1":
            # Between the approval's check and the deletes: c3 starts to match, c2 is replaced by another object.
            cluster.objects["ConfigMap"].append(_cm("c3", app="x"))
            next(c for c in cluster.objects["ConfigMap"] if c["metadata"]["name"] == "c2")["metadata"]["uid"] = "uid-cm-c2-new"
        return await real(kind, name, namespace, dry_run, options, scrub)

    cluster.delete_clean = racing
    cluster.deletes.clear()
    done = (await _apply(pa))["action_result"]
    assert not [c for c in cluster.collection_deletes if not c["dry_run"]]
    # The fake records a delete only once its uid precondition holds: c2's was refused (409).
    assert [(d["name"], d["options"]) for d in cluster.deletes] == [("c1", {"propagationPolicy": "Background", "preconditions": {"uid": "uid-cm-c1"}})]
    assert sorted(c["metadata"]["name"] for c in cluster.objects["ConfigMap"]) == ["c2", "c3", "keep"]
    result = done["operations"][0]
    assert result["outcome"] == "done" and result["result"]["deleted"] == 1
    assert result["result"]["skipped"] == [{"name": "c2", "why": "replaced by another object of that name"}]


async def test_a_delete_by_selector_that_fails_part_way_says_how_many_were_deleted(cluster):
    cluster.objects["ConfigMap"] = [_cm("c1", app="x"), _cm("c2", app="x")]
    pa = await _pa(DELETE_X)
    cluster.fail_on[("delete", "ConfigMap", "c2")] = fx.api_error(500, "etcd timeout", "InternalError")
    done = (await _apply(pa))["action_result"]
    result = done["operations"][0]
    assert done["status"] == "partially_applied" and result["outcome"] == "unknown" and result["sent"] is True
    assert "1 of 2 object(s) were deleted" in result["error"]
    # Refused before anything was deleted: nothing changed.
    cluster.objects["ConfigMap"] = [_cm("c1", app="x"), _cm("c2", app="x")]
    cluster.fail_on.clear()
    pa = await _pa(DELETE_X)
    cluster.fail_on[("delete", "ConfigMap", "c1")] = fx.api_error(403, "configmaps is forbidden", "Forbidden")
    with pytest.raises(StepRefused, match="Nothing was changed"):
        await _apply(pa)
    assert len(cluster.objects["ConfigMap"]) == 2


async def test_a_delete_by_selector_past_the_listed_matches_is_sent_as_one_selector_delete(cluster, monkeypatch):
    monkeypatch.setattr(operations, "MAX_MATCHED", 1)
    cluster.objects["ConfigMap"] = [_cm("c1", app="x"), _cm("c2", app="x")]
    pa = await _pa(DELETE_X)
    cluster.deletes.clear()
    done = (await _apply(pa))["action_result"]
    sent = [c for c in cluster.collection_deletes if not c["dry_run"]]
    assert done["status"] == "succeeded" and len(sent) == 1 and sent[0]["label_selector"] == "app=x" and cluster.deletes == []


# ---------------------------------------------------------------- the check of the result after a write


def _deployment_op(body):
    return {"verb": "create", "kind": "Deployment", "apiVersion": "apps/v1", "namespace": P, "name": "web",
            "resource": {"group": "apps", "version": "v1", "plural": "deployments", "namespaced": True}, "body": body}


def _resources(cpu, memory):
    return {"spec": {"template": {"spec": {"containers": [{"name": "app", "resources": {"requests": {"cpu": cpu, "memory": memory}}}]}}}}


async def test_a_quantity_the_api_server_wrote_another_way_is_the_same_value():
    live = {"metadata": {"name": "web", "creationTimestamp": "2026-12-14T00:00:00Z", "generation": 1}, **_resources("500m", "1Gi")}
    body = {"metadata": {"name": "web", "creationTimestamp": None, "generation": None}, **_resources("0.5", "1024Mi")}
    assert kube_operations._check(_deployment_op(body), {"exists": False}, {"exists": True, "uid": "u", "object": live}) == {"ok": True, "state": "present"}
    other = kube_operations._check(_deployment_op(_resources("600m", "1Gi")), {"exists": False}, {"exists": True, "uid": "u", "object": live})
    assert other["ok"] is False and other["differs"] == ["spec.template.spec.containers[app].resources.requests.cpu"]


@pytest.mark.parametrize("path, quantity", [
    ("spec.template.spec.containers[app].resources.limits.memory", True),
    ("spec.resources.requests.storage", True),
    ("spec.hard.requests.ephemeral-storage", True),
    ("spec.hard.pods", True),
    ("status.capacity.cpu", True),
    ("spec.limits[0].defaultRequest.cpu", True),
    ("spec.overhead.podFixed.memory", True),
    ("spec.template.spec.volumes[cache].emptyDir.sizeLimit", True),
    ("spec.metrics[0].resource.target.averageValue", True),
    ("metadata.labels.size", False),
    ("metadata.annotations.limits", False),
    ("data.max", False),
    ("spec.replicas", False),
    ("spec.template.spec.containers[app].env[SIZE].value", False),
])
async def test_only_fields_that_hold_quantities_are_compared_as_quantities(path, quantity):
    assert kube_operations._holds_quantity(path) is quantity


async def test_labels_and_data_are_compared_literally():
    op = {"verb": "create", "kind": "ConfigMap", "apiVersion": "v1", "namespace": P, "name": "c",
          "resource": {"group": "", "version": "v1", "plural": "configmaps", "namespaced": True},
          "body": {"metadata": {"labels": {"size": "1.0"}, "annotations": {"replicas": "1k"}}, "data": {"limit": "1000", "ratio": "0.5"}}}
    live = {"metadata": {"labels": {"size": "1"}, "annotations": {"replicas": "1000"}}, "data": {"limit": "1k", "ratio": "500m"}}
    out = kube_operations._check(op, {"exists": False}, {"exists": True, "uid": "u", "object": live})
    assert out["ok"] is False and sorted(out["differs"]) == ["data.limit", "data.ratio", "metadata.annotations.replicas", "metadata.labels.size"]


async def test_a_json_patch_that_writes_approved_into_a_condition_field_counts_as_an_approval():
    def op(body):
        return {"verb": "patch", "kind": "CertificateSigningRequest", "subresource": "approval", "patch_type": "json", "body": body}

    # A scalar written into an existing condition's type cannot be told apart from an approval: it counts.
    assert operations.approves_certificate(op([{"op": "replace", "path": "/status/conditions/0/type", "value": "Approved"}]))
    assert operations.approves_certificate(op([{"op": "replace", "path": "/status/conditions/0/status", "value": "True"}]))
    assert operations.approves_certificate(op([{"op": "remove", "path": "/status/conditions/0"}]))
    assert operations.approves_certificate(op([{"op": "add", "path": "/status/conditions/-", "value": {"type": "Approved", "status": "True"}}]))
    assert operations.approves_certificate(op(["not a step"]))
    # The whole document, a malformed pointer, or a "from" under /status count; an Approved value counts anywhere.
    assert operations.approves_certificate(op([{"op": "replace", "path": "", "value": {"status": {"conditions": [{"type": "Approved"}]}}}]))
    assert operations.approves_certificate(op([{"op": "replace", "path": "", "value": {"spec": {}}}]))
    assert operations.approves_certificate(op([{"op": "replace", "path": "status/conditions/0/type", "value": "Approved"}]))
    assert operations.approves_certificate(op([{"op": "add", "path": "/metadata/annotations/x", "value": {"type": "Approved"}}]))
    assert operations.approves_certificate(op([{"op": "move", "from": "/status/conditions/0", "path": "/metadata/x"}]))
    # A move or copy into /status counts even when it carries a harmless-looking value it never writes.
    assert operations.approves_certificate(op([{"op": "copy", "from": "/metadata/x", "path": "/status/conditions/-", "value": {"type": "Denied"}}]))
    assert operations.approves_certificate(op([{"op": "move", "from": "/metadata/x", "path": "/status/conditions/-", "value": {"type": "Denied"}}]))
    assert operations.approves_certificate(op([{"op": "remove", "path": "/status/conditions/0", "value": {"type": "Denied"}}]))
    assert operations.approves_certificate(op([{"op": "merge", "path": "/metadata/x", "value": "y"}]))
    # A "from" on an add is not read by the API, so it does not count.
    assert not operations.approves_certificate(op([{"op": "add", "path": "/metadata/labels/x", "from": "/status", "value": "y"}]))
    assert not operations.approves_certificate(op([{"op": "add", "path": "/metadata/labels/x", "value": "y"}]))
    # A denial, written whole, is not an approval.
    assert not operations.approves_certificate(op([{"op": "add", "path": "/status/conditions/-", "value": {"type": "Denied", "status": "True", "reason": "x"}}]))
    assert not operations.approves_certificate(op([{"op": "replace", "path": "/status", "value": {"conditions": [{"type": "Denied", "status": "True"}]}}]))
    assert not operations.approves_certificate(op([{"op": "test", "path": "/metadata/uid", "value": "u"}]))


# ---------------------------------------------------------------- finalizers


def _held(cluster, *finalizers, deleting=False):
    obj = {"kind": "ConfigMap", "metadata": {"name": "held", "namespace": P, "uid": "uid-held", "finalizers": list(finalizers)}, "data": {"a": "1"}}
    if deleting:
        obj["metadata"]["deletionTimestamp"] = fx.iso(5)
    cluster.objects.setdefault("ConfigMap", []).append(obj)


def _held_op(verb="patch", **fields):
    return {"verb": verb, "kind": "ConfigMap", "namespace": P, "name": "held", **fields}


@pytest.mark.parametrize("op", [
    _held_op(patch_type="merge", body={"metadata": {"finalizers": None}}),
    _held_op(patch_type="merge", body={"metadata": {"finalizers": []}}),
    _held_op(patch_type="merge", body={"metadata": {"finalizers": ["b.io/two"]}}),
    _held_op(patch_type="strategic", body={"metadata": {"$deleteFromPrimitiveList/finalizers": ["a.io/one"]}}),
    _held_op(patch_type="json", body=[{"op": "remove", "path": "/metadata/finalizers"}]),
    _held_op(patch_type="json", body=[{"op": "remove", "path": "/metadata/finalizers/0"}]),
    _held_op(patch_type="json", body=[{"op": "replace", "path": "/metadata/finalizers", "value": ["b.io/two"]}]),
    _held_op("update", body={"metadata": {"name": "held", "namespace": P}, "data": {"a": "1"}}),
])
@pytest.mark.parametrize("deleting", [False, True])
async def test_taking_finalizers_off_is_high_and_not_reversible(cluster, op, deleting):
    _held(cluster, "a.io/one", "b.io/two", deleting=deleting)
    pa = await _pa(op)
    assert pa["risk_tier"] == "high" and pa["reversible"] is False
    assert pa["operations_display"][0]["risk_tier"] == "high" and pa["operations_display"][0]["reversible"] is False
    assert any("a.io/one" in r["message"] for r in pa["risks"])
    assert any("already being deleted" in r["message"] for r in pa["risks"]) is deleting


@pytest.mark.parametrize("op", [
    _held_op(patch_type="merge", body={"data": {"a": "2"}}),
    _held_op(patch_type="merge", body={"metadata": {"labels": {"x": "y"}}}),
    _held_op(patch_type="merge", body={"metadata": {"finalizers": ["a.io/one", "c.io/three"]}}),
    _held_op(patch_type="strategic", body={"metadata": {"finalizers": ["c.io/three"]}}),
    _held_op(patch_type="json", body=[{"op": "add", "path": "/metadata/finalizers/-", "value": "c.io/three"}]),
    _held_op("update", body={"metadata": {"name": "held", "namespace": P, "finalizers": ["a.io/one"]}, "data": {"a": "2"}}),
])
async def test_a_write_that_keeps_the_finalizers_is_rated_as_before(cluster, op):
    _held(cluster, "a.io/one")
    pa = await _pa(op)
    assert not any("finalizer" in r["message"] for r in pa["risks"]) and pa["reversible"] is True


async def test_finalizing_a_namespace_is_not_reversible(cluster):
    pa = await _pa({"verb": "update", "kind": "Namespace", "name": P, "subresource": "finalize", "body": {"metadata": {"name": P}, "spec": {"finalizers": []}}})
    assert pa["risk_tier"] in ("high", "critical") and pa["reversible"] is False and any("finalizers" in r["message"] for r in pa["risks"])


# ---------------------------------------------------------------- a pod template in any kind


def _op_of(kind, group, body, patch_type=None, verb="create"):
    return {"verb": verb, "kind": kind, "name": "x", "namespace": P, "resource": {"group": group}, "body": body, "patch_type": patch_type}


_TEMPLATE = {"spec": {"hostNetwork": True, "serviceAccountName": "builder", "containers": [
    {"name": "a", "image": "a:1", "securityContext": {"privileged": True}, "env": [{"name": "X", "valueFrom": {"secretKeyRef": {"name": "s", "key": "k"}}}]}]}}


@pytest.mark.parametrize("kind, group, body", [
    ("ReplicationController", "", {"spec": {"template": _TEMPLATE}}),
    ("Rollout", "argoproj.io", {"spec": {"template": _TEMPLATE}}),
    ("PodTemplate", "", {"template": _TEMPLATE}),
    ("ScaledJob", "keda.sh", {"spec": {"jobTargetRef": {"template": _TEMPLATE}}}),
])
async def test_a_pod_template_of_any_kind_is_rated(kind, group, body):
    facts = operations.template_facts(_op_of(kind, group, body))
    assert facts["touches_secrets"] is True and len(facts["reasons"]) == 4 == len(set(facts["reasons"])), facts
    plain = {"spec": {"template": {"spec": {"containers": [{"name": "a", "image": "a:1"}]}}}}
    assert operations.template_facts(_op_of(kind, group, plain)) == {"reasons": [], "touches_secrets": False}


async def test_a_partial_template_of_another_kind_is_rated():
    facts = operations.template_facts(_op_of("Rollout", "argoproj.io", {"spec": {"template": {"spec": {"hostPID": True}}}}, "merge", "patch"))
    assert facts["reasons"]
    step = {"op": "replace", "path": "/spec/template/spec/containers/0/securityContext", "value": {"privileged": True}}
    assert operations.template_facts(_op_of("Rollout", "argoproj.io", [step], "json", "patch"))["reasons"]
    # The same words outside a pod template say nothing about a pod.
    assert not operations.template_facts(_op_of("ConfigMap", "", [{"op": "add", "path": "/data/note", "value": "hostNetwork secretName"}], "json", "patch"))["reasons"]


@pytest.mark.parametrize("step, secret", [
    ({"op": "add", "path": "/spec/template/spec/volumes/-", "value": {"name": "v", "projected": {"sources": [{"secret": {"name": "db"}}]}}}, True),
    ({"op": "add", "path": "/spec/template/spec/volumes/0/projected/sources/-", "value": {"secret": {"name": "db"}}}, True),
    ({"op": "replace", "path": "/spec/template/spec/volumes/0/projected/sources", "value": [{"secret": {"name": "db"}}]}, True),
    ({"op": "replace", "path": "/spec/template/spec/volumes/0/projected/sources/0/secret/name", "value": "db"}, True),
    ({"op": "add", "path": "/spec/template/spec/volumes/-", "value": {"name": "v", "projected": {"sources": [{"configMap": {"name": "c"}}]}}}, False),
    ({"op": "remove", "path": "/spec/template/spec/volumes/0/projected/sources/0"}, False),
])
async def test_a_json_patch_that_projects_a_secret_touches_secrets(step, secret):
    assert operations.template_facts(_op_of("Deployment", "apps", [step], "json", "patch"))["touches_secrets"] is secret


@pytest.mark.parametrize("step, reason", [
    ({"op": "add", "path": "/spec/template/spec/serviceAccount", "value": "admin"}, "ServiceAccount the pods run as"),
    ({"op": "add", "path": "/spec/template/spec", "value": {"serviceAccount": "admin", "containers": []}}, "ServiceAccount the pods run as"),
    ({"op": "add", "path": "/spec/template/spec/containers/0/securityContext/capabilities/add/-", "value": "SYS_ADMIN"}, "capabilities.*SYS_ADMIN"),
    ({"op": "replace", "path": "/spec/template/spec/containers/0/securityContext", "value": {"capabilities": {"add": ["cap_net_admin"]}}}, "capabilities.*NET_ADMIN"),
    # A projected ServiceAccount token, a capability any container may have, and one taken away.
    ({"op": "add", "path": "/spec/template/spec/volumes/-", "value": {"name": "t", "projected": {"sources": [{"serviceAccountToken": {"path": "t"}}]}}}, None),
    ({"op": "add", "path": "/spec/template/spec/containers/0/securityContext/capabilities/add/-", "value": "NET_BIND_SERVICE"}, None),
    ({"op": "add", "path": "/spec/template/spec/containers/0/securityContext/capabilities/drop/-", "value": "ALL"}, None),
])
async def test_a_json_patch_that_raises_what_a_pod_may_do_is_rated(step, reason):
    reasons = operations.template_facts(_op_of("Deployment", "apps", [step], "json", "patch"))["reasons"]
    assert (len(reasons) == 1 and re.search(reason, reasons[0])) if reason else reasons == []


@pytest.mark.parametrize("added, strong", [(["SYS_ADMIN", "CHOWN"], "SYS_ADMIN"), (["ALL"], "ALL"), (["CAP_SYS_PTRACE"], "SYS_PTRACE"), (["NET_BIND_SERVICE", "CHOWN"], None), ([], None)])
async def test_linux_capabilities_beyond_the_baseline_are_rated(added, strong):
    container = {"name": "app", "securityContext": {"capabilities": {"add": added, "drop": ["ALL"]}}}
    body = {"spec": {"template": {"spec": {"containers": [container]}}}}
    reasons = operations.template_facts(_op_of("Deployment", "apps", body, "strategic", "patch"))["reasons"]
    assert reasons == ([f"it adds Linux capabilities to a container ({strong})"] if strong else [])


@pytest.mark.parametrize("meta, gone", [
    ({"$patch": "replace", "name": "checkout"}, ["example.com/a"]), ({"$retainKeys": ["name", "labels"], "labels": {"a": "b"}}, ["example.com/a"]),
    ({"$patch": "replace", "name": "checkout", "finalizers": ["example.com/a"]}, []), ({"labels": {"a": "b"}}, []), ({"finalizers": ["example.com/b"]}, []),
])
async def test_a_strategic_patch_that_replaces_the_metadata_takes_its_finalizers_off(cluster, meta, gone):
    op = _op_of("Deployment", "apps", {"metadata": meta}, "strategic", "patch")
    assert operations.removed_finalizers(op, {"metadata": {"name": "checkout", "finalizers": ["example.com/a"]}}) == gone
    if gone:
        next(d for d in cluster.objects["Deployment"] if d["metadata"]["name"] == "checkout")["metadata"]["finalizers"] = ["example.com/a"]
        pa = await _pa({"verb": "patch", "kind": "Deployment", "apiVersion": "apps/v1", "namespace": P, "name": "checkout", "patch_type": "strategic", "body": {"metadata": meta}})
        assert pa["risk_tier"] == "high" and pa["reversible"] is False and any("takes off the finalizer(s) example.com/a" in r["message"] for r in pa["risks"])
