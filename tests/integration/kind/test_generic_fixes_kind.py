"""Generic operations and sealed actions against a real API server (a local kind cluster; see conftest.py): a delete by
selector runs as one uid-bound delete per approved object, a server-side apply that creates a RoleBinding is rated on
its body, and a sealed scale is refused at approval when an autoscaler has started to scale its object.

Cluster: one control plane and at least one worker that can pull registry.k8s.io/pause:3.10, no metrics-server. Each
test works in a namespace of its own, deleted afterwards.
"""

import json

import pytest

pytest.importorskip("kubernetes")

import k8s_fixtures as fx  # noqa: E402
from test_k8s_capabilities import ScriptedLLM, _change, _ctx  # noqa: E402

from common.capabilities_base import StepRefused  # noqa: E402
from k8s_agent.actions import request_level  # noqa: E402
from k8s_agent.capabilities import apply_approved_change, propose_change  # noqa: E402
from k8s_agent.tools import discovery, operations, sealing  # noqa: E402

pytestmark = [pytest.mark.kind, pytest.mark.asyncio]

PAUSE = "registry.k8s.io/pause:3.10"
NOTHING = {"find_workload": {"resolution": None, "candidates": []}}


@pytest.fixture
def agent(agent_kube, monkeypatch):
    monkeypatch.setenv(sealing.KEY_ENV, "kind-sealing-key-0123456789-abcdefghij")  # gitleaks:allow
    monkeypatch.setenv(operations.SELF_NAMESPACE_ENV, "ari")
    monkeypatch.setenv(operations.SELF_NAMES_ENV, "ari-k8s-agent")
    return agent_kube


async def _create(kube, kind, namespace, body):
    return await kube.create(await discovery.resolve(kube, kind), namespace, body, False)


async def _names(kube, kind, namespace, selector=None):
    return sorted(o["metadata"]["name"] for o in await kube.list_clean(await discovery.resolve(kube, kind), namespace, selector))


async def _uid(kube, kind, name, namespace):
    return (await kube.get_clean(await discovery.resolve(kube, kind), name, namespace))["metadata"]["uid"]


