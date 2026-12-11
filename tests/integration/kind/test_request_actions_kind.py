"""The request-level typed actions against a real API server (a local kind cluster; see conftest.py): `delete` of
any kind with its per-kind facts and the wait until gone, the `create_*` generators, `create_token` and
`certificate_approve` / `certificate_deny`. For each, the real server-side dry run changes nothing, the approved
write lands bound to the approved uid, and the verification reads the outcome from the cluster. A planted canary (a
Secret's value) must appear in no proposal, result or error.

Cluster: any kind cluster whose nodes can pull registry.k8s.io/pause:3.10. Cluster-scoped objects (namespaces, a
CRD, ClusterRoles, certificate signing requests) are created by the tests under unique names and removed.
"""

import asyncio
import base64
import json
import time
import uuid

import pytest

pytest.importorskip("kubernetes")

import k8s_fixtures as fx  # noqa: E402
from test_k8s_capabilities import ScriptedLLM, _change, _ctx  # noqa: E402

from k8s_agent.actions import kube_operations  # noqa: E402
from k8s_agent.capabilities import apply_approved_change, propose_change  # noqa: E402
from k8s_agent.tools import sealing, typed_objects, write  # noqa: E402

pytestmark = [pytest.mark.kind, pytest.mark.asyncio]

PAUSE = "registry.k8s.io/pause:3.10"
NOTHING = {"find_workload": {"resolution": None, "candidates": []}}
LITERAL = "Lit3ral-Pa55-kind"


@pytest.fixture(autouse=True)
def sealing_key(monkeypatch):
    monkeypatch.setenv(sealing.KEY_ENV, "kind-sealing-key-0123456789-abcdefghij")  # gitleaks:allow


def _no_canary(*things):
    for thing in things:
        text = json.dumps(thing, default=str)
        assert fx.CANARY not in text and LITERAL not in text and base64.b64encode(fx.CANARY.encode()).decode() not in text


async def _propose(prompt, action, **params):
    llm = ScriptedLLM(_change(action=action, params=params))
    result = await propose_change.run(_ctx("propose_change", prompt, results=NOTHING, llm=llm))
    _no_canary(result)
    assert "pending_action" in result, result
    return fx.a2a_round_trip(result["pending_action"])


async def _apply(pa, attempt=1):
    result = (await apply_approved_change.run(_ctx("apply_approved_change", "", params=pa, confirmed=True, attempt=attempt)))["action_result"]
    _no_canary(result)
    return result


async def _gone(kube, kind, name, namespace=None, timeout=120):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            await kube.get_clean(kind, name, namespace)
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "status", None) == 404:
                return
            raise
        await asyncio.sleep(1)
    raise AssertionError(f"{kind} {name} is still there")


async def _kind(kube, name, api_version="v1"):
    from k8s_agent.tools import discovery

    return await discovery.resolve(kube, name, api_version)


def _unique(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:6]}"


async def test_a_namespace_delete_lists_its_contents_dry_runs_and_waits_until_gone(agent_kube):
    kube, name = agent_kube, _unique("ari-p2b-ns")
    await kube.create("Namespace", None, {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": name}}, False)
    await kube.create("ConfigMap", name, {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "flags"}, "data": {"a": "b"}}, False)
    pa = await _propose(f"delete namespace {name}", "delete", kind="namespace", names=[name])
    assert pa["risk_tier"] == "critical" and pa["categories"] == ["delete:Namespace"]
    contents = next(r["message"] for r in pa["risks"] if "is deleted with it" in r["message"])
    assert "ConfigMap" in contents and pa["dry_run"][0]["status"] == "ok"
    assert (await kube.get_clean("Namespace", name))["metadata"].get("deletionTimestamp") is None, "the dry run deleted it"
    done = await _apply(pa)
    assert done["status"] == "succeeded", done
    await _gone(kube, "Namespace", name, timeout=5)


async def test_a_crd_delete_counts_its_custom_resources(agent_kube, namespace):
    kube, group = agent_kube, f"{uuid.uuid4().hex[:6]}.ari.example"
    crd = {"apiVersion": "apiextensions.k8s.io/v1", "kind": "CustomResourceDefinition", "metadata": {"name": f"widgets.{group}"},
           "spec": {"group": group, "scope": "Namespaced", "names": {"kind": "Widget", "plural": "widgets", "singular": "widget"},
                    "versions": [{"name": "v1", "served": True, "storage": True,
                                  "schema": {"openAPIV3Schema": {"type": "object", "x-kubernetes-preserve-unknown-fields": True}}}]}}
    await kube.create("CustomResourceDefinition", None, crd, False)
    from k8s_agent.tools import catalog, discovery

    widget = catalog.custom(group, "v1", "widgets", "Widget", True)
    for _ in range(30):
        try:
            for i in range(2):
                await kube.create(widget, namespace, {"apiVersion": f"{group}/v1", "kind": "Widget", "metadata": {"name": f"w{i}"}}, False)
            break
        except Exception:  # noqa: BLE001 — the new API takes a moment to be served
            await asyncio.sleep(1)
    discovery.forget(kube)
    pa = await _propose(f"delete crd widgets.{group}", "delete", kind="crd", names=[f"widgets.{group}"])
    assert any("Every Widget (2, in 1 namespace(s))" in r["message"] and r["level"] == "critical" for r in pa["risks"]), pa["risks"]
    done = await _apply(pa)
    assert done["status"] == "succeeded", done


async def test_an_object_a_finalizer_holds_is_reported_with_it(agent_kube, namespace):
    kube = agent_kube
    await kube.create("ConfigMap", namespace, {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "held", "finalizers": ["example.io/hold"]}}, False)
    pa = await _propose(f"delete configmap held in namespace {namespace}", "delete", kind="configmap", names=["held"], namespace=namespace)
    assert any("example.io/hold" in n for n in pa["notes"])
    sealed = kube_operations.opened(pa)
    ops, snapshot = sealed["operations"], sealed["snapshot"]
    [result] = (await write.execute_operations(ops, snapshot))["operations"]
    assert result["outcome"] == "done", result
    outcome = await typed_objects.wait_deleted(ops, 2)
    assert outcome["status"] == "in_progress" and "example.io/hold" in outcome["detail"], outcome
    await kube.patch_clean("ConfigMap", "held", namespace, {"metadata": {"finalizers": None}}, "application/merge-patch+json", False)
    await _gone(kube, "ConfigMap", "held", namespace)


