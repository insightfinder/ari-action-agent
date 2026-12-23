"""Verifying a change by the state it produced, not by the API accepting it.

An accepted patch and a live change are different statements. Success
follows Kubernetes' own rollout semantics, and the wait is bounded by the
Deployment's own `progressDeadlineSeconds` — InsightFinder's Java services
take minutes to start (startup probes allow ~160 s per pod), so any fixed
short timeout would report healthy rollouts as failures.

Pods that cannot be scheduled are classified from Cluster Autoscaler's
events and status (see `capacity.classify_pending`): a scale-up in
progress is waited for; a node group that cannot grow, or provisioning
that keeps failing (an EC2 quota, or no spot capacity), ends the wait early with the
reason. Nothing here ever rolls a change back — that is a change of its
own and needs its own request and approval.

A rollout that looks finished is watched a little longer before it is
called a success: a container that is killed for its memory limit is
"ready" for a few seconds after every start, so the first ready look
proves nothing (found live, 2026-10-14: a limit raised from 32Mi to 256Mi
was reported "succeeded" after 10 s while the new pod kept OOM-crashing).
"""

import asyncio
import time
from datetime import datetime

from ..stepkit import cluster_message
from . import capacity, governance, quantities, read

_FAILING_WAIT_REASONS = {
    "CrashLoopBackOff",
    "ImagePullBackOff",
    "ErrImagePull",
    "InvalidImageName",
    "CreateContainerConfigError",
    "CreateContainerError",
    "RunContainerError",
}
POLL_SECONDS = 10
# How long new pods must stay up, without a restart, after the rollout looks done.
STABILITY_SECONDS = 45


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def _new_pods(pods: list[dict], applied_at: datetime | None) -> list[dict]:
    if applied_at is None:
        return pods
    out = []
    for pod in pods:
        created = _parse(pod.get("created_at"))
        if created is None or created >= applied_at:
            out.append(pod)
    return out


def _pending(pods: list[dict]) -> list[dict]:
    out = []
    for pod in pods:
        if pod.get("phase") != "Pending" or pod.get("deleting"):
            continue
        scheduled = next((c for c in pod.get("conditions") or [] if c.get("type") == "PodScheduled"), None)
        if scheduled and scheduled.get("status") == "False":
            out.append(pod)
    return out


def _all_containers(pod: dict) -> list[dict]:
    """A pod's container statuses, its init containers' too: one that cannot start keeps the pod's own from starting,
    which then say only that they wait (PodInitializing)."""
    return [*(pod.get("init_containers") or []), *(pod.get("containers") or [])]


def _failing(pods: list[dict]) -> list[dict]:
    failing = []
    for pod in pods:
        for c in _all_containers(pod):
            state = c.get("state") or {}
            if state.get("state") == "waiting" and state.get("reason") in _FAILING_WAIT_REASONS:
                last = c.get("last_state") or {}
                failing.append(
                    {
                        "pod": pod.get("name"),
                        "container": c.get("name"),
                        "reason": state.get("reason"),
                        "last_termination": (
                            f"{last.get('reason')} (exit code {last.get('exit_code')})"
                            if last.get("state") == "terminated"
                            else None
                        ),
                    }
                )
    return failing


def _restart_counts(pods: list[dict]) -> dict:
    return {
        (pod.get("name"), c.get("name")): c.get("restart_count") or 0
        for pod in pods
        for c in _all_containers(pod)
    }


def _restarted_since(baseline: dict, pods: list[dict]) -> list[dict]:
    """New pods whose containers restarted, or are down, since the rollout first looked done."""
    out = []
    for pod in pods:
        for c in _all_containers(pod):
            key = (pod.get("name"), c.get("name"))
            state = c.get("state") or {}
            down = state.get("state") == "terminated" and (state.get("exit_code") or 0) != 0
            if (c.get("restart_count") or 0) > baseline.get(key, 0) or down or (
                state.get("state") == "waiting" and state.get("reason") in _FAILING_WAIT_REASONS
            ):
                last = c.get("last_state") or state
                out.append(
                    {
                        "pod": pod.get("name"),
                        "container": c.get("name"),
                        "reason": state.get("reason") or "Restarted",
                        "last_termination": (
                            f"{last.get('reason')} (exit code {last.get('exit_code')})"
                            if last.get("state") == "terminated"
                            else None
                        ),
                    }
                )
    return out


def _resources_match(pods: list[dict], container: str, applied: dict) -> bool:
    """At least one ready pod runs `container` with every applied value."""
    for pod in pods:
        if not any(c.get("ready") for c in pod.get("containers") or []):
            continue
        actual = (pod.get("resources") or {}).get(container) or {}
        ok = True
        for side, values in (applied or {}).items():
            for resource, value in (values or {}).items():
                have = (actual.get(side) or {}).get(resource)
                try:
                    if have is None or quantities.to_units(resource, have) != quantities.to_units(resource, value):
                        ok = False
                except ValueError:
                    ok = False
        if ok:
            return True
    return False


def wanted_replicas(view: dict, target: dict) -> int | None:
    """The replica count a `replicas` target asks for. A workload scaled up from 0 under an HPA (`autoscaler`, its
    bounds) is counted by that HPA from then on: any count within its bounds is as good as the approved one."""
    bounds, now = target.get("autoscaler"), view.get("replicas")
    if bounds and now and (bounds.get("min") or 1) <= now <= (bounds.get("max") or now):
        return now
    return target.get("replicas", now)


