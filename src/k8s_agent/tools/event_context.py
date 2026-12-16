"""What a Warning event means now, decided by rules, not by the model.

A health check over a cluster that Cluster Autoscaler grows and shrinks is full of events from nodes coming and
going: a new node's network plugin is not up for its first minute, the kubelet has not loaded a pod's ConfigMaps
yet ("not registered"), the DaemonSet controller cleans up pods on a node that is being removed. Read raw, these
look like faults (found in the ARI chat on prod, 2026-12-01: "missing Alloy config", "failed DaemonSet pods on
node X", "memory pressure on 41 nodes"; the ConfigMap existed, the node was gone, and the scheduler had said that
41 nodes had too little unrequested memory for the pod's request). Each event group gets a `context` sentence when
its wording is one of these, and is moved to `settled_events` when the cluster shows it is over: the pod it is
about is gone, or has started and is ready, or the node it names no longer exists.
"""

import re
from datetime import datetime, timedelta

# The scheduler's FailedScheduling / PodScheduled message: "0/75 nodes are available: 1 node(s) were
# unschedulable, 24 node(s) had untolerated taint(s), 50 Insufficient memory. no new claims to deallocate,
# preemption: ..." (kube-scheduler 1.30-1.37 wording).
_AVAILABLE = re.compile(r"^\s*(\d+)/(\d+) nodes are available:\s*(.*)$", re.DOTALL)
_ITEM = re.compile(r"^(\d+)\s+(.+)$")
_KNOWN = (
    (re.compile(r"^Insufficient (cpu|memory)$", re.IGNORECASE), "insufficient_{0}",
     ("{n} node(s) have less unrequested {0} left than the pod requests (requests against allocatable at "
      "scheduling time, not the node's actual {0} use{1})")),
    (re.compile(r"^Too many pods$", re.IGNORECASE), "too_many_pods", "{n} node(s) are at their pod limit"),
    (re.compile(r"^node\(s\) had untolerated taint", re.IGNORECASE), "taint",
     "{n} node(s) have taints the pod does not tolerate"),
    (re.compile(r"^node\(s\) were unschedulable", re.IGNORECASE), "cordoned", "{n} node(s) are cordoned"),
    (re.compile(r"^node\(s\) didn't match Pod's node affinity", re.IGNORECASE), "affinity",
     "{n} node(s) are excluded by the pod's node selector or affinity"),
    (re.compile(r"^node\(s\) didn't match pod (anti-)?affinity rules", re.IGNORECASE), "pod_affinity",
     "{n} node(s) are excluded by the pod's pod (anti-)affinity rules"),
    (re.compile(r"^node\(s\) didn't match pod topology spread constraints", re.IGNORECASE), "topology_spread",
     "{n} node(s) are excluded by the pod's topology spread constraints"),
    (re.compile(r"^node\(s\) had volume node affinity conflict", re.IGNORECASE), "volume_affinity",
     "{n} node(s) are in another zone than the pod's volume"),
    (re.compile(r"^node\(s\) didn't have free ports", re.IGNORECASE), "ports", "{n} node(s) have the pod's host port in use"),
)
_PRESSURE = {"memory": ", and not a MemoryPressure condition"}


def scheduling_failure(message: str | None) -> dict | None:
    """The scheduler's "0/N nodes are available: ..." message as counts per reason, each with a plain sentence.
    None for any other wording. Reasons it does not know are counted as `other` without their text (the
    message itself is cluster text and stays in its fenced field)."""
    if not message:
        return None
    m = _AVAILABLE.match(str(message))
    if not m:
        return None
    available, total, rest = int(m.group(1)), int(m.group(2)), m.group(3)
    # The list ends at the first ". " (then "preemption: ..." or other notes follow).
    listed = re.split(r"\.(?:\s|$)", rest, maxsplit=1)[0]
    reasons = []
    for part in (p.strip() for p in listed.split(",")):
        item = _ITEM.match(part)
        if not item:
            continue
        n, text = int(item.group(1)), item.group(2).strip()
        for pattern, code, sentence in _KNOWN:
            hit = pattern.match(text)
            if hit:
                resource = (hit.group(1) or "").lower() if hit.groups() else ""
                reasons.append({
                    "nodes": n,
                    "reason": code.format(resource),
                    "meaning": sentence.format(resource, _PRESSURE.get(resource, ""), n=n),
                })
                break
        else:
            reasons.append({"nodes": n, "reason": "other", "meaning": f"{n} node(s) for another reason (see the message)"})
    return {
        "nodes_total": total,
        "nodes_that_fit": available,
        "reasons": reasons,
        "summary": (
            f"{available} of {total} nodes can take this pod as it is requested: "
            + "; ".join(r["meaning"] for r in reasons)
            + "."
        ),
    }


