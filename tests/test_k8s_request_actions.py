"""The request-level typed actions: `delete` (any kind), the `create_*` generators and `certificate_approve` /
`certificate_deny`, routed by `actions/request_level.py` when no workload-level typed action takes the request.

Each: the route (a gate-passing request reaches the spec, negations and reported speech do not, "other" goes generic),
a proposal with its guardrail metadata and per-kind risks, every refusal, real drift refused at approval, apply and
verification on the fake cluster, write errors and retries, and a planted canary (fx.CANARY, in a Secret, a pod's
args and a token the fake issues) that appears in no proposal, result, prompt or error.
"""

import asyncio
import base64
import json
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("kubernetes")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import k8s_fixtures as fx  # noqa: E402
from test_k8s_capabilities import ScriptedLLM, _change, _ctx, _resolved  # noqa: E402

from common.capabilities_base import StepRefused  # noqa: E402
from k8s_agent.actions import certificate, kube_operations, request_level  # noqa: E402
from k8s_agent.capabilities import apply_approved_change, propose_change  # noqa: E402
from k8s_agent.tools import kube_read, operations, read, rollout, sealing, typed_objects, write  # noqa: E402

KEY = "test-sealing-key-0123456789-abcdefghij"  # gitleaks:allow
NOTHING = {"find_workload": {"resolution": None, "candidates": []}}
LITERAL = "Lit3ral-Pa55-x9"


def _ns(name, finalizers=None):
    meta = {"name": name, "uid": f"uid-ns-{name}"}
    obj = {"kind": "Namespace", "metadata": meta, "spec": {"finalizers": ["kubernetes"]}, "status": {"phase": "Active"}}
    if finalizers:
        meta["finalizers"] = finalizers
    return obj


def _cm(name, namespace="shop", labels=None, data=None):
    return {"kind": "ConfigMap", "metadata": {"name": name, "namespace": namespace, "uid": f"uid-cm-{name}", "labels": labels or {}}, "data": data or {"mode": "a"}}


def _secret(name, values, namespace="shop"):
    data = {k: base64.b64encode(v.encode()).decode() for k, v in values.items()}
    return {"kind": "Secret", "type": "Opaque", "metadata": {"name": name, "namespace": namespace, "uid": f"uid-secret-{name}"}, "data": data}


def _csr(name, cn, orgs=(), signer="kubernetes.io/kube-apiserver-client", conditions=None, username="jane"):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn), *(x509.NameAttribute(NameOID.ORGANIZATION_NAME, o) for o in orgs)])
    pem = x509.CertificateSigningRequestBuilder().subject_name(subject).sign(key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM)
    return {
        "kind": "CertificateSigningRequest",
        "metadata": {"name": name, "uid": f"uid-csr-{name}"},
        "spec": {"request": base64.b64encode(pem).decode(), "signerName": signer, "usages": ["client auth"], "username": username, "groups": ["system:authenticated"]},
        "status": {"conditions": conditions or []},
    }


def _crb(name, role, groups=()):
    return {"kind": "ClusterRoleBinding", "metadata": {"name": name, "uid": f"uid-crb-{name}"},
            "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": role},
            "subjects": [{"kind": "Group", "apiGroup": "rbac.authorization.k8s.io", "name": g} for g in groups]}


EXTRA = [
    fx.api_resource("example.io", "v1", "widgets", "Widget"),
    fx.api_resource("storage.k8s.io", "v1", "storageclasses", "StorageClass", namespaced=False, short_names=("sc",)),
    fx.api_resource("scheduling.k8s.io", "v1", "priorityclasses", "PriorityClass", namespaced=False, short_names=("pc",)),
    fx.api_resource("", "v1", "resourcequotas", "ResourceQuota", short_names=("quota",)),
    fx.api_resource("policy", "v1", "poddisruptionbudgets", "PodDisruptionBudget", short_names=("pdb",)),
    fx.api_resource("networking.k8s.io", "v1", "ingresses", "Ingress", short_names=("ing",)),
    fx.api_resource("admissionregistration.k8s.io", "v1", "validatingwebhookconfigurations", "ValidatingWebhookConfiguration", namespaced=False),
]


@pytest.fixture
def cluster(monkeypatch):
    bare = fx.pod("debug")
    bare["metadata"].pop("ownerReferences", None)
    pv = {"kind": "PersistentVolume", "metadata": {"name": "pv-1", "uid": "uid-pv-1"},
          "spec": {"persistentVolumeReclaimPolicy": "Delete", "claimRef": {"namespace": "shop", "name": "data"}, "capacity": {"storage": "10Gi"}},
          "status": {"phase": "Bound"}}
    claim = fx.pvc("data")
    claim["spec"]["volumeName"] = "pv-1"
    crd = {"kind": "CustomResourceDefinition", "metadata": {"name": "widgets.example.io", "uid": "uid-crd-widgets"},
           "spec": {"group": "example.io", "scope": "Namespaced", "names": {"kind": "Widget", "plural": "widgets"},
                    "versions": [{"name": "v1", "served": True, "storage": True}]}}
    fake = fx.FakeClient(
        {
            "Namespace": [_ns("shop"), _ns("team-a"), _ns("ari")],
            "Deployment": [fx.deployment("checkout")],
            "ReplicaSet": [fx.replicaset("checkout", 3, template_hash=fx.TEMPLATE_HASH, replicas=2)],
            "Pod": [fx.pod("checkout-1"), fx.pod("checkout-2"), bare, fx.job_pod("report-1-abcde", "report-1"), fx.pod("team-a-1", namespace="team-a")],
            "ConfigMap": [_cm("app-config"), _cm("flags-1", labels={"app": "x"}), _cm("flags-2", labels={"app": "x"}), _cm("team-cm", namespace="team-a")],
            "Secret": [_secret("db-creds", {"password": fx.CANARY}), _secret("team-secret", {"k": fx.CANARY}, namespace="team-a")],
            "ServiceAccount": [{"kind": "ServiceAccount", "metadata": {"name": "builder", "namespace": "shop", "uid": "uid-sa-builder"}}],
            "PersistentVolumeClaim": [claim],
            "PersistentVolume": [pv],
            "CustomResourceDefinition": [crd],
            "Widget": [{"kind": "Widget", "metadata": {"name": f"w{i}", "namespace": ns, "uid": f"uid-w{i}"}} for i, ns in enumerate(("shop", "shop", "team-a"))],
            "ClusterRole": [{"kind": "ClusterRole", "metadata": {"name": "wide", "uid": "uid-cr-wide"}, "rules": [{"apiGroups": ["*"], "resources": ["*"], "verbs": ["*"]}]},
                            {"kind": "ClusterRole", "metadata": {"name": "view", "uid": "uid-cr-view"}, "rules": [{"apiGroups": [""], "resources": ["pods"], "verbs": ["get"]}]}],
            "ClusterRoleBinding": [_crb("admins", "cluster-admin", ["ops-admins"]), _crb("wide-binding", "wide", ["devs"])],
            "RoleBinding": [],
            "Role": [],
            "CertificateSigningRequest": [_csr("csr-plain", "jane"), _csr("csr-masters", "eve", ["system:masters"]),
                                          _csr("csr-ops", "bob", ["ops-admins"]), _csr("csr-system", "system:kube-scheduler"),
                                          _csr("csr-done", "amy", conditions=[{"type": "Approved", "status": "True"}])],
        },
    )
    fake.extra_resources = list(EXTRA)
    fake.auto_rollout = True
    for pod in fake.objects["Pod"]:
        pod["spec"]["containers"][0].setdefault("args", ["--token", fx.CANARY])
        for owner in pod["metadata"].get("ownerReferences") or []:
            owner["controller"] = True
    for module in (read, write, kube_read, typed_objects):
        monkeypatch.setattr(module, "get_client", lambda: fake)
    monkeypatch.setattr(rollout, "POLL_SECONDS", 0)
    monkeypatch.setattr(rollout, "STABILITY_SECONDS", 0)
    monkeypatch.setattr(typed_objects, "POLL_SECONDS", 0)
    monkeypatch.setattr(certificate, "ISSUE_WAIT_SECONDS", 0)
    monkeypatch.setenv(sealing.KEY_ENV, KEY)
    monkeypatch.setenv(operations.SELF_NAMESPACE_ENV, "ari")
    monkeypatch.setenv(operations.SELF_NAMES_ENV, "ari-k8s-agent")
    return fake


def _no_canary(*things):
    for thing in things:
        text = json.dumps(thing, default=str)
        assert fx.CANARY not in text and base64.b64encode(fx.CANARY.encode()).decode() not in text, "a planted secret value leaked"


async def _propose(prompt, *responses, results=NOTHING, options=None):
    llm = ScriptedLLM(*responses)
    result = await propose_change.run(_ctx("propose_change", prompt, results=results, llm=llm, options=options))
    _no_canary(result, *llm.prompts)
    return result, llm


async def _pending(prompt, action, results=NOTHING, **params):
    result, llm = await _propose(prompt, _change(action=action, params=params), results=results)
    assert "pending_action" in result, result
    return fx.a2a_round_trip(result["pending_action"]), llm


async def _apply(pa, attempt=1):
    result = await asyncio.wait_for(
        apply_approved_change.run(_ctx("apply_approved_change", "ok", params=pa, confirmed=True, attempt=attempt)), timeout=30
    )
    _no_canary(result)
    return result["action_result"]


async def _refused_at_apply(pa, match, attempt=1):
    with pytest.raises(StepRefused, match=match) as caught:
        await asyncio.wait_for(apply_approved_change.run(_ctx("apply_approved_change", "ok", params=pa, confirmed=True, attempt=attempt)), timeout=30)
    _no_canary(str(caught.value))


def _real(records):
    return [r for r in records if not r["dry_run"]]


def _has(cluster, kind, name):
    return any(o["metadata"]["name"] == name for o in cluster.objects.get(kind, []))


def _obj(cluster, kind, name):
    return next(o for o in cluster.objects.get(kind, []) if o["metadata"]["name"] == name)


def _guardrail(pa, categories, reversible, tier=None, secrets=False):
    assert pa["kubernetes_change"] is True and pa["categories"] == categories and pa["reversible"] is reversible
    assert pa["touches_secrets"] is secrets and isinstance(pa["touches_agent_itself"], bool)
    assert pa["targets"] and all({"apiVersion", "kind", "namespace", "name"} <= set(t) for t in pa["targets"])
    assert pa["operations_display"] and pa["dry_run"] and pa["created_at"]
    if tier:
        assert pa["risk_tier"] == tier, pa["risks"]


def _risk(pa, level, text):
    assert any(r["level"] == level and text in r["message"] for r in pa["risks"]), pa["risks"]


# ---------------------------------------------------------------- the route


@pytest.mark.asyncio
async def test_a_request_that_asks_for_a_delete_reaches_the_typed_spec(cluster):
    pa, llm = await _pending("delete configmap app-config in namespace shop", "delete", kind="configmap", names=["app-config"], namespace="shop")
    assert pa["action"] == "delete" and len(llm.prompts) == 1 and "- delete:" in llm.prompts[0] and "- create_" not in llm.prompts[0]
    _guardrail(pa, ["delete:ConfigMap"], False, tier="high")
    assert pa["targets"] == [{"apiVersion": "v1", "kind": "ConfigMap", "namespace": "shop", "name": "app-config"}]


@pytest.mark.parametrize("prompt", [
    "remove label app from pod checkout-1 in namespace shop",
    "remove env var FOO from deployment web",
    "remove the taint dedicated from node node-a",
    "Remove the dedicated taint from node node-a.",
    "remove the team label from deployment web in namespace shop",
    "remove user alice from rolebinding viewers in shop",
])
def test_a_removal_inside_an_object_is_not_a_delete(prompt):
    assert "delete" not in [s.name for s in request_level.offered(prompt)]


@pytest.mark.parametrize("prompt", [
    "delete the pods with label app=web in namespace shop",
    "delete all configmaps labelled team=old in namespace shop",
    "remove node node-a from the cluster",
    "delete the configmap taint-settings in namespace shop",
])
def test_a_delete_that_mentions_a_label_or_a_node_is_still_a_delete(prompt):
    assert "delete" in [s.name for s in request_level.offered(prompt)]


@pytest.mark.parametrize("prompt", [
    "don't delete configmap app-config",
    "why did the operator delete configmap app-config?",
    "please do not create namespace team-b",
    "never approve csr csr-plain",
])
@pytest.mark.asyncio
async def test_negations_and_reported_speech_do_not_reach_the_typed_specs(cluster, prompt):
    assert request_level.offered(prompt) == []
    result, llm = await _propose(prompt, 'OPERATIONS_JSON: {"none": true}')
    assert "refusal" in result and len(llm.prompts) == 1 and "CHANGE_JSON" not in llm.prompts[0]


@pytest.mark.asyncio
async def test_other_sends_the_request_the_generic_way(cluster):
    op = {"verb": "patch", "kind": "ConfigMap", "namespace": "shop", "name": "app-config", "body": {"data": {"mode": "b"}}}
    result, llm = await _propose("delete the mode key of configmap app-config", _change(action="other"), "OPERATIONS_JSON: " + json.dumps({"operations": [op]}))
    assert result["pending_action"]["action"] == "kube_operations" and len(llm.prompts) == 2


@pytest.mark.asyncio
async def test_a_workload_resolved_pod_delete_still_goes_to_delete_pod(cluster):
    result, llm = await _propose("delete pod checkout-1", _change(action="delete_pod", pod="checkout-1"), results=_resolved("checkout"))
    assert result["pending_action"]["action"] == "delete_pod" and len(llm.prompts) == 1


@pytest.mark.asyncio
async def test_a_request_level_delete_of_a_workloads_pod_goes_to_delete_pod(cluster):
    pa, _ = await _pending("delete pod checkout-1 in namespace shop", "delete", kind="pod", names=["checkout-1"], namespace="shop")
    assert pa["action"] == "delete_pod" and pa["workload"] == "checkout" and pa["pod_uid"]


@pytest.mark.asyncio
async def test_the_extraction_offers_only_the_specs_whose_gate_passes(cluster):
    _, llm = await _propose("create a service account builder2 in namespace shop", _change(action="none"), 'OPERATIONS_JSON: {"none": true}')
    offered = [line.split(":")[0][2:] for line in llm.prompts[0].splitlines() if line.startswith("- ")]
    assert offered == ["create_serviceaccount", "other", "none"]


# ---------------------------------------------------------------- delete


@pytest.mark.asyncio
async def test_a_namespace_delete_lists_what_goes_with_it_and_waits_until_it_is_gone(cluster):
    pa, _ = await _pending("delete namespace team-a", "delete", kind="namespace", names=["team-a"])
    _guardrail(pa, ["delete:Namespace"], False, tier="critical", secrets=False)
    _risk(pa, "critical", "Everything in namespace team-a is deleted with it: 1 ConfigMap, 1 Pod, 1 Secret, 1 Widget")
    [dry] = cluster.deletes
    assert dry["dry_run"] and dry["options"]["preconditions"] == {"uid": "uid-ns-team-a"}
    cluster.deletes.clear()
    done = await _apply(pa)
    [real] = _real(cluster.deletes)
    assert real["kind"] == "Namespace" and real["options"]["preconditions"] == {"uid": "uid-ns-team-a"}
    assert done["status"] == "succeeded" and not _has(cluster, "Namespace", "team-a")


@pytest.mark.asyncio
async def test_a_namespace_held_by_a_finalizer_is_reported_with_it(cluster):
    _obj(cluster, "Namespace", "team-a")["metadata"]["finalizers"] = ["example.io/cleanup"]
    pa, _ = await _pending("delete namespace team-a", "delete", kind="namespace", names=["team-a"])
    cluster.held.add(("Namespace", "team-a"))
    sealed = kube_operations.opened(pa)
    ops = sealed["operations"]
    await write.execute_operations(ops, sealed["snapshot"])
    outcome = await typed_objects.wait_deleted(ops, 0.05)
    assert outcome["status"] == "in_progress" and "example.io/cleanup" in outcome["detail"]
    [left] = outcome["left"]
    assert left["state"] == "terminating" and left["namespace_finalizers"] == ["kubernetes"]
    # Asked again while it is Terminating: refused as ineffective, with what holds it.
    result, _ = await _propose("delete namespace team-a", _change(action="delete", params={"kind": "namespace", "names": ["team-a"]}))
    assert "Already being deleted" in result["refusal"]["reason"] and "example.io/cleanup" in result["refusal"]["reason"]


@pytest.mark.asyncio
async def test_a_pvc_whose_volume_is_deleted_with_it_is_critical(cluster):
    pa, _ = await _pending("delete pvc data in namespace shop", "delete", kind="pvc", names=["data"], namespace="shop")
    _risk(pa, "critical", "PersistentVolume pv-1, whose reclaimPolicy is Delete: the volume and all data on it are deleted")
    _obj(cluster, "PersistentVolume", "pv-1")["spec"]["persistentVolumeReclaimPolicy"] = "Retain"
    pa, _ = await _pending("delete pvc data in namespace shop", "delete", kind="pvc", names=["data"], namespace="shop")
    _risk(pa, "high", "reclaimPolicy is Retain: the volume and its data are kept")
    assert not any("reclaimPolicy is Delete" in r["message"] for r in pa["risks"])


@pytest.mark.asyncio
async def test_a_pv_bound_to_a_claim_is_critical(cluster):
    pa, _ = await _pending("delete pv pv-1", "delete", kind="pv", names=["pv-1"])
    _guardrail(pa, ["delete:PersistentVolume"], False, tier="critical")
    _risk(pa, "critical", "bound to claim shop/data")
    assert pa["targets"][0]["namespace"] is None


@pytest.mark.asyncio
async def test_a_crd_delete_counts_its_custom_resources(cluster):
    pa, _ = await _pending("delete crd widgets.example.io", "delete", kind="crd", names=["widgets.example.io"])
    _risk(pa, "critical", "Every Widget (3, in 2 namespace(s)) is deleted with it")


@pytest.mark.asyncio
async def test_rbac_deletes_are_critical_with_who_loses_what(cluster):
    pa, _ = await _pending("delete clusterrole wide", "delete", kind="clusterrole", names=["wide"])
    _risk(pa, "critical", "ClusterRoleBinding wide-binding")
    pa, _ = await _pending("delete clusterrolebinding admins", "delete", kind="clusterrolebinding", names=["admins"])
    _risk(pa, "critical", "Group ops-admins lose(s) ClusterRole cluster-admin")


@pytest.mark.asyncio
async def test_pods_without_a_workload_are_deleted_here_as_high(cluster):
    pa, _ = await _pending("delete pod debug in namespace shop", "delete", kind="pod", names=["debug"], namespace="shop")
    assert pa["action"] == "delete"
    _risk(pa, "high", "nothing recreates it")
    pa, _ = await _pending("delete pod report-1-abcde in namespace shop", "delete", kind="pod", names=["report-1-abcde"], namespace="shop")
    _risk(pa, "high", "Job report-1 controls Pod shop/report-1-abcde and recreates it")


@pytest.mark.asyncio
async def test_a_selector_delete_names_each_object_and_a_large_one_is_a_collection(cluster, monkeypatch):
    pa, _ = await _pending("delete configmaps app=x in namespace shop", "delete", kind="configmaps", label_selector="app=x", namespace="shop")
    assert [t["name"] for t in pa["targets"]] == ["flags-1", "flags-2"] and pa["verbs"] == ["delete"]
    done = await _apply(pa)
    assert done["status"] == "succeeded" and not _has(cluster, "ConfigMap", "flags-1") and not _has(cluster, "ConfigMap", "flags-2")
    monkeypatch.setattr(operations, "MAX_OPERATIONS", 1)
    cluster.objects["ConfigMap"] += [_cm("bulk-1", labels={"app": "y"}), _cm("bulk-2", labels={"app": "y"})]
    pa, _ = await _pending("delete configmaps app=y in namespace shop", "delete", kind="configmaps", label_selector="app=y", namespace="shop")
    assert pa["categories"] == ["deletecollection:ConfigMap"] and any("deleted as one collection" in n for n in pa["notes"])
    cluster.objects["ConfigMap"].append(_cm("bulk-3", labels={"app": "y"}))
    await _refused_at_apply(pa, "the selector of the ConfigMap delete now also matches bulk-3")


@pytest.mark.asyncio
async def test_a_kind_written_in_the_plural_is_stated_when_the_model_gives_its_singular(cluster):
    pa, _ = await _pending("delete all ConfigMaps labelled app=x in namespace shop", "delete", kind="ConfigMap", label_selector="app=x", namespace="shop")
    assert [t["name"] for t in pa["targets"]] == ["flags-1", "flags-2"] and pa["verbs"] == ["delete"]