def moved_away(dep: dict, target: dict) -> str | None:
    """What no longer holds the approved value on the Deployment, or None. Something that manages the
    Deployment (a GitOps reconcile, a Helm upgrade, a person) can put its own value back while the
    rollout is watched; the rollout then never completes, and that is not "still in progress"."""
    kind = target.get("kind")
    if kind == "paused":
        if bool(dep.get("paused")) != bool(target.get("paused")):
            return f"the Deployment is {'paused' if dep.get('paused') else 'not paused'} again"
        return None
    if kind == "images":
        # An image change or a rollback: image automation or a Helm upgrade rolling forward puts its own image back.
        current = {c.get("name"): c.get("image") for c in (dep.get("template") or {}).get("containers") or []}
        for container, image in (target.get("images") or {}).items():
            if container not in current:
                return f"container {container} is no longer in the pod template"
            if current.get(container) != image:
                return f"container {container} runs image {current.get(container)} again, not the approved {image}"
        return None
    if kind == "replicas":
        if dep.get("replicas") != wanted_replicas(dep, target):
            return f"spec.replicas is {dep.get('replicas')} again, not the approved {target.get('replicas')}"
        return None
    if kind == "startup_probe":
        container = target.get("container")
        spec = next((c for c in (dep.get("template") or {}).get("containers") or [] if c.get("name") == container), None)
        probe = (spec or {}).get("startup_probe") or {}
        if spec is None:
            return f"container {container} is no longer in the pod template"
        if (probe.get("failure_threshold"), probe.get("period_seconds")) != (target.get("failure_threshold"), target.get("period_seconds")):
            return (
                f"the startup probe of container {container} is "
                + (f"failureThreshold {probe.get('failure_threshold')} x periodSeconds {probe.get('period_seconds')}" if probe else "gone")
                + f" again, not the approved failureThreshold {target.get('failure_threshold')} x periodSeconds {target.get('period_seconds')}"
            )
        return None
    if kind != "resources":
        return None
    container = target.get("container")
    current = next((c.get("resources") or {} for c in (dep.get("template") or {}).get("containers") or [] if c.get("name") == container), None)
    if current is None:
        return f"container {container} is no longer in the pod template"
    for side, values in (target.get("resources") or {}).items():
        for resource, value in (values or {}).items():
            have = (current.get(side) or {}).get(resource)
            try:
                same = have is not None and quantities.to_units(resource, have) == quantities.to_units(resource, value)
            except ValueError:
                same = False
            if not same:
                return f"{side}.{resource} of container {container} is {have} again, not the approved {value}"
    return None


def _about_this_change(cond: dict, generation_ok: bool, applied_at: datetime | None) -> bool:
    """Whether a Deployment condition describes the rollout this change started.

    A Deployment already stuck before the change (the case a resource fix is
    usually approved for) still carries the old ProgressDeadlineExceeded until
    the controller acts on the patch. Until it has observed the new generation,
    and for a condition last updated before the change was applied, the
    condition is the previous rollout's verdict, not this one's.
    """
    if not generation_ok:
        return False
    updated = _parse(cond.get("last_update"))
    return applied_at is None or updated is None or updated >= applied_at


def assess(dep: dict, target: dict, pods: list[dict], sched_events: list[dict], ca: dict, applied_at: datetime | None) -> dict:
    """One look at the cluster: `done` + `status`, or still in progress."""
    status = dep.get("status") or {}
    counts = {
        "desired": dep.get("replicas"),
        "updated": status.get("updated"),
        "ready": status.get("ready"),
        "available": status.get("available"),
    }
    generation_ok = (dep.get("observed_generation") or 0) >= (dep.get("generation") or 0)
    for cond in dep.get("conditions") or []:
        if (
            cond.get("type") == "Progressing"
            and cond.get("reason") == "ProgressDeadlineExceeded"
            and _about_this_change(cond, generation_ok, applied_at)
        ):
            return {"done": True, "status": "rollout_failed", "detail": cluster_message(cond.get("message")), "replicas": counts}

    new_pods = _new_pods(pods, applied_at)
    failing = _failing(new_pods)
    if failing:
        return {"done": True, "status": "new_pods_failing", "failing": failing, "replicas": counts}

    pending = _pending(new_pods)
    scheduling = None
    if pending:
        scheduling = capacity.classify_pending(pending, sched_events, ca)
        scheduling["pending_pods"] = len(pending)
        scheduling["node_groups"] = capacity.node_group_summary(ca)
        if scheduling["stop_waiting"]:
            return {"done": True, "status": "unschedulable", "scheduling": scheduling, "replicas": counts}

    kind = target.get("kind")
    if kind == "autoscaler":
        # The autoscaler moves the Deployment into the new bounds: at least `min` available, and no
        # more than `max` replicas (a lowered max scales down).
        minimum, maximum = target.get("min"), target.get("max")
        within_min = minimum is None or (status.get("available") or 0) >= minimum
        within_max = maximum is None or (dep.get("replicas") or 0) <= maximum
        if within_min and within_max:
            return {"done": True, "status": "succeeded", "replicas": counts}
    else:
        desired = wanted_replicas(dep, target)
        progressing = next((c for c in dep.get("conditions") or [] if c.get("type") == "Progressing"), None)
        # A paused Deployment scales but rolls nothing out: its pods may stay on an older template, and its
        # Progressing condition says it is paused.
        paused = kind == "replicas" and bool(dep.get("paused"))
        complete = (
            generation_ok
            and dep.get("replicas") == desired
            and all((status.get(k) or 0) == desired for k in (("ready", "available") if paused else ("updated", "ready", "available")))
            and (paused or progressing is None or progressing.get("reason") == "NewReplicaSetAvailable")
        )
        if complete and kind == "resources" and desired:  # at 0 replicas there is no pod to show the values
            complete = _resources_match(pods, target.get("container"), target.get("resources"))
        if complete:
            return {"done": True, "status": "succeeded", "replicas": counts}

    return {"done": False, "status": "in_progress", "scheduling": scheduling, "replicas": counts}


