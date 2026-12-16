"""The typed actions on a resolved workload or node against a real API server (a local kind cluster; see conftest.py): for each, the real
server-side dry run changes nothing, the approved write lands, and the verification reads the outcome from the
cluster. A planted canary in every pod template's env must appear in no proposal, result or error.

Cluster: one control plane and two workers (`kind create cluster --config` with two `role: worker` nodes) whose
nodes can pull registry.k8s.io/pause:3.10, registry.k8s.io/pause:3.9 and busybox:1.36. Cluster-scoped actions
(cordon, drain) act on a worker of that throwaway cluster only.
"""

import asyncio
import json
import time

import pytest

pytest.importorskip("kubernetes")

import k8s_fixtures as fx  # noqa: E402
from test_k8s_capabilities import ScriptedLLM, _change, _ctx  # noqa: E402

from k8s_agent.capabilities import apply_approved_change, propose_change  # noqa: E402

pytestmark = [pytest.mark.kind, pytest.mark.asyncio]

PAUSE = "registry.k8s.io/pause:3.10"
PAUSE_OLD = "registry.k8s.io/pause:3.9"
BUSYBOX = "busybox:1.36"


def _container(name="app", image=PAUSE):
    return {"name": name, "image": image, "imagePullPolicy": "IfNotPresent", "env": [{"name": "TOKEN", "value": fx.CANARY}]}


def _template(app, image=PAUSE):
    return {"metadata": {"labels": {"app": app}}, "spec": {"terminationGracePeriodSeconds": 1, "containers": [_container(image=image)]}}


def _workload(kind, name, namespace, replicas=2, image=PAUSE):
    spec = {"selector": {"matchLabels": {"app": name}}, "template": _template(name, image)}
    if kind != "DaemonSet":
        spec["replicas"] = replicas
    if kind == "StatefulSet":
        spec["serviceName"] = name
    return {"apiVersion": "apps/v1", "kind": kind, "metadata": {"name": name, "namespace": namespace}, "spec": spec}