@pytest.mark.asyncio
async def test_propagation_and_grace_period_come_from_the_request_in_the_body(cluster):
    prompt = "delete configmap app-config in namespace shop with propagation orphan and a grace period of 5 seconds"
    pa, _ = await _pending(prompt, "delete", kind="configmap", names=["app-config"], namespace="shop", propagation="Orphan",
                           propagation_quote="propagation orphan", grace_period_seconds=5, grace_period_quote="grace period of 5 seconds")
    [dry] = cluster.deletes
    assert dry["options"] == {"propagationPolicy": "Orphan", "gracePeriodSeconds": 5, "preconditions": {"uid": "uid-cm-app-config"}}
    assert any("Orphan" in n for n in pa["notes"])
    cluster.deletes.clear()
    await _apply(pa)
    [real] = _real(cluster.deletes)
    assert real["options"]["propagationPolicy"] == "Orphan" and real["options"]["gracePeriodSeconds"] == 5


def test_delete_options_go_in_the_body_with_dry_run_never_in_the_query():
    from k8s_agent.tools.client import Kube

    body = Kube._delete_body(True, {"propagationPolicy": "Foreground", "gracePeriodSeconds": 0, "preconditions": {"uid": "u"}})
    assert body["dryRun"] == ["All"] and body["propagationPolicy"] == "Foreground" and body["preconditions"] == {"uid": "u"}


@pytest.mark.parametrize("prompt,params,reason", [
    ("delete app-config", {"kind": "configmap", "names": ["app-config"]}, "Which kind of object"),
    ("delete configmap app-config", {"kind": "configmap", "names": ["app-confi"]}, "not written in the request"),
    ("delete configmap ghost in namespace shop", {"kind": "configmap", "names": ["ghost"], "namespace": "shop"}, "does not exist"),
    ("delete configmaps app=none in namespace shop", {"kind": "configmaps", "label_selector": "app=none", "namespace": "shop"}, "No ConfigMap"),
    ("delete gizmo g1 in namespace shop", {"kind": "gizmo", "names": ["g1"], "namespace": "shop"}, "serves no resource"),
    ("delete configmap app-config", {"kind": "configmap", "names": ["app-config"]}, "names no namespace"),
    ("delete configmap app-config in namespace shop", {"kind": "configmap", "names": ["app-config"], "namespace": "shop", "propagation": "Orphan",
                                                       "propagation_quote": "orphan"}, "propagation policy"),
    ("delete configmap app-config in namespace shop", {"kind": "configmap", "namespace": "shop"}, "not clear"),
])
@pytest.mark.asyncio
async def test_a_delete_that_is_not_stated_or_has_nothing_to_delete_is_refused(cluster, prompt, params, reason):
    result, _ = await _propose(prompt, _change(action="delete", params=params))
    assert reason in result["refusal"]["reason"], result
    assert not cluster.deletes


@pytest.mark.asyncio
async def test_a_target_made_again_or_already_gone_is_drift(cluster):
    pa, _ = await _pending("delete configmap app-config in namespace shop", "delete", kind="configmap", names=["app-config"], namespace="shop")
    _obj(cluster, "ConfigMap", "app-config")["metadata"]["uid"] = "uid-new"
    await _refused_at_apply(pa, "deleted and created again")
    cluster.objects["ConfigMap"] = [c for c in cluster.objects["ConfigMap"] if c["metadata"]["name"] != "app-config"]
    # Gone before this agent sent anything: someone else's delete, never reported as this agent's.
    await _refused_at_apply(pa, "someone else|no longer exists")
    assert not _real(cluster.deletes)


@pytest.mark.asyncio
async def test_a_delete_whose_write_fails_is_not_retried_and_a_retry_after_its_own_write_verifies(cluster):
    pa, _ = await _pending("delete configmap app-config in namespace shop", "delete", kind="configmap", names=["app-config"], namespace="shop")
    cluster.fail_on[("delete", "ConfigMap", "app-config")] = fx.api_error(503, "etcd unavailable", "ServiceUnavailable")
    await _refused_at_apply(pa, "not retried|still as it was")
    assert _has(cluster, "ConfigMap", "app-config")
    # A lost worker after the delete landed: the retry finds it gone and verifies instead of deleting again. A gone
    # object does not say who deleted it, so the retry does not claim it as this agent's.
    cluster.objects["ConfigMap"] = [c for c in cluster.objects["ConfigMap"] if c["metadata"]["name"] != "app-config"]
    again = await _apply(pa, attempt=2)
    assert again["status"] == "partially_applied" and "someone else did" in again["verification"]["detail"] and not _real(cluster.deletes)


@pytest.mark.asyncio
async def test_deleting_a_secret_touches_secrets_and_never_shows_it(cluster):
    pa, _ = await _pending("delete secret db-creds in namespace shop", "delete", kind="secret", names=["db-creds"], namespace="shop")
    _guardrail(pa, ["delete:Secret"], False, secrets=True)
    done = await _apply(pa)
    assert done["status"] == "succeeded"


@pytest.mark.asyncio
async def test_a_delete_in_the_agents_own_namespace_touches_the_agent_itself(cluster):
    cluster.objects["ConfigMap"].append(_cm("ari-k8s-agent", namespace="ari"))
    pa, _ = await _pending("delete configmap ari-k8s-agent in namespace ari", "delete", kind="configmap", names=["ari-k8s-agent"], namespace="ari")
    assert pa["touches_agent_itself"] is True and pa["risk_tier"] == "critical"


# ---------------------------------------------------------------- generators


@pytest.mark.asyncio
async def test_a_secret_from_literal_values_is_sealed_masked_and_created(cluster):
    prompt = f"kubectl create secret generic api-creds --from-literal=password={LITERAL} -n shop"
    pa, llm = await _pending(prompt, "create_secret", name="api-creds", namespace="shop", secret_type="generic",
                             data=[{"key": "password", "value": LITERAL}])
    _guardrail(pa, ["create:Secret"], True, secrets=True)
    assert pa["sealed_operations"].startswith("v1.") and "operations" not in pa
    shown = json.dumps(pa)
    assert LITERAL not in shown and base64.b64encode(LITERAL.encode()).decode() not in shown and "[SET len<16]" in shown
    done = await _apply(pa)
    assert LITERAL not in json.dumps(done) and done["status"] == "succeeded"
    created = _obj(cluster, "Secret", "api-creds")
    assert base64.b64decode(created["data"]["password"]).decode() == LITERAL


@pytest.mark.asyncio
async def test_a_secret_from_another_secrets_key_is_read_only_when_it_runs(cluster):
    prompt = "create secret generic copy in namespace shop with key password from secret db-creds key password"
    pa, _ = await _pending(prompt, "create_secret", name="copy", namespace="shop", secret_type="generic",
                           data=[{"key": "password", "from_secret": {"name": "db-creds", "key": "password"}}])
    assert cluster.secret_reads == [] and "$secretRef" in json.dumps(pa["operations_display"])
    done = await _apply(pa)
    assert cluster.secret_reads == [("shop", "db-creds", "password")] and done["status"] == "succeeded"
    assert base64.b64decode(_obj(cluster, "Secret", "copy")["data"]["password"]).decode() == fx.CANARY


@pytest.mark.asyncio
async def test_tls_and_docker_registry_secrets_are_built_as_kubectl_builds_them(cluster):
    prompt = "create secret docker-registry regcred --docker-server=registry.example --docker-username=bot --docker-password=" + LITERAL + " -n shop"
    pa, _ = await _pending(prompt, "create_secret", name="regcred", namespace="shop", secret_type="docker-registry", docker_server="registry.example",
                           docker_username="bot", docker_password=LITERAL)
    await _apply(pa)
    created = _obj(cluster, "Secret", "regcred")
    config = json.loads(base64.b64decode(created["data"][".dockerconfigjson"]))
    assert created["type"] == "kubernetes.io/dockerconfigjson" and config["auths"]["registry.example"]["password"] == LITERAL
    result, _ = await _propose("create secret tls site -n shop with tls.crt from secret db-creds key password",
                               _change(action="create_secret", params={"name": "site", "namespace": "shop", "secret_type": "tls",
                                                                        "data": [{"key": "tls.crt", "from_secret": {"name": "db-creds", "key": "password"}}]}))
    assert "tls.key" in result["refusal"]["reason"]


@pytest.mark.parametrize("value", ["[MASKED len<16 hmac=deadbeef]", "[REDACTED]"])
@pytest.mark.asyncio
async def test_a_mask_marker_written_back_is_refused(cluster, value):
    result, _ = await _propose(f"create secret generic back -n shop --from-literal=password={value}",
                               _change(action="create_secret", params={"name": "back", "namespace": "shop", "data": [{"key": "password", "value": value}]}))
    assert "masked or redacted" in result["refusal"]["reason"] and not _real(cluster.creates)


@pytest.mark.asyncio
async def test_a_value_not_written_in_the_request_is_refused_without_echoing_it(cluster):
    result, _ = await _propose("create secret generic api -n shop --from-literal=password=one",
                               _change(action="create_secret", params={"name": "api", "namespace": "shop", "data": [{"key": "password", "value": "invented-value"}]}))
    assert "not written in the request" in result["refusal"]["reason"] and "invented-value" not in json.dumps(result)


@pytest.mark.asyncio
async def test_an_existing_object_is_refused_unless_the_request_asks_to_replace_it(cluster):
    result, _ = await _propose("create configmap app-config -n shop --from-literal=mode=b",
                               _change(action="create_configmap", params={"name": "app-config", "namespace": "shop", "data": [{"key": "mode", "value": "b"}]}))
    assert "already exists" in result["refusal"]["reason"]
    pa, _ = await _pending("create configmap app-config -n shop with mode=b and replace the existing one", "create_configmap", name="app-config", namespace="shop",
                           data=[{"key": "mode", "value": "b"}])
    _guardrail(pa, ["update:ConfigMap"], False, tier="high")
    _risk(pa, "high", "replaced whole")
    done = await _apply(pa)
    assert done["status"] == "succeeded" and _obj(cluster, "ConfigMap", "app-config")["data"] == {"mode": "b"}


@pytest.mark.asyncio
async def test_an_object_created_by_someone_else_meanwhile_refuses_the_approval(cluster):
    pa, _ = await _pending("create namespace team-b", "create_namespace", name="team-b")
    _guardrail(pa, ["create:Namespace"], True)
    cluster.objects["Namespace"].append(_ns("team-b"))
    await _refused_at_apply(pa, "exists now")


@pytest.mark.asyncio
async def test_namespace_serviceaccount_and_configmap_are_created_and_verified(cluster):
    for prompt, action, params, kind in [
        ("create namespace team-b", "create_namespace", {"name": "team-b"}, "Namespace"),
        ("create serviceaccount deployer -n shop", "create_serviceaccount", {"name": "deployer", "namespace": "shop"}, "ServiceAccount"),
        ("create configmap flags -n shop --from-literal=beta=on", "create_configmap", {"name": "flags", "namespace": "shop", "data": [{"key": "beta", "value": "on"}]}, "ConfigMap"),
    ]:
        pa, _ = await _pending(prompt, action, **params)
        done = await _apply(pa)
        assert done["status"] == "succeeded" and _has(cluster, kind, params["name"]), done
        # A lost worker after its own create: the retry verifies the object instead of creating it again, and does
        # not claim it (an object does not say who created it).
        again = await _apply(pa, attempt=2)
        assert again["status"] == "partially_applied" and "someone else did" in again["verification"]["detail"]


@pytest.mark.asyncio
async def test_without_the_sealing_key_a_generator_is_refused(cluster, monkeypatch):
    monkeypatch.delenv(sealing.KEY_ENV)
    result, _ = await _propose("create namespace team-b", _change(action="create_namespace", params={"name": "team-b"}))
    assert result["refusal"]["sealing_key_missing"] is True


@pytest.mark.parametrize("prompt,params,level,text", [
    ("create clusterrole god --verb=* --resource=*", {"name": "god", "verbs": ["*"], "resources": ["*"]}, "critical", "wildcard"),
    ("create clusterrole binder --verb=bind,get --resource=clusterroles", {"name": "binder", "verbs": ["bind", "get"], "resources": ["clusterroles"]}, "critical", "bind"),
    ("create clusterrole reader --verb=get,list --resource=secrets", {"name": "reader", "verbs": ["get", "list"], "resources": ["secrets"]}, "high", "read Secrets"),
])
@pytest.mark.asyncio
async def test_rbac_roles_that_grant_wildcards_or_escalation_are_critical(cluster, prompt, params, level, text):
    pa, _ = await _pending(prompt, "create_clusterrole", **params)
    _risk(pa, level, text)
    assert pa["categories"] == ["create:ClusterRole"]


@pytest.mark.asyncio
async def test_a_role_resolves_each_resources_api_group(cluster):
    pa, _ = await _pending("create role deployer --verb=get,patch --resource=deployments,pods/log -n shop", "create_role", name="deployer",
                           namespace="shop", verbs=["get", "patch"], resources=["deployments", "pods/log"])
    rules = pa["operations_display"][0]["body"]["rules"]
    assert {"apiGroups": ["apps"], "resources": ["deployments"], "verbs": ["get", "patch"]} in rules
    assert {"apiGroups": [""], "resources": ["pods/log"], "verbs": ["get", "patch"]} in rules


@pytest.mark.parametrize("prompt,params,text", [
    ("create clusterrolebinding root --clusterrole=cluster-admin --user=jane", {"name": "root", "clusterrole": "cluster-admin", "users": ["jane"]}, "cluster-admin"),
    ("create clusterrolebinding open --clusterrole=view --group=system:authenticated", {"name": "open", "clusterrole": "view", "groups": ["system:authenticated"]}, "everyone"),
    ("create clusterrolebinding devs2 --clusterrole=wide --group=devs", {"name": "devs2", "clusterrole": "wide", "groups": ["devs"]}, "wildcard"),
])
@pytest.mark.asyncio
async def test_bindings_to_cluster_admin_to_everyone_or_to_a_wildcard_role_are_critical(cluster, prompt, params, text):
    pa, _ = await _pending(prompt, "create_clusterrolebinding", **params)
    _risk(pa, "critical", text)


@pytest.mark.asyncio
async def test_a_rolebinding_to_a_missing_role_says_it_grants_nothing_yet(cluster):
    pa, _ = await _pending("create rolebinding ci --role=builder --serviceaccount=shop:builder -n shop", "create_rolebinding", name="ci", namespace="shop",
                           role="builder", serviceaccounts=["shop:builder"])
    assert any("grants nothing until it does" in n for n in pa["notes"])
    assert pa["operations_display"][0]["body"]["subjects"] == [{"kind": "ServiceAccount", "namespace": "shop", "name": "builder"}]


@pytest.mark.asyncio
async def test_quota_priorityclass_pdb_service_ingress_cronjob_and_job_are_built_from_the_request(cluster):
    cases = [
        ("create quota team --hard=pods=10,requests.cpu=4 -n shop", "create_quota",
         {"name": "team", "namespace": "shop", "hard": [{"resource": "pods", "value": "10"}, {"resource": "requests.cpu", "value": "4"}]}, "medium", "go past these limits"),
        ("create priorityclass urgent --value=1000 --global-default", "create_priorityclass", {"name": "urgent", "value": 1000, "global_default": True}, "high", "global default"),
        ("create pdb web --selector=app=web --min-available=1 -n shop", "create_poddisruptionbudget",
         {"name": "web", "namespace": "shop", "selector": "app=web", "min_available": "1"}, "medium", "Evictions"),
        ("create service loadbalancer web --tcp=80:8080 -n shop", "create_service", {"name": "web", "namespace": "shop", "service_type": "loadbalancer", "tcp": ["80:8080"]},
         "high", "outside the cluster"),
        ('create ingress web --rule="shop.example.com/*=web:80" -n shop', "create_ingress", {"name": "web", "namespace": "shop", "rules": ["shop.example.com/*=web:80"]},
         "high", "shop.example.com/ -> web"),
        ('create cronjob nightly --image=busybox:1.36 --schedule="0 2 * * *" -n shop -- date', "create_cronjob",
         {"name": "nightly", "namespace": "shop", "image": ["busybox:1.36"], "schedule": "0 2 * * *", "command": ["date"]}, "medium", "0 2 * * *"),
        ("create job once --image=busybox:1.36 -n shop -- date", "create_job", {"name": "once", "namespace": "shop", "image": ["busybox:1.36"], "command": ["date"]}, "medium", "runs as soon"),
    ]
    for prompt, action, params, level, text in cases:
        pa, _ = await _pending(prompt, action, **params)
        _risk(pa, level, text)
        done = await _apply(pa)
        assert done["status"] == "succeeded", (action, done)
    assert _obj(cluster, "ResourceQuota", "team")["spec"]["hard"] == {"pods": "10", "requests.cpu": "4"}
    assert _obj(cluster, "Service", "web")["spec"]["ports"][0] == {"name": "80-8080", "port": 80, "targetPort": 8080, "protocol": "TCP"}
    ingress = _obj(cluster, "Ingress", "web")["spec"]["rules"][0]
    assert ingress["host"] == "shop.example.com" and ingress["http"]["paths"][0]["pathType"] == "Prefix"


@pytest.mark.asyncio
async def test_a_headless_service_takes_no_ports_and_an_ingress_path_is_kept_as_written(cluster):
    pa, _ = await _pending("create service clusterip db --clusterip=None -n shop", "create_service", name="db", namespace="shop", service_type="clusterip", headless=True)
    assert pa["operations_display"][0]["body"]["spec"] == {"type": "ClusterIP", "clusterIP": "None", "selector": {"app": "db"}}
    pa, _ = await _pending('create ingress web --rule="shop.example.com/api/=web:80" --rule="shop.example.com/img/*=web:80" -n shop', "create_ingress", name="web",
                           namespace="shop", rules=["shop.example.com/api/=web:80", "shop.example.com/img/*=web:80"])
    paths = [r["http"]["paths"][0] for r in pa["operations_display"][0]["body"]["spec"]["rules"]]
    assert [(p["path"], p["pathType"]) for p in paths] == [("/api/", "Exact"), ("/img/", "Prefix")]
    pa, _ = await _pending("create service nodeport web --tcp=80:8080 --node-port=30080 -n shop", "create_service", name="web", namespace="shop",
                           service_type="nodeport", tcp=["80:8080"], node_port=30080)
    assert pa["operations_display"][0]["body"]["spec"]["ports"][0]["nodePort"] == 30080


@pytest.mark.parametrize("prompt,offered", [
    ("create a cron job nightly in namespace shop", ["create_cronjob"]),
    ("create a job once in namespace shop", ["create_job"]),
    ("create a role binding x in namespace shop", ["create_rolebinding"]),
    ("create a cluster role binding x", ["create_clusterrolebinding"]),
    ("create a cluster role reader", ["create_clusterrole"]),
    ("create a role reader in namespace shop", ["create_role"]),
    ("create a service account builder in namespace shop", ["create_serviceaccount"]),
    ("create a service web in namespace shop", ["create_service"]),
])
def test_a_request_that_names_one_kind_is_offered_only_that_generator(prompt, offered):
    assert [s.name for s in request_level.offered(prompt) if s.name.startswith("create_")] == offered


@pytest.mark.asyncio
async def test_a_created_job_is_not_reversible_for_it_runs_at_once(cluster):
    pa, _ = await _pending("create job once --image=busybox:1.36 -n shop -- date", "create_job", name="once", namespace="shop", image=["busybox:1.36"], command=["date"])
    _guardrail(pa, ["create:Job"], False)
    pa, _ = await _pending('create cronjob nightly --image=busybox:1.36 --schedule="0 2 * * *" -n shop -- date', "create_cronjob", name="nightly", namespace="shop",
                           image=["busybox:1.36"], schedule="0 2 * * *", command=["date"])
    _guardrail(pa, ["create:CronJob"], True)


@pytest.mark.asyncio
async def test_a_deployment_is_created_and_its_rollout_verified(cluster):
    pa, _ = await _pending("create deployment web --image=registry.example/web:2 --replicas=2 -n shop", "create_deployment", name="web", namespace="shop",
                           image=["registry.example/web:2"], replicas=2)
    create = cluster.create

    async def create_and_roll_out(kind, namespace, body, dry_run, *args, **kwargs):
        answer = await create(kind, namespace, body, dry_run, *args, **kwargs)
        if not dry_run and fx._kind_name(kind) == "Deployment":
            cluster._roll_out(_obj(cluster, "Deployment", body["metadata"]["name"]))
        return answer

    cluster.create = create_and_roll_out
    body = pa["operations_display"][0]["body"]
    assert body["spec"]["replicas"] == 2 and body["spec"]["template"]["spec"]["containers"] == [{"name": "web", "image": "registry.example/web:2"}]
    done = await _apply(pa)
    assert done["status"] == "succeeded" and _obj(cluster, "Deployment", "web")["status"]["readyReplicas"] == 2, done


@pytest.mark.asyncio
async def test_a_job_from_a_cronjob_is_not_a_generator(cluster):
    assert [s.name for s in request_level.offered("kubectl create job manual --from=cronjob/report")] == []