def _held(observed: float, watched: str, since: str, what: str) -> dict:
    """The outcome of a change that is in place and was watched for `observed` seconds: succeeded, with a note when the
    wait window ended before STABILITY_SECONDS were over."""
    out = {"done": True, "status": "succeeded", "stable_for_seconds": round(observed)}
    if observed < STABILITY_SECONDS:
        out["note"] = f"{watched} watched for only {round(observed)}s after {since} (the wait window ended); check the {what} again later."
    return out


async def wait_rollout(
    namespace: str,
    deployment: str,
    target: dict,
    applied_at: str,
    max_wait_seconds: float,
    poll_seconds: float | None = None,
) -> dict:
    """Poll until `assess` is done or `max_wait_seconds` elapse."""
    poll_seconds = POLL_SECONDS if poll_seconds is None else poll_seconds
    applied = _parse(applied_at)
    started = time.monotonic()
    stable_since: float | None = None
    baseline: dict = {}
    while True:
        dep = await read.get_deployment(namespace, deployment)
        elapsed = round(time.monotonic() - started)
        moved = moved_away(dep, target)
        if moved:
            return {
                "done": True,
                "status": "reverted",
                "detail": (
                    f"The change was applied, then undone: {moved}. Something that manages this Deployment, "
                    "most likely a GitOps reconcile or a Helm upgrade, restored its own value."
                ),
                "waited_seconds": elapsed,
            }
        pods = await read.list_pods(namespace, selector=dep.get("label_selector") or dep.get("selector") or None)
        sched_events: list[dict] = []
        ca: dict = {"available": False, "reason": "not needed"}
        if _pending(_new_pods(pods, applied)):
            sched_events = await read.list_scheduling_events(namespace)
            ca = await read.get_ca_status()
        verdict = assess(dep, target, pods, sched_events, ca, applied)
        elapsed = round(time.monotonic() - started)
        new_pods = _new_pods(pods, applied)
        if stable_since is not None:
            restarted = _restarted_since(baseline, new_pods)
            if restarted:
                return {
                    "done": True,
                    "status": "new_pods_failing",
                    "failing": restarted,
                    "detail": f"new pods restarted within {round(time.monotonic() - stable_since)}s of becoming ready",
                    "replicas": verdict.get("replicas"),
                    "waited_seconds": elapsed,
                }
        if verdict["done"] and verdict["status"] == "succeeded":
            if stable_since is None:
                stable_since, baseline = time.monotonic(), _restart_counts(new_pods)
            observed = time.monotonic() - stable_since
            if observed >= STABILITY_SECONDS or elapsed >= max_wait_seconds:
                return {**verdict, "waited_seconds": elapsed, **_held(observed, "Pods were", "becoming ready", "Deployment")}
            await asyncio.sleep(min(poll_seconds, max(1.0, STABILITY_SECONDS - observed)))
            continue
        stable_since = None
        if verdict["done"]:
            verdict["waited_seconds"] = elapsed
            return verdict
        if elapsed >= max_wait_seconds:
            scheduling = verdict.get("scheduling")
            if scheduling and scheduling.get("cause") == "failed_scheduling":
                verdict["status"] = "unschedulable"
            else:
                verdict["status"] = "in_progress"
                verdict["note"] = (
                    "The change is applied but the rollout had not finished when the wait window "
                    f"({int(max_wait_seconds)}s) ended"
                    + ("; Cluster Autoscaler is still adding nodes" if scheduling and scheduling.get("cause") == "scaling_up" else "")
                    + ". This is not a failure; check the Deployment again later."
                )
            verdict["done"] = True
            verdict["waited_seconds"] = elapsed
            return verdict
        await asyncio.sleep(min(poll_seconds, max(1.0, max_wait_seconds - elapsed)))


# ---------------------------------------------------------------- in-place pod resize


def _container_status(pod: dict, container: str) -> dict:
    return next((c for c in pod.get("containers") or [] if c.get("name") == container), {})


def _resize_condition(pod: dict, kind: str) -> dict | None:
    return next((c for c in pod.get("conditions") or [] if c.get("type") == kind and c.get("status") == "True"), None)


def _status_matches(pod: dict, container: str, approved: dict) -> bool:
    actual = (pod.get("status_resources") or {}).get(container)
    if actual is None:
        return False
    for side, values in (approved or {}).items():
        for resource, value in (values or {}).items():
            have = (actual.get(side) or {}).get(resource)
            try:
                if have is None or quantities.to_units(resource, have) != quantities.to_units(resource, value):
                    return False
            except ValueError:
                return False
    return True