async def _ready(kube, kind, name, namespace, timeout=180):
    """Until the workload's controller reports every pod ready for its current spec."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        raw = await kube.get(kind, name, namespace)
        status, spec = raw.get("status") or {}, raw.get("spec") or {}
        current = (status.get("observedGeneration") or 0) >= (raw["metadata"].get("generation") or 0)
        if kind == "DaemonSet":
            done = current and status.get("desiredNumberScheduled") and status.get("numberReady") == status.get("desiredNumberScheduled")
        else:
            done = current and (status.get("readyReplicas") or 0) == spec.get("replicas", 1) and (status.get("updatedReplicas") or 0) == spec.get("replicas", 1)
        if done:
            return raw
        await asyncio.sleep(2)
    raise AssertionError(f"{kind} {namespace}/{name} did not become ready")


def _resolved(kind, name, namespace):
    if kind == "Deployment":
        return {"find_workload": {"resolution": {"scope": "deployment", "namespace": namespace, "name": name}}}
    if kind == "Node":
        return {"find_workload": {"resolution": {"scope": "node", "kind": "Node", "namespace": None, "name": name}}}
    return {"find_workload": {"resolution": {"scope": "workload", "kind": kind, "namespace": namespace, "name": name}}}


def _no_canary(*things):
    for thing in things:
        assert fx.CANARY not in json.dumps(thing, default=str)


async def _propose_with(prompt, change, results):
    llm = ScriptedLLM(change)
    result = await propose_change.run(_ctx("propose_change", prompt, results=results, llm=llm))
    _no_canary(result, llm.prompts)
    assert "pending_action" in result, result
    return fx.a2a_round_trip(result["pending_action"])


async def _apply(pa, attempt=1):
    result = (await apply_approved_change.run(_ctx("apply_approved_change", "", params=pa, confirmed=True, attempt=attempt)))["action_result"]
    _no_canary(result)
    return result


def _fingerprint(raw):
    meta = raw["metadata"]
    return meta.get("generation"), json.dumps(raw.get("spec"), sort_keys=True)


async def test_statefulset_restart_and_scale(agent_kube, namespace):
    kube = agent_kube
    await kube.create("StatefulSet", namespace, _workload("StatefulSet", "db", namespace), False)
    before = await _ready(kube, "StatefulSet", "db", namespace)

    pa = await _propose_with("restart statefulset db", _change(action="rollout_restart"), _resolved("StatefulSet", "db", namespace))
    assert pa["action"] == "rollout_restart" and pa["risk_tier"] == "high" and pa["dry_run"]["dry_run"] is True
    assert _fingerprint(await kube.get("StatefulSet", "db", namespace)) == _fingerprint(before), "the dry run changed the StatefulSet"
    done = await _apply(pa)
    assert done["status"] == "succeeded", done
    raw = await kube.get("StatefulSet", "db", namespace)
    assert raw["spec"]["template"]["metadata"]["annotations"]["kubectl.kubernetes.io/restartedAt"] == pa["restarted_at"]

    before = await _ready(kube, "StatefulSet", "db", namespace)
    pa = await _propose_with("scale statefulset db to 3 replicas", _change(action="scale", replicas=3, replicas_quote="to 3 replicas"),
                             _resolved("StatefulSet", "db", namespace))
    assert _fingerprint(await kube.get("StatefulSet", "db", namespace)) == _fingerprint(before)
    done = await _apply(pa)
    assert done["status"] == "succeeded", done
    assert (await kube.get("StatefulSet", "db", namespace))["status"]["readyReplicas"] == 3
    # A retried step after its own write: the real server's managedFields name this agent's field manager.
    again = await _apply(pa, attempt=2)
    assert again["applied"]["already_at_target"] is True and again["applied"]["field_manager"] == "ari-k8s-agent", again

    # Template CPU and a startup probe on the StatefulSet, verified on its new pods.
    before = await _ready(kube, "StatefulSet", "db", namespace)
    change = _change(action="set_resources", container="app", resources={"requests": {"cpu": {"value": "50m", "quote": "50m"}}})
    pa = await _propose_with("set the cpu request of statefulset db to 50m", change, _resolved("StatefulSet", "db", namespace))
    assert _fingerprint(await kube.get("StatefulSet", "db", namespace)) == _fingerprint(before)
    done = await _apply(pa)
    assert done["status"] == "succeeded", done
    pod = await kube.get("Pod", "db-0", namespace)
    assert pod["spec"]["containers"][0]["resources"]["requests"]["cpu"] == "50m"

    # A StatefulSet whose container has probes (busybox: pause has no shell to run a check in).
    probed = _workload("StatefulSet", "probed", namespace, replicas=1, image=BUSYBOX)
    container = probed["spec"]["template"]["spec"]["containers"][0]
    container.update(command=["sh", "-c", "sleep 3600"], startupProbe={"exec": {"command": ["true"]}, "periodSeconds": 10, "failureThreshold": 6},
                     livenessProbe={"exec": {"command": ["true"]}, "periodSeconds": 10, "failureThreshold": 3})
    await kube.create("StatefulSet", namespace, probed, False)
    before = await _ready(kube, "StatefulSet", "probed", namespace)
    change = _change(action="set_startup_probe", container="app", startup_time_quote="5 minutes")
    pa = await _propose_with("give statefulset probed 5 minutes to start", change, _resolved("StatefulSet", "probed", namespace))
    assert pa["failure_threshold"] == 30 and _fingerprint(await kube.get("StatefulSet", "probed", namespace)) == _fingerprint(before)
    done = await _apply(pa)
    assert done["status"] == "succeeded", done
    assert (await kube.get("StatefulSet", "probed", namespace))["spec"]["template"]["spec"]["containers"][0]["startupProbe"]["failureThreshold"] == 30

    # One pod deleted: the controller recreates it under the same name, with a new uid.
    old = await kube.get("Pod", "db-1", namespace)
    pa = await _propose_with("delete pod db-1", _change(action="delete_pod", pod="db-1"), _resolved("StatefulSet", "db", namespace))
    assert (await kube.get("Pod", "db-1", namespace))["metadata"]["uid"] == old["metadata"]["uid"], "the dry run deleted the pod"
    done = await _apply(pa)
    assert done["status"] == "succeeded", done
    assert (await kube.get("Pod", "db-1", namespace))["metadata"]["uid"] != old["metadata"]["uid"]


async def test_daemonset_restart(agent_kube, namespace):
    kube = agent_kube
    await kube.create("DaemonSet", namespace, _workload("DaemonSet", "agent", namespace), False)
    before = await _ready(kube, "DaemonSet", "agent", namespace)
    pa = await _propose_with("restart daemonset agent", _change(action="rollout_restart"), _resolved("DaemonSet", "agent", namespace))
    assert _fingerprint(await kube.get("DaemonSet", "agent", namespace)) == _fingerprint(before)
    done = await _apply(pa)
    assert done["status"] == "succeeded", done


async def test_set_image_pause_resume_and_rollback(agent_kube, namespace):
    kube = agent_kube
    await kube.create("Deployment", namespace, _workload("Deployment", "web", namespace), False)
    before = await _ready(kube, "Deployment", "web", namespace)
    results = _resolved("Deployment", "web", namespace)

    pa = await _propose_with(f"set the image of deployment web to {PAUSE_OLD}", _change(action="set_image", image=PAUSE_OLD), results)
    assert pa["risk_tier"] == "high" and _fingerprint(await kube.get("Deployment", "web", namespace)) == _fingerprint(before)
    done = await _apply(pa)
    assert done["status"] == "succeeded", done
    assert (await kube.get("Deployment", "web", namespace))["spec"]["template"]["spec"]["containers"][0]["image"] == PAUSE_OLD

    pa = await _propose_with("pause the rollout of deployment web", _change(action="rollout_pause"), results)
    assert not (await kube.get("Deployment", "web", namespace))["spec"].get("paused")
    assert (await _apply(pa))["status"] == "succeeded"
    pa = await _propose_with("resume the rollout of deployment web", _change(action="rollout_resume"), results)
    assert (await _apply(pa))["status"] == "succeeded"
    assert not (await kube.get("Deployment", "web", namespace))["spec"].get("paused")

    before = await _ready(kube, "Deployment", "web", namespace)
    pa = await _propose_with("roll back deployment web to the previous revision", _change(action="rollout_undo"), results)
    assert pa["images"] == {"app": PAUSE} and "containers" not in json.dumps(pa["snapshot"])
    assert _fingerprint(await kube.get("Deployment", "web", namespace)) == _fingerprint(before), "the dry run rolled back"
    done = await _apply(pa)
    assert done["status"] == "succeeded", done
    raw = await kube.get("Deployment", "web", namespace)
    assert raw["spec"]["template"]["spec"]["containers"][0]["image"] == PAUSE
    # The env value came back from the old revision's template, and never through the proposal.
    assert raw["spec"]["template"]["spec"]["containers"][0]["env"] == [{"name": "TOKEN", "value": fx.CANARY}]


async def test_cronjob_suspend_and_run_now(agent_kube, namespace):
    kube = agent_kube
    pod = {"restartPolicy": "Never", "containers": [{**_container(image=BUSYBOX), "command": ["sh", "-c", "echo done"]}]}
    cronjob = {
        "apiVersion": "batch/v1", "kind": "CronJob", "metadata": {"name": "report", "namespace": namespace},
        "spec": {"schedule": "0 0 1 1 *", "jobTemplate": {"spec": {"backoffLimit": 0, "template": {"spec": pod}}}},
    }
    await kube.create("CronJob", namespace, cronjob, False)
    results = _resolved("CronJob", "report", namespace)

    pa = await _propose_with("suspend cronjob report", _change(action="suspend_cronjob"), results)
    assert pa["risk_tier"] == "high" and not (await kube.get("CronJob", "report", namespace))["spec"].get("suspend")
    assert (await _apply(pa))["status"] == "succeeded"
    assert (await kube.get("CronJob", "report", namespace))["spec"]["suspend"] is True
    pa = await _propose_with("resume cronjob report", _change(action="resume_cronjob"), results)
    assert (await kube.get("CronJob", "report", namespace))["spec"]["suspend"] is True, "the dry run resumed it"
    assert (await _apply(pa))["status"] == "succeeded"
    assert (await kube.get("CronJob", "report", namespace))["spec"]["suspend"] is False

    pa = await _propose_with("run cronjob report now", _change(action="create_job_from_cronjob"), results)
    assert pa["verbs"] == ["create"] and pa["reversible"] is False
    assert not await kube.list("Job", namespace), "the dry run created a Job"
    done = await _apply(pa)
    assert done["status"] == "succeeded", done
    job = await kube.get("Job", pa["job"], namespace)
    assert job["metadata"]["annotations"]["cronjob.kubernetes.io/instantiate"] == "manual"
    cron_uid = (await kube.get("CronJob", "report", namespace))["metadata"]["uid"]
    assert job["metadata"]["ownerReferences"][0]["uid"] == cron_uid and job["metadata"]["ownerReferences"][0]["controller"] is True


async def test_cordon_uncordon_and_drain_a_worker(agent_kube, namespace):
    kube = agent_kube
    nodes = [n for n in await kube.list("Node") if "node-role.kubernetes.io/control-plane" not in (n["metadata"].get("labels") or {})]
    assert len(nodes) >= 2, "the kind cluster needs two workers"
    deployment = _workload("Deployment", "spread", namespace, replicas=2)
    await kube.create("Deployment", namespace, deployment, False)
    await _ready(kube, "Deployment", "spread", namespace)
    pods = await kube.list("Pod", namespace, "app=spread")
    target = pods[0]["spec"]["nodeName"]
    results = _resolved("Node", target, None)
    try:
        pa = await _propose_with(f"cordon node {target}", _change(action="cordon"), results)
        assert pa["target"] == {"kind": "Node", "namespace": None, "name": target}
        assert not (await kube.get("Node", target))["spec"].get("unschedulable"), "the dry run cordoned the node"
        assert (await _apply(pa))["status"] == "succeeded"
        assert (await kube.get("Node", target))["spec"]["unschedulable"] is True
        pa = await _propose_with(f"uncordon node {target}", _change(action="uncordon"), results)
        assert (await _apply(pa))["status"] == "succeeded"
        assert not (await kube.get("Node", target))["spec"].get("unschedulable")

        pa = await _propose_with(f"drain node {target}", _change(action="drain"), results)
        assert f"Deployment/{namespace}/spread" in pa["workloads"] and pa["reversible"] is False
        assert not (await kube.get("Node", target))["spec"].get("unschedulable"), "the dry run cordoned the node"
        assert {p["metadata"]["uid"] for p in await kube.list("Pod", namespace, "app=spread")} == {p["metadata"]["uid"] for p in pods}, "the dry run evicted"
        done = await _apply(pa)
        assert done["status"] == "succeeded", json.dumps([done["applied"], done["verification"]])
        assert f"{namespace}/{pods[0]['metadata']['name']}" in done["applied"]["evicted"]
        assert not [p for p in await kube.list("Pod", namespace, "app=spread") if p["spec"].get("nodeName") == target and not p["metadata"].get("deletionTimestamp")]
    finally:
        await kube.patch_clean("Node", target, None, {"spec": {"unschedulable": False}}, "application/merge-patch+json", False)