@pytest.mark.asyncio
async def test_a_token_is_never_dry_run_and_never_shown(cluster):
    pa, _ = await _pending("create a token for serviceaccount builder -n shop with duration 1h", "create_token", name="builder", namespace="shop", duration="1h")
    assert not cluster.creates, "a dry run of a token request issues a real token"
    _guardrail(pa, ["create:ServiceAccount/token"], False, tier="high", secrets=True)
    assert any("Not dry-run" in n for n in pa["notes"]) and pa["operations_display"][0]["body"]["spec"] == {"expirationSeconds": 3600}
    done = await _apply(pa)
    [sent] = cluster.creates
    assert sent["subresource"] == "token" and not sent["dry_run"]
    assert done["status"] == "applied_unverified" and "[MASKED" in json.dumps(done["operations"])
    # A retried step cannot tell whether a token was already issued: nothing is sent again, and the result says
    # the earlier attempt may have issued it.
    again = await _apply(pa, attempt=2)
    assert again["status"] == "partially_applied" and "whether they were sent cannot be read from the cluster" in again["verification"]["detail"]
    assert [o["outcome"] for o in again["operations"]] == ["unknown"] and len(cluster.creates) == 1


@pytest.mark.asyncio
async def test_a_token_for_a_serviceaccount_that_does_not_exist_is_refused(cluster):
    result, _ = await _propose("create a token for serviceaccount ghost -n shop", _change(action="create_token", params={"name": "ghost", "namespace": "shop"}))
    assert "does not exist" in result["refusal"]["reason"]


# ---------------------------------------------------------------- certificates


@pytest.mark.asyncio
async def test_approving_a_plain_client_certificate_is_high_and_shows_who_asked(cluster):
    pa, _ = await _pending("approve csr csr-plain", "certificate_approve", names=["csr-plain"])
    _guardrail(pa, ["patch:CertificateSigningRequest/approval"], False, tier="high", secrets=True)
    [shown] = pa["before"]["requests"]
    assert shown["requester"] == "jane" and shown["signer"] == "kubernetes.io/kube-apiserver-client" and shown["usages"] == ["client auth"]
    assert shown["subject"].startswith("CN=jane; O=-")
    done = await _apply(pa)
    assert done["status"] == "succeeded"
    conditions = _obj(cluster, "CertificateSigningRequest", "csr-plain")["status"]["conditions"]
    assert [c["type"] for c in conditions] == ["Approved"]


@pytest.mark.parametrize("name,text", [
    ("csr-masters", "system:masters"),
    ("csr-ops", "ops-admins"),
    ("csr-system", "system:kube-scheduler"),
])
@pytest.mark.asyncio
async def test_approving_a_client_certificate_for_a_privileged_identity_is_critical(cluster, name, text):
    pa, _ = await _pending(f"approve csr {name}", "certificate_approve", names=[name])
    _risk(pa, "critical", text)


@pytest.mark.parametrize("name,orgs,signer,level,text", [
    ("csr-devs", ["devs"], "kubernetes.io/kube-apiserver-client", "critical", "ClusterRole wide, which grants a wildcard"),
    ("csr-viewers", ["viewers"], "kubernetes.io/kube-apiserver-client", "high", None),
    ("csr-kubelet", ["system:nodes"], "kubernetes.io/kube-apiserver-client-kubelet", "critical", "system:node:node-a"),
    ("csr-serving", ["system:nodes"], "kubernetes.io/kubelet-serving", "high", None),
])
@pytest.mark.asyncio
async def test_a_client_certificate_for_a_group_bound_to_a_wildcard_role_is_critical(cluster, name, orgs, signer, level, text):
    cn = "system:node:node-a" if "kubelet" in signer else "dave"
    cluster.objects["CertificateSigningRequest"].append(_csr(name, cn, orgs, signer=signer))
    cluster.objects["ClusterRoleBinding"].append(_crb("view-binding", "view", ["viewers"]))
    pa, _ = await _pending(f"approve csr {name}", "certificate_approve", names=[name])
    assert pa["risk_tier"] == level, pa["risks"]
    if text:
        _risk(pa, "critical", text)


def test_the_client_certificate_rating_is_one_function_for_every_caller():
    from k8s_agent.tools import client_certs

    bindings = [
        {"role_ref": {"kind": "ClusterRole", "name": "cluster-admin"}, "subjects": [{"kind": "Group", "name": "ops"}, {"kind": "User", "name": "root"}]},
        {"role_ref": {"kind": "ClusterRole", "name": "esc"}, "subjects": [{"kind": "Group", "name": "ci"}]},
        {"role_ref": {"kind": "ClusterRole", "name": "ro"}, "subjects": [{"kind": "Group", "name": "ro-group"}]},
        {"role_ref": {"kind": "Role", "name": "cluster-admin"}, "subjects": [{"kind": "Group", "name": "ns-only"}]},
    ]
    roles = {"esc": [{"apiGroups": [""], "resources": ["pods"], "verbs": ["escalate"]}], "ro": [{"apiGroups": [""], "resources": ["pods"], "verbs": ["get"]}]}
    privileged = client_certs.privileged_subjects(bindings, roles)
    assert privileged == {"groups": {"ops": "cluster-admin", "ci": "esc"}, "users": {"root": "cluster-admin"}}
    client = "kubernetes.io/kube-apiserver-client"
    risks = client_certs.client_certificate_risks("csr x", client, {"common_name": ["root"], "organizations": ["ci", "ro-group"]}, privileged)
    assert [r["level"] for r in risks] == ["critical", "critical"]
    assert client_certs.client_certificate_risks("csr x", client, {"common_name": ["amy"], "organizations": ["ro-group", "ns-only"]}, privileged) == []
    assert client_certs.client_certificate_risks("csr x", "example.com/custom", {"common_name": ["root"]}, privileged) == []
    assert client_certs.client_certificate_risks("csr x", client, None, privileged, "unreadable")[0]["level"] == "critical"


@pytest.mark.asyncio
async def test_a_decided_request_is_refused_and_a_deny_is_final(cluster):
    result, _ = await _propose("approve csr csr-done", _change(action="certificate_approve", params={"names": ["csr-done"]}))
    assert "csr-done is Approved" in result["refusal"]["reason"]
    pa, _ = await _pending("kubectl certificate deny csr-plain", "certificate_deny", names=["csr-plain"])
    _guardrail(pa, ["patch:CertificateSigningRequest/approval"], False)
    done = await _apply(pa)
    assert done["status"] == "succeeded" and _obj(cluster, "CertificateSigningRequest", "csr-plain")["status"]["conditions"][0]["type"] == "Denied"


@pytest.mark.asyncio
async def test_a_request_decided_by_someone_else_after_the_proposal_refuses_the_approval(cluster):
    pa, _ = await _pending("approve csr csr-plain", "certificate_approve", names=["csr-plain"])
    _obj(cluster, "CertificateSigningRequest", "csr-plain")["status"]["conditions"] = [{"type": "Denied", "status": "True"}]
    await _refused_at_apply(pa, "approved, denied or failed by someone else")


@pytest.mark.asyncio
async def test_a_certificate_request_not_named_in_the_request_is_refused(cluster):
    result, _ = await _propose("approve the pending csr", _change(action="certificate_approve", params={"names": ["csr-plain"]}))
    assert "not named in the request" in result["refusal"]["reason"]


# ---------------------------------------------------------------- what comes back with the confirmation


@pytest.mark.parametrize("tamper,match", [
    (lambda pa: pa.update(operations=[{"verb": "delete", "apiVersion": "v1", "kind": "ConfigMap", "namespace": "shop", "name": "flags-1"}]), None),
    (lambda pa: pa.update(targets=[{"apiVersion": "v1", "kind": "ConfigMap", "namespace": "shop", "name": "flags-1"}]), "targets shown"),
    (lambda pa: pa.pop("sealed_operations"), "no sealed operations"),
    (lambda pa: pa.pop("operations_digest"), "no sealed operations"),
    (lambda pa: pa.update(id="another-id"), "not sealed by this worker for this proposal"),
])
@pytest.mark.asyncio
async def test_a_confirmation_whose_operations_were_changed_on_the_way_is_refused(cluster, tamper, match):
    pa, _ = await _pending("delete configmap app-config in namespace shop", "delete", kind="configmap", names=["app-config"], namespace="shop")
    tamper(pa)
    if match is None:
        # Plain operations beside the seal are never read: what runs is the sealed delete of app-config.
        done = await _apply(pa)
        assert [d["name"] for d in _real(cluster.deletes)] == ["app-config"] and _has(cluster, "ConfigMap", "flags-1"), done
        return
    await _refused_at_apply(pa, match)
    assert not _real(cluster.deletes) and _has(cluster, "ConfigMap", "app-config")


@pytest.mark.asyncio
async def test_another_proposals_seal_is_refused(cluster):
    first, _ = await _pending("delete configmap app-config in namespace shop", "delete", kind="configmap", names=["app-config"], namespace="shop")
    second, _ = await _pending("delete configmap flags-1 in namespace shop", "delete", kind="configmap", names=["flags-1"], namespace="shop")
    first.update(sealed_operations=second["sealed_operations"], operations_digest=second["operations_digest"])
    await _refused_at_apply(first, "not sealed by this worker for this proposal")
    assert not _real(cluster.deletes)


@pytest.mark.asyncio
async def test_a_delete_that_lands_for_some_targets_only_is_partially_applied(cluster):
    pa, _ = await _pending("delete configmaps app=x in namespace shop", "delete", kind="configmaps", label_selector="app=x", namespace="shop")
    cluster.fail_on[("delete", "ConfigMap", "flags-2")] = fx.api_error(403, "forbidden", "Forbidden")
    done = await _apply(pa)
    assert done["status"] == "partially_applied" and "flags-2" in done["verification"]["detail"], done
    assert done["applied"] == {"done": 1, "failed": 1, "unknown": 0, "not_run": 0}
    assert not _has(cluster, "ConfigMap", "flags-1") and _has(cluster, "ConfigMap", "flags-2")


@pytest.mark.asyncio
async def test_a_create_the_api_refuses_at_apply_changes_nothing_and_is_not_retried(cluster):
    pa, _ = await _pending("create namespace team-b", "create_namespace", name="team-b")
    cluster.fail_on[("create", "Namespace", "team-b")] = fx.api_error(403, "forbidden by policy", "Forbidden")
    await _refused_at_apply(pa, "not retried|still as it was")
    assert not _has(cluster, "Namespace", "team-b")


@pytest.mark.asyncio
async def test_an_apply_after_the_approval_window_is_refused(cluster, monkeypatch):
    pa, _ = await _pending("create namespace team-b", "create_namespace", name="team-b")
    monkeypatch.setattr(apply_approved_change, "DEFAULT_PROPOSAL_MAX_AGE_HOURS", 1e-9)
    await _refused_at_apply(pa, "an approval stays valid")
    assert not _has(cluster, "Namespace", "team-b")



@pytest.mark.asyncio
async def test_a_created_at_changed_on_the_way_is_refused(cluster):
    pa, _ = await _pending("delete configmap app-config in namespace shop", "delete", kind="configmap", names=["app-config"], namespace="shop")
    pa["created_at"] = "2099-01-01T00:00:00+00:00"
    await _refused_at_apply(pa, "created_at is not the one it was sealed with")
    assert not _real(cluster.deletes)


@pytest.mark.asyncio
async def test_more_named_objects_than_one_proposal_deletes_are_refused_never_widened(cluster, monkeypatch):
    monkeypatch.setattr(operations, "MAX_OPERATIONS", 1)
    result, _ = await _propose("delete configmap flags-1 flags-2 in namespace shop",
                               _change(action="delete", params={"kind": "configmap", "names": ["flags-1", "flags-2"], "namespace": "shop"}))
    assert "at most 1 named objects" in result["refusal"]["reason"] and not cluster.deletes and not cluster.collection_deletes


@pytest.mark.asyncio
async def test_a_request_level_delete_after_the_typed_extraction_declined_reaches_delete(cluster):
    llm = ScriptedLLM(_change(action="other"), _change(action="delete", params={"kind": "deployment", "names": ["checkout"], "namespace": "shop"}))
    result = await propose_change.run(_ctx("propose_change", "delete deployment checkout in namespace shop", results=_resolved("checkout"), llm=llm))
    assert result["pending_action"]["action"] == "delete" and result["pending_action"]["categories"] == ["delete:Deployment"]
    # The second call offers delete but not delete_pod, which the model already declined for this Deployment.
    assert "- delete:" in llm.prompts[1] and "- delete_pod:" not in llm.prompts[1]


@pytest.mark.parametrize("prompt,params,reason", [
    ("delete all in namespace shop", {"kind": "configmaps", "all": True, "namespace": "shop"}, "Which kind of object"),
    ("delete configmaps in namespace shop", {"kind": "configmaps", "all": True, "namespace": "shop"}, "not clear"),
    ("delete configmap app-config in namespace shop now", {"kind": "configmap", "names": ["app-config"], "namespace": "shop", "grace_period_seconds": 0,
                                                           "grace_period_quote": "now"}, "grace period"),
    ("delete podmetrics checkout-1 in namespace shop", {"kind": "podmetrics", "names": ["checkout-1"], "namespace": "shop"}, "does not serve delete"),
])
@pytest.mark.asyncio
async def test_more_delete_refusals(cluster, prompt, params, reason):
    result, _ = await _propose(prompt, _change(action="delete", params=params))
    assert reason in result["refusal"]["reason"], result


@pytest.mark.parametrize("prompt,action,params,reason", [
    ("create configmap -n shop", "create_configmap", {"name": "flags", "namespace": "shop"}, "name of the ConfigMap"),
    ("create configmap flags -n elsewhere", "create_configmap", {"name": "flags", "namespace": "other"}, "Namespace other"),
    ("create configmap flags", "create_configmap", {"name": "flags"}, "names none"),
    ("create configmap flags -n shop --from-literal=a=b", "create_configmap", {"name": "flags", "namespace": "shop", "data": [{"key": "a", "value": "c"}]}, "not written"),
    ("create secret opaque api -n shop", "create_secret", {"name": "api", "namespace": "shop", "secret_type": "opaque"}, "Secret type"),
    ("create secret generic api -n shop --from-literal=password=x", "create_secret", {"name": "api", "namespace": "shop", "data": [{"key": "pwd", "value": "x"}]}, "Key pwd"),
    ("create secret docker-registry reg -n shop --docker-server=r.example", "create_secret",
     {"name": "reg", "namespace": "shop", "secret_type": "docker-registry", "docker_server": "r.example"}, "docker-registry Secret needs"),
    ("create secret generic api -n shop with password from secret db-creds", "create_secret",
     {"name": "api", "namespace": "shop", "data": [{"key": "password", "from_secret": {"name": "db-creds", "key": "pass"}}]}, "is read from is not named"),
    ("create role r -n shop --verb=get", "create_role", {"name": "r", "namespace": "shop", "verbs": ["get"]}, "needs verbs and resources"),
    ("create role r -n shop --verb=fly --resource=pods", "create_role", {"name": "r", "namespace": "shop", "verbs": ["fly"], "resources": ["pods"]}, "not RBAC verbs"),
    ("create role r -n shop --verb=get --resource=gizmos", "create_role", {"name": "r", "namespace": "shop", "verbs": ["get"], "resources": ["gizmos"]}, "serves no resource"),
    ("create rolebinding b -n shop --role=r", "create_rolebinding", {"name": "b", "namespace": "shop", "role": "r"}, "at least one user"),
    ("create rolebinding b -n shop --role=r --serviceaccount=ci", "create_rolebinding", {"name": "b", "namespace": "shop", "role": "r", "serviceaccounts": ["ci"]}, "namespace:name"),
    ("create quota q -n shop", "create_quota", {"name": "q", "namespace": "shop"}, "at least one hard limit"),
    ("create priorityclass p", "create_priorityclass", {"name": "p", "value": 5}, "value written"),
    ("create priorityclass p --value=5 --preemption-policy=Sometimes", "create_priorityclass", {"name": "p", "value": 5, "preemption_policy": "Sometimes"}, "preemption policy"),
    ("create pdb p -n shop --selector=app!=web --min-available=1", "create_poddisruptionbudget",
     {"name": "p", "namespace": "shop", "selector": "app!=web", "min_available": "1"}, "equality label selector"),
    ("create deployment d -n shop --image=web", "create_deployment", {"name": "d", "namespace": "shop", "image": ["web:2"]}, "full image reference"),
    ("create deployment d -n shop --image=web:2 --replicas=3", "create_deployment", {"name": "d", "namespace": "shop", "image": ["web:2"], "replicas": 4}, "replicas or the port"),
    # A type nobody wrote is only ever ClusterIP, Kubernetes' own default; one the request writes is never replaced by it.
    ("create service svc -n shop --tcp=80", "create_service", {"name": "svc", "namespace": "shop", "service_type": "loadbalancer", "tcp": ["80"]}, "Service type"),
    ("create service nodeport svc -n shop --tcp=80", "create_service", {"name": "svc", "namespace": "shop", "service_type": "clusterip", "tcp": ["80"]}, "Service type"),
    ("create service clusterip svc -n shop", "create_service", {"name": "svc", "namespace": "shop", "service_type": "clusterip"}, "needs its ports"),
    ("create service externalname svc -n shop", "create_service", {"name": "svc", "namespace": "shop", "service_type": "externalname"}, "external name"),
    ("create service clusterip svc -n shop --tcp=80 --node-port=30080", "create_service",
     {"name": "svc", "namespace": "shop", "service_type": "clusterip", "tcp": ["80"], "node_port": 30080}, "node port"),
    ("create ingress i -n shop --rule=badrule", "create_ingress", {"name": "i", "namespace": "shop", "rules": ["badrule"]}, "host/path=service:port"),
    ("create ingress i -n shop", "create_ingress", {"name": "i", "namespace": "shop"}, "needs a rule"),
    ("create cronjob c -n shop --image=busybox:1.36", "create_cronjob", {"name": "c", "namespace": "shop", "image": ["busybox:1.36"]}, "schedule"),
    ("create job j -n shop --image=busybox:1.36 -- date", "create_job", {"name": "j", "namespace": "shop", "image": ["busybox:1.36"], "command": ["rm", "-rf"]}, "word for word"),
    ("create a token for serviceaccount builder -n shop for a while", "create_token", {"name": "builder", "namespace": "shop", "duration": "a while"}, "duration"),
    ("create a token for serviceaccount builder -n shop", "create_token", {"name": "builder", "namespace": "shop", "audiences": ["vault"]}, "audience"),
    ("create a token for serviceaccount builder -n shop --duration=5m", "create_token", {"name": "builder", "namespace": "shop", "duration": "5m"}, "less than 600 seconds"),
    ("create a token for serviceaccount builder -n shop --duration=0", "create_token", {"name": "builder", "namespace": "shop", "duration": "0"}, "less than 600 seconds"),
    ("create service nodeport svc -n shop --tcp=80:30080 --node-port=31000", "create_service",
     {"name": "svc", "namespace": "shop", "service_type": "nodeport", "tcp": ["80:30080"], "node_port": 30080}, "not written beside the node port"),
])
@pytest.mark.asyncio
async def test_every_generator_refusal(cluster, prompt, action, params, reason):
    result, _ = await _propose(prompt, _change(action=action, params=params))
    assert reason in result["refusal"]["reason"], result
    assert not _real(cluster.creates)


@pytest.mark.asyncio
async def test_an_unstated_service_type_is_cluster_ip(cluster):
    params = {"name": "web2", "namespace": "shop", "service_type": "clusterip", "tcp": ["80:8080"]}
    for given in (params, {**params, "service_type": None}):
        pa, _ = await _pending("Create a service web2 in namespace shop with port 80 going to port 8080", "create_service", **given)
        assert pa["action"] == "create_service" and pa["operations_display"][0]["body"]["spec"]["type"] == "ClusterIP"


@pytest.mark.parametrize("words", ["that routes to deployment checkout", "that targets the checkout deployment", "in front of deployment checkout"])
@pytest.mark.asyncio
async def test_a_service_for_a_named_workload_never_selects_by_its_own_name(cluster, words):
    """The selector would be app=web2, which no pod of checkout has: the generic way reads the workload's labels."""
    await _went_generic(f"Create a service web2 in namespace shop {words}, with port 80 going to port 8080", "create_service",
                        name="web2", namespace="shop", service_type="clusterip", tcp=["80:8080"])


@pytest.mark.parametrize("prompt,action,params,reason", [
    ("approve csr ghost", "certificate_approve", {"names": ["ghost"]}, "does not exist"),
    ("approve csr csr-plain", "certificate_approve", {"names": ["csr-plain"], "reason": "trust me"}, "reason is not written"),
])
@pytest.mark.asyncio
async def test_more_certificate_refusals(cluster, prompt, action, params, reason):
    result, _ = await _propose(prompt, _change(action=action, params=params))
    assert reason in result["refusal"]["reason"], result


