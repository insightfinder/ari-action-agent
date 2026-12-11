"""The typed actions planned as exact operations (`actions/planned.py`) against a real API server (a local kind
cluster; see conftest.py): the real discovery, server-side dry run, strategic merge patches, subresources (scale,
ephemeralcontainers), EndpointSlices and HPA conditions. A planted canary in a pod template's env must appear in no
proposal, model prompt or result.

Cluster: one control plane and one worker whose nodes can pull registry.k8s.io/pause:3.10 and busybox:1.36, and no
metrics-server. Cluster-scoped actions (taint, a node label, node debugging) act on the worker of that throwaway
cluster only; the taints are removed again.
"""

import asyncio
import json
import time

import pytest

pytest.importorskip("kubernetes")

import k8s_fixtures as fx  # noqa: E402
from test_k8s_capabilities import ScriptedLLM, _ctx  # noqa: E402

from k8s_agent.actions import kube_operations  # noqa: E402
from k8s_agent.capabilities import apply_approved_change, propose_change  # noqa: E402
from k8s_agent.tools import discovery, sealing  # noqa: E402

pytestmark = [pytest.mark.kind, pytest.mark.asyncio]

PAUSE = "registry.k8s.io/pause:3.10"
BUSYBOX = "busybox:1.36"
NOTHING = {"find_workload": {"resolution": None, "candidates": []}}


@pytest.fixture(autouse=True)
def sealed(monkeypatch):
    monkeypatch.setenv(sealing.KEY_ENV, "kind-sealing-key-0123456789-abcdefghij")  # gitleaks:allow
    monkeypatch.setattr(kube_operations, "MAX_CHECK_SECONDS", 90)


def _deployment(name, namespace, image=PAUSE, port=8080, replicas=1):
    container = {"name": "app", "image": image, "imagePullPolicy": "IfNotPresent", "env": [{"name": "TOKEN", "value": fx.CANARY}],
                 "ports": [{"containerPort": port}], "resources": {"requests": {"cpu": "10m", "memory": "16Mi"}}}
    return {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": name, "namespace": namespace},
            "spec": {"replicas": replicas, "selector": {"matchLabels": {"app": name}},
                     "template": {"metadata": {"labels": {"app": name}}, "spec": {"terminationGracePeriodSeconds": 1, "containers": [container]}}}}


async def _create(kube, kind, namespace, body):
    return await kube.create(await discovery.resolve(kube, kind), namespace, body, False)


async def _get(kube, kind, name, namespace=None):
    return await kube.get_clean(await discovery.resolve(kube, kind), name, namespace)