async def wait_resize(
    namespace: str,
    pod: str,
    container: str,
    resources: dict,
    uid: str | None,
    max_wait_seconds: float,
    restarts_before: int | None = None,
    poll_seconds: float | None = None,
) -> dict:
    """Poll one pod after an in-place resize until the kubelet reports the approved values as applied.

    Succeeded: the same pod (uid) shows the approved values in `status.containerStatuses[].resources`, no
    PodResizePending/PodResizeInProgress condition is left, and the container is ready and stays up without a
    further restart for STABILITY_SECONDS (a restart is expected once under `RestartContainer`; a lowered
    memory limit can OOM-kill the restarted process right after). With `restarts_before` set (a restart is
    expected), nothing counts as applied until the container has restarted past it, so the old container
    still reporting ready is never taken as the result. Infeasible ends the wait at once; Deferred
    (the node has the room only once other pods shrink or leave) is waited for until the window ends.
    """
    poll_seconds = POLL_SECONDS if poll_seconds is None else poll_seconds
    started = time.monotonic()
    stable_since: float | None = None
    baseline = 0
    while True:
        view = await read.get_pod(namespace, pod)
        elapsed = round(time.monotonic() - started)
        base = {"pod": pod, "container": container, "waited_seconds": elapsed}
        if view is None or (uid and view.get("uid") != uid):
            return {
                **base,
                "done": True,
                "status": "pod_replaced",
                "detail": (
                    "The pod was replaced while the resize was being watched (it no longer exists, or has a new uid); "
                    "its replacement runs with the Deployment template's values."
                ),
            }
        pending = _resize_condition(view, "PodResizePending")
        in_progress = _resize_condition(view, "PodResizeInProgress")
        status = _container_status(view, container)
        state = status.get("state") or {}
        failing = state.get("state") == "waiting" and state.get("reason") in _FAILING_WAIT_REASONS
        base["restart_count"] = status.get("restart_count")
        if pending and pending.get("reason") == "Infeasible":
            return {
                **base,
                "done": True,
                "status": "resize_infeasible",
                "detail": "The kubelet cannot apply this resize on the pod's node: " + (cluster_message(pending.get("message")) or "Infeasible"),
            }
        applied = _status_matches(view, container, resources)
        if applied and failing:
            last = status.get("last_state") or {}
            return {
                **base,
                "done": True,
                "status": "container_failing",
                "detail": (
                    f"The resize was applied but container {container} is failing: {state.get('reason')}"
                    + (f" (last termination {last.get('reason')}, exit code {last.get('exit_code')})" if last.get("state") == "terminated" else "")
                ),
            }
        restarted = restarts_before is None or (status.get("restart_count") or 0) > restarts_before
        if applied and restarted and not pending and not in_progress and status.get("ready"):
            if stable_since is None:
                stable_since, baseline = time.monotonic(), status.get("restart_count") or 0
            elif (status.get("restart_count") or 0) > baseline:
                last = status.get("last_state") or {}
                return {
                    **base,
                    "done": True,
                    "status": "container_failing",
                    "detail": (
                        f"Container {container} restarted again within {round(time.monotonic() - stable_since)}s of the resize "
                        + (f"({last.get('reason')}, exit code {last.get('exit_code')})" if last.get("state") == "terminated" else "")
                    ).strip(),
                }
            observed = time.monotonic() - stable_since
            if observed >= STABILITY_SECONDS or elapsed >= max_wait_seconds:
                return {**base, **_held(observed, "The container was", "the resize was applied", "pod"), "node": view.get("node_name")}
        else:
            stable_since = None
        if elapsed >= max_wait_seconds:
            if pending and pending.get("reason") == "Deferred":
                return {
                    **base,
                    "done": True,
                    "status": "resize_deferred",
                    "detail": (
                        "The resize is accepted but deferred: the node does not have the room right now; the kubelet "
                        "applies it once it does. " + (cluster_message(pending.get("message")) or "")
                    ).strip(),
                }
            note = cluster_message((in_progress or {}).get("message"))
            return {
                **base,
                "done": True,
                "status": "in_progress",
                "note": (
                    "The resize was accepted but had not been reported as applied when the wait window "
                    f"({int(max_wait_seconds)}s) ended" + (f" ({note})" if note else "") + "; check the pod again later."
                ),
            }
        await asyncio.sleep(min(poll_seconds, max(1.0, max_wait_seconds - elapsed)))


# ---------------------------------------------------------------- a deleted pod


def pod_ready(pod: dict) -> bool:
    containers = pod.get("containers") or []
    return pod.get("phase") == "Running" and not pod.get("deleting") and bool(containers) and all(c.get("ready") for c in containers)


def desired_pods(view: dict) -> int:
    """How many pods the workload's controller keeps: a DaemonSet's is one per eligible node (its status)."""
    if view.get("kind") == "DaemonSet":
        return (view.get("status") or {}).get("desired") or 0
    return view.get("replicas") or 0


async def _scheduling(namespace: str, pending: list[dict]) -> dict | None:
    if not pending:
        return None
    events = await read.list_scheduling_events(namespace)
    ca = await read.get_ca_status()
    scheduling = capacity.classify_pending(pending, events, ca)
    scheduling["pending_pods"] = len(pending)
    scheduling["node_groups"] = capacity.node_group_summary(ca)
    return scheduling