@pytest.mark.asyncio
async def test_approving_a_denied_request_is_refused(cluster):
    _obj(cluster, "CertificateSigningRequest", "csr-plain")["status"]["conditions"] = [{"type": "Denied", "status": "True"}]
    result, _ = await _propose("approve csr csr-plain", _change(action="certificate_approve", params={"names": ["csr-plain"]}))
    assert "A denied request cannot be approved" in result["refusal"]["reason"]


@pytest.mark.asyncio
async def test_a_created_object_not_found_afterwards_is_applied_unverified(cluster):
    pa, _ = await _pending("create namespace team-b", "create_namespace", name="team-b")
    create = cluster.create

    async def create_then_lose(kind, namespace, body, dry_run, *args, **kwargs):
        answer = await create(kind, namespace, body, dry_run, *args, **kwargs)
        if not dry_run:
            cluster.objects["Namespace"] = [n for n in cluster.objects["Namespace"] if n["metadata"]["name"] != "team-b"]
        return answer

    cluster.create = create_then_lose
    done = await _apply(pa)
    assert done["status"] == "applied_unverified" and "Namespace team-b" in done["verification"]["detail"]


@pytest.mark.asyncio
async def test_an_approval_whose_condition_is_not_there_afterwards_is_applied_unverified(cluster):
    pa, _ = await _pending("approve csr csr-plain", "certificate_approve", names=["csr-plain"])
    patch = cluster.patch_clean

    async def patch_without_effect(kind, name, namespace, body, content_type, dry_run, subresource=None, *args, **kwargs):
        return await patch(kind, name, namespace, body, content_type, True, subresource, *args, **kwargs)

    cluster.patch_clean = patch_without_effect
    done = await _apply(pa)
    assert done["status"] == "applied_unverified" and "No Approved condition on: csr-plain" in done["verification"]["detail"]


@pytest.mark.asyncio
async def test_a_terminating_object_is_reported_with_fenced_conditions(cluster):
    namespace = _obj(cluster, "Namespace", "team-a")
    namespace["status"]["conditions"] = [{"type": "NamespaceContentRemaining", "status": "True", "message": "Some resources are remaining: widgets.example.io has 1"}]
    pa, _ = await _pending("delete namespace team-a", "delete", kind="namespace", names=["team-a"])
    cluster.held.add(("Namespace", "team-a"))
    sealed = kube_operations.opened(pa)
    ops = sealed["operations"]
    await write.execute_operations(ops, sealed["snapshot"])
    outcome = await typed_objects.wait_deleted(ops, 0)
    [condition] = outcome["left"][0]["conditions"]
    assert condition["type"] == "NamespaceContentRemaining" and condition["message"].startswith("<<<UNTRUSTED CLUSTER MESSAGE")



def _generic(op):
    return "OPERATIONS_JSON: " + json.dumps({"operations": [op]})


_RB_ADMIN = {"verb": "create", "apiVersion": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding", "namespace": "shop", "name": "ops-admin",
             "body": {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding", "metadata": {"name": "ops-admin", "namespace": "shop"},
                      "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "cluster-admin"},
                      "subjects": [{"kind": "User", "apiGroup": "rbac.authorization.k8s.io", "name": "mallory"}]}}
_ROLE_WILD = {"verb": "create", "apiVersion": "rbac.authorization.k8s.io/v1", "kind": "Role", "namespace": "shop", "name": "anything",
              "body": {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "Role", "metadata": {"name": "anything", "namespace": "shop"},
                       "rules": [{"apiGroups": [""], "resources": ["*"], "verbs": ["get"]}]}}
_ROLE_ESCALATE = {**_ROLE_WILD, "name": "escalator", "body": {**_ROLE_WILD["body"], "metadata": {"name": "escalator", "namespace": "shop"},
                                                            "rules": [{"apiGroups": ["rbac.authorization.k8s.io"], "resources": ["roles"], "verbs": ["escalate"]}]}}
_RB_ANON = {**_RB_ADMIN, "name": "anon", "body": {**_RB_ADMIN["body"], "metadata": {"name": "anon", "namespace": "shop"},
                                                 "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "view"},
                                                 "subjects": [{"kind": "User", "apiGroup": "rbac.authorization.k8s.io", "name": "system:anonymous"}]}}


@pytest.mark.parametrize("prompt,op,text", [
    ("apply a RoleBinding named ops-admin in namespace shop that gives user mallory the cluster-admin ClusterRole", _RB_ADMIN, "cluster-admin"),
    ("apply a Role named anything in namespace shop that may get every core resource", _ROLE_WILD, "wildcard"),
    ("apply a Role named escalator in namespace shop that may escalate roles", _ROLE_ESCALATE, "escalate"),
    ("apply a RoleBinding named anon in namespace shop that gives anonymous users the view ClusterRole", _RB_ANON, "system:anonymous"),
])
@pytest.mark.asyncio
async def test_generic_rbac_writes_are_rated_as_the_typed_generators_rate_them(cluster, prompt, op, text):
    assert request_level.offered(prompt) == []
    result, _ = await _propose(prompt, _generic(op))
    pa = result["pending_action"]
    assert pa["action"] == "kube_operations"
    _guardrail(pa, [f"create:{op['kind']}"], True, tier="critical")
    _risk(pa, "critical", text)


@pytest.mark.asyncio
async def test_approving_a_client_certificate_for_a_user_bound_to_cluster_admin_is_critical(cluster):
    cluster.objects["ClusterRoleBinding"].append({"kind": "ClusterRoleBinding", "metadata": {"name": "root", "uid": "uid-crb-root"},
        "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "cluster-admin"},
        "subjects": [{"kind": "User", "apiGroup": "rbac.authorization.k8s.io", "name": "root-admin"}]})
    cluster.objects["CertificateSigningRequest"].append(_csr("csr-root", "root-admin"))
    pa, _ = await _pending("approve csr csr-root", "certificate_approve", names=["csr-root"])
    assert pa["risk_tier"] == "critical"
    _risk(pa, "critical", "root-admin")



@pytest.mark.parametrize("prompt,delete", [
    ("remove container sidecar from deployment checkout in namespace shop", False),
    ("delete the volume data from statefulset db", False),
    ("remove port 8080 from service web in namespace shop", False),
    ("delete configmap app-config from namespace shop", True),
    ("remove pod debug from the cluster", True),
    ("delete pod debug from ns shop", True),
    ("delete configmap app-config from shop namespace", True),
    ("delete configmap app-config from the prod cluster", True),
])
def test_removing_something_from_a_named_object_is_not_a_delete_of_it(prompt, delete):
    assert ("delete" in [s.name for s in request_level.offered(prompt)]) is delete


@pytest.mark.parametrize("prompt,params", [
    # The kind and name belong to another change of the same request.
    ("delete pod debug in namespace shop and restart deployment checkout", {"kind": "deployment", "names": ["checkout"], "namespace": "shop"}),
    ("delete pod debug in namespace shop. Then scale deployment checkout to 3", {"kind": "deployment", "names": ["checkout"], "namespace": "shop"}),
])
@pytest.mark.asyncio
async def test_a_delete_takes_its_kind_and_names_from_its_own_clause(cluster, prompt, params):
    result, _ = await _propose(prompt, _change(action="delete", params=params))
    assert "the part of the request that asks for the delete" in result["refusal"]["reason"], result
    assert not cluster.deletes


@pytest.mark.asyncio
async def test_a_removal_from_a_resolved_deployment_never_becomes_its_delete(cluster):
    prompt = "remove container sidecar from deployment checkout in namespace shop"
    result, llm = await _propose(prompt, _change(action="other"),
                                 _change(action="delete", params={"kind": "deployment", "names": ["checkout"], "namespace": "shop"}),
                                 results=_resolved("checkout"))
    assert "pending_action" not in result or result["pending_action"]["categories"] != ["delete:Deployment"]
    assert not cluster.deletes



@pytest.mark.asyncio
async def test_a_delete_whose_first_attempt_failed_before_sending_never_claims_someone_elses_delete(cluster, monkeypatch):
    pa, _ = await _pending("delete configmap app-config in namespace shop", "delete", kind="configmap", names=["app-config"], namespace="shop")
    real = kube_read.observe_operations
    calls = {"n": 0}

    async def flaky(ops):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("reading the target failed: HTTP 503")
        return await real(ops)

    monkeypatch.setattr(kube_read, "observe_operations", flaky)
    # Not retried: a retry that found the ConfigMap gone could not tell this agent's delete from someone else's.
    await _refused_at_apply(pa, "before its first operation was sent")
    assert _has(cluster, "ConfigMap", "app-config")
    # Someone else deletes it; a retry (a lost worker) that finds it gone does not claim the delete as its own.
    cluster.objects["ConfigMap"] = [c for c in cluster.objects["ConfigMap"] if c["metadata"]["name"] != "app-config"]
    again = await _apply(pa, attempt=2)
    assert "already_at_target" not in again["applied"] and again["status"] == "partially_applied"
    assert again["operations"][0]["outcome"] == "unknown" and again["operations"][0]["now"]["exists"] is False
    assert "someone else did" in again["verification"]["detail"] and not _real(cluster.deletes)


@pytest.mark.asyncio
async def test_a_retried_approval_counts_only_its_own_condition_as_applied(cluster):
    pa, _ = await _pending("approve csr csr-plain", "certificate_approve", names=["csr-plain"])
    done = await _apply(pa)
    assert done["status"] == "succeeded"
    # A lost worker after its own approval: the condition it wrote (its reason and time) says it was this proposal.
    again = await _apply(pa, attempt=2)
    assert again["applied"]["already_at_target"] is True and again["status"] == "succeeded"
    # Approved by someone else instead: never claimed.
    pa, _ = await _pending("approve csr csr-ops", "certificate_approve", names=["csr-ops"])
    _obj(cluster, "CertificateSigningRequest", "csr-ops")["status"]["conditions"] = [{"type": "Approved", "status": "True", "reason": "KubectlApprove"}]
    again = await _apply(pa, attempt=2)
    assert "already_at_target" not in again["applied"] and again["status"] == "partially_applied"
    assert "someone else" in again["verification"]["detail"]



@pytest.mark.asyncio
async def test_set_selector_sees_every_pod_of_a_large_namespace_and_refuses_past_the_cap(cluster, monkeypatch):
    cluster.objects["Service"] = [{"kind": "Service", "metadata": {"name": "web", "namespace": "shop", "uid": "uid-svc-web"},
                                   "spec": {"type": "ClusterIP", "selector": {"app": "old"}, "ports": [{"port": 80}]}}]
    cluster.objects["Pod"] += [fx.pod(f"filler-{i:03d}", app="filler") for i in range(210)]
    cluster.objects["Pod"] += [fx.pod("web-new-1", app="web-v2"), fx.pod("web-new-2", app="web-v2")]
    prompt = "set selector of service web in namespace shop to app=web-v2"
    answer = _change(action="set_selector", params={"kind": "service", "name": "web", "namespace": "shop", "selector": [{"key": "app", "value": "web-v2"}]})
    result, _ = await _propose(prompt, answer)
    pa = result["pending_action"]
    assert pa["after"]["pods"] == ["web-new-1", "web-new-2"] and pa["check"]["pods"] == 2
    # Past what one listing holds, nothing is guessed from a part of it.
    monkeypatch.setattr(typed_objects, "MAX_MATCHED", 100)
    result, _ = await _propose(prompt, answer)
    assert "More than 100 Pod objects" in result["refusal"]["reason"], result



@pytest.mark.asyncio
async def test_a_collection_delete_whose_objects_a_controller_replaces_is_gone_not_left(cluster, monkeypatch):
    monkeypatch.setattr(operations, "MAX_OPERATIONS", 1)
    cluster.objects["ConfigMap"] += [_cm("bulk-1", labels={"app": "y"}), _cm("bulk-2", labels={"app": "y"})]
    pa, _ = await _pending("delete configmaps app=y in namespace shop", "delete", kind="configmaps", label_selector="app=y", namespace="shop")
    assert pa["categories"] == ["deletecollection:ConfigMap"]
    original = cluster.delete_collection

    async def delete_and_replace(kind, namespace, dry_run, *args, **kwargs):
        answer = await original(kind, namespace, dry_run, *args, **kwargs)
        if not dry_run:
            # A controller makes new ones at once: same labels, new uids. The approved objects are gone.
            cluster.objects["ConfigMap"] += [{**_cm(f"bulk-{i}", labels={"app": "y"}), "metadata": {**_cm(f"bulk-{i}", labels={"app": "y"})["metadata"], "uid": f"uid-new-{i}"}}
                                             for i in (1, 2)]
        return answer

    monkeypatch.setattr(cluster, "delete_collection", delete_and_replace)
    done = await _apply(pa)
    assert done["status"] == "succeeded", done



def _kustomization(cluster, prune=True, deletion_policy=None, entries=("ari_ari-k8s-agent_apps_Deployment", "_ari__Namespace")):
    cluster.extra_resources.append(fx.api_resource("kustomize.toolkit.fluxcd.io", "v1", "kustomizations", "Kustomization", short_names=("ks",)))
    spec = {"prune": prune, "interval": "10m", "path": "./platform", "sourceRef": {"kind": "GitRepository", "name": "repo"}}
    if deletion_policy:
        spec["deletionPolicy"] = deletion_policy
    cluster.objects["Kustomization"] = [{"apiVersion": "kustomize.toolkit.fluxcd.io/v1", "kind": "Kustomization",
        "metadata": {"name": "platform", "namespace": "flux-system", "uid": "uid-ks-platform", "generation": 1}, "spec": spec,
        "status": {"inventory": {"entries": [{"id": e, "v": "v1"} for e in entries]}}}]
    cluster.objects["Namespace"].append(_ns("flux-system"))


@pytest.mark.asyncio
async def test_deleting_a_kustomization_that_prunes_the_agent_touches_the_agent_and_says_what_goes(cluster):
    _kustomization(cluster)
    pa, _ = await _pending("delete kustomization platform in namespace flux-system", "delete", kind="kustomization", names=["platform"], namespace="flux-system")
    assert pa["touches_agent_itself"] is True and pa["risk_tier"] == "critical", pa["risks"]
    _risk(pa, "critical", "2 object(s) in its inventory")
    _risk(pa, "critical", "the agent")
    # The same delete written as a generic operation is rated the same.
    op = {"verb": "delete", "apiVersion": "kustomize.toolkit.fluxcd.io/v1", "kind": "Kustomization", "namespace": "flux-system", "name": "platform"}
    prompt = "get rid of the platform kustomization in flux-system"
    assert request_level.offered(prompt) == []
    result, _ = await _propose(prompt, "OPERATIONS_JSON: " + json.dumps({"operations": [op]}))
    pa = result["pending_action"]
    assert pa["action"] == "kube_operations" and pa["touches_agent_itself"] is True and pa["risk_tier"] == "critical"
    _risk(pa, "critical", "the agent")


@pytest.mark.asyncio
async def test_deleting_a_kustomization_that_orphans_its_objects_does_not_say_they_go(cluster):
    _kustomization(cluster, prune=False, entries=("shop_web_apps_Deployment",))
    pa, _ = await _pending("delete kustomization platform in namespace flux-system", "delete", kind="kustomization", names=["platform"], namespace="flux-system")
    assert pa["touches_agent_itself"] is False
    _risk(pa, "medium", "stay")


@pytest.mark.asyncio
async def test_counts_past_the_list_cap_say_so(cluster, monkeypatch):
    monkeypatch.setattr(typed_objects, "MAX_COUNTED", 1)
    cluster.objects["PersistentVolumeClaim"] += [fx.pvc("a"), fx.pvc("b")]
    for claim in cluster.objects["PersistentVolumeClaim"]:
        claim["spec"]["storageClassName"] = "fast"
    cluster.objects["StorageClass"] = [{"kind": "StorageClass", "metadata": {"name": "fast", "uid": "uid-sc-fast"}, "provisioner": "x"}]
    pa, _ = await _pending("delete storageclass fast", "delete", kind="storageclass", names=["fast"])
    _risk(pa, "critical", "1+ PVC(s) use")


@pytest.mark.asyncio
async def test_a_crds_resources_are_counted_at_a_served_version(cluster):
    crd = _obj(cluster, "CustomResourceDefinition", "widgets.example.io")
    # The storage version is no longer served: counting at it would fail.
    crd["spec"]["versions"] = [{"name": "v1alpha1", "served": False, "storage": True}, {"name": "v1", "served": True, "storage": False}]
    original = cluster.list_clean

    async def list_clean(kind, *args, **kwargs):
        if getattr(kind, "version", None) == "v1alpha1":
            raise fx.api_error(404, "the server could not find the requested resource", "NotFound")
        return await original(kind, *args, **kwargs)

    cluster.list_clean = list_clean
    found = await typed_objects.inspect_objects({"kind": "CustomResourceDefinition", "names": ["widgets.example.io"]})
    facts = found["objects"][0]["facts"]
    assert facts.get("resources") == 3 and "resources_error" not in facts, facts



@pytest.mark.parametrize("prompt,action,params,reason", [
    # Each value is written in the request, but beside another field than the one it lands on.
    (f"kubectl create secret generic db --from-literal=username=admin --from-literal=password={LITERAL} -n shop", "create_secret",
     {"name": "db", "namespace": "shop", "secret_type": "generic", "data": [{"key": "username", "value": LITERAL}, {"key": "password", "value": "admin"}]},
     "not written beside its key"),
    ("create configmap flags --from-literal=mode=fast --from-literal=level=debug -n shop", "create_configmap",
     {"name": "flags", "namespace": "shop", "data": [{"key": "mode", "value": "debug"}, {"key": "level", "value": "fast"}]}, "not written beside its key"),
    ("create quota team --hard=pods=10,requests.cpu=4 -n shop", "create_quota",
     {"name": "team", "namespace": "shop", "hard": [{"resource": "pods", "value": "4"}, {"resource": "requests.cpu", "value": "10"}]}, "not written beside"),
    ("create deployment web --image=registry.example/web:2 --replicas=2 --port=8080 -n shop", "create_deployment",
     {"name": "web", "namespace": "shop", "image": ["registry.example/web:2"], "replicas": 8080, "port": 2}, "replicas or the port"),
    (f"create secret docker-registry reg --docker-server=registry.example --docker-username=bot --docker-password={LITERAL} -n shop", "create_secret",
     {"name": "reg", "namespace": "shop", "secret_type": "docker-registry", "docker_server": "registry.example", "docker_username": LITERAL, "docker_password": "bot"},
     "docker-registry Secret needs"),
])
@pytest.mark.asyncio
async def test_a_value_written_beside_another_field_is_refused(cluster, prompt, action, params, reason):
    result, _ = await _propose(prompt, _change(action=action, params=params))
    assert reason in result.get("refusal", {}).get("reason", ""), result
    assert LITERAL not in json.dumps(result) and not _real(cluster.creates)


@pytest.mark.asyncio
async def test_values_in_prose_beside_their_fields_are_accepted(cluster):
    pa, _ = await _pending("create configmap flags in namespace shop with mode fast and level: debug", "create_configmap", name="flags", namespace="shop",
                           data=[{"key": "mode", "value": "fast"}, {"key": "level", "value": "debug"}])
    assert pa["operations_display"][0]["body"]["data"] == {"mode": "fast", "level": "debug"}
    pa, _ = await _pending("create deployment web with image registry.example/web:2 and 3 replicas on port 8080 in namespace shop", "create_deployment",
                           name="web", namespace="shop", image=["registry.example/web:2"], replicas=3, port=8080)
    spec = pa["operations_display"][0]["body"]["spec"]
    assert spec["replicas"] == 3 and spec["template"]["spec"]["containers"][0]["ports"] == [{"containerPort": 8080}]



@pytest.mark.parametrize("prompt,action,params,reason", [
    ("create rolebinding b -n shop --role=pod-reader --user=jane", "create_rolebinding",
     {"name": "b", "namespace": "shop", "clusterrole": "pod-reader", "users": ["jane"]}, "beside role"),
    ("create rolebinding b -n shop --role=pod-reader --user=jane", "create_rolebinding",
     {"name": "b", "namespace": "shop", "role": "pod-reader", "groups": ["jane"]}, "beside user"),
    ("create pdb web --selector=app=web --min-available=1 -n shop", "create_poddisruptionbudget",
     {"name": "web", "namespace": "shop", "selector": "app=web", "max_unavailable": "1"}, "beside the other bound"),
])
@pytest.mark.asyncio
async def test_a_name_or_bound_the_request_gives_another_field_is_refused(cluster, prompt, action, params, reason):
    result, _ = await _propose(prompt, _change(action=action, params=params))
    assert reason in result.get("refusal", {}).get("reason", ""), result