def _cm(name, namespace, **labels):
    return {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": name, "namespace": namespace, "labels": labels}, "data": {"a": "1"}}


async def _propose(prompt, *, ops=None, reply=None):
    if ops is not None:
        # A request a request-level typed action's gate passes is offered to those actions first; the model declines them.
        first = (_change(action="other"),) if request_level.offered(prompt) else ()
        llm = ScriptedLLM(*first, "OPERATIONS_JSON: " + json.dumps({"operations": ops}))
    else:
        llm = ScriptedLLM(reply)
    result = await propose_change.run(_ctx("propose_change", prompt, results=NOTHING, llm=llm))
    assert "pending_action" in result, result
    return fx.a2a_round_trip(result["pending_action"])


async def _apply(pa):
    return (await apply_approved_change.run(_ctx("apply_approved_change", "ok", params=pa, confirmed=True, attempt=1)))["action_result"]


async def test_a_delete_by_selector_deletes_each_approved_object_by_its_uid(agent, namespace, monkeypatch):
    kube = agent
    for name in ("c1", "c2", "c3"):
        await _create(kube, "ConfigMap", namespace, _cm(name, namespace, app="x"))
    await _create(kube, "ConfigMap", namespace, _cm("keep", namespace, app="y"))
    uids = {name: await _uid(kube, "ConfigMap", name, namespace) for name in ("c1", "c2", "c3")}
    pa = await _propose(f"delete every configmap with label app=x in namespace {namespace}",
                        ops=[{"verb": "deletecollection", "kind": "ConfigMap", "namespace": namespace, "options": {"labelSelector": "app=x"}}])
    assert pa["dry_run"][0]["status"] == "ok" and pa["dry_run"][0]["count"] == 3 and pa["categories"] == ["deletecollection:ConfigMap"]
    assert await _names(kube, "ConfigMap", namespace, "app=x") == ["c1", "c2", "c3"]

    real = kube.delete_clean
    sent = []

    async def racing(kind, name, ns, dry_run, options=None, scrub=()):
        if not dry_run:
            sent.append((name, (options or {}).get("preconditions")))
        if not dry_run and name == "c1":
            # After the approval's check and before the deletes reach them: c2 is replaced by another object of its
            # name, c3 is deleted by someone else, and c4 starts to match the selector.
            await real(kind, "c2", ns, False)
            await _create(kube, "ConfigMap", ns, _cm("c2", ns, app="x"))
            await real(kind, "c3", ns, False)
            await _create(kube, "ConfigMap", ns, _cm("c4", ns, app="x"))
        return await real(kind, name, ns, dry_run, options, scrub=scrub)

    monkeypatch.setattr(kube, "delete_clean", racing)
    done = await _apply(pa)
    result = done["operations"][0]
    assert done["status"] == "succeeded" and result["outcome"] == "done", done
    assert result["result"]["deleted"] == 1
    assert sorted(result["result"]["skipped"], key=lambda s: s["name"]) == [
        {"name": "c2", "why": "replaced by another object of that name"}, {"name": "c3", "why": "already gone"}]
    assert sent == [("c1", {"uid": uids["c1"]}), ("c2", {"uid": uids["c2"]}), ("c3", {"uid": uids["c3"]})]
    # The replacement c2 and the newcomer c4 were never approved: both are still there.
    assert await _names(kube, "ConfigMap", namespace, "app=x") == ["c2", "c4"]
    assert await _names(kube, "ConfigMap", namespace, "app=y") == ["keep"]


async def test_a_delete_by_selector_that_matches_more_since_the_proposal_is_refused(agent, namespace):
    kube = agent
    await _create(kube, "ConfigMap", namespace, _cm("c1", namespace, app="x"))
    pa = await _propose(f"delete every configmap with label app=x in namespace {namespace}",
                        ops=[{"verb": "deletecollection", "kind": "ConfigMap", "namespace": namespace, "options": {"labelSelector": "app=x"}}])
    await _create(kube, "ConfigMap", namespace, _cm("c9", namespace, app="x"))
    with pytest.raises(StepRefused, match="now also matches c9"):
        await _apply(pa)
    assert await _names(kube, "ConfigMap", namespace, "app=x") == ["c1", "c9"]


async def test_a_server_side_apply_that_creates_a_rolebinding_to_cluster_admin_is_critical(agent, namespace):
    body = {"roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "cluster-admin"},
            "subjects": [{"kind": "User", "apiGroup": "rbac.authorization.k8s.io", "name": "bob"}]}
    pa = await _propose(f"server-side apply a rolebinding bob-admin in namespace {namespace} binding cluster-admin to user bob",
                        ops=[{"verb": "apply", "kind": "RoleBinding", "namespace": namespace, "name": "bob-admin", "body": body}])
    assert pa["categories"] == ["apply:RoleBinding"] and pa["dry_run"][0]["status"] == "ok"
    assert pa["risk_tier"] == "critical", pa["risks"]
    assert any(r["level"] == "critical" and "binds cluster-admin" in r["message"] for r in pa["risks"])
    assert not any("could not be read" in r["message"] for r in pa["risks"])
    assert await _names(agent, "RoleBinding", namespace) == []


async def test_a_sealed_scale_is_refused_at_approval_when_an_hpa_now_scales_it(agent, namespace):
    kube = agent
    rs = {"apiVersion": "apps/v1", "kind": "ReplicaSet", "metadata": {"name": "solo"},
          "spec": {"replicas": 1, "selector": {"matchLabels": {"app": "solo"}},
                   "template": {"metadata": {"labels": {"app": "solo"}}, "spec": {"terminationGracePeriodSeconds": 1,
                                                                                  "containers": [{"name": "app", "image": PAUSE, "imagePullPolicy": "IfNotPresent"}]}}}}
    await _create(kube, "ReplicaSet", namespace, rs)
    pa = await _propose(f"scale replicaset solo to 2 in namespace {namespace}",
                        reply="CHANGE_JSON: " + json.dumps({"action": "scale", "params": {"kind": "replicaset", "namespace": namespace, "name": "solo",
                                                                                          "replicas": 2, "replicas_quote": "to 2"}}))
    assert pa["action"] == "scale" and pa["categories"] == ["patch:ReplicaSet/scale"]
    hpa = {"apiVersion": "autoscaling/v2", "kind": "HorizontalPodAutoscaler", "metadata": {"name": "solo-hpa", "namespace": namespace},
           "spec": {"scaleTargetRef": {"apiVersion": "apps/v1", "kind": "ReplicaSet", "name": "solo"}, "minReplicas": 1, "maxReplicas": 3}}
    await _create(kube, "HorizontalPodAutoscaler", namespace, hpa)
    with pytest.raises(StepRefused, match=f"HorizontalPodAutoscaler solo-hpa now scales ReplicaSet {namespace}/solo.*Nothing was changed"):
        await _apply(pa)
    raw = await kube.get_clean(await discovery.resolve(kube, "ReplicaSet"), "solo", namespace)
    assert raw["spec"]["replicas"] == 1