async def wait_pod_replaced(
    namespace: str,
    pod: str,
    uid: str,
    workload_kind: str,
    workload: str,
    applied_at: str | None,
    max_wait_seconds: float,
    poll_seconds: float | None = None,
) -> dict:
    """Poll after a pod was deleted until its controller has replaced it.

    Succeeded needs positive evidence, because a delete bumps no generation and the workload's counts can
    look complete before anything happened: the pod with `uid` is gone (a replacement could reuse
    the name, so the uid decides), a pod of the workload created after the delete is ready, and the new pods
    stay up without a restart for STABILITY_SECONDS. The workload's other pods are reported (`ready` of
    `desired`) but not waited for: one deleted pod does not mend a sibling that is itself failing.
    """
    poll_seconds = POLL_SECONDS if poll_seconds is None else poll_seconds
    applied = _parse(applied_at)
    started = time.monotonic()
    stable_since: float | None = None
    baseline: dict = {}
    while True:
        current = await read.get_pod(namespace, pod)
        old_gone = current is None or current.get("uid") != uid
        view = await read.get_workload(workload_kind, namespace, workload)
        pods = await read.list_pods(namespace, selector=view.get("label_selector") or view.get("selector") or None, active_only=True)
        own = [p for p in pods if governance.owned_by(p, workload_kind, workload)]
        new = [p for p in _new_pods(own, applied) if p.get("uid") != uid]
        elapsed = round(time.monotonic() - started)
        base = {"pod": pod, "replacement": sorted(p.get("name") for p in new), "waited_seconds": elapsed}
        failing = _failing(new)
        if failing:
            return {**base, "done": True, "status": "new_pods_failing", "failing": failing}
        scheduling = await _scheduling(namespace, _pending(new))
        if scheduling and scheduling.get("stop_waiting"):
            return {**base, "done": True, "status": "unschedulable", "scheduling": scheduling}
        desired = desired_pods(view)
        ready = sum(1 for p in own if pod_ready(p))
        if stable_since is not None:
            restarted = _restarted_since(baseline, new)
            if restarted:
                return {
                    **base,
                    "done": True,
                    "status": "new_pods_failing",
                    "failing": restarted,
                    "detail": f"the replacement restarted within {round(time.monotonic() - stable_since)}s of becoming ready",
                }
        if old_gone and any(pod_ready(p) for p in new):
            if stable_since is None:
                stable_since, baseline = time.monotonic(), _restart_counts(new)
            observed = time.monotonic() - stable_since
            if observed >= STABILITY_SECONDS or elapsed >= max_wait_seconds:
                return {**base, **_held(observed, "The replacement was", "becoming ready", "pod's workload"), "ready": ready, "desired": desired}
        else:
            stable_since = None
        if elapsed >= max_wait_seconds:
            if scheduling and scheduling.get("cause") == "failed_scheduling":
                return {**base, "done": True, "status": "unschedulable", "scheduling": scheduling}
            return {
                **base,
                "done": True,
                "status": "in_progress",
                "ready": ready,
                "desired": desired,
                "note": (
                    f"The pod was deleted, but when the wait window ({int(max_wait_seconds)}s) ended "
                    + ("it was still terminating (graceful shutdown or a finalizer)" if not old_gone else "its replacement was not ready yet")
                    + ". This is not a failure; check the pod's workload again later."
                ),
            }
        await asyncio.sleep(min(poll_seconds, max(1.0, max_wait_seconds - elapsed)))


# PVC conditions by which the external resizer or the kubelet report a failed attempt (retried by them).
_PVC_RESIZE_ERRORS = ("ControllerResizeError", "NodeResizeError")


async def wait_pvc_expanded(
    namespace: str,
    pvc: str,
    uid: str,
    storage: str,
    max_wait_seconds: float,
    poll_seconds: float | None = None,
) -> dict:
    """Poll after a PVC's size was raised until the volume reports it.

    `succeeded` needs the PVC's own status: its capacity at least the approved size (the storage driver grew the
    volume and, for a mounted filesystem, the kubelet grew the filesystem). A resize the driver or the kubelet
    reports as infeasible is `resize_failed`. Still short when the wait ends is `resize_pending`, not a failure:
    the size is asked for and the volume grows on its own (a volume no pod mounts grows its filesystem when next
    mounted). The same PVC (uid) throughout, or `pvc_replaced`.
    """
    poll_seconds = POLL_SECONDS if poll_seconds is None else poll_seconds
    target = quantities.memory_bytes(storage)
    started = time.monotonic()
    while True:
        current = await read.get_pvc(namespace, pvc)
        if current is None or current.get("uid") != uid:
            return {
                "status": "pvc_replaced",
                "detail": f"PVC {namespace}/{pvc} " + ("no longer exists" if current is None else "was replaced (new uid)") + " after the change.",
            }
        observed = {
            "requested": current.get("requested"),
            "capacity": current.get("capacity"),
            "allocated": current.get("allocated") or None,
            "resize_status": current.get("resize_status"),
            "conditions": current.get("conditions") or [],
        }
        capacity = quantities.memory_bytes(current["capacity"]) if current.get("capacity") else 0
        if capacity >= target:
            return {"status": "succeeded", **observed, "detail": f"The volume now has {current.get('capacity')} (asked {storage})."}
        # The state of an earlier, larger resize stays until the resizer takes this one up (`allocated` is the size it
        # last tried).
        tried = quantities.memory_bytes(current["allocated"]) if current.get("allocated") else target
        if str(current.get("resize_status") or "").endswith("Infeasible") and tried == target:
            return {
                "status": "resize_failed",
                **observed,
                "detail": f"The resize to {storage} was rejected as infeasible ({current.get('resize_status')}); the volume keeps {current.get('capacity')}.",
            }
        if time.monotonic() - started >= max_wait_seconds:
            errors = [c for c in observed["conditions"] if c in _PVC_RESIZE_ERRORS]
            state = current.get("resize_status") or ", ".join(observed["conditions"]) or "none reported"
            outlook = (
                f"The resizer reported {', '.join(errors)}: it retries on its own (an AWS EBS volume, for example, "
                "waits until its previous change has finished optimizing), but check the PVC's events for the cause."
                if errors
                else "It grows on its own; a volume no pod mounts grows its filesystem when it is next mounted."
            )
            return {
                "status": "resize_pending",
                **observed,
                "detail": (
                    f"{storage} is asked for and the volume still has {current.get('capacity')} after "
                    f"{int(max_wait_seconds)} s (state: {state}). {outlook}"
                ),
            }
        await asyncio.sleep(poll_seconds)


# ---------------------------------------------------------------- StatefulSets and DaemonSets


def held_rollout(view: dict, own: list[dict], applied: datetime | None) -> list[str]:
    """The pods from before a template change that keep a StatefulSet's rollout from going on: under OrderedReady its
    controller replaces nothing while a pod is not Running and Ready, also not the pod that the change is to mend."""
    if view.get("kind") != "StatefulSet" or view.get("pod_management_policy") == "Parallel" or applied is None:
        return []
    new = {p.get("uid") or p.get("name") for p in _new_pods(own, applied)}
    return sorted(p["name"] for p in own if (p.get("uid") or p.get("name")) not in new and not p.get("deleting") and not pod_ready(p))