async def _until(probe, timeout=180, what="the condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = await probe()
        if value:
            return value
        await asyncio.sleep(2)
    raise AssertionError(f"{what} was not reached")


async def _ready(kube, name, namespace):
    async def probe():
        raw = await _get(kube, "Deployment", name, namespace)
        status = raw.get("status") or {}
        current = (status.get("observedGeneration") or 0) >= raw["metadata"]["generation"]
        return raw if current and (status.get("readyReplicas") or 0) == raw["spec"]["replicas"] and (status.get("updatedReplicas") or 0) == raw["spec"]["replicas"] else None

    return await _until(probe, what=f"Deployment {namespace}/{name} ready")


async def _pods(kube, namespace, app):
    return [p for p in await kube.list_clean(await discovery.resolve(kube, "Pod"), namespace) if (p["metadata"].get("labels") or {}).get("app") == app and not p["metadata"].get("deletionTimestamp")]


def _no_canary(*things):
    for thing in things:
        assert fx.CANARY not in json.dumps(thing, default=str)


def _answer(action, **params):
    return "CHANGE_JSON: " + json.dumps({"action": action, "params": params})


def _flat(action, **fields):
    return "CHANGE_JSON: " + json.dumps({"action": action, **fields})


def _resolved(name, namespace):
    return {"find_workload": {"resolution": {"scope": "deployment", "namespace": namespace, "name": name}}}


async def _propose(prompt, reply, results=NOTHING):
    llm = ScriptedLLM(reply)
    result = await propose_change.run(_ctx("propose_change", prompt, results=results, llm=llm))
    _no_canary(result, llm.prompts)
    assert "pending_action" in result, result
    pa = result["pending_action"]
    assert pa["sealed_operations"] and pa["categories"] == sorted(set(pa["categories"])) and pa["operations_display"]
    return fx.a2a_round_trip(pa)


async def _apply(pa):
    result = (await apply_approved_change.run(_ctx("apply_approved_change", "", params=pa, confirmed=True, attempt=1)))["action_result"]
    _no_canary(result)
    return result


async def test_label_annotate_set_env_and_service_account_on_a_deployment(agent_kube, namespace):
    kube = agent_kube
    await _create(kube, "Deployment", namespace, _deployment("web", namespace))
    await _create(kube, "Service", namespace, {"apiVersion": "v1", "kind": "Service", "metadata": {"name": "web"},
                                             "spec": {"selector": {"app": "web"}, "ports": [{"port": 80, "targetPort": 8080}]}})
    await _ready(kube, "web", namespace)
    pod = (await _pods(kube, namespace, "web"))[0]["metadata"]["name"]

    pa = await _propose(f"remove label app from pod {pod} in namespace {namespace}",
                        _answer("label", kind="pod", namespace=namespace, name=pod, labels=[{"key": "app", "value": None}]))
    messages = " ".join(r["message"] for r in pa["risks"])
    assert "Service web stops selecting this pod" in messages and "stops selecting its own pod" in messages
    assert (await _get(kube, "Pod", pod, namespace))["metadata"]["labels"]["app"] == "web", "the dry run changed the pod"
    done = await _apply(pa)
    assert done["status"] == "succeeded", done
    assert "app" not in (await _get(kube, "Pod", pod, namespace))["metadata"]["labels"]

    pa = await _propose("annotate deployment web owner=team-a", _flat("annotate", annotations=[{"key": "owner", "value": "team-a"}]), _resolved("web", namespace))
    assert (await _apply(pa))["status"] == "succeeded"
    assert (await _get(kube, "Deployment", "web", namespace))["metadata"]["annotations"]["owner"] == "team-a"

    await _ready(kube, "web", namespace)
    pa = await _propose("set env LOG_LEVEL=debug on deployment web", _flat("set_env", env=[{"name": "LOG_LEVEL", "value": "debug"}]), _resolved("web", namespace))
    assert pa["categories"] == ["patch:Deployment"]
    done = await _apply(pa)
    assert done["status"] == "succeeded", done
    env = {e["name"]: e for e in (await _get(kube, "Deployment", "web", namespace))["spec"]["template"]["spec"]["containers"][0]["env"]}
    # TOKEN is kept (the read masks its value).
    assert env["LOG_LEVEL"]["value"] == "debug" and "TOKEN" in env

    await _create(kube, "ServiceAccount", namespace, {"apiVersion": "v1", "kind": "ServiceAccount", "metadata": {"name": "reader"}})
    await _ready(kube, "web", namespace)
    pa = await _propose("set serviceaccount of deployment web to reader", _flat("set_service_account", service_account="reader"), _resolved("web", namespace))
    assert not any("does not exist" in r["message"] for r in pa["risks"])
    assert (await _apply(pa))["status"] == "succeeded"
    assert (await _get(kube, "Deployment", "web", namespace))["spec"]["template"]["spec"]["serviceAccountName"] == "reader"


async def test_expose_set_selector_autoscale_and_scale_a_replicaset(agent_kube, namespace):
    kube = agent_kube
    await _create(kube, "Deployment", namespace, _deployment("api", namespace))
    await _ready(kube, "api", namespace)

    pa = await _propose("expose deployment api --port=80 --target-port=8080 --name=api-svc",
                        _flat("expose", ports=[{"port": 80, "target_port": 8080}], service_name="api-svc"), _resolved("api", namespace))
    assert pa["categories"] == ["create:Service"]
    done = await _apply(pa)
    assert done["status"] == "succeeded" and done["verification"]["check"]["ready_endpoints"] >= 1, done

    await _create(kube, "Deployment", namespace, _deployment("api2", namespace))
    await _ready(kube, "api2", namespace)
    pa = await _propose(f"kubectl set selector service api-svc app=api2 -n {namespace}",
                        _answer("set_selector", kind="service", namespace=namespace, name="api-svc", selector=[{"key": "app", "value": "api2"}]))
    assert any(r["level"] == "high" for r in pa["risks"])
    done = await _apply(pa)
    assert done["status"] == "succeeded", done
    assert (await _get(kube, "Service", "api-svc", namespace))["spec"]["selector"] == {"app": "api2"}

    pa = await _propose("autoscale deployment api --min=1 --max=3 --cpu-percent=70",
                        _flat("autoscale", min=1, min_quote="--min=1", max=3, max_quote="--max=3", cpu_percent=70, cpu_percent_quote="--cpu-percent=70"),
                        _resolved("api", namespace))
    assert pa["categories"] == ["create:HorizontalPodAutoscaler"] and any("metrics API" in r["message"] for r in pa["risks"])
    done = await _apply(pa)
    # No metrics-server in this cluster: the HPA exists and says it cannot read CPU.
    assert done["status"] == "applied_unverified" and done["verification"]["check"]["conditions"], done
    assert done["operations"][0]["verification"]["ok"] is True, "the HPA was not read back as approved"
    hpa = await _get(kube, "HorizontalPodAutoscaler", "api", namespace)
    assert hpa["spec"]["maxReplicas"] == 3

    rs = {"apiVersion": "apps/v1", "kind": "ReplicaSet", "metadata": {"name": "solo"},
          "spec": {"replicas": 1, "selector": {"matchLabels": {"app": "solo"}},
                   "template": {"metadata": {"labels": {"app": "solo"}}, "spec": {"terminationGracePeriodSeconds": 1, "containers": [{"name": "app", "image": PAUSE}]}}}}
    await _create(kube, "ReplicaSet", namespace, rs)
    pa = await _propose(f"scale replicaset solo to 2 in namespace {namespace}",
                        _answer("scale", kind="replicaset", namespace=namespace, name="solo", replicas=2, replicas_quote="to 2"))
    assert pa["categories"] == ["patch:ReplicaSet/scale"]
    done = await _apply(pa)
    assert done["status"] == "succeeded" and done["verification"]["check"]["replicas"] == 2, done


async def test_run_debug_and_set_subject(agent_kube, namespace):
    kube = agent_kube
    pa = await _propose(f"kubectl run tmp -n {namespace} --image={BUSYBOX} --restart=Never -- sleep 3600",
                        _answer("run", namespace=namespace, name="tmp", image=BUSYBOX, args=["sleep", "3600"], restart="Never"))
    assert pa["categories"] == ["create:Pod"]
    done = await _apply(pa)
    assert done["status"] == "succeeded", done

    pa = await _propose(f"kubectl debug pod tmp -n {namespace} -it --image={BUSYBOX} --target=tmp",
                        _answer("debug", kind="pod", namespace=namespace, name="tmp", mode="ephemeral", image=BUSYBOX, container="tmp"))
    assert pa["categories"] == ["patch:Pod/ephemeralcontainers"] and pa["reversible"] is False
    done = await _apply(pa)
    assert done["status"] == "succeeded", done
    assert (await _get(kube, "Pod", "tmp", namespace))["spec"]["ephemeralContainers"][0]["targetContainerName"] == "tmp"

    pa = await _propose(f"kubectl debug pod tmp -n {namespace} --copy-to=tmp-copy",
                        _answer("debug", kind="pod", namespace=namespace, name="tmp", mode="copy", copy_name="tmp-copy"))
    done = await _apply(pa)
    assert done["status"] == "succeeded", done
    copy_ = await _get(kube, "Pod", "tmp-copy", namespace)
    assert not copy_["metadata"].get("labels") and "ephemeralContainers" not in copy_["spec"]

    await _create(kube, "RoleBinding", namespace, {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding", "metadata": {"name": "viewers"},
                                                 "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "view"}, "subjects": []})
    pa = await _propose(f"add user alice to rolebinding viewers in {namespace}",
                        _answer("set_subject", kind="rolebinding", namespace=namespace, name="viewers", subjects=[{"kind": "User", "name": "alice"}]))
    assert pa["risk_tier"] == "high" and pa["categories"] == ["patch:RoleBinding"]
    assert (await _apply(pa))["status"] == "succeeded"
    assert (await _get(kube, "RoleBinding", "viewers", namespace))["subjects"] == [{"kind": "User", "apiGroup": "rbac.authorization.k8s.io", "name": "alice"}]
    pa = await _propose(f"remove user alice from rolebinding viewers in {namespace}",
                        _answer("set_subject", kind="rolebinding", namespace=namespace, name="viewers", remove=True, subjects=[{"kind": "User", "name": "alice"}]))
    assert (await _apply(pa))["status"] == "succeeded"
    assert not (await _get(kube, "RoleBinding", "viewers", namespace)).get("subjects")


async def test_taint_a_worker_with_no_execute_and_label_it(agent_kube, namespace):
    kube = agent_kube
    worker = next(n["metadata"]["name"] for n in await kube.list_clean(await discovery.resolve(kube, "Node")) if "node-role.kubernetes.io/control-plane" not in (n["metadata"].get("labels") or {}))
    pod = {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "victim"},
           "spec": {"nodeName": worker, "terminationGracePeriodSeconds": 0, "containers": [{"name": "app", "image": PAUSE}]}}
    await _create(kube, "Pod", namespace, pod)
    await _until(lambda: _phase(kube, "victim", namespace), what="the victim pod running")
    try:
        pa = await _propose(f"taint node {worker} ari-test=evict:NoExecute",
                            _answer("taint", kind="node", name=worker, taints=[{"key": "ari-test", "value": "evict", "effect": "NoExecute"}]))
        risk = next(r for r in pa["risks"] if "evicts" in r["message"])
        assert risk["level"] == "critical" and "victim" in risk["message"]
        done = await _apply(pa)
        assert done["status"] == "succeeded", done
        assert not await _exists(kube, "victim", namespace)

        pa = await _propose(f"taint node {worker} ari-test-", _answer("taint", kind="node", name=worker, taints=[{"key": "ari-test", "remove": True}]))
        assert (await _apply(pa))["status"] == "succeeded"
        assert not any(t["key"] == "ari-test" for t in (await _get(kube, "Node", worker))["spec"].get("taints") or [])

        pa = await _propose(f"label node {worker} ari-test=yes", _answer("label", kind="node", name=worker, labels=[{"key": "ari-test", "value": "yes"}]))
        assert (await _apply(pa))["status"] == "succeeded"
        pa = await _propose(f"label node {worker} ari-test-", _answer("label", kind="node", name=worker, labels=[{"key": "ari-test", "value": None}]))
        assert (await _apply(pa))["status"] == "succeeded"
    finally:
        node = await _get(kube, "Node", worker)
        left = [t for t in node["spec"].get("taints") or [] if t["key"] == "ari-test"]
        if left:
            await kube.patch_clean(await discovery.resolve(kube, "Node"), worker, None, {"spec": {"taints": [t for t in node["spec"]["taints"] if t["key"] != "ari-test"]}}, "application/merge-patch+json", False)


async def _phase(kube, name, namespace):
    raw = await _get(kube, "Pod", name, namespace)
    return (raw.get("status") or {}).get("phase") == "Running"


async def _exists(kube, name, namespace):
    try:
        await _get(kube, "Pod", name, namespace)
    except Exception:  # noqa: BLE001
        return False
    return True