async def test_a_bare_pod_is_deleted_here_with_the_grace_period_asked_for(agent_kube, namespace):
    kube = agent_kube
    spec = {"terminationGracePeriodSeconds": 1, "containers": [{"name": "app", "image": PAUSE, "imagePullPolicy": "IfNotPresent"}]}
    await kube.create("Pod", namespace, {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "bare"}, "spec": spec}, False)
    pa = await _propose(f"delete pod bare in namespace {namespace} with a grace period of 0 seconds", "delete", kind="pod", names=["bare"],
                        namespace=namespace, grace_period_seconds=0, grace_period_quote="grace period of 0 seconds")
    assert pa["action"] == "delete" and any("nothing recreates it" in r["message"] for r in pa["risks"])
    done = await _apply(pa)
    assert done["status"] == "succeeded", done


async def test_generators_create_what_the_request_states_and_keep_secret_values_hidden(agent_kube, namespace):
    kube = agent_kube
    await kube.create(await _kind(kube, "Secret"), namespace, {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "source"}, "stringData": {"password": fx.CANARY}}, False)
    pa = await _propose(f"kubectl create secret generic api -n {namespace} --from-literal=token={LITERAL} with password from secret source key password",
                        "create_secret", name="api", namespace=namespace, data=[{"key": "token", "value": LITERAL},
                                                                                {"key": "password", "from_secret": {"name": "source", "key": "password"}}])
    assert pa["touches_secrets"] is True and pa["dry_run"][0]["status"] == "not_dry_runnable"  # a Secret's data is never dry-run
    with pytest.raises(Exception):
        await kube.get_clean(await _kind(kube, "Secret"), "api", namespace)
    done = await _apply(pa)
    assert done["status"] == "succeeded", done
    raw = await kube.get_clean(await _kind(kube, "Secret"), "api", namespace)
    assert set(raw["data"]) == {"token", "password"} and raw["data"]["token"].startswith("[MASKED")

    for prompt, action, params in [
        (f"create configmap flags -n {namespace} --from-literal=beta=on", "create_configmap", {"name": "flags", "namespace": namespace, "data": [{"key": "beta", "value": "on"}]}),
        (f"create serviceaccount builder -n {namespace}", "create_serviceaccount", {"name": "builder", "namespace": namespace}),
        (f"create role reader --verb=get,list --resource=pods,deployments -n {namespace}", "create_role",
         {"name": "reader", "namespace": namespace, "verbs": ["get", "list"], "resources": ["pods", "deployments"]}),
        (f"create rolebinding reader --role=reader --serviceaccount={namespace}:builder -n {namespace}", "create_rolebinding",
         {"name": "reader", "namespace": namespace, "role": "reader", "serviceaccounts": [f"{namespace}:builder"]}),
        (f"create service clusterip web --tcp=80:8080 -n {namespace}", "create_service", {"name": "web", "namespace": namespace, "service_type": "clusterip", "tcp": ["80:8080"]}),
        (f"create quota team --hard=pods=10 -n {namespace}", "create_quota", {"name": "team", "namespace": namespace, "hard": [{"resource": "pods", "value": "10"}]}),
        (f"create pdb web --selector=app=web --min-available=1 -n {namespace}", "create_poddisruptionbudget",
         {"name": "web", "namespace": namespace, "selector": "app=web", "min_available": "1"}),
        (f"create deployment web --image={PAUSE} --replicas=1 -n {namespace}", "create_deployment", {"name": "web", "namespace": namespace, "image": [PAUSE], "replicas": 1}),
        (f"create job once --image={PAUSE} -n {namespace}", "create_job", {"name": "once", "namespace": namespace, "image": [PAUSE]}),
    ]:
        pa = await _propose(prompt, action, **params)
        assert pa["dry_run"][0]["status"] == "ok", (action, pa["dry_run"])
        done = await _apply(pa)
        assert done["status"] == "succeeded", (action, done)
    rules = (await kube.get_clean(await _kind(kube, "Role", "rbac.authorization.k8s.io/v1"), "reader", namespace))["rules"]
    assert {"apiGroups": ["apps"], "resources": ["deployments"], "verbs": ["get", "list"]} in rules
    # An existing object is refused as kubectl create refuses it.
    llm = ScriptedLLM(_change(action="create_configmap", params={"name": "flags", "namespace": namespace, "data": [{"key": "beta", "value": "on"}]}))
    result = await propose_change.run(_ctx("propose_change", f"create configmap flags -n {namespace} --from-literal=beta=on", results=NOTHING, llm=llm))
    assert "already exists" in result["refusal"]["reason"]