def workload_rolled_out(view: dict) -> bool:
    """A StatefulSet or DaemonSet has finished rolling out its current template, by its controller's own counts."""
    status = view.get("status") or {}
    if (view.get("observed_generation") or 0) < (view.get("generation") or 0):
        return False
    desired = desired_pods(view)
    if view.get("kind") == "StatefulSet":
        partition = (view.get("strategy") or {}).get("partition") or 0
        updated_ok = (status.get("updated") or 0) >= max(desired - partition, 0)
        revision_ok = partition > 0 or status.get("current_revision") == status.get("update_revision")
        return updated_ok and revision_ok and (status.get("ready") or 0) == desired
    return all((status.get(k) or 0) == desired for k in ("updated", "ready", "available"))


def replicas_reached(view: dict, replicas: int | None) -> bool:
    """A StatefulSet runs exactly `replicas` ready pods for its current spec. A scale is judged on the counts
    alone, not on the template revision: a StatefulSet whose own rollout is pending (OnDelete, a partition, a stuck
    update) scales all the same. `status.replicas` still counts a removed pod while it terminates."""
    status = view.get("status") or {}
    return (
        (view.get("observed_generation") or 0) >= (view.get("generation") or 0)
        and view.get("replicas") == replicas
        and status.get("replicas") == replicas
        and status.get("ready") == replicas
    )


def _statefulset_pace(view: dict, target: dict | None) -> str:
    if view.get("kind") != "StatefulSet":
        return ""
    if (target or {}).get("kind") != "replicas":
        return "; a StatefulSet replaces its pods one at a time"
    if view.get("pod_management_policy") == "Parallel":
        return ""
    return "; a StatefulSet (OrderedReady) adds or removes its pods one at a time"


async def wait_workload_rollout(
    kind: str,
    namespace: str,
    name: str,
    applied_at: str | None,
    max_wait_seconds: float,
    poll_seconds: float | None = None,
    target: dict | None = None,
) -> dict:
    """Poll a StatefulSet or DaemonSet after a change until its controller reports it done, then watch the new pods
    for STABILITY_SECONDS. A template change (a restart, an image, resources, a probe) is done at
    `workload_rolled_out`; a `{"kind": "replicas", "replicas": n}` target (a StatefulSet scaled) at
    `replicas_reached`. With a `target` whose approved value is put back while watched (`moved_away`), it ends
    `reverted`. A StatefulSet replaces one pod at a time and waits for each to be ready, so a long one often ends
    `in_progress`: not a failure."""
    poll_seconds = POLL_SECONDS if poll_seconds is None else poll_seconds
    applied = _parse(applied_at)
    started = time.monotonic()
    stable_since: float | None = None
    baseline: dict = {}
    while True:
        view = await read.get_workload(kind, namespace, name)
        moved = moved_away(view, target) if target else None
        if moved:
            return {
                "done": True,
                "status": "reverted",
                "detail": (
                    f"The change was applied, then undone: {moved}. Something that manages this {kind}, most "
                    "likely a GitOps reconcile or a Helm upgrade, restored its own value."
                ),
                "waited_seconds": round(time.monotonic() - started),
            }
        pods = await read.list_pods(namespace, selector=view.get("label_selector") or view.get("selector") or None, active_only=True)
        own = [p for p in pods if governance.owned_by(p, kind, name)]
        new = _new_pods(own, applied)
        elapsed = round(time.monotonic() - started)
        counts = {"desired": desired_pods(view), **{k: (view.get("status") or {}).get(k) for k in ("updated", "ready")}}
        base = {"replicas": counts, "waited_seconds": elapsed}
        failing = _failing(new)
        if failing:
            return {**base, "done": True, "status": "new_pods_failing", "failing": failing}
        scheduling = await _scheduling(namespace, _pending(new))
        if scheduling and scheduling.get("stop_waiting"):
            return {**base, "done": True, "status": "unschedulable", "scheduling": scheduling}
        if stable_since is not None:
            restarted = _restarted_since(baseline, new)
            if restarted:
                return {
                    **base,
                    "done": True,
                    "status": "new_pods_failing",
                    "failing": restarted,
                    "detail": f"new pods restarted within {round(time.monotonic() - stable_since)}s of becoming ready",
                }
        scaled = (target or {}).get("kind") == "replicas"
        done = replicas_reached(view, wanted_replicas(view, target)) if scaled else workload_rolled_out(view)
        if done and (target or {}).get("kind") == "resources" and desired_pods(view):
            done = _resources_match(new or pods, target.get("container"), target.get("resources"))
        if done:
            if stable_since is None:
                stable_since, baseline = time.monotonic(), _restart_counts(new)
            observed = time.monotonic() - stable_since
            if observed >= STABILITY_SECONDS or elapsed >= max_wait_seconds:
                return {**base, **_held(observed, "Pods were", "becoming ready", kind)}
        else:
            stable_since = None
        if elapsed >= max_wait_seconds:
            if scheduling and scheduling.get("cause") == "failed_scheduling":
                return {**base, "done": True, "status": "unschedulable", "scheduling": scheduling}
            held = [] if scaled else held_rollout(view, own, applied)
            if held:
                return {
                    **base,
                    "done": True,
                    "status": "in_progress",
                    "held_by": held,
                    "note": (
                        f"The change is applied but the rollout waits: pod(s) {', '.join(held)} from before the change are not ready, "
                        "and an OrderedReady StatefulSet replaces no pod while one is not. Unless they recover on their own, "
                        "delete them: the controller makes them again from the new template, then goes on."
                    ),
                }
            return {
                **base,
                "done": True,
                "status": "in_progress",
                "note": (
                    f"The change is applied but the {kind} had not finished rolling out when the wait window "
                    f"({int(max_wait_seconds)}s) ended" + _statefulset_pace(view, target) + ". This is not a failure; check it again later."
                ),
            }
        await asyncio.sleep(min(poll_seconds, max(1.0, max_wait_seconds - elapsed)))