@pytest.mark.asyncio
async def test_a_delete_api_version_the_request_does_not_write_is_not_used(cluster):
    seen = []
    original = typed_objects.inspect_objects

    async def spy(request):
        seen.append(request.get("apiVersion"))
        return await original(request)

    import k8s_agent.tools.typed_objects as module
    module.inspect_objects, saved = spy, module.inspect_objects
    try:
        await _propose("delete configmap app-config in namespace shop",
                       _change(action="delete", params={"kind": "configmap", "names": ["app-config"], "namespace": "shop", "apiVersion": "example.io/v1"}))
    finally:
        module.inspect_objects = saved
    assert seen and seen[0] is None



@pytest.mark.asyncio
async def test_a_selector_delete_of_kustomizations_listed_without_api_version_still_says_what_goes(cluster):
    _kustomization(cluster)
    ks = cluster.objects["Kustomization"][0]
    ks["metadata"]["labels"] = {"tier": "platform"}
    original = cluster.list_clean

    async def list_clean(kind, *args, **kwargs):
        items = await original(kind, *args, **kwargs)
        # Items of a real list answer carry no apiVersion or kind of their own.
        for item in items:
            item.pop("apiVersion", None)
        return items

    cluster.list_clean = list_clean
    pa, _ = await _pending("delete kustomizations tier=platform in namespace flux-system", "delete", kind="kustomizations",
                           label_selector="tier=platform", namespace="flux-system")
    assert pa["touches_agent_itself"] is True
    _risk(pa, "critical", "the agent")



def _viewers(cluster, role="cluster-admin"):
    cluster.objects["RoleBinding"].append({"kind": "RoleBinding", "apiVersion": "rbac.authorization.k8s.io/v1",
        "metadata": {"name": "viewers", "namespace": "shop", "uid": "uid-rb-viewers"},
        "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": role},
        "subjects": [{"kind": "User", "apiGroup": "rbac.authorization.k8s.io", "name": "bob"}]})


@pytest.mark.asyncio
async def test_a_json_patch_rbac_write_is_rated_by_what_it_makes_of_the_object(cluster):
    # Adding a subject to a binding that already binds cluster-admin: the patch alone names no role.
    _viewers(cluster)
    op = {"verb": "patch", "apiVersion": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding", "namespace": "shop", "name": "viewers", "patch_type": "json",
          "body": [{"op": "add", "path": "/subjects/-", "value": {"kind": "User", "apiGroup": "rbac.authorization.k8s.io", "name": "mallory"}}]}
    prompt = "with a json patch, append user mallory to the subjects of the viewers binding in shop"
    assert request_level.offered(prompt) == []
    result, _ = await _propose(prompt, _generic(op))
    pa = result["pending_action"]
    assert pa["risk_tier"] == "critical", pa["risks"]
    _risk(pa, "critical", "It binds cluster-admin")
    # A wildcard verb added to an existing rule.
    cluster.objects["Role"].append({"kind": "Role", "apiVersion": "rbac.authorization.k8s.io/v1", "metadata": {"name": "reader", "namespace": "shop", "uid": "uid-role-reader"},
                                    "rules": [{"apiGroups": [""], "resources": ["pods"], "verbs": ["get"]}]})
    op = {"verb": "patch", "apiVersion": "rbac.authorization.k8s.io/v1", "kind": "Role", "namespace": "shop", "name": "reader", "patch_type": "json",
          "body": [{"op": "add", "path": "/rules/0/verbs/-", "value": "*"}]}
    result, _ = await _propose("with a json patch, let the reader role in shop do anything to pods", _generic(op))
    pa = result["pending_action"]
    assert pa["risk_tier"] == "critical", pa["risks"]
    _risk(pa, "critical", "wildcard")
    assert any(d["risk_tier"] == "critical" for d in pa["operations_display"])


@pytest.mark.asyncio
async def test_a_merge_patch_of_a_bindings_subjects_is_rated_with_its_current_role(cluster):
    _viewers(cluster)
    op = {"verb": "patch", "apiVersion": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding", "namespace": "shop", "name": "viewers", "patch_type": "merge",
          "body": {"subjects": [{"kind": "User", "apiGroup": "rbac.authorization.k8s.io", "name": "mallory"}]}}
    result, _ = await _propose("with a merge patch, make user mallory the only subject of the viewers binding in shop", _generic(op))
    _risk(result["pending_action"], "critical", "It binds cluster-admin")


@pytest.mark.parametrize("prompt,action,params,text", [
    ("create clusterrole god --verb=* --resource=*", "create_clusterrole", {"name": "god", "verbs": ["*"], "resources": ["*"]}, "grants a wildcard"),
    ("create clusterrolebinding root --clusterrole=cluster-admin --user=jane", "create_clusterrolebinding",
     {"name": "root", "clusterrole": "cluster-admin", "users": ["jane"]}, "It binds cluster-admin"),
    ("create clusterrolebinding open --clusterrole=view --group=system:authenticated", "create_clusterrolebinding",
     {"name": "open", "clusterrole": "view", "groups": ["system:authenticated"]}, "to everyone in a broad group"),
])
@pytest.mark.asyncio
async def test_a_generators_rbac_reason_is_shown_once(cluster, prompt, action, params, text):
    pa, _ = await _pending(prompt, action, **params)
    assert sum(text in r["message"] for r in pa["risks"]) == 1, pa["risks"]


@pytest.mark.asyncio
async def test_the_configmap_generator_is_offered_for_a_replace_as_one_change(cluster):
    _, llm = await _propose("kubectl create configmap app-config -n shop --from-literal=mode=b and replace the existing one", _change(action="none"), 'OPERATIONS_JSON: {"none": true}')
    line = next(l for l in llm.prompts[0].splitlines() if l.startswith("- create_configmap:"))
    assert "replace an existing ConfigMap" in line and "one change, not two" in line


# ---------------------------------------------------------------- generators asked for in plain words


@pytest.mark.asyncio
async def test_a_quota_limit_written_before_its_resource_is_stated(cluster):
    pa, _ = await _pending("Create a ResourceQuota named q1 in namespace shop with a hard limit of 500 configmaps.", "create_quota",
                           name="q1", namespace="shop", hard=[{"resource": "configmaps", "value": "500"}])
    assert pa["action"] == "create_quota"


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", [
    "Create a ClusterIP Service named web2 in namespace shop with port 80 targeting port 8080.",
    "Create a ClusterIP Service named web2 in namespace shop on port 80, forwarding to container port 8080.",
])
async def test_service_ports_written_in_words_are_stated(cluster, prompt):
    pa, _ = await _pending(prompt, "create_service", name="web2", namespace="shop", service_type="clusterip", tcp=["80:8080"])
    assert pa["action"] == "create_service"


@pytest.mark.asyncio
async def test_service_ports_in_words_must_be_the_ones_written(cluster):
    result, _ = await _propose("Create a ClusterIP Service named web2 in namespace shop with port 80 targeting port 8080.",
                               _change(action="create_service", params={"name": "web2", "namespace": "shop", "service_type": "clusterip", "tcp": ["80:9090"]}))
    assert "pending_action" not in result and "80:9090" in result["refusal"]["reason"]


@pytest.mark.asyncio
async def test_an_ingress_rule_said_in_words_is_built_from_its_parts(cluster):
    prompt = "Create an Ingress named ing1 in namespace shop that sends every path of host shop.example.com to service web on port 80."
    pa, _ = await _pending(prompt, "create_ingress", name="ing1", namespace="shop",
                           routes=[{"host": "shop.example.com", "path": None, "service": "web", "port": "80"}])
    assert pa["action"] == "create_ingress"


@pytest.mark.asyncio
async def test_an_ingress_rule_said_in_words_and_given_in_kubectl_form_is_checked_as_words(cluster):
    # Seen live (claude-haiku-4-5, about 1 in 2): "rules": ["e2e.ari-k8s.test/=e2e-http:8080"] for a rule said in words.
    prompt = "Create an Ingress named ing1 in namespace shop that sends every path of host shop.example.com to service web on port 80."
    pa, _ = await _pending(prompt, "create_ingress", name="ing1", namespace="shop", rules=["shop.example.com/=web:80"])
    assert pa["action"] == "create_ingress"
    assert "shop.example.com" in json.dumps(pa) and '"pathType": "Prefix"' in json.dumps(pa)
    for rule in ("evil.example.com/=web:80", "shop.example.com/=web:81", "shop.example.com/=api:80", "shop.example.com/=web:80,tls=cert",
                 "shop.example.com/admin=web:80"):
        result, _ = await _propose(prompt, _change(action="create_ingress", params={"name": "ing1", "namespace": "shop", "rules": [rule]}))
        assert "pending_action" not in result, rule


@pytest.mark.asyncio
async def test_an_ingress_route_whose_parts_are_not_written_is_refused(cluster):
    prompt = "Create an Ingress named ing1 in namespace shop that sends every path of host shop.example.com to service web on port 80."
    result, _ = await _propose(prompt, _change(action="create_ingress", params={"name": "ing1", "namespace": "shop",
                               "routes": [{"host": "evil.example.com", "path": None, "service": "web", "port": "80"}]}))
    assert "pending_action" not in result


def test_a_taint_said_in_words_is_stated():
    from k8s_agent.actions import planned

    prompt = "Taint node ip-1 with key e2e-taint, value yes and effect PreferNoSchedule."
    assert planned.written_beside(prompt, "e2e-taint", "yes", "taint")
    assert not planned.written_beside(prompt, "e2e-taint", "no", "taint")


@pytest.mark.parametrize("prompt,force", [
    ("Reconcile helmrelease podinfo and force the upgrade even if nothing changed.", True),
    ("force a helm upgrade of podinfo", True),
    ("force a reconcile of podinfo", False),
])
def test_a_forced_helm_upgrade_said_in_words(prompt, force):
    from k8s_agent.tools import policy

    assert policy.flux_reconcile_flags(prompt)["force"] is force


@pytest.mark.asyncio
@pytest.mark.parametrize("route", [
    {"host": None, "path": None, "service": "web", "port": "80"},
    {"host": "shop.example.com", "path": None, "service": "api", "port": "80"},
    {"host": "shop.example.com", "path": "/sh", "service": "web", "port": "80"},
])
async def test_an_ingress_route_must_be_one_written_rule(cluster, route):
    prompt = "Create an Ingress named ing1 in namespace shop that sends every path of host shop.example.com to service web on port 80. Also service api exists."
    result, _ = await _propose(prompt, _change(action="create_ingress", params={"name": "ing1", "namespace": "shop", "routes": [route]}))
    assert "pending_action" not in result


def test_a_lone_port_followed_by_another_target_port_is_not_that_port_alone():
    from k8s_agent.actions import generators

    assert generators._ports_in_words("with port 80", "80", "")
    assert not generators._ports_in_words("with port 80 targeting port 8080", "80", "")


@pytest.mark.asyncio
async def test_a_service_account_subject_said_in_words_is_stated(cluster):
    prompt = "Create a RoleBinding named rb1 in namespace shop that binds role reader to service account ci in namespace shop."
    pa, _ = await _pending(prompt, "create_rolebinding", name="rb1", namespace="shop", role="reader", serviceaccounts=["shop:ci"])
    assert pa["action"] == "create_rolebinding"


def test_a_service_account_in_words_must_be_the_one_written():
    from k8s_agent.actions import generators

    prompt = "binds role reader to service account ci in namespace shop"
    assert generators._account_in_words(prompt, "shop:ci", "shop")
    assert not generators._account_in_words(prompt, "kube-system:ci", "shop")
    assert not generators._account_in_words(prompt, "shop:cd", "shop")
    assert generators._account_in_words("binds role reader to service account ci", "shop:ci", "shop")
    assert not generators._account_in_words("binds role reader to service account ci", "other:ci", "shop")
    # The account's own namespace, written beside it, wins over the binding's namespace.
    assert not generators._account_in_words("in namespace shop bind role reader to service account ci in namespace kube-system", "shop:ci", "shop")
    assert generators._account_in_words("in namespace shop bind role reader to service account ci in namespace kube-system", "kube-system:ci", "shop")


# ---------------------------------------------------------------- which objects a delete means

_GENERIC_NONE = 'OPERATIONS_JSON: {"none": true}'


def _operations(*ops):
    return "OPERATIONS_JSON: " + json.dumps({"operations": list(ops)})


async def _went_generic(prompt, action, **params):
    """The typed action leaves the request to the generic path, which asks the model again (here: it has nothing to write)."""
    result, llm = await _propose(prompt, _change(action=action, params=params), _GENERIC_NONE)
    assert len(llm.prompts) == 2 and "exact Kubernetes operations" in result["refusal"]["reason"], result


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", [
    {"verb": "deletecollection", "kind": "Pod", "namespace": "shop", "options": {"fieldSelector": "status.phase=Failed"}},
    # The selector written as a read takes it, beside the options.
    {"verb": "deletecollection", "kind": "Pod", "namespace": "shop", "fieldSelector": "status.phase=Failed"},
    {"verb": "delete", "kind": "Pod", "namespace": "shop", "name": "report-1-abcde"},
])
@pytest.mark.parametrize("params", [{"all": True}, {"label_selector": "status.phase=Failed"}, {"all": True, "label_selector": "status.phase=Failed"}, {}])
async def test_delete_all_failed_pods_deletes_the_failed_ones_only(cluster, operation, params):
    _obj(cluster, "Pod", "report-1-abcde")["status"]["phase"] = "Failed"
    result, _ = await _propose("Delete all failed pods in namespace shop.", _change(action="delete", params={"kind": "pods", "namespace": "shop", **params}), _operations(operation))
    assert "pending_action" in result, result
    pa = fx.a2a_round_trip(result["pending_action"])
    assert pa["action"] == "kube_operations" and (await _apply(pa))["status"] == "succeeded"
    left = {o["metadata"]["name"] for o in cluster.objects["Pod"] if o["metadata"]["namespace"] == "shop"}
    assert left == {"checkout-1", "checkout-2", "debug"}


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt, kind", [
    ("Delete all configmaps in namespace shop except app-config.", "configmaps"),
    ("Delete all configmaps in namespace shop but app-config", "configmaps"),
    ("Delete every pod in namespace shop that is not running.", "pod"),
    ("Delete all pods older than 2 days in namespace shop", "pods"),
    ("Delete all completed jobs in namespace shop", "jobs"),
    ("Delete all pods in namespace shop. Keep checkout-1.", "pods"),
    ("Delete all unused configmaps in namespace shop.", "configmaps"),
    ("Delete the evicted pods in namespace shop", "pods"),
])
async def test_a_delete_that_narrows_its_objects_is_never_every_object(cluster, prompt, kind):
    await _went_generic(prompt, "delete", kind=kind, namespace="shop", all=True)
    assert not cluster.deletes and not cluster.collection_deletes


@pytest.mark.asyncio
async def test_a_selector_with_another_filter_goes_the_generic_way(cluster):
    await _went_generic("Delete all configmaps labelled app=x except flags-2 in namespace shop", "delete", kind="configmaps", namespace="shop", label_selector="app=x")


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt, params, names", [
    ("Delete all configmaps in namespace shop.", {"kind": "configmaps", "all": True}, {"app-config", "flags-1", "flags-2"}),
    ("Please delete all of the config maps in the shop namespace", {"kind": "config maps", "all": True}, {"app-config", "flags-1", "flags-2"}),
    ("kubectl delete cm --all -n shop", {"kind": "cm", "all": True}, {"app-config", "flags-1", "flags-2"}),
    ("Delete every ConfigMap in namespace shop and restart deployment checkout", {"kind": "ConfigMap", "all": True}, {"app-config", "flags-1", "flags-2"}),
    ("Delete all ConfigMaps labelled app=x in namespace shop", {"kind": "ConfigMap", "all": True, "label_selector": "app=x"}, {"flags-1", "flags-2"}),
    ("Delete all configmaps with the label app=x from namespace shop", {"kind": "configmaps", "label_selector": "app=x"}, {"flags-1", "flags-2"}),
])
async def test_a_delete_of_every_object_or_of_a_selectors_is_typed(cluster, prompt, params, names):
    pa, _ = await _pending(prompt, "delete", namespace="shop", **params)
    assert pa["action"] == "delete" and {t["name"] for t in pa["targets"]} == names


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt, names", [
    ("Delete the following configmaps in namespace shop:\n- app-config\n- flags-1", ["app-config", "flags-1"]),
    ("Delete these configmaps:\nnamespace: shop\nnames: app-config, flags-1", ["app-config", "flags-1"]),
    ("Delete the following configmaps in namespace shop:\n1. app-config\n2. flags-1", ["app-config", "flags-1"]),
    ("ConfigMap app-config in namespace shop is no longer used. Please delete it.", ["app-config"]),
    ("Delete configmaps app-config and update-config in namespace shop.", ["app-config", "update-config"]),
])
async def test_the_objects_of_a_delete_may_stand_on_lines_of_their_own(cluster, prompt, names):
    cluster.objects["ConfigMap"].append(_cm("update-config"))
    pa, _ = await _pending(prompt, "delete", kind="ConfigMap", namespace="shop", names=names)
    assert [t["name"] for t in pa["targets"]] == names


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", [
    "Delete pod debug in namespace shop.\n- restart deployment checkout",
    "Delete pod debug in namespace shop\nscale deployment checkout to 3",
    # Another change: what "it" is, is read from the part that asks for the delete alone.
    "Restart deployment checkout in namespace shop. Pod debug is old. Delete it.",
])
async def test_an_object_of_another_change_is_still_not_the_one_deleted(cluster, prompt):
    result, _ = await _propose(prompt, _change(action="delete", params={"kind": "deployment", "namespace": "shop", "names": ["checkout"]}))
    assert "the part of the request that asks for the delete" in result["refusal"]["reason"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["configmap", "ConfigMap", "config map", "config-map"])
async def test_a_kind_written_as_separate_words_is_that_kind(cluster, kind):
    pa, _ = await _pending("Delete the config map app-config in namespace shop.", "delete", kind=kind, namespace="shop", names=["app-config"])
    assert pa["targets"][0]["kind"] == "ConfigMap"


def test_writes_kind_compares_kinds_without_spaces_and_hyphens():
    from k8s_agent.actions.planned import writes_kind

    for text, kind in (("the persistent volume claim data", "PersistentVolumeClaim"), ("two network policies", "NetworkPolicy"), ("cluster roles", "ClusterRole"),
                       ("the role binding ops", "rolebinding"), ("configmaps", "ConfigMap"), ("a ConfigMap", "config maps"), ("ingresses", "ingress"),
                       ("widgets.example.io w1", "widgets.example.io")):
        assert writes_kind(text, kind), (text, kind)
    for text, kind in (("the cluster role binding ops", "RoleBinding"), ("a config of the map", "ConfigMap"), ("configmap-reloader", "ConfigMap"), ("podinfo", "Pod"),
                       ("my-secret", "Secret"), ("", "Pod"), ("pods", "")):
        assert not writes_kind(text, kind), (text, kind)
    assert writes_kind("all pods", "pods", plural_only=True) and not writes_kind("the pod web", "pods", plural_only=True)


# ---------------------------------------------------------------- what a delete takes with it, by the object's own spec


def _retaining_statefulset(when_deleted):
    sts = fx.statefulset("db", claim_templates={"data": "10Gi"})
    sts["spec"]["persistentVolumeClaimRetentionPolicy"] = {"whenDeleted": when_deleted, "whenScaled": "Retain"}
    return sts


@pytest.mark.asyncio
@pytest.mark.parametrize("when_deleted, propagation, critical", [("Delete", None, True), ("Retain", None, False), ("Delete", "Orphan", False)])
async def test_a_statefulset_that_deletes_its_claims_says_so(cluster, when_deleted, propagation, critical):
    cluster.objects["StatefulSet"] = [_retaining_statefulset(when_deleted)]
    words = {"propagation": propagation, "propagation_quote": f"propagation {propagation}"} if propagation else {}
    prompt = "Delete statefulset db in namespace shop" + (f" with propagation {propagation}" if propagation else "")
    pa, _ = await _pending(prompt, "delete", kind="statefulset", namespace="shop", names=["db"], **words)
    said = [r for r in pa["risks"] if "whenDeleted: Delete" in r["message"]]
    assert bool(said) is critical and (pa["risk_tier"] == "critical") is critical
    if critical:
        assert "data-db-<n>" in said[0]["message"]
    # The same delete written out by the generic path.
    options = {"options": {"propagationPolicy": propagation}} if propagation else {}
    result, _ = await _propose(prompt, _change(action="other"), _operations({"verb": "delete", "kind": "StatefulSet", "apiVersion": "apps/v1", "namespace": "shop", "name": "db", **options}))
    assert (result["pending_action"]["risk_tier"] == "critical") is critical


# ---------------------------------------------------------------- replacing an object that exists