async def test_a_token_request_is_not_dry_run_and_the_token_is_masked(agent_kube, namespace):
    kube = agent_kube
    await kube.create(await _kind(kube, "ServiceAccount"), namespace, {"apiVersion": "v1", "kind": "ServiceAccount", "metadata": {"name": "ci"}}, False)
    pa = await _propose(f"create a token for serviceaccount ci -n {namespace} with duration 10m", "create_token", name="ci", namespace=namespace, duration="10m")
    assert pa["dry_run"][0]["status"] != "ok" and pa["categories"] == ["create:ServiceAccount/token"]
    done = await _apply(pa)
    token = done["operations"][0]["result"]["token"]
    assert done["status"] == "applied_unverified" and token.startswith("[MASKED"), done


def _csr_pem(cn, orgs=()):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn), *(x509.NameAttribute(NameOID.ORGANIZATION_NAME, o) for o in orgs)])
    return x509.CertificateSigningRequestBuilder().subject_name(subject).sign(key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM)


async def test_certificate_requests_are_approved_and_denied_with_their_subject(agent_kube):
    kube = agent_kube
    names = {"admin": _unique("ari-p2b-csr-admin"), "plain": _unique("ari-p2b-csr-plain")}
    # The API server itself refuses a kube-apiserver-client request for system:masters; a group a ClusterRoleBinding
    # binds to cluster-admin is the privileged case it lets through.
    group, crb = _unique("ari-p2b-admins"), await _kind(kube, "ClusterRoleBinding", "rbac.authorization.k8s.io/v1")
    await kube.create(crb, None, {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "ClusterRoleBinding", "metadata": {"name": group},
                                  "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "cluster-admin"},
                                  "subjects": [{"apiGroup": "rbac.authorization.k8s.io", "kind": "Group", "name": group}]}, False)
    for which, cn, orgs in (("admin", "eve", [group]), ("plain", "jane", [])):
        body = {"apiVersion": "certificates.k8s.io/v1", "kind": "CertificateSigningRequest", "metadata": {"name": names[which]},
                "spec": {"request": base64.b64encode(_csr_pem(cn, orgs)).decode(), "signerName": "kubernetes.io/kube-apiserver-client",
                         "usages": ["client auth"], "expirationSeconds": 600}}
        await kube.create(await _kind(kube, "CertificateSigningRequest", "certificates.k8s.io/v1"), None, body, False)
    try:
        pa = await _propose(f"approve csr {names['admin']}", "certificate_approve", names=[names["admin"]])
        assert pa["risk_tier"] == "critical" and any(group in r["message"] and r["level"] == "critical" for r in pa["risks"]), pa["risks"]
        assert pa["before"]["requests"][0]["subject"].startswith(f"CN=eve; O={group}")
        pa = await _propose(f"approve csr {names['plain']}", "certificate_approve", names=[names["plain"]])
        assert pa["risk_tier"] == "high" and pa["dry_run"][0]["status"] == "ok"
        done = await _apply(pa)
        # kind's controller-manager signs kube-apiserver-client requests within seconds.
        assert done["status"] == "succeeded" and done["verification"]["check"]["certificate_issued"] == {names["plain"]: True}, done
        pa = await _propose(f"kubectl certificate deny {names['admin']}", "certificate_deny", names=[names["admin"]])
        done = await _apply(pa)
        assert done["status"] == "succeeded", done
        raw = await kube.get_clean(await _kind(kube, "CertificateSigningRequest", "certificates.k8s.io/v1"), names["admin"])
        assert [c["type"] for c in raw["status"]["conditions"]] == ["Denied"]
    finally:
        for name in names.values():
            await kube.delete_clean(await _kind(kube, "CertificateSigningRequest", "certificates.k8s.io/v1"), name, None, False)
        await kube.delete_clean(crb, group, None, False)