# ---------------------------------------------------------------- values nothing acknowledges


async def wait_paused(
    namespace: str,
    name: str,
    paused: bool,
    max_wait_seconds: float,
    poll_seconds: float | None = None,
) -> dict:
    """Poll after `spec.paused` was set until the Deployment controller has acted on it: it has observed the new
    generation and its Progressing condition says `DeploymentPaused` (or, resumed, no longer does). A Deployment
    whose rollout had already timed out keeps `ProgressDeadlineExceeded` through a pause (the controller never
    overwrites it; seen on test, 2026-11-25), so that counts too. The value must then hold for STABILITY_SECONDS:
    something that manages the Deployment may put its own back. A resume that has a template change to roll out
    is verified by `wait_rollout` instead."""
    poll_seconds = POLL_SECONDS if poll_seconds is None else poll_seconds
    started = time.monotonic()
    held_since: float | None = None
    while True:
        dep = await read.get_deployment(namespace, name)
        elapsed = round(time.monotonic() - started)
        progressing = next((c for c in dep.get("conditions") or [] if c.get("type") == "Progressing"), None) or {}
        base = {"paused": bool(dep.get("paused")), "progressing_reason": progressing.get("reason"), "waited_seconds": elapsed}
        if bool(dep.get("paused")) != paused:
            return {
                **base,
                "done": True,
                "status": "reverted",
                "detail": (
                    f"spec.paused was set to {str(paused).lower()}, then changed back. Something that manages this "
                    "Deployment, a person or a GitOps reconcile, restored its own value."
                ),
            }
        observed = (dep.get("observed_generation") or 0) >= (dep.get("generation") or 0)
        reason = progressing.get("reason")
        acted = observed and (reason in ("DeploymentPaused", "ProgressDeadlineExceeded", None) if paused else reason != "DeploymentPaused")
        if acted:
            held_since = held_since if held_since is not None else time.monotonic()
            held = time.monotonic() - held_since
            if held >= STABILITY_SECONDS:
                return {**base, "done": True, "status": "succeeded", "stable_for_seconds": round(held)}
        else:
            held_since = None
        if elapsed >= max_wait_seconds:
            return {
                **base,
                "done": True,
                "status": "in_progress",
                "note": (
                    f"spec.paused is {str(paused).lower()}, but when the wait window ({int(max_wait_seconds)}s) ended "
                    "the Deployment controller had not reported it yet. This is not a failure; check again later."
                ),
            }
        await asyncio.sleep(min(poll_seconds, max(1.0, max_wait_seconds - elapsed)))


async def wait_cronjob_suspend(
    namespace: str,
    name: str,
    suspend: bool,
    max_wait_seconds: float,
    poll_seconds: float | None = None,
) -> dict:
    """Poll after a CronJob's `spec.suspend` was set until it has held for STABILITY_SECONDS. No controller
    acknowledges a suspend, so holding is the evidence: a GitOps reconcile or a person may put the old value back.
    Jobs already running are reported (`active_jobs`); a suspend does not stop them. A resume may start a run at
    once for a schedule missed while suspended; it shows here as an active Job."""
    poll_seconds = POLL_SECONDS if poll_seconds is None else poll_seconds
    started = time.monotonic()
    while True:
        cj = await read.get_workload("CronJob", namespace, name)
        elapsed = round(time.monotonic() - started)
        status = cj.get("status") or {}
        base = {
            "suspend": bool(cj.get("suspend")),
            "active_jobs": status.get("active_jobs") or [],
            "last_schedule_time": status.get("last_schedule_time"),
            "waited_seconds": elapsed,
        }
        if bool(cj.get("suspend")) != suspend:
            return {
                **base,
                "done": True,
                "status": "reverted",
                "detail": (
                    f"spec.suspend was set to {str(suspend).lower()}, then changed back. Something that manages this "
                    "CronJob, most likely a GitOps reconcile or a Helm upgrade, restored its own value."
                ),
            }
        if elapsed >= min(STABILITY_SECONDS, max_wait_seconds):
            return {**base, "done": True, "status": "succeeded", "stable_for_seconds": elapsed}
        await asyncio.sleep(min(poll_seconds, max(1.0, STABILITY_SECONDS - elapsed)))