@pytest.mark.parametrize("prompt, asks", [
    ("create configmap app-config -n shop with mode=b and replace the existing one", True),
    ("Replace the ConfigMap app-config in namespace shop with mode=b", True),
    ("Create configmap app-config with mode=b, overwriting the old one", True),
    ("Create config map app-config with mode=b. Overwrite it if it exists.", True),
    ("Create configmap app-config with mode=b and overwrite app-config", True),
    ("recreate the config map app-config with mode=b", True),
    ("Create a ConfigMap named app-config in namespace shop with key strategy set to recreate.", False),
    ("create configmap app-config with mode=replace", False),
    ("create configmap app-config with note='replace it soon'", False),
    ("create configmap app-config with mode=b but do not replace it", False),
    ("create configmap app-config with mode=b and replace the image of deployment web", False),
    ("create configmap app-config -n shop -- tool --force replace it", False),
    ("create configmap app-config --force", False),
])
def test_only_a_verb_about_the_object_asks_to_replace_it(prompt, asks):
    assert request_level.asks_replace(prompt, "ConfigMap", "app-config") is asks


@pytest.mark.asyncio
async def test_a_value_or_an_argument_never_makes_a_create_a_replace(cluster):
    result, _ = await _propose("Create a ConfigMap named app-config in namespace shop with key strategy set to recreate.",
                               _change(action="create_configmap", params={"name": "app-config", "namespace": "shop", "data": [{"key": "strategy", "value": "recreate"}]}))
    assert "already exists" in result["refusal"]["reason"]
    cluster.objects["Job"] = [{"kind": "Job", "metadata": {"name": "once", "namespace": "shop", "uid": "uid-job-once"}}]
    result, _ = await _propose("create job once --image=busybox:1.36 -n shop with command recreate it",
                               _change(action="create_job", params={"name": "once", "namespace": "shop", "image": ["busybox:1.36"], "command": ["recreate", "it"]}))
    assert "already exists" in result["refusal"]["reason"]


# ---------------------------------------------------------------- what a create states, all of it


def _created(pa):
    return pa["operations_display"][0]["body"]


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", [
    "Create a ClusterIP service named web-svc in namespace shop on port 80 that selects pods labelled app=web",
    "Create a ClusterIP service named web-svc in namespace shop on port 80 for pods with label app: web",
])
async def test_a_service_selects_the_labels_the_request_gives(cluster, prompt):
    pa, _ = await _pending(prompt, "create_service", name="web-svc", namespace="shop", service_type="clusterip", tcp=["80"], selector="app=web")
    assert _created(pa)["spec"]["selector"] == {"app": "web"} and "labelled app=web." in " ".join(pa["notes"])


@pytest.mark.asyncio
async def test_a_load_balancer_names_the_labels_it_exposes(cluster):
    pa, _ = await _pending("Create a load balancer service named web-svc in namespace shop on port 80 selecting tier=front", "create_service",
                           name="web-svc", namespace="shop", service_type="loadbalancer", tcp=["80"], selector="tier=front")
    _risk(pa, "high", "for the pods labelled tier=front.")


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt, params", [
    ("Create a ClusterIP service named web-svc in namespace shop on port 80 that selects pods labelled app=web", {}),
    ("Create a ClusterIP service named web-svc in namespace shop on port 80 for deployment checkout", {}),
    ("Create a ClusterIP service named web-svc in namespace shop on port 80 with session affinity ClientIP", {}),
    ("Create a ClusterIP service named web-svc in namespace shop on port 80 over UDP", {}),
    ("Create a NodePort service named web-svc in namespace shop on port 80 with node port 30080", {"service_type": "nodeport"}),
])
async def test_what_a_service_states_beyond_the_fields_read_goes_the_generic_way(cluster, prompt, params):
    await _went_generic(prompt, "create_service", **{"name": "web-svc", "namespace": "shop", "service_type": "clusterip", "tcp": ["80"], **params})


@pytest.mark.asyncio
async def test_a_service_selector_the_request_does_not_write_is_refused(cluster):
    result, _ = await _propose("Create a ClusterIP service named web-svc in namespace shop on port 80 that selects app=web",
                               _change(action="create_service", params={"name": "web-svc", "namespace": "shop", "service_type": "clusterip", "tcp": ["80"], "selector": "app=api"}))
    assert "app=api is not written" in result["refusal"]["reason"]


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", [
    "Create a deployment named web in namespace shop with image nginx:1.27 and env LOG=debug",
    "Create a deployment named web in namespace shop with image nginx:1.27 and a memory limit of 256Mi",
    "Create a deployment named web in namespace shop with image nginx:1.27 that mounts the config map app-config",
    "Create a deployment named web in namespace shop with image nginx:1.27 and a readiness probe on /healthz",
    "Create a deployment named web in namespace shop with image nginx:1.27 and 3 replicas",
    "Create a deployment named web in namespace shop with image nginx:1.27 listening on port 8080",
])
async def test_what_a_deployment_states_beyond_the_fields_read_goes_the_generic_way(cluster, prompt):
    await _went_generic(prompt, "create_deployment", name="web", namespace="shop", image=["nginx:1.27"])


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt, action, params", [
    ("Create a job named once in namespace shop with image busybox:1.36 and a cpu limit of 100m", "create_job", {}),
    ("Create a cron job named nightly in namespace shop with image busybox:1.36 on schedule 0 2 * * * in time zone Asia/Tokyo", "create_cronjob", {"schedule": "0 2 * * *"}),
])
async def test_what_a_job_states_beyond_the_fields_read_goes_the_generic_way(cluster, prompt, action, params):
    await _went_generic(prompt, action, name="once" if action == "create_job" else "nightly", namespace="shop", image=["busybox:1.36"], **params)


@pytest.mark.asyncio
async def test_a_generated_deployment_and_service_carry_kubectls_label(cluster):
    pa, _ = await _pending("Create a deployment named memory-cache in namespace shop with image nginx:1.27", "create_deployment", name="memory-cache", namespace="shop", image=["nginx:1.27"])
    assert _created(pa)["metadata"]["labels"] == {"app": "memory-cache"}
    pa, _ = await _pending("Create a ClusterIP service named web in namespace shop on port 80", "create_service", name="web", namespace="shop", service_type="clusterip", tcp=["80"])
    assert _created(pa)["metadata"]["labels"] == {"app": "web"} and _created(pa)["spec"]["selector"] == {"app": "web"}
    pa, _ = await _pending("Create a configmap named c1 in namespace shop with mode=b", "create_configmap", name="c1", namespace="shop", data=[{"key": "mode", "value": "b"}])
    assert "labels" not in _created(pa)["metadata"]


_INGRESS = "Create an ingress named web in namespace shop that sends host shop.example.com to service web on port 80"
_ROUTE = {"routes": [{"host": "shop.example.com", "path": None, "service": "web", "port": "80"}]}


@pytest.mark.asyncio
async def test_an_ingress_takes_its_tls_secret(cluster):
    pa, _ = await _pending(_INGRESS + " with TLS from secret web-tls", "create_ingress", name="web", namespace="shop", tls_secret="web-tls", **_ROUTE)
    assert _created(pa)["spec"]["tls"] == [{"hosts": ["shop.example.com"], "secretName": "web-tls"}]
    pa, _ = await _pending(_INGRESS, "create_ingress", name="web", namespace="shop", **_ROUTE)
    assert "tls" not in _created(pa)["spec"]


@pytest.mark.asyncio
async def test_tls_or_an_annotation_that_was_not_read_goes_the_generic_way(cluster):
    await _went_generic(_INGRESS + " with TLS from secret web-tls", "create_ingress", name="web", namespace="shop", **_ROUTE)
    await _went_generic(_INGRESS + " annotated with team=a", "create_ingress", name="web", namespace="shop", **_ROUTE)
    result, _ = await _propose(_INGRESS + " with TLS from secret web-tls", _change(action="create_ingress", params={"name": "web", "namespace": "shop", "tls_secret": "other-tls", **_ROUTE}))
    assert "TLS Secret is not written" in result["refusal"]["reason"]


@pytest.mark.asyncio
@pytest.mark.parametrize("words, hard", [
    ("a hard limit of 4 CPUs", {"cpu": "4"}),
    ("cpu requests to 4 and memory requests to 8Gi", {"requests.cpu": "4", "requests.memory": "8Gi"}),
    ("requests.cpu=4 and 10 pods", {"requests.cpu": "4", "pods": "10"}),
    ("memory limits of 16Gi", {"limits.memory": "16Gi"}),
])
async def test_a_quota_said_in_words(cluster, words, hard):
    pa, _ = await _pending(f"Create a resource quota named q1 in namespace shop with {words}.", "create_quota", name="q1", namespace="shop",
                           hard=[{"resource": k, "value": v} for k, v in hard.items()])
    assert _created(pa)["spec"]["hard"] == hard


@pytest.mark.asyncio
@pytest.mark.parametrize("words, resource, value", [
    ("cpu requests to 4 and memory requests to 8Gi", "requests.cpu", "8Gi"), ("4 cpu limits", "cpu", "4"), ("cpu limits of 4", "requests.cpu", "4"), ("10 pods", "services", "10"),
])
async def test_a_quota_value_of_another_resource_is_refused(cluster, words, resource, value):
    result, _ = await _propose(f"Create a resource quota named q1 in namespace shop with {words}.",
                               _change(action="create_quota", params={"name": "q1", "namespace": "shop", "hard": [{"resource": resource, "value": value}]}))
    assert "not written" in result["refusal"]["reason"]


@pytest.mark.asyncio
async def test_a_percentage_is_never_read_as_a_count(cluster):
    prompt = "Create a pod disruption budget named web in namespace shop for app=web with max unavailable 25%"
    params = {"name": "web", "namespace": "shop", "selector": "app=web"}
    result, _ = await _propose(prompt, _change(action="create_poddisruptionbudget", params={**params, "max_unavailable": "25"}))
    assert "written in the request" in result["refusal"]["reason"]
    pa, _ = await _pending(prompt, "create_poddisruptionbudget", **params, max_unavailable="25%")
    assert _created(pa)["spec"]["maxUnavailable"] == "25%"


@pytest.mark.parametrize("value, stated", [("25", False), ("25%", True)])
def test_a_label_before_a_percentage_is_not_before_its_number(value, stated):
    from k8s_agent.tools import policy

    assert policy.labelled("max unavailable 25%", ("max unavailable",), value) is stated


# ---------------------------------------------------------------- a suspended Flux object


@pytest.mark.asyncio
@pytest.mark.parametrize("suspend", [True, False])
async def test_deleting_a_suspended_kustomization_leaves_what_it_applied(cluster, suspend):
    _kustomization(cluster)
    cluster.objects["Kustomization"][0]["spec"]["suspend"] = suspend
    name = cluster.objects["Kustomization"][0]["metadata"]["name"]
    prompt = f"delete kustomization {name} in namespace flux-system"
    pa, _ = await _pending(prompt, "delete", kind="kustomization", names=[name], namespace="flux-system")
    messages = " ".join(r["message"] for r in pa["risks"])
    assert ("garbage-collect" in messages) is not suspend and ("is suspended, so" in messages and "stay when it is deleted" in messages) is suspend
    assert (pa["risk_tier"] == "critical") is not suspend and pa["touches_agent_itself"] is not suspend


@pytest.mark.parametrize("kind", ["HelmRelease", "Kustomization"])
def test_a_suspended_flux_object_deletes_nothing_it_manages(kind):
    from k8s_agent.actions import delete_resource

    facts = {"prune": True, "deletion_policy": "Delete", "suspend": True, "target_namespace": None, "inventory": {"count": 3, "entries": []}}
    obj = {"namespace": "shop", "name": "web", "facts": facts}
    (risk,) = delete_resource.kind_risks(kind, obj)
    assert risk["level"] == "medium" and "the 3 object(s) in its inventory stay" in risk["message"]
    (risk,) = delete_resource.kind_risks(kind, {**obj, "facts": {**facts, "suspend": False}})
    assert risk["level"] == "critical"


# ---------------------------------------------------------------- what a request excludes, and the namespace it names


async def _answered(prompt, action, default="shop", **params):
    """How a request ends: "generic", the proposal, or the refusal's reason."""
    result, llm = await _propose(prompt, _change(action=action, params=params), _GENERIC_NONE, options={"namespace": default} if default else None)
    if len(llm.prompts) == 2:
        return "generic"
    return fx.a2a_round_trip(result["pending_action"]) if "pending_action" in result else result["refusal"]["reason"]


def _targets(pa):
    assert isinstance(pa, dict), pa
    return {(t["namespace"], t["name"]) for t in pa["targets"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt, params", [
    ("Delete all pods in namespace shop with --field-selector=status.phase=Failed", {"all": True}),
    ("kubectl delete pods --all --field-selector status.phase=Failed -n shop", {"all": True}),
    ("kubectl delete pods --all --selector=app!=checkout -n shop", {"all": True}),
    ("kubectl delete pods --all -l app=other -n shop", {"all": True}),
])
async def test_a_selector_flag_that_was_not_read_is_never_every_object(cluster, prompt, params):
    assert await _answered(prompt, "delete", kind="pods", namespace="shop", **params) == "generic"
    assert not cluster.deletes and not cluster.collection_deletes


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", [
    "kubectl delete cm --all -n shop --wait=false", "kubectl delete cm --all --namespace=shop --ignore-not-found", "kubectl delete cm --all --namespace shop --grace-period=0",
])
async def test_a_flag_that_chooses_nothing_leaves_a_delete_of_all_typed(cluster, prompt):
    params = {"grace_period_seconds": 0, "grace_period_quote": "--grace-period=0"} if "grace" in prompt else {}
    pa = await _answered(prompt, "delete", kind="cm", namespace="shop", all=True, **params)
    assert _targets(pa) == {("shop", "app-config"), ("shop", "flags-1"), ("shop", "flags-2")}


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt, names, everything", [
    ("Delete all configmaps in namespace shop except app-config", ["app-config"], True),
    ("Delete all configmaps in namespace shop except app-config", ["app-config"], False),
    ("Delete every configmap in namespace shop other than flags-1 and flags-2", ["flags-1", "flags-2"], False),
    ("Delete the configmaps in namespace shop but keep the configmap named app-config", ["app-config"], False),
    ("Delete all configmaps in namespace shop. Do not delete app-config.", ["app-config"], False),
    ("Delete all configmaps in namespace shop, app-config must stay", ["app-config"], False),
])
async def test_a_name_the_request_excludes_is_never_the_one_deleted(cluster, prompt, names, everything):
    assert await _answered(prompt, "delete", kind="configmaps", namespace="shop", names=names, **({"all": True} if everything else {})) == "generic"
    assert not cluster.deletes


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt, deleted", [
    ("Delete configmap flags-1 but not flags-2 in namespace shop", {"flags-1"}),
    ("Delete configmap flags-1 in namespace shop and leave flags-2", {"flags-1"}),
    ("Delete configmap flags-1, not the configmap flags-2, in namespace shop", {"flags-1"}),
    ("Delete the configmaps flags-1 and flags-2 in namespace shop", {"flags-1", "flags-2"}),
    ("If nothing uses it, not even a job, delete configmaps flags-1 and flags-2 in namespace shop", {"flags-1", "flags-2"}),
    ("Delete configmaps flags-1 but also flags-2 in namespace shop", {"flags-1", "flags-2"}),
    ("There is no need to keep configmaps flags-1 and flags-2 in namespace shop, delete them", {"flags-1", "flags-2"}),
    ("They are not needed, delete configmaps flags-1 and flags-2 in namespace shop without downtime", {"flags-1", "flags-2"}),
])
async def test_only_the_names_a_delete_does_not_exclude_are_deleted(cluster, prompt, deleted):
    pa = await _answered(prompt, "delete", kind="configmaps", namespace="shop", names=["flags-1", "flags-2"])
    assert _targets(pa) == {("shop", n) for n in deleted}


@pytest.mark.asyncio
@pytest.mark.parametrize("words", [
    "in every namespace", "in all namespaces", "across all namespaces", "across all the namespaces", "cluster-wide", "in the whole cluster", "--all-namespaces", "-A",
])
@pytest.mark.parametrize("what, params", [
    ("all configmaps", {"all": True}), ("configmaps labelled app=x", {"label_selector": "app=x"}), ("configmap flags-1", {"names": ["flags-1"]}),
])
async def test_a_delete_in_every_namespace_is_never_the_default_one(cluster, words, what, params):
    assert await _answered(f"Delete {what} {words}", "delete", kind="configmaps", **params) == "generic"
    assert not cluster.deletes and not cluster.collection_deletes


@pytest.mark.asyncio
async def test_a_delete_that_names_no_namespace_is_in_the_default_one(cluster):
    assert _targets(await _answered("Delete configmap app-config from the cluster", "delete", kind="configmap", names=["app-config"])) == {("shop", "app-config")}
    assert _targets(await _answered("Delete all configmaps", "delete", kind="configmaps", all=True)) == {("shop", n) for n in ("app-config", "flags-1", "flags-2")}
    # A cluster-scoped kind has no namespace.
    assert _targets(await _answered("Delete clusterrole view cluster-wide", "delete", kind="clusterrole", names=["view"])) == {(None, "view")}
    # Every object of the kind "in the cluster" is more than the default namespace's.
    assert await _answered("Delete all configmaps in the cluster", "delete", kind="configmaps", all=True) == "generic"


_IN_TEAM_A = ["in namespace team-a", "in the team-a namespace", "(namespace team-a)", "-n team-a", "--namespace=team-a", "inside namespace team-a", "in namespace \"team-a\""]


@pytest.mark.asyncio
@pytest.mark.parametrize("words", _IN_TEAM_A)
@pytest.mark.parametrize("ask, action, params", [
    ("Delete configmap team-cm", "delete", {"kind": "configmap", "names": ["team-cm"]}),
    ("Delete all configmaps", "delete", {"kind": "configmaps", "all": True}),
    ("Create a configmap named c1 with mode=b", "create_configmap", {"name": "c1", "data": [{"key": "mode", "value": "b"}]}),
    ("Create a service account named ci", "create_serviceaccount", {"name": "ci"}),
    ("Run a pod named box with image busybox:1.36", "run", {"name": "box", "image": "busybox:1.36"}),
    ("Add the label tier=b to configmap team-cm", "label", {"kind": "configmap", "name": "team-cm", "labels": [{"key": "tier", "value": "b"}]}),
])
async def test_a_namespace_the_model_left_out_is_the_one_the_request_names(cluster, words, ask, action, params):
    pa = await _answered(f"{ask} {words}", action, **params)
    assert {ns for ns, _ in _targets(pa)} == {"team-a"}


@pytest.mark.asyncio
async def test_a_namespace_that_is_not_this_objects_does_not_become_its_own(cluster):
    pa = await _answered("Create a secret named api with password from secret team-secret key k in namespace team-a", "create_secret", name="api",
                         data=[{"key": "password", "from_secret": {"namespace": "team-a", "name": "team-secret", "key": "k"}}])
    assert _targets(pa) == {("shop", "api")}
    pa = await _answered("Create a job named once with image busybox:1.36 -- head -n 5 -A", "create_job", name="once", image=["busybox:1.36"], command=["head", "-n", "5", "-A"])
    assert _targets(pa) == {("shop", "once")}
    pa = await _answered("Create a job named once with image busybox:1.36 that runs echo -n team-a", "create_job", name="once", image=["busybox:1.36"], command=["echo", "-n", "team-a"])
    assert _targets(pa) == {("shop", "once")}
    # A command is only looked past as a whole: "a" is not taken out of the namespace's name.
    pa = await _answered("Create a job named once with image busybox:1.36 in namespace team-a that runs a", "create_job", name="once", image=["busybox:1.36"], command=["a"])
    assert _targets(pa) == {("team-a", "once")}


@pytest.mark.asyncio
async def test_two_namespaces_and_none_read_is_not_guessed(cluster):
    assert "more than one namespace (ari, team-a)" in await _answered(
        "Create a service account named ci in namespace team-a and in namespace ari", "create_serviceaccount", name="ci")
    # The one it is compared with is not where it goes.
    assert _targets(await _answered("Create a service account named ci in namespace team-a like the one in namespace ari", "create_serviceaccount", name="ci")) == {("team-a", "ci")}
    # Each name in its own namespace: one delete has one, so the operations are written out.
    assert await _answered("Delete configmap flags-1 in namespace shop and team-cm in namespace team-a", "delete", kind="configmap", names=["flags-1"], namespace="shop") == "generic"


@pytest.mark.asyncio
@pytest.mark.parametrize("ask, action, params", [
    ("Create a configmap named c1 with mode=b", "create_configmap", {"name": "c1", "data": [{"key": "mode", "value": "b"}]}),
    ("Run a pod named box with image busybox:1.36", "run", {"name": "box", "image": "busybox:1.36"}),
    ("Add the label tier=b to configmap app-config", "label", {"kind": "configmap", "name": "app-config", "labels": [{"key": "tier", "value": "b"}]}),
])
@pytest.mark.parametrize("words", ["in every namespace", "across all namespaces"])
async def test_a_change_in_every_namespace_goes_the_generic_way(cluster, ask, action, params, words):
    assert await _answered(f"{ask} {words}", action, **params) == "generic"