# Wordings from a pod's first seconds on a node (kubelet 1.30-1.37).
_NOT_REGISTERED = re.compile(r'object "[^"]*"/"[^"]*" not registered')
_CACHE_SYNC = re.compile(r"failed to sync (configmap|secret) cache: timed out waiting for the condition")
_CNI = re.compile(r"network is not ready|cni plugin not initiali[sz]ed|NetworkPluginNotReady", re.IGNORECASE)
_DAEMON_POD = re.compile(r"Found failed daemon pod (\S+)/(\S+) on node (\S+), will try to kill it")
# Reasons that only describe a pod getting started: once the pod runs and is ready, they are over.
_START_REASONS = {"FailedScheduling", "FailedMount", "NetworkNotReady", "FailedCreatePodSandBox", "FailedAttachVolume"}


def event_context(group: dict) -> str | None:
    """A plain sentence on what an event's wording means, for the wordings that are routinely misread."""
    message = str(group.get("raw_message") or "")
    reason = group.get("reason")
    if _NOT_REGISTERED.search(message):
        return (
            "the kubelet had not yet loaded this object for the pod (usual in a pod's first seconds, above all on a "
            "new node); it does not mean the object is missing, which reads 'not found'"
        )
    if _CACHE_SYNC.search(message):
        return "the kubelet's cache was still syncing (usual on a node that just started); not a missing object"
    if reason == "NetworkNotReady" or _CNI.search(message):
        return "the node's network plugin had not started yet (usual in a new node's first minute)"
    if reason == "NodeShutdown":
        return (
            "the pod's node is shutting down (Cluster Autoscaler removing it, or the instance being replaced); a "
            "controller's pods are started again elsewhere"
        )
    if reason == "FailedDaemonPod" and _DAEMON_POD.search(message):
        return (
            "the DaemonSet controller found its pod failed on that node and replaces it; on a node that is being "
            "removed or just joined this is part of the node coming or going"
        )
    if reason == "FailedScheduling":
        parsed = scheduling_failure(message)
        if parsed:
            return parsed["summary"]
    return None


# A Kubernetes object name (DNS-1123 subdomain). Names in rule output come from event fields any writer of
# events sets, so only a name of this shape is repeated; anything else is "the pod" / "the node".
_NAME = re.compile(r"^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$")
# Event and container times come from different clocks (kubelet, runtime).
_CLOCK_SLACK_SECONDS = 5


def _named(kind: str, name) -> str:
    return f"{kind} {name}" if isinstance(name, str) and _NAME.match(name) else f"the {kind}"


def _parse_time(value):
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _started_after(pod: dict, seen) -> bool:
    """Whether every container of the pod started its current run after the event was last seen (so the event
    belongs to the pod's start, not to the pod as it runs now)."""
    at = _parse_time(seen)
    containers = pod.get("containers") or []
    starts = [s for s in (_parse_time((c.get("state") or {}).get("started_at")) for c in containers) if s is not None]
    if at is None or not containers or len(starts) != len(containers):
        return False
    return at <= min(starts) + timedelta(seconds=_CLOCK_SLACK_SECONDS)


def pod_ready(pod: dict) -> bool:
    containers = pod.get("containers") or []
    running = [*containers, *(c for c in pod.get("init_containers") or [] if c.get("sidecar"))]
    return pod.get("phase") == "Running" and not pod.get("deleting") and bool(containers) and all(c.get("ready") for c in running)


def settled_because(group: dict, pods: dict | None, nodes: set[str] | None) -> str | None:
    """Why an event group is over, or None when nothing shows that it is.

    `pods`: (namespace, name) -> pod view for every pod in the checked scope, or None when the listing is not
    complete (then a missing pod proves nothing). `nodes`: the names of every node, or None when not read."""
    involved = group.get("involved") or {}
    kind, namespace, name = involved.get("kind"), involved.get("namespace"), involved.get("name")
    reason = group.get("reason")
    message = str(group.get("raw_message") or "")
    if kind == "Pod" and pods is not None:
        pod = pods.get((namespace, name))
        if pod is None:
            return f"{_named('pod', name)} no longer exists (scaled down or replaced since)"
        # Only an event from before the pod's containers started: a running pod can still fail a mount (its
        # Secret deleted) or lose its network (the CNI restarted), and that is current.
        if reason in _START_REASONS and pod_ready(pod) and _started_after(pod, group.get("last_seen")):
            return f"{_named('pod', name)} has since started and is ready: this was while it was starting"
    if kind == "Node" and nodes is not None and name not in nodes:
        return f"{_named('node', name)} no longer exists (Cluster Autoscaler removed it, or it was replaced)"
    daemon = _DAEMON_POD.search(message) if reason == "FailedDaemonPod" else None
    if daemon:
        pod_ns, pod_name, node = daemon.groups()
        if nodes is not None and node not in nodes:
            return f"{_named('node', node)} no longer exists (Cluster Autoscaler removed it, or it was replaced)"
        if pods is not None and (pod_ns, pod_name) not in pods:
            return f"the failed {_named('pod', pod_name)} has been removed"
    return None


def needs_nodes(groups: list[dict]) -> bool:
    return any(
        (g.get("involved") or {}).get("kind") == "Node" or (g.get("reason") == "FailedDaemonPod")
        for g in groups
    )