async def wait_job(
    namespace: str,
    name: str,
    uid: str | None,
    max_wait_seconds: float,
    poll_seconds: float | None = None,
) -> dict:
    """Poll after `create_job_from_cronjob` created Job `name` until it finishes. `succeeded`: its Complete condition.
    `job_failed`: its Failed condition (backoffLimit or activeDeadlineSeconds reached). A pod of it failing to start
    (CrashLoopBackOff, an image that cannot be pulled) is `new_pods_failing`, one that cannot be scheduled
    `unschedulable`. Still running when the wait ends is `in_progress` with `started` (a pod of it ran): not a
    failure, the run goes on without the agent. `job_missing`: the Job (that uid) is gone, deleted or pruned."""
    poll_seconds = POLL_SECONDS if poll_seconds is None else poll_seconds
    started = time.monotonic()
    while True:
        job = await read.get_job(namespace, name)
        elapsed = round(time.monotonic() - started)
        if job is None or (uid and job.get("uid") != uid):
            return {
                "done": True,
                "status": "job_missing",
                "job": name,
                "waited_seconds": elapsed,
                "detail": f"Job {namespace}/{name} " + ("no longer exists" if job is None else "was replaced (new uid)") + " while it was watched.",
            }
        status = job.get("status") or {}
        conditions = {c.get("type"): c for c in job.get("conditions") or [] if c.get("status") == "True"}
        base = {
            "job": name,
            "active": status.get("active"),
            "succeeded": status.get("succeeded"),
            "failed": status.get("failed"),
            "start_time": status.get("start_time"),
            "waited_seconds": elapsed,
        }
        if "Complete" in conditions or "SuccessCriteriaMet" in conditions:
            return {**base, "done": True, "status": "succeeded", "completion_time": status.get("completion_time")}
        if "Failed" in conditions or "FailureTarget" in conditions:
            cond = conditions.get("Failed") or conditions.get("FailureTarget") or {}
            return {**base, "done": True, "status": "job_failed", "detail": cluster_message(cond.get("message") or cond.get("reason"))}
        pods = await read.list_pods(namespace, selector=f"job-name={name}")
        failing = _failing(pods)
        if failing:
            return {**base, "done": True, "status": "new_pods_failing", "failing": failing}
        scheduling = await _scheduling(namespace, _pending(pods))
        if scheduling and scheduling.get("stop_waiting"):
            return {**base, "done": True, "status": "unschedulable", "scheduling": scheduling}
        if elapsed >= max_wait_seconds:
            ran = bool(status.get("start_time")) and any(p.get("phase") in ("Running", "Succeeded", "Failed") for p in pods)
            return {
                **base,
                "done": True,
                "status": "in_progress",
                "started": ran,
                "note": (
                    ("The Job started and was still running" if ran else "The Job was created but no pod of it had started")
                    + f" when the wait window ({int(max_wait_seconds)}s) ended. This is not a failure; check the Job again later."
                ),
            }
        await asyncio.sleep(min(poll_seconds, max(1.0, max_wait_seconds - elapsed)))


# ---------------------------------------------------------------- nodes


def _node_gone(node: dict | None, uid: str | None) -> bool:
    return node is None or bool(uid and node.get("uid") != uid)


async def wait_node_schedulable(
    node: str,
    uid: str | None,
    unschedulable: bool,
    max_wait_seconds: float,
    poll_seconds: float | None = None,
) -> dict:
    """Poll after a cordon or uncordon until `spec.unschedulable` has held for STABILITY_SECONDS (nothing
    acknowledges it). A node removed meanwhile (Cluster Autoscaler, a spot interruption) is `node_gone`."""
    poll_seconds = POLL_SECONDS if poll_seconds is None else poll_seconds
    started = time.monotonic()
    while True:
        view = await read.get_node_state(node)
        elapsed = round(time.monotonic() - started)
        if _node_gone(view, uid):
            return {"done": True, "status": "node_gone", "node": node, "waited_seconds": elapsed,
                    "detail": f"Node {node} was removed (or replaced) while watched."}
        base = {"node": node, "unschedulable": bool(view.get("unschedulable")), "ready": view.get("ready"), "waited_seconds": elapsed}
        if bool(view.get("unschedulable")) != unschedulable:
            return {**base, "done": True, "status": "reverted",
                    "detail": f"spec.unschedulable was set to {str(unschedulable).lower()}, then changed back by something else."}
        if elapsed >= min(STABILITY_SECONDS, max_wait_seconds):
            return {**base, "done": True, "status": "succeeded", "stable_for_seconds": elapsed}
        await asyncio.sleep(min(poll_seconds, max(1.0, STABILITY_SECONDS - elapsed)))


async def wait_drain(
    node: str,
    uid: str | None,
    max_wait_seconds: float,
    poll_seconds: float | None = None,
) -> dict:
    """Poll after a drain until no pod it evicts is left on the node (DaemonSet and mirror pods stay), read live.
    Evicted pods take their termination grace period to go, so only those (already deleting) are waited for: a pod
    still running and not deleting was not evicted (a budget held it to the end, or the eviction failed), and this
    read-only check never evicts, so it ends `drain_incomplete` at once. The node uncordoned meanwhile is
    `reverted`; removed meanwhile (Cluster Autoscaler takes empty nodes) is `node_gone`. `succeeded` means the
    node is empty of them, not that their replacements already run elsewhere."""
    poll_seconds = POLL_SECONDS if poll_seconds is None else poll_seconds
    started = time.monotonic()
    while True:
        view = await read.get_node_state(node)
        elapsed = round(time.monotonic() - started)
        if _node_gone(view, uid):
            return {"done": True, "status": "node_gone", "node": node, "waited_seconds": elapsed,
                    "detail": f"Node {node} was removed (or replaced) while watched; nothing of the drain is left to check there."}
        if not view.get("unschedulable"):
            return {"done": True, "status": "reverted", "node": node, "waited_seconds": elapsed,
                    "detail": "The node was uncordoned while the drain was watched: new pods may land on it again."}
        on_node = await read.list_node_pods(node)
        left = governance.drain_plan(on_node)["evict"]
        terminating = [p for p in on_node if p.get("deleting") and p.get("owner_kind") != "DaemonSet"]
        base = {"node": node, "waited_seconds": elapsed, "remaining": sorted(f"{p['namespace']}/{p['name']}" for p in left),
                "terminating": len(terminating)}
        if left:
            return {
                **base,
                "done": True,
                "status": "drain_incomplete",
                "note": "Pods a disruption budget held back (or that could not be evicted) remain on the node; it stays "
                "cordoned. Nothing was forced.",
            }
        if not terminating:
            return {**base, "done": True, "status": "succeeded"}
        if elapsed >= max_wait_seconds:
            return {
                **base,
                "done": True,
                "status": "in_progress",
                "note": "Every pod was evicted; some were still shutting down when the wait window ended. This is not a failure.",
            }
        await asyncio.sleep(min(poll_seconds, max(1.0, max_wait_seconds - elapsed)))