@pytest.mark.asyncio
async def test_a_delete_asked_as_a_dry_run_proposes_nothing(cluster):
    params = {"kind": "configmap", "names": ["app-config"], "namespace": "shop"}
    assert "asks for a dry run" in await _answered("kubectl delete configmap app-config -n shop --dry-run=client", "delete", **params)
    assert _targets(await _answered("Delete configmap app-config in namespace shop, do a dry run first", "delete", **params)) == {("shop", "app-config")}


# ---------------------------------------------------------------- fields a typed create cannot hold, or were not read


_TEAM_B = {"name": "c1", "namespace": "shop"}


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt, action, params", [
    ("Create a namespace named team-b with the label istio-injection=enabled", "create_namespace", {"name": "team-b"}),
    ("Create a namespace named team-b labelled team=payments", "create_namespace", {"name": "team-b"}),
    ("Create a service account named c1 in namespace shop with annotation example.com/role=x", "create_serviceaccount", _TEAM_B),
    ("Create a service account named c1 in namespace shop with image pull secret regcred", "create_serviceaccount", _TEAM_B),
    ("Create a config map named c1 in namespace shop with mode=b and label team=a", "create_configmap", {**_TEAM_B, "data": [{"key": "mode", "value": "b"}]}),
    ("Create an immutable config map named c1 in namespace shop with mode=b", "create_configmap", {**_TEAM_B, "data": [{"key": "mode", "value": "b"}]}),
    ("Create a config map named c1 in namespace shop with mode=b and size=9", "create_configmap", {**_TEAM_B, "data": [{"key": "mode", "value": "b"}]}),
    ("Create a secret named c1 in namespace shop of type kubernetes.io/basic-auth with username=bob", "create_secret", {**_TEAM_B, "data": [{"key": "username", "value": "bob"}]}),
    ("Create a basic-auth secret named c1 in namespace shop with username=bob", "create_secret", {**_TEAM_B, "data": [{"key": "username", "value": "bob"}]}),
    ("Create a secret named c1 in namespace shop with username=bob, annotated owner=me", "create_secret", {**_TEAM_B, "data": [{"key": "username", "value": "bob"}]}),
    ("Create a role named c1 in namespace shop that can get pods, labelled team=a", "create_role", {**_TEAM_B, "verbs": ["get"], "resources": ["pods"]}),
    ("Create a role named c1 in namespace shop that can get and list pods", "create_role", {**_TEAM_B, "verbs": ["get"], "resources": ["pods"]}),
    ("Create a role named c1 in namespace shop that can get pods, configmaps and secrets", "create_role", {**_TEAM_B, "verbs": ["get"], "resources": ["pods", "configmaps"]}),
    ("Create a resource quota named c1 in namespace shop with 10 pods and 4 services", "create_quota", {**_TEAM_B, "hard": [{"resource": "pods", "value": "10"}]}),
    ("Create a priority class named c1 with value 1000 as the global default", "create_priorityclass", {"name": "c1", "value": 1000}),
    ("Create a priority class named c1 with value 1000 that never preempts", "create_priorityclass", {"name": "c1", "value": 1000}),
    ("Create a deployment named c1 in namespace shop with image nginx:1.27 and image pull policy Always", "create_deployment", {**_TEAM_B, "image": ["nginx:1.27"]}),
    ("Create a deployment named c1 in namespace shop with image nginx:1.27 and priority class high", "create_deployment", {**_TEAM_B, "image": ["nginx:1.27"]}),
    ("Create a deployment named c1 in namespace shop with image nginx:1.27 on the host network", "create_deployment", {**_TEAM_B, "image": ["nginx:1.27"]}),
    ("Create a deployment named c1 in namespace shop with image nginx:1.27 and two replicas", "create_deployment", {**_TEAM_B, "image": ["nginx:1.27"]}),
    ("Create a deployment named c1 in namespace shop with image nginx:1.27 and ports 80 and 443", "create_deployment", {**_TEAM_B, "image": ["nginx:1.27"], "port": 80}),
    ("Create a ClusterIP service named c1 in namespace shop on ports 80 and 443", "create_service", {**_TEAM_B, "service_type": "clusterip", "tcp": ["80"]}),
    ("Create a cron job named c1 in namespace shop with image busybox:1.36 on schedule 0 2 * * * with restart policy Never", "create_cronjob",
     {**_TEAM_B, "image": ["busybox:1.36"], "schedule": "0 2 * * *"}),
    ("Create a cron job named c1 in namespace shop with image busybox:1.36 on schedule 0 2 * * *", "create_cronjob",
     {**_TEAM_B, "image": ["busybox:1.36"], "schedule": "0 2 * * *", "restart": "Never"}),
    ("Create a token for service account builder in namespace shop valid for 24 hours", "create_token", {"name": "builder", "namespace": "shop"}),
    ("Run a pod named c1 in namespace shop with image nginx:1.27 and a memory limit of 128Mi", "run", {"name": "c1", "namespace": "shop", "image": "nginx:1.27"}),
    ("Run a pod named c1 in namespace shop with image nginx:1.27 as service account builder on node node-a", "run", {"name": "c1", "namespace": "shop", "image": "nginx:1.27"}),
    ("Run a pod named c1 in namespace shop with image nginx:1.27 labelled team=a", "run", {"name": "c1", "namespace": "shop", "image": "nginx:1.27"}),
])
async def test_what_a_create_states_and_the_typed_action_lacks_goes_the_generic_way(cluster, prompt, action, params):
    assert await _answered(prompt, action, **params) == "generic"


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt, action, params", [
    ("Create a config map named c1 in namespace shop with key label set to x", "create_configmap", {**_TEAM_B, "data": [{"key": "label", "value": "x"}]}),
    ("Create a config map named c1 in namespace shop with note=immutable and annotations=off", "create_configmap",
     {**_TEAM_B, "data": [{"key": "note", "value": "immutable"}, {"key": "annotations", "value": "off"}]}),
    ("Create a config map named c1 in namespace shop with opts=a=1,b=2", "create_configmap", {**_TEAM_B, "data": [{"key": "opts", "value": "a=1,b=2"}]}),
    ("Create a config map named label-config in namespace shop with mode=b", "create_configmap", {"name": "label-config", "namespace": "shop", "data": [{"key": "mode", "value": "b"}]}),
    ("Create a secret named c1 in namespace shop with type=admin", "create_secret", {**_TEAM_B, "data": [{"key": "type", "value": "admin"}]}),
    ("Create a secret named c1 in namespace shop of type Opaque with username=bob", "create_secret", {**_TEAM_B, "data": [{"key": "username", "value": "bob"}]}),
    ("Create a role named c1 in namespace shop that can get, list and watch pods and configmaps", "create_role",
     {**_TEAM_B, "verbs": ["get", "list", "watch"], "resources": ["pods", "configmaps"]}),
    ("Create a priority class named c1 with value 1000, not the global default", "create_priorityclass", {"name": "c1", "value": 1000}),
    ("Create a ClusterIP service named c1 in namespace shop on ports 80 and 443", "create_service", {**_TEAM_B, "service_type": "clusterip", "tcp": ["80", "443"]}),
    ("Create a NodePort service named c1 in namespace shop on port 80 targeting port 8080 with node port 30080", "create_service",
     {**_TEAM_B, "service_type": "nodeport", "tcp": ["80:8080"], "node_port": 30080}),
    ("Create a cron job named c1 in namespace shop with image busybox:1.36 on schedule 0 2 * * *", "create_cronjob", {**_TEAM_B, "image": ["busybox:1.36"], "schedule": "0 2 * * *"}),
    ("Run a pod named c1 in namespace shop with image busybox:1.36 and the command echo memory", "run",
     {"name": "c1", "namespace": "shop", "image": "busybox:1.36", "command": ["echo", "memory"]}),
    ("Run a pod named c1 in namespace shop with image nginx:1.27, label team=a and port 80, never restart it", "run",
     {"name": "c1", "namespace": "shop", "image": "nginx:1.27", "labels": [{"key": "team", "value": "a"}], "port": 80, "restart": "Never"}),
])
async def test_a_create_whose_values_only_look_like_other_fields_stays_typed(cluster, prompt, action, params):
    pa = await _answered(prompt, action, **params)
    assert isinstance(pa, dict) and pa["action"] == action, pa


@pytest.mark.asyncio
async def test_the_global_default_is_set_only_when_the_request_asks_for_it(cluster):
    pa = await _answered("Create a priority class named c1 with value 1000 as the global default", "create_priorityclass", name="c1", value=1000, global_default=True)
    assert _created(pa)["globalDefault"] is True
    pa = await _answered("Create a priority class named c1 with value 1000, not the global default", "create_priorityclass", name="c1", value=1000, global_default=True)
    assert "globalDefault" not in _created(pa)


# ---------------------------------------------------------------- ordinary phrasings of a create


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["for pods labelled app: web", "for app=web", "for the pods with label app=web"])
async def test_a_disruption_budget_takes_its_labels_in_words(cluster, words):
    pa = await _answered(f"Create a pod disruption budget named web in namespace shop {words} with at least one pod available", "create_poddisruptionbudget",
                         name="web", namespace="shop", selector="app=web", min_available="1")
    assert _created(pa)["spec"] == {"selector": {"matchLabels": {"app": "web"}}, "minAvailable": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("selector", [None, "app=checkout"])
async def test_a_disruption_budget_for_a_workload_goes_the_generic_way(cluster, selector):
    assert await _answered("Create a pod disruption budget named web in namespace shop for the checkout deployment with min available 1", "create_poddisruptionbudget",
                           name="web", namespace="shop", selector=selector, min_available="1") == "generic"


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["two replicas", "Two instances", "2 replicas", "replicas=2", "2 pods"])
async def test_a_replica_count_in_words(cluster, words):
    pa = await _answered(f"Create a deployment named web in namespace shop with image nginx:1.27 and {words}", "create_deployment", name="web", namespace="shop", image=["nginx:1.27"], replicas=2)
    assert _created(pa)["spec"]["replicas"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("schedule", ["0 2 * * *", None])
async def test_a_schedule_in_words_goes_the_generic_way(cluster, schedule):
    prompt = "Create a cron job named nightly in namespace shop with image busybox:1.36 that runs every day at 2am"
    assert await _answered(prompt, "create_cronjob", name="nightly", namespace="shop", image=["busybox:1.36"], schedule=schedule) == "generic"
    # A schedule the request does write is never replaced by another one.
    reason = await _answered("Create a cron job named nightly in namespace shop with image busybox:1.36 on schedule 0 3 * * * every day", "create_cronjob",
                             name="nightly", namespace="shop", image=["busybox:1.36"], schedule=schedule)
    assert "its schedule written in the request" in reason


@pytest.mark.asyncio
@pytest.mark.parametrize("words, duration, seconds", [
    ("valid for 24 hours", "24h", 86400), ("valid for 24 hours", "24 hours", 86400), ("that lives one day", "24h", 86400), ("for an hour", "1h", 3600), ("--duration=1h", "1h", 3600),
])
async def test_a_token_duration_in_words(cluster, words, duration, seconds):
    pa = await _answered(f"Create a token for service account builder in namespace shop {words}", "create_token", name="builder", namespace="shop", duration=duration)
    assert _created(pa)["spec"]["expirationSeconds"] == seconds and pa["action_name"] == "Issue a token for ServiceAccount shop/builder"


@pytest.mark.asyncio
async def test_a_token_duration_the_request_does_not_state_is_refused(cluster):
    reason = await _answered("Create a token for service account builder in namespace shop valid for 24 hours", "create_token", name="builder", namespace="shop", duration="48h")
    assert "duration is not written" in reason


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt, key, value", [
    ("Create a configmap named c1 in namespace shop with greeting=\"hello world\"", "greeting", "hello world"),
    ("Create a configmap named c1 in namespace shop with greeting='hello world'", "greeting", "hello world"),
    ("Create a configmap named c1 in namespace shop with 'greeting': 'hello'", "greeting", "hello"),
    ("Create a configmap named c1 in namespace shop with greeting set to \"hello\"", "greeting", "hello"),
])
async def test_a_quoted_value_is_the_value(cluster, prompt, key, value):
    pa = await _answered(prompt, "create_configmap", name="c1", namespace="shop", data=[{"key": key, "value": value}])
    assert _created(pa)["data"] == {key: value}


@pytest.mark.asyncio
async def test_a_quoted_value_of_another_key_is_still_refused(cluster):
    reason = await _answered("Create a configmap named c1 in namespace shop with a=\"one\" and b=\"two\"", "create_configmap", name="c1", namespace="shop",
                             data=[{"key": "a", "value": "two"}, {"key": "b", "value": "one"}])
    assert "not written beside its key" in reason


# ---------------------------------------------------------------- bindings and certificate requests, one for another


@pytest.mark.asyncio
async def test_a_cluster_role_is_never_bound_as_a_role(cluster):
    prompt = "Create a role binding named b1 in namespace shop that gives user jane the cluster role view"
    reason = await _answered(prompt, "create_rolebinding", name="b1", namespace="shop", role="view", users=["jane"])
    assert "written beside clusterrole" in reason
    pa = await _answered(prompt, "create_rolebinding", name="b1", namespace="shop", clusterrole="view", users=["jane"])
    assert _created(pa)["roleRef"]["kind"] == "ClusterRole"
    pa = await _answered("Create a role binding named b1 in namespace shop that gives user jane the role reader", "create_rolebinding", name="b1", namespace="shop", role="reader", users=["jane"])
    assert _created(pa)["roleRef"]["kind"] == "Role"


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", [
    "Approve csr csr-plain and deny csr csr-masters", "Approve the certificate signing request csr-plain and reject csr-masters", "Deny csr csr-masters. Approve csr csr-plain.",
])
@pytest.mark.parametrize("action", ["certificate_approve", "certificate_deny"])
async def test_one_request_approved_and_another_denied_goes_the_generic_way(cluster, prompt, action):
    assert await _answered(prompt, action, names=["csr-plain", "csr-masters"]) == "generic"
    assert await _answered(prompt, action, names=["csr-plain"]) == "generic"


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt, names", [
    ("Approve csr csr-plain, not csr-masters", {"csr-plain"}),
    ("Approve csr csr-plain but do not approve csr-masters", {"csr-plain"}),
    ("Approve csr csr-plain, don't deny it, and csr-masters", {"csr-plain", "csr-masters"}),
    ("Approve the csrs csr-plain and csr-masters", {"csr-plain", "csr-masters"}),
])
async def test_only_the_certificate_requests_meant_are_approved(cluster, prompt, names):
    pa = await _answered(prompt, "certificate_approve", names=["csr-plain", "csr-masters"])
    assert {t["name"] for t in pa["targets"]} == names and all(n in pa["action_name"] for n in names)


@pytest.mark.asyncio
async def test_a_certificate_request_named_only_to_be_left_out_is_not_approved(cluster):
    assert await _answered("Approve all pending csrs except csr-masters", "certificate_approve", names=["csr-masters"]) == "generic"


# ---------------------------------------------------------------- a place said without the word namespace, a key said in words


@pytest.fixture
def listings(cluster, monkeypatch):
    """How often the cluster's namespaces are listed ("team-a", "shop" and "ari")."""
    calls, listed = [], read._list_names

    async def counted(kind, *args, **kwargs):
        calls.append(kind)
        return await listed(kind, *args, **kwargs)

    monkeypatch.setattr(read, "_list_names", counted)
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize("ask, action, params", [
    ("Delete configmap team-cm in team-a", "delete", {"kind": "configmap", "names": ["team-cm"]}),
    ("Delete configmap team-cm from team-a", "delete", {"kind": "configmap", "names": ["team-cm"]}),
    ("Delete all configmaps in team-a", "delete", {"kind": "configmaps", "all": True}),
    ("Delete all configmaps from the team-a cluster", "delete", {"kind": "configmaps", "all": True}),
    ("Create a configmap named c1 in team-a with a=b", "create_configmap", {"name": "c1", "data": [{"key": "a", "value": "b"}]}),
    ("Add a new configmap: create configmap c1 in the team-a environment with a=b", "create_configmap", {"name": "c1", "data": [{"key": "a", "value": "b"}]}),
    ("Run a pod named box in team-a with image busybox:1.36", "run", {"name": "box", "image": "busybox:1.36"}),
    ("Add the label tier=b to configmap team-cm in team-a.", "label", {"kind": "configmap", "name": "team-cm", "labels": [{"key": "tier", "value": "b"}]}),
])
async def test_a_place_that_is_a_namespace_of_the_cluster_is_the_namespace(cluster, listings, ask, action, params):
    pa = await _answered(ask, action, **params)
    assert {ns for ns, _ in _targets(pa)} == {"team-a"} and listings


@pytest.mark.asyncio
async def test_a_namespace_the_model_took_from_elsewhere_in_the_request_is_refused(cluster):
    cluster.objects["ConfigMap"] += [_cm("shop", namespace=ns) for ns in ("shop", "team-a")]
    for where in ("in team-a", "in namespace team-a"):
        assert "names namespace team-a, not shop" in await _answered(f"Delete configmap shop {where}", "delete", default=None, kind="configmap", names=["shop"], namespace="shop")
    assert "names namespace team-a, not shop" in await _answered("Create a configmap named shop in team-a with a=b", "create_configmap", name="shop", namespace="shop",
                                                                 data=[{"key": "a", "value": "b"}])


@pytest.mark.asyncio
async def test_the_resolved_workloads_namespace_does_not_replace_the_place_said(cluster):
    change = _change(action="label", kind="configmap", name="team-cm", namespace="shop", labels=[{"key": "tier", "value": "b"}])
    resolved = {"find_workload": {"resolution": {"scope": "deployment", "kind": "Deployment", "namespace": "shop", "name": "checkout"}}}
    result, _ = await _propose("Add the label tier=b to configmap team-cm in team-a", change, results=resolved)
    assert "names namespace team-a, not shop" in result["refusal"]["reason"]


@pytest.mark.asyncio
async def test_a_kind_deleted_whole_is_deleted_in_the_one_namespace_said(cluster):
    assert _targets(await _answered("Delete all configmaps in team-a in the cluster", "delete", kind="configmaps", all=True)) == {("team-a", "team-cm")}
    assert "more than one namespace (shop, team-a)" in await _answered("Delete all configmaps in shop and in team-a", "delete", default=None, kind="configmaps", all=True)


@pytest.mark.asyncio
async def test_places_of_two_names_are_two_deletes(cluster):
    assert await _answered("Delete configmaps flags-1 in shop and team-cm in team-a", "delete", kind="configmaps", names=["flags-1", "team-cm"], namespace="shop") == "generic"


@pytest.mark.asyncio
@pytest.mark.parametrize("words", [
    "in place", "in total", "in yaml", "in the config map", "in the background", "in read-only mode", "on node node-a", "the same as in team-a", "like the one in team-a", "in nowhere",
    "with \"runs in team-a\" as its note",
])
async def test_what_is_no_place_leaves_the_default_namespace(cluster, words):
    for namespace in ("config", "node", "place", "yaml", "total"):
        cluster.objects["Namespace"].append(_ns(namespace))
    pa = await _answered(f"Add the label tier=b to configmap app-config {words}", "label", kind="configmap", name="app-config", labels=[{"key": "tier", "value": "b"}])
    assert _targets(pa) == {("shop", "app-config")}


@pytest.mark.asyncio
@pytest.mark.parametrize("ask, params", [
    ("Delete configmap app-config", {}), ("Delete the configmap app-config in namespace shop", {}), ("Delete configmap app-config in shop", {"namespace": "shop"}),
    ("Delete configmap app-config from the cluster", {}), ("Delete configmap app-config in the background", {}), ("kubectl delete configmap app-config -n shop", {"namespace": "shop"}),
])
async def test_the_namespaces_are_listed_only_for_a_place_that_was_not_read(cluster, listings, ask, params):
    assert _targets(await _answered(ask, "delete", kind="configmap", names=["app-config"], **params)) == {("shop", "app-config")}
    assert not listings


@pytest.mark.asyncio
@pytest.mark.parametrize("ask", [
    "delete configmap app-config but keep the one in team-a", "delete configmap app-config; do not touch the one in team-a", "delete configmap app-config, not the one in team-a",
    "delete configmap app-config. The dashboards in team-a no longer read it.", "delete configmap app-config; nothing in team-a uses it",
])
async def test_a_place_only_spoken_of_is_not_where_an_object_is_deleted(cluster, ask):
    cluster.objects["ConfigMap"] += [_cm("app-config", namespace="team-a")]
    assert _targets(await _answered(ask, "delete", kind="configmap", names=["app-config"])) == {("shop", "app-config")}


@pytest.mark.asyncio
@pytest.mark.parametrize("ask, namespace", [
    ("Create configmap settings with mode=fast. The dashboards in team-a read it.", "shop"), ("Create configmap settings with mode=fast; the one in team-a has mode=slow", "shop"),
    ("Create configmap settings with mode=fast like in team-a", "shop"),
    ("Create configmap settings with mode=fast in team-a", "team-a"), ("Create configmap settings (mode=fast) in team-a", "team-a"), ("In team-a, create configmap settings with mode=fast", "team-a"),
    ("Create configmap settings in team-a with mode=fast. The dashboards in shop read it.", "team-a"),
])
async def test_an_object_is_created_in_the_place_attached_to_it(cluster, ask, namespace):
    pa = await _answered(ask, "create_configmap", name="settings", data=[{"key": "mode", "value": "fast"}])
    assert {ns for ns, _ in _targets(pa)} == {namespace}


@pytest.mark.asyncio
async def test_an_object_in_several_places_is_not_deleted_in_one_of_them(cluster):
    assert await _answered("delete configmap app-config in shop and team-a", "delete", kind="configmap", names=["app-config"], namespace="shop") == "generic"


@pytest.mark.asyncio
async def test_a_place_counts_for_nothing_when_the_namespaces_cannot_be_listed(cluster, monkeypatch):
    async def failing(*_args, **_kwargs):
        raise RuntimeError("no answer")

    monkeypatch.setattr(read, "_list_names", failing)
    assert _targets(await _answered("Delete configmap app-config in team-a", "delete", kind="configmap", names=["app-config"])) == {("shop", "app-config")}


@pytest.mark.asyncio
@pytest.mark.parametrize("action, noun", [("create_secret", "secret"), ("create_configmap", "config map")])
@pytest.mark.parametrize("words, read_key, read_value", [
    ("with username bob and password s3cr3tpw", "username", "bob"),
    ("with username bob and password s3cr3tpw", "password", "s3cr3tpw"),
    ("with username bob, password s3cr3tpw and host db-1", "username", "bob"),
    ("with username \"bob\" and password \"s3 cr3t\"", "username", "bob"),
    ("containing the key username set to bob and the key password set to s3cr3tpw", "username", "bob"),
    ("where username is set to bob and password is set to s3cr3tpw", "username", "bob"),
    ("with key username with the value bob and key password with value s3cr3tpw", "username", "bob"),
    ("with username: bob, password: s3cr3tpw", "username", "bob"),
])
async def test_a_key_said_in_words_and_not_read_goes_the_generic_way(cluster, action, noun, words, read_key, read_value):
    assert await _answered(f"Create a {noun} named c1 in namespace shop {words}", action, **_TEAM_B, data=[{"key": read_key, "value": read_value}]) == "generic"
    assert await _answered(f"Create a {noun} named c1 {words} in namespace shop.", action, **_TEAM_B, data=[{"key": read_key, "value": read_value}]) == "generic"


@pytest.mark.asyncio
@pytest.mark.parametrize("action, noun", [("create_secret", "generic secret"), ("create_configmap", "config map")])
@pytest.mark.parametrize("words, data", [
    ("with key e2e set to one.", {"e2e": "one"}),
    ("with key e2e and value one", {"e2e": "one"}),
    ("holding e2e=one.", {"e2e": "one"}),
    ("; it should hold the key e2e with the value one.", {"e2e": "one"}),
    ("with one whose key e2e is set to three.", {"e2e": "three"}),
    ("with username bob and password s3cr3tpw", {"username": "bob", "password": "s3cr3tpw"}),
    ("with username bob, password s3cr3tpw and host db-1", {"username": "bob", "password": "s3cr3tpw", "host": "db-1"}),
    ("with username bob and check it", {"username": "bob"}),
    ("with username bob and restart deployment checkout", {"username": "bob"}),
    ("with greeting=\"hello, name is bob and mode set to x\"", {"greeting": "hello, name is bob and mode set to x"}),
    ("with key token set to SECRET-e2e-3f6a9d2c7b18.", {"token": "SECRET-e2e-3f6a9d2c7b18"}),  # gitleaks:allow
])
async def test_the_keys_that_were_all_read_stay_typed(cluster, action, noun, words, data):
    pa = await _answered(f"Create a {noun} named c1 in namespace shop {words}", action, **_TEAM_B, data=[{"key": k, "value": v} for k, v in data.items()])
    assert isinstance(pa, dict) and pa["action"] == action, pa


def test_a_long_run_of_spaces_between_a_key_and_its_value_is_read_quickly():
    from k8s_agent.actions.generators import _unread_pair

    started = time.monotonic()
    assert _unread_pair("create secret c1 with key a" + " " * 50000 + "b", {"a": "b"}) is None
    assert time.monotonic() - started < 2


@pytest.mark.parametrize("name, data", [
    ("cm_create", {"e2e": "one"}), ("cm_replace", {"e2e": "three"}), ("para_cm_create", {"e2e": "one"}), ("para_cm_create_2", {"e2e": "one"}),
    ("secret_create", {"token": None}), ("secret_rotate", {"token": None}),
])
def test_the_live_prompts_state_no_other_key(name, data):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    import k8s_agent_live_test as live

    from k8s_agent.actions.generators import _unread_key, _unread_pair

    entry = live.PARAPHRASES.get(name) or live.PROMPTS[name][1]
    values = {k: v or {"secret_create": live.SECRET_CREATED, "secret_rotate": live.SECRET_ROTATED}[name] for k, v in data.items()}
    assert _unread_key(entry, values) is None and _unread_pair(entry, values) is None


# ---------------------------------------------------------------- what a request only speaks of changes nothing


@pytest.mark.asyncio
@pytest.mark.parametrize("ask, names", [
    ("delete configmaps flags-1 and flags-2 in shop; the cleanup job did not delete flags-2", ["flags-1", "flags-2"]),
    ("delete configmaps flags-1 and flags-2 in shop. The nightly job keeps flags-2 around for no reason.", ["flags-1", "flags-2"]),
    ("delete configmaps flags-1 and flags-2 in shop; the nightly cleanup never removed flags-1", ["flags-1", "flags-2"]),
    ("The cleanup removed everything except configmap flags-1 in shop; delete it", ["flags-1"]),
    ("We deleted all configmaps but flags-1 in shop. Delete configmap flags-1 now", ["flags-1"]),
    ("Every pod is fine but configmap flags-1 in shop is stale; delete it", ["flags-1"]),
    ("The app was fine but configmap flags-1 in shop is stale; delete it", ["flags-1"]),
    ("I don't want to keep the configmap flags-1 in shop; delete it", ["flags-1"]),
    ("There is no need to keep configmap flags-1 in shop, delete it", ["flags-1"]),
    ("delete configmaps flags-1 and flags-2 in shop; nobody should keep flags-1 around", ["flags-1", "flags-2"]),
    ("delete configmaps flags-1 and flags-2 in shop; no team must keep flags-1", ["flags-1", "flags-2"]),
    ("delete configmaps flags-1 and flags-2 in shop; the team no longer keeps flags-1", ["flags-1", "flags-2"]),
    ("delete configmaps flags-1 and flags-2 in shop; we do not need to keep flags-1", ["flags-1", "flags-2"]),
    ("delete configmaps flags-1 and flags-2 in shop; we no longer want to keep flags-1", ["flags-1", "flags-2"]),
    ("delete configmaps flags-1 and flags-2 in shop; there is no reason flags-1 should stay", ["flags-1", "flags-2"]),
    ("delete configmaps flags-1 and flags-2 in shop; I don't think flags-1 must stay", ["flags-1", "flags-2"]),
    ("Why keep configmap flags-1 in shop? Please delete it.", ["flags-1"]),
    ("helm uninstall does not delete configmap flags-1 in shop; delete it for me", ["flags-1"]),
    ("The migration ended, leaving configmap flags-1 orphaned in shop: delete it", ["flags-1"]),
    ("cleanup job keeps skipping configmap flags-1 in shop, so delete it", ["flags-1"]),
    ("Delete nothing but configmap flags-1 in shop", ["flags-1"]),
    ("Delete configmap flags-1 in shop, other than that nothing should change", ["flags-1"]),
    ("The cleanup job deletes old ones but otherwise keeps flags-1; delete configmap flags-1 in shop", ["flags-1"]),
    ("Delete configmap flags-1 in shop. Do not touch any object other than flags-1.", ["flags-1"]),
    ("Delete configmap flags-1 in shop. Besides flags-1 nothing should change.", ["flags-1"]),
    ("Delete configmap flags-1 in shop; flags-1 should not be there", ["flags-1"]),
    ("Delete configmap flags-1 in shop, it was already deleted in team-a", ["flags-1"]),
    ("Delete configmap flags-1 in shop; flags-1 must stay in team-a", ["flags-1"]),
])
async def test_a_report_or_a_double_negative_leaves_no_name_out(cluster, ask, names):
    assert _targets(await _answered(ask, "delete", kind="configmap", names=names, namespace="shop")) == {("shop", n) for n in names}


@pytest.mark.asyncio
@pytest.mark.parametrize("leaving", [
    "but keep flags-2", "but not flags-2", ", not flags-2", "; do not delete flags-2", ". Please don't touch flags-2", ", leave flags-2 alone", "; flags-2 must stay", ". I want to keep flags-2",
    ", keeping flags-2", "without touching flags-2", "; flags-2 should not be deleted", "except flags-2", ". You must not remove the configmap flags-2",
    ", other than that keep flags-2", ", apart from that keep flags-2", ", aside from that keep flags-2", ". Aside from this leave flags-2 alone", "; besides that do not delete flags-2", ", otherwise keep flags-2",
    ", beyond that please keep flags-2", ", except for that keep flags-2",
    ". Nobody uses flags-1 but keep flags-2", ". There is no rush and please keep flags-2", ". We should keep flags-2", ". Nobody minds, flags-2 must stay",
    ", and never flags-2", "; do not under any circumstances delete flags-2", ". I'd rather keep flags-2",
])
async def test_an_instruction_to_leave_a_name_is_followed(cluster, leaving):
    asked = f"Delete configmap flags-1 in shop{leaving if leaving[0] in ';,.' else ' ' + leaving}"
    assert _targets(await _answered(asked, "delete", kind="configmap", names=["flags-1", "flags-2"], namespace="shop")) == {("shop", "flags-1")}


@pytest.mark.asyncio
@pytest.mark.parametrize("ask", [
    "Delete configmaps flags-1 and flags-2 in shop but keep flags-2", "Delete configmaps flags-1 and flags-2 in shop. Do not delete flags-2.",
])
async def test_a_name_asked_for_and_excluded_is_refused(cluster, ask):
    reason = await _answered(ask, "delete", kind="configmap", names=["flags-1", "flags-2"], namespace="shop")
    assert "names flags-2 to be deleted and also says to leave it alone" in reason


def test_reading_what_is_left_out_takes_no_longer_with_a_long_request():
    from k8s_agent.actions import planned

    for seed in ("not ", "keep the ", "do not delete ", "except a ", " ", "and "):
        started = time.monotonic()
        planned.left_out(seed * (40000 // len(seed)) + "checkout", ["checkout", "a"], "ConfigMap")
        planned.asked_text(seed * (40000 // len(seed)))
        assert time.monotonic() - started < 2, seed


@pytest.mark.asyncio
@pytest.mark.parametrize("words", [
    "to check the memory usage of the node", "so I can test the service account permissions", "to reach the checkout service on port 8080", "(no labels needed)",
    "because the old one had a memory limit of 1Gi", ". The last one was on node node-a", ". It should not restart checkout",
])
async def test_a_field_a_pod_request_only_speaks_of_stays_typed(cluster, words):
    pa = await _answered(f"Run a pod tmp in shop with image busybox:1.36 {words}", "run", name="tmp", image="busybox:1.36", namespace="shop")
    assert isinstance(pa, dict) and pa["action"] == "run", pa


@pytest.mark.asyncio
@pytest.mark.parametrize("words", [
    "with a memory limit of 128Mi", "with memory 128Mi", "and 128Mi of memory", "using service account builder", "with service account builder to test its permissions", "on node node-a",
    "that mounts pvc data", "with privileged access", "with the label team=a", "listening on port 8080", "and never restart it", "to check DNS, with a cpu limit of 100m",
    "to check DNS with a cpu limit of 100m", "with host network",
])
async def test_a_field_a_pod_request_states_and_no_one_read_goes_the_generic_way(cluster, words):
    assert await _answered(f"Run a pod tmp in shop with image busybox:1.36 {words}", "run", name="tmp", image="busybox:1.36", namespace="shop") == "generic"


@pytest.mark.asyncio
@pytest.mark.parametrize("ask, action, params", [
    ("Create a configmap c1 in shop with mode=fast (no labels needed)", "create_configmap", {"name": "c1", "data": [{"key": "mode", "value": "fast"}]}),
    ("Create a configmap c1 in shop for the metadata labels tool with mode=fast", "create_configmap", {"name": "c1", "data": [{"key": "mode", "value": "fast"}]}),
    ("Create a configmap c1 with two entries, mode=fast and size=9, in shop", "create_configmap", {"name": "c1", "data": [{"key": "mode", "value": "fast"}, {"key": "size", "value": "9"}]}),
    ("Create a configmap c1 in shop with mode=fast because checkout is set to read it", "create_configmap", {"name": "c1", "data": [{"key": "mode", "value": "fast"}]}),
    ("Create a ResourceQuota team in shop limiting it to 10 pods; the team has 3 services there", "create_quota", {"name": "team", "hard": [{"resource": "pods", "value": "10"}]}),
    ("Create quota team in shop with 1 load balancer services.loadbalancers=1", "create_quota", {"name": "team", "hard": [{"resource": "services.loadbalancers", "value": "1"}]}),
    ("Create a token for service account builder in shop; the old one expired 2 days ago", "create_token", {"name": "builder"}),
    ("Create a token for service account builder in shop, the job needs it every 5 minutes", "create_token", {"name": "builder"}),
    ('Create a cronjob restart-check in shop with image busybox:1.36, schedule "0 2 * * *"', "create_cronjob", {"name": "restart-check", "image": ["busybox:1.36"], "schedule": "0 2 * * *"}),
    ('Create a cronjob nightly in shop with image busybox:1.36, schedule "0 2 * * *". It should not restart checkout.', "create_cronjob", {"name": "nightly", "image": ["busybox:1.36"], "schedule": "0 2 * * *"}),
    ("Create a role reader in shop that can get and list pods, so the team can watch and debug", "create_role", {"name": "reader", "verbs": ["get", "list"], "resources": ["pods"]}),
    ("Create a deployment web2 in shop with image nginx:1.27. We had 3 pods crashing in the old one.", "create_deployment", {"name": "web2", "image": ["nginx:1.27"]}),
    ("Create priorityclass urgent with value 1000 that can preempt lower priority pods", "create_priorityclass", {"name": "urgent", "value": 1000}),
])
async def test_what_a_create_only_speaks_of_stays_typed(cluster, ask, action, params):
    pa = await _answered(ask, action, namespace="shop", **params)
    assert isinstance(pa, dict) and pa["action"] == action, pa


@pytest.mark.asyncio
@pytest.mark.parametrize("ask, action, params", [
    ("Create a ResourceQuota team in shop with 10 pods and 3 services", "create_quota", {"name": "team", "hard": [{"resource": "pods", "value": "10"}]}),
    ("Create a token for service account builder in shop that expires in 2 days", "create_token", {"name": "builder"}),
    ("Create a 1 hour token for service account builder in shop", "create_token", {"name": "builder"}),
    ('Create a cronjob nightly in shop with image busybox:1.36, schedule "0 2 * * *", and never restart it', "create_cronjob", {"name": "nightly", "image": ["busybox:1.36"], "schedule": "0 2 * * *"}),
    ('Create a cronjob nightly in shop with image busybox:1.36, schedule "0 2 * * *", restart policy Never', "create_cronjob", {"name": "nightly", "image": ["busybox:1.36"], "schedule": "0 2 * * *"}),
    ("Create a role reader in shop that can get, list and watch pods", "create_role", {"name": "reader", "verbs": ["get", "list"], "resources": ["pods"]}),
    ("Create priorityclass urgent with value 1000 that never preempts other pods", "create_priorityclass", {"name": "urgent", "value": 1000}),
])
async def test_what_a_create_states_and_no_one_read_goes_the_generic_way(cluster, ask, action, params):
    assert await _answered(ask, action, namespace="shop", **params) == "generic"


@pytest.mark.asyncio
@pytest.mark.parametrize("words, decided", [("or deny it if it is invalid", True), ("and deny csr-ops", False)])
async def test_approving_one_request_with_a_condition_is_not_two_decisions(cluster, words, decided):
    pa = await _answered(f"Approve csr csr-plain, {words}", "certificate_approve", names=["csr-plain"])
    assert (isinstance(pa, dict) and pa["action"] == "certificate_approve") if decided else pa == "generic"


@pytest.mark.parametrize("prompt, meant", [
    ("set the memory limit to 3Gi on checkout; do not change the init container", False),
    ("set the memory limit to 3Gi on checkout, leave the migrate init container alone", False),
    ("set the memory limit to 3Gi on checkout, wait for the init container to finish", False),
    ("set the memory limit to 3Gi on checkout. OOM kills started after the migrate init container ran.", False),
    ("the init container of checkout is fine; set its memory limit to 3Gi", False),
    ("set the memory limit of the init container of checkout to 3Gi", True),
    ("give the migrate init container of checkout 3Gi", True),
    ("don't restart anything; raise the memory limit of the migrate container of checkout to 3Gi", True),
])
def test_an_init_container_only_spoken_of_is_not_the_one_to_change(prompt, meant):
    from k8s_agent.actions.set_resources import init_container_meant

    assert init_container_meant(prompt, {"container": None}, {"init_container_names": ["migrate"], "containers": [{"name": "app"}]}) is meant


@pytest.mark.asyncio
@pytest.mark.parametrize("ask, namespace", [
    ("delete configmap app-config but keep the one in namespace team-a", "shop"), ("delete configmap app-config, not the one in the team-a namespace", "shop"),
    ("delete configmap app-config; the team-a one stays", "shop"), ("delete configmap app-config. Nothing in namespace team-a uses it.", "shop"),
    ("delete configmap app-config (in team-a)", "team-a"), ("delete configmap app-config. It is in team-a.", "team-a"), ("delete app-config, a configmap in team-a", "team-a"),
    ("delete configmap app-config in namespace team-a but not in namespace shop", "team-a"),
])
async def test_an_object_is_deleted_where_the_request_says(cluster, ask, namespace):
    cluster.objects["ConfigMap"] += [_cm("app-config", namespace="team-a")]
    assert _targets(await _answered(ask, "delete", kind="configmap", names=["app-config"])) == {(namespace, "app-config")}


@pytest.mark.asyncio
@pytest.mark.parametrize("ask, namespace", [
    ("Create configmap settings with mode=fast, not in namespace team-a", "shop"), ("Create configmap settings with mode=fast. Do not create it in namespace team-a.", "shop"),
    ("Create configmap settings with mode=fast. Put it in team-a.", "team-a"), ("Create configmap settings with mode=fast (in team-a)", "team-a"),
    ("Create configmap settings with mode=fast. It belongs in namespace team-a.", "team-a"),
])
async def test_an_object_is_created_where_the_request_says(cluster, ask, namespace):
    assert _targets(await _answered(ask, "create_configmap", name="settings", data=[{"key": "mode", "value": "fast"}])) == {(namespace, "settings")}


@pytest.mark.asyncio
async def test_an_objects_namespace_is_never_guessed(cluster):
    cluster.objects["ConfigMap"] += [_cm("app-config", namespace="team-a"), _cm("app-config", namespace="ari")]
    # Two places asked for: one delete has one.
    assert await _answered("delete configmap app-config in team-a, then in ari", "delete", kind="configmap", names=["app-config"]) == "generic"
    ask, params = "delete configmap app-config for the job in team-a", {"kind": "configmap", "names": ["app-config"]}
    for given in ({}, {"namespace": "team-a"}):
        assert "speaks of team-a" in await _answered(ask, "delete", **params, **given)
    # The caller's own namespace and the model's reading say the same.
    assert _targets(await _answered(ask, "delete", default="team-a", **params, namespace="team-a")) == {("team-a", "app-config")}
    assert _targets(await _answered(ask, "delete", default="team-a", **params)) == {("team-a", "app-config")}


@pytest.mark.asyncio
@pytest.mark.parametrize("ask, namespace", [
    ("team-a: delete configmap app-config", "team-a"), ("删除 team-a 的 configmap app-config", "team-a"), ("在 team-a 环境删除 configmap app-config", "team-a"),
    ("删除 configmap app-config，不要动 team-a 的", "shop"), ("删除 configmap app-config，team-a 环境报警了", None),
])
async def test_an_objects_place_that_heads_the_request_or_stands_in_chinese_text(cluster, ask, namespace):
    cluster.objects["ConfigMap"] += [_cm("app-config", namespace="team-a")]
    answer = await _answered(ask, "delete", kind="configmap", names=["app-config"])
    if namespace:
        assert _targets(answer) == {(namespace, "app-config")}
    else:
        assert "speaks of team-a" in answer
