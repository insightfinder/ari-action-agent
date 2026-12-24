"""Pod-level health, collected deterministically.

No model decides what is unhealthy: the rules in tools/health_rules.py
produce findings with their evidence, and the shared `respond` step only
summarises them. Missing data is reported as a gap (events expire after
about an hour; metrics-server may be absent; RBAC may deny a read) — an
absent signal is never presented as a healthy one.
"""

import asyncio
import re
import time
from datetime import datetime, timezone

from common.capabilities_base import StepContext

from ..stepkit import cluster_message, finish, options, request_only, resolved_target, untrusted_block, scrubbed_errors
from ..tools import capacity, carry, catalog, event_context, governance, health_rules, policy, quantities, table_filters

# How long a new pod may be not ready before its Deployment's missing replica counts as a problem: pulling an
# image and passing a readiness check on a node that just joined takes minutes.
STARTING_GRACE_SECONDS = 600
# Logs read at once, and when to stop reading them: this much of the step's time, or this many characters in the report.
_LOGS_AT_ONCE = 10
_LOGS_SECONDS = 120
_LOGS_CHARS = 4_000_000


_REPLICATED = ("Deployment", "StatefulSet", "DaemonSet")
# What a report's `summary` counts.
_COUNTS = ("deployments", "deployments_degraded", "workloads", "workloads_degraded", "pods", "pods_unhealthy", "findings", "warning_events", "settled_events")

# How a request says how many it wants: "top 5 problems", "show me only 10 pods", "the 3 most severe issues", "the last 50
# lines of the logs". A number that describes the cluster ("only 2 pods are running", "the logs show 5 errors") is no limit
# (`table_filters.describes`).
_ASKS = (
    r"(?:^|[.,;:!?]\s*|\b(?:please|and|then|you|to|just|only)\s+)(?:show|list|return|give|include|limit)\b"
    r"(?:\s+(?:me|us|it|them|this|only|just|to|at|most|up|no|more|than|the|first|last|top|worst|latest|newest|recent|results?|report))*\s+"
)
# The words between a number and what it counts: "top 3 of the worst problems"; "the last 2 events for each pod" counts
# events, not pods.
_WORDS = r"(?:\s+of(?=\s+(?:the|these|those|all|our|my)\b)(?:\s+(?:the|these|those|all|our|my))+)?\s+(?:(?!(?:of|in|on|with|for|from|by|the|a|each|every)\b)[a-z-]+\s+){0,3}?"
# "the last 5 events were odd" tells about them; "the last 5 events are enough" asks for them.
_NOT_DESCRIBED = rf"(?!\s+(?!{table_filters.SUFFICES})(?:is|are|was|were|has|have|had|remains?)\b)"
_FINDINGS = r"(?:findings?|problems?|issues?|failures?|errors?)\b(?!\s+(?:events?|logs?|lines?|pods?)\b)"
_PODS = r"pods?\b(?!\s+(?:findings?|problems?|issues?|failures?|errors?|events?|logs?)\b)"
_EVENTS = r"events?\b"
_WORST = r"(?:most\s+(?:severe|serious|critical|important|urgent)|worst)\b"
_NUMBER = r"(\d+)"
_LIMITS = {
    "findings": (
        rf"(?:\b(?:top|worst|only|just)\s+(?:the\s+)?|{_ASKS}){_NUMBER}{_WORDS}{_FINDINGS}{_NOT_DESCRIBED}",
        rf"\b{_NUMBER}\s+{_WORST}(?!\s+(?:[a-z-]+\s+)?(?:pods?|events?)\b)",
        rf"\b(?:top|worst)\s+{_NUMBER}\s*(?:$|[.,;:!?])",
    ),
    "pods": (rf"(?:\b(?:top|worst)\s+|{_ASKS}){_NUMBER}{_WORDS}{_PODS}", rf"\b{_NUMBER}\s+{_WORST}\s+(?:[a-z-]+\s+)?{_PODS}"),
    "events": (rf"(?:\b(?:top|last|latest|newest|recent|only|just)\s+(?:the\s+)?|{_ASKS}){_NUMBER}{_WORDS}{_EVENTS}{_NOT_DESCRIBED}",),
    "log_lines": (
        rf"(?:\b(?:last|latest|newest|final|tail|only|just|at\s+most|up\s+to)\s+(?:the\s+)?|{_ASKS}){_NUMBER}\s+(?:[a-z]+\s+){{0,2}}?lines?\b",
        rf"\b{_NUMBER}\s+(?:log\s+lines?|lines?\s+of\s+(?:[a-z]+\s+){{0,3}}?logs?)\b",
    ),
}
_LIMITS = {name: tuple(re.compile(p) for p in patterns) for name, patterns in _LIMITS.items()}
_NOUNS = {"findings": _FINDINGS, "pods": _PODS, "events": _EVENTS, "log_lines": r"lines?\b"}


def stated_limits(request: str | None) -> dict:
    """How many findings, pods, events (of each list) and log lines (of each container) the request asks for, by name; a
    name is left out when the request states no number for it, and the report then has them all."""
    text = re.sub(r"\s+", " ", table_filters.numbers_in_digits(request or "")).strip()
    out = {}
    for name, patterns in _LIMITS.items():
        found = next((m for p in patterns for m in p.finditer(text) if not table_filters.describes(text, *m.span(1), _NOUNS[name])), None)
        if found and 0 < int(found.group(1)) <= 1_000_000:
            out[name] = int(found.group(1))
    return out


def _pod_rows(pods: list[dict], usage: dict, unhealthy: set) -> list[dict]:
    """One row per pod of the scope, healthy ones included, unhealthy first, then by name: its name, phase, ready
    containers, restarts, node and (when metrics-server reports it) usage per container."""
    rows = []
    for p in pods:
        containers = catalog.pod_containers(p)
        key = f"{p.get('namespace')}/{p.get('name')}"
        row = {
            "namespace": p.get("namespace"),
            "name": p.get("name"),
            "phase": p.get("phase"),
            "ready": f"{containers['ready']}/{containers['total']}",
            "restarts": containers["restarts"],
            "node": p.get("node_name"),
        }
        if p.get("deleting"):
            row["deleting"] = True
        if usage.get(key):
            row["usage"] = usage[key]
        rows.append(row)
    rows.sort(key=lambda r: ((r["namespace"], r["name"]) not in unhealthy, r["namespace"] or "", r["name"] or ""))
    return rows


def _carried(report: dict) -> dict:
    """`report` as one result can carry it: whole, but for a very large cluster. Then the log tails are shortened first,
    and the rows after them (the healthiest pods, the rarest events, the least severe findings), each with how many were
    left out."""
    report, shortened = carry.fit_texts(report)
    if shortened:
        report["gaps"].append("the report is larger than one result can carry: its longest texts (log tails) are shortened")
    for key in ("pods", "settled_events", "warning_events", "findings"):
        rows, total = report[key], len(report[key])
        while len(rows) > 50 and carry.packed(report) > carry.MAX_PACKED_BYTES:
            rows = report[key] = rows[: len(rows) // 2]
        if len(rows) < total:
            if f"{key}_omitted" in report:
                report[f"{key}_omitted"] += total - len(rows)
            report["gaps"].append(f"the report is larger than one result can carry: {total - len(rows)} of {total} {key.replace('_', ' ')} are left out")
    return report


def _event_groups(events: list[dict]) -> list[dict]:
    """Warning events grouped by (reason, involved object), most frequent first. `raw_message` and `involved` are
    for the rules only and are dropped before the report (see `_digest`)."""
    grouped: dict = {}
    for e in events:
        involved = e.get("involved") or {}
        key = (e.get("reason"), involved.get("kind"), involved.get("namespace"), involved.get("name"))
        entry = grouped.setdefault(
            key,
            {
                "reason": e.get("reason"),
                "object": f"{involved.get('kind')}/{involved.get('namespace')}/{involved.get('name')}",
                "count": 0,
                "last_seen": e.get("last_seen"),
                "message": cluster_message(e.get("message")),
                "raw_message": e.get("message"),
                "involved": involved,
            },
        )
        entry["count"] += e.get("count") or 1
    return sorted(grouped.values(), key=lambda g: -g["count"])


def _digest(groups: list[dict], pods: dict | None, nodes: set[str] | None) -> tuple[list[dict], list[dict]]:
    """(ongoing, settled): each group with a `context` sentence where its wording is routinely misread (and the
    parsed `scheduling` failure for FailedScheduling); the settled ones carry `settled`, why they are over."""
    ongoing, settled = [], []
    for group in groups:
        entry = {k: v for k, v in group.items() if k not in ("raw_message", "involved")}
        context = event_context.event_context(group)
        if context:
            entry["context"] = context
        if group.get("reason") == "FailedScheduling":
            parsed = event_context.scheduling_failure(group.get("raw_message"))
            if parsed:
                entry["scheduling"] = parsed
        why = event_context.settled_because(group, pods, nodes)
        if why:
            entry["settled"] = why
            settled.append(entry)
        else:
            ongoing.append(entry)
    return ongoing, settled


def _age_seconds(created_at, now: datetime) -> float | None:
    try:
        return (now - datetime.fromisoformat(str(created_at))).total_seconds()
    except ValueError:
        return None


async def _pending_scheduling(ctx: StepContext, findings: list[dict], pods: list[dict], gaps: list[str]) -> None:
    """Adds `scheduling` (Cluster Autoscaler's part, from `capacity.classify_pending`) to each Pending pod's finding,
    per Deployment (or pod) and namespace. A pod CA is adding a node for is waiting, not failing: info."""
    pending = [f for f in findings if f["kind"] == "Pod" and f["severity"] == "critical" and f.get("pending")]
    if not pending:
        return
    by_pod = {(p.get("namespace"), p.get("name")): p for p in pods}
    namespaces = sorted({f["namespace"] for f in pending})
    try:
        ca = await ctx.tool("get_ca_status")()
    except Exception as exc:  # noqa: BLE001 — context for the finding, not the finding itself
        ca = {"available": False, "reason": str(exc)}
    events: dict = {}
    for i, ns in enumerate(namespaces):
        try:
            events[ns] = await ctx.tool("list_scheduling_events")(ns, 30, i == 0)
        except Exception as exc:  # noqa: BLE001
            gaps.append(f"scheduling events in {ns} could not be read: {exc}")
            events[ns] = []
    groups: dict = {}
    for f in pending:
        if f["namespace"] not in events:
            continue
        pod = by_pod.get((f["namespace"], f["name"])) or {"name": f["name"]}
        groups.setdefault((f["namespace"], governance.deployment_of(pod) or f["name"]), []).append((f, pod))
    shared = events.get(namespaces[0], []) if namespaces else []
    kube_system = [e for e in shared if (e.get("involved") or {}).get("namespace") == "kube-system"]
    # Events can be written by anything allowed to create them, so a TriggeredScaleUp alone never clears a pod:
    # Cluster Autoscaler's own status ConfigMap must show a scale-up under way.
    ca_scaling = bool(ca.get("available")) and (
        str(ca.get("cluster_scale_up_status") or "") == "InProgress"
        or any((g.get("target") or 0) > (g.get("registered") or 0) for g in ca.get("node_groups") or [] if g.get("registered") is not None)
    )
    now = datetime.now(timezone.utc)
    for (ns, _), members in groups.items():
        pool = events[ns] + ([] if ns == namespaces[0] else kube_system)
        for finding, pod in members:
            # Per pod: a sibling's scale-up says nothing about a pod that fits no node.
            verdict = capacity.classify_pending([pod], pool, ca)
            finding["scheduling"] = {**(finding.get("scheduling") or {}), "cause": verdict["cause"], "autoscaler": verdict["detail"]}
            age = _age_seconds(pod.get("created_at"), now)
            if verdict["cause"] == "scaling_up" and ca_scaling and age is not None and age <= STARTING_GRACE_SECONDS:
                finding["severity"] = "info"
                finding["reason"] = "Unschedulable (waiting for a new node)"
                finding["scheduling"]["meaning"] = (
                    "Cluster Autoscaler is adding a node for this pod; it is scheduled when the node joins (a few minutes)"
                )


def _starting_replicas(findings: list[dict], pods: list[dict], now: datetime) -> None:
    """A Deployment, StatefulSet or DaemonSet short of replicas only because its missing pods are new and still starting,
    or waiting for a node Cluster Autoscaler is adding (a scale-up, or a rollout in progress), is not degraded: its
    ReplicasUnavailable finding becomes ReplicasStarting (info). A StatefulSet that starts its pods in order has only
    the next one to show."""
    # A usage reading near a limit is not a failure: a JVM starting up runs at its CPU limit for a minute.
    flagged = {
        (f["namespace"], f["name"]) for f in findings
        if f["kind"] == "Pod" and f["severity"] != "info" and f["reason"] not in ("NearCpuLimit", "NearMemoryLimit")
    }
    waiting = {(f["namespace"], f["name"]) for f in findings if f["kind"] == "Pod" and f["reason"] == "Unschedulable (waiting for a new node)"}
    for finding in findings:
        if finding["kind"] not in _REPLICATED or finding["reason"] != "ReplicasUnavailable":
            continue
        ns, name = finding["namespace"], finding["name"]
        not_ready = [
            p for p in pods
            if p.get("namespace") == ns and not p.get("deleting") and not event_context.pod_ready(p)
            and (governance.deployment_of(p) == name if finding["kind"] == "Deployment" else governance.owned_by(p, finding["kind"], name))
        ]
        missing = 1 if finding.get("in_order") else finding.get("missing") or 0
        if not not_ready or len(not_ready) < missing:
            continue

        def starting(p):
            key = (p.get("namespace"), p.get("name"))
            if key in waiting:
                return True
            age = _age_seconds(p.get("created_at"), now)
            return key not in flagged and age is not None and age <= STARTING_GRACE_SECONDS

        if all(starting(p) for p in not_ready):
            new_node = any((p.get("namespace"), p.get("name")) in waiting for p in not_ready)
            finding["severity"] = "info"
            finding["reason"] = "ReplicasStarting"
            finding["evidence"] += (
                f"; the other {len(not_ready)} pod(s) are new and starting"
                + (" or waiting for a node Cluster Autoscaler is adding" if new_node else "")
                + ", with no failure found on them"
            )


# Kubernetes' vowel-free safe-encoding alphabet: pod-template-hash values and
# generated Pod name suffixes are drawn from it, ordinary name segments
# ("gateway", "worker") almost never are.
_GENERATED = "[bcdfghjklmnpqrstvwxz2456789]"


def _belongs_to(name: str | None, deployment: str, own_pods: set[str] | frozenset = frozenset()) -> bool:
    """Whether `name` is `deployment`, one of its listed Pods (`own_pods`, selected by its selector), or an
    object it generated: a ReplicaSet `<deployment>-<pod-template-hash>` or a Pod `<deployment>-<hash>-<suffix>`
    that is gone by now.

    A plain prefix test would hand `api-gateway`'s events to `api`.
    """
    if not name:
        return False
    if name == deployment or name in own_pods:
        return True
    # A pod-template-hash is a 32-bit hash written out digit by digit, so 6 to 10 characters in
    # practice; a shorter vowel-free segment ("api-grpc", "api-cms") is a name, not a hash.
    pattern = rf"{re.escape(deployment)}-{_GENERATED}{{6,10}}(?:-{_GENERATED}{{5}})?"
    return re.fullmatch(pattern, name) is not None


_deployment_of = governance.deployment_of


def _flagged_keys(findings: list[dict], pods: list[dict]) -> set[tuple[str, str]]:
    """(namespace, Deployment) for every Deployment a finding is about, directly or through its Pods."""
    owners = {(p.get("namespace"), p.get("name")): _deployment_of(p) for p in pods}
    keys = set()
    for f in findings:
        if f["kind"] == "Deployment":
            keys.add((f["namespace"], f["name"]))
        elif f["kind"] == "Pod" and owners.get((f["namespace"], f["name"])):
            keys.add((f["namespace"], owners[(f["namespace"], f["name"])]))
    return keys


# An OOM-killed container's suggested memory limit: this many times its current limit.
# The peak it needed is not on record (metrics-server samples before the kill, and a crash loop leaves few), so
# this is a first step, capped by what the largest eligible node can give; still killed, raise it again.
OOM_LIMIT_FACTOR = 2
# Killed after running at least this long: more like a leak or growth with load than a limit set too low.
LONG_RUN_SECONDS = 3600


async def _oom_suggestions(ctx: StepContext, findings: list[dict], pods: list[dict], templates: dict) -> None:
    """Adds `suggestion` to each OOMKilled finding: a memory limit of `OOM_LIMIT_FACTOR` x the current one, capped by
    node capacity, and for a Deployment the request that would get it proposed. `templates` maps (namespace,
    Deployment) to its view."""
    oom = [f for f in findings if f.get("kind") == "Pod" and f.get("killed_by") == "oom"]
    if not oom:
        return
    by_pod = {(p.get("namespace"), p.get("name")): p for p in pods}
    nodes = all_pods = None
    made: dict = {}
    for finding in oom:
        pod = by_pod.get((finding["namespace"], finding["name"])) or {}
        container = finding.get("container")
        # An init container runs before the others: what its node has room for, which the cap is about, is not its limit.
        owner = governance.deployment_of(pod) if not finding.get("init_container") else None
        key = (finding["namespace"], owner or finding["name"], container)
        if key in made:
            finding["suggestion"] = made[key]
            continue
        limit = ((pod.get("limits") or {}).get(container) or {}).get("memory")
        if not limit:
            made[key] = finding["suggestion"] = {
                "field": "limits.memory",
                "container": container,
                "note": "the container has no memory limit, so it was killed when its node ran out of memory, not at "
                "a limit of its own: set a memory request that reserves what it uses rather than a larger limit",
            }
            continue
        current = quantities.to_units("memory", limit)
        want = -(-current * OOM_LIMIT_FACTOR // quantities.MI) * quantities.MI
        suggestion = {"field": "limits.memory", "container": container, "from": limit,
                      "basis": f"{OOM_LIMIT_FACTOR} x the current limit {limit}"}
        dep = templates.get((finding["namespace"], owner)) if owner else None
        if dep is not None:
            if nodes is None:
                nodes = await ctx.tool("list_nodes")()
                all_pods = await ctx.tool("list_pods")(None, None, True)
            cap = capacity.resource_cap(nodes, all_pods, dep["template"], policy.headroom_ratio(options(ctx)), container, {"memory": want})
            room = (cap or {}).get("memory", {}).get("cap")
            if room is not None and room < want:
                if room <= current:
                    suggestion["note"] = (
                        f"no eligible node can give container {container} more than its current limit "
                        f"({quantities.format_memory(room)} at most on {cap['memory']['node']}); larger nodes, or less "
                        "memory used, are needed"
                    )
                    made[key] = finding["suggestion"] = suggestion
                    continue
                want = room
                suggestion["basis"] += f", capped by the largest eligible node ({cap['memory']['node']})"
        suggestion["to"] = quantities.format_memory(want)
        ran = finding.get("last_run_seconds")
        if ran is not None and ran >= LONG_RUN_SECONDS:
            suggestion["pattern"] = "long_run"
            suggestion["note"] = (
                f"it ran {ran // 60} min before being killed, which looks more like a memory leak or growth with load "
                "than a limit set too low: a larger limit only delays the next OOM kill; use it to stop the restarts "
                "and find what uses the memory"
            )
        else:
            suggestion["pattern"] = "early" if ran is not None else "unknown"
            suggestion["note"] = (
                "a first step, not a measured need (the peak it used before being killed is not on record): if it is "
                "still OOM-killed, raise it again or find what uses the memory"
            )
        if dep is not None:
            suggestion["request"] = (
                f"set the memory limit of container {container} in deployment {owner} in namespace "
                f"{finding['namespace']} to {suggestion['to']}"
            )
        made[key] = finding["suggestion"] = suggestion


@scrubbed_errors
async def run(ctx: StepContext) -> dict:
    found = ctx.results.get("find_workload")
    if found is not None and not found.get("resolution"):
        # A name that matches nothing (or several things) is not widened to the whole namespace: the
        # report would look like an answer about a workload it never looked at.
        not_there = found.get("not_there") or {}  # it is in another namespace than the one the request names
        candidates = found.get("candidates") or [f"{w['namespace']}/{w['name']}" for w in not_there.get("workloads") or []]
        return finish(
            {
                "report": {
                    "scope": {"type": "unresolved", "namespace": None, "deployment": None, "candidates": candidates},
                    "as_of": datetime.now(timezone.utc).isoformat(),
                    # Null, not 0: nothing was counted, and "0 unhealthy pods" would read as healthy.
                    "summary": dict.fromkeys(_COUNTS),
                    "limits": {},
                    "findings": [],
                    "findings_omitted": 0,
                    "pods": [],
                    "pods_omitted": 0,
                    "warning_events": [],
                    "settled_events": [],
                    "container_resources": {},
                    "gaps": [
                        "Nothing was checked: "
                        + (not_there.get("reason") or "the request did not match exactly one Deployment, namespace or the whole cluster").rstrip(".")
                        + (f"; candidates: {', '.join(candidates)}." if candidates else ".")
                        + " Name the Deployment (or the namespace) as it appears in the cluster."
                    ],
                }
            }
        )
    target = resolved_target(ctx)
    scope = target.get("scope")
    namespace = target.get("namespace") or options(ctx).get("namespace")
    if scope not in ("deployment", "workload", "node", "namespace", "cluster"):
        scope = "namespace" if namespace else "cluster"
    if scope in ("cluster", "node"):
        namespace = None

    gaps: list[str] = []
    workload = None
    others: list[dict] = []  # the StatefulSets and DaemonSets of a namespace or the cluster
    workload_incomplete = False
    node = None
    if scope == "node":
        # The pods running on one node, in any namespace, and the node itself.
        node = await ctx.tool("get_node")(target["name"])
        deployments = []
        pods = await ctx.tool("list_pods_on_node")(target["name"]) if node else []
        if node is None:
            gaps.append(f"node {target['name']} no longer exists (Cluster Autoscaler may have removed it)")
    elif scope == "deployment":
        dep = await ctx.tool("get_deployment")(namespace, target["name"])
        deployments = [dep]
        pods = await ctx.tool("list_pods")(namespace, dep.get("label_selector") or dep.get("selector") or None)
    elif scope == "workload":
        # A StatefulSet, DaemonSet or CronJob: its own pods (a CronJob's are its Jobs'), never widened to the
        # namespace.
        workload = await ctx.tool("get_workload")(target["kind"], namespace, target["name"])
        deployments = []
        selected = await ctx.tool("list_pods")(namespace, workload.get("label_selector") or workload.get("selector") or None)
        pods = [p for p in selected if governance.owned_by(p, target["kind"], target["name"])]
        workload_incomplete = getattr(selected, "incomplete", False)
    else:
        listed = await asyncio.gather(
            ctx.tool("list_pods")(namespace), *(ctx.tool("list_deployment_views")(namespace, kind) for kind in _REPLICATED), return_exceptions=True
        )
        for kind, result in zip(("Pod", *_REPLICATED), listed):
            # Without the pods or the Deployments there is no report; without the others, a gap.
            if isinstance(result, BaseException) and (kind in ("Pod", "Deployment") or not isinstance(result, Exception)):
                raise result
            if isinstance(result, Exception):
                gaps.append(f"{kind}s could not be listed, so only the pods they have were checked: {result}")
            elif kind != "Pod" and getattr(result, "incomplete", False):
                gaps.append(f"more {kind}s than one listing reads: only the first {len(result)} were checked")
        pods, deployments = listed[0], listed[1]
        others = [w for result in listed[2:] if not isinstance(result, Exception) for w in result]
    # The filtered list of a workload's pods is a plain list: the listing's flag is kept separately.
    incomplete = getattr(pods, "incomplete", False) or (scope == "workload" and workload_incomplete)
    if incomplete:
        gaps.append(f"more pods than one listing reads: only the first {len(pods)} were checked")

    # Events, probe kills and usage are independent reads: read at once.
    events, kills, metrics = await asyncio.gather(
        ctx.tool("list_events")(namespace), ctx.tool("list_probe_kills")(namespace), ctx.tool("get_pod_metrics")(namespace), return_exceptions=True
    )
    if isinstance(metrics, BaseException):
        raise metrics
    if isinstance(events, Exception):  # events are supporting evidence
        exc, events = events, []
        gaps.append(f"events could not be read: {exc}")
    elif isinstance(events, BaseException):
        raise events
    if getattr(events, "incomplete", False):
        gaps.append("more Warning events than one listing reads: the newest ones may be missing here")
    if scope in ("deployment", "workload", "node"):
        own_pods: dict = {}  # by namespace: two namespaces can each have a pod "db-0"
        for p in pods:
            own_pods.setdefault(p.get("namespace"), set()).add(p.get("name"))
        events = [
            e
            for e in events
            if _belongs_to((e.get("involved") or {}).get("name"), target["name"], own_pods.get((e.get("involved") or {}).get("namespace"), frozenset()))
            or (target.get("kind") == "CronJob" and governance.is_cronjob_job((e.get("involved") or {}).get("name"), target["name"]))
        ]
    if not events:
        gaps.append(
            "No Warning events in the last 60 minutes. Events expire (about an hour by default), so this "
            "means nothing recent was recorded — not that nothing happened."
        )

    # What restarted a container: a probe kill is a Normal event, so list_events (Warning only) misses it.
    if isinstance(kills, Exception):  # supporting evidence, like the events
        exc, kills = kills, []
        gaps.append(f"probe kills (Killing events) could not be read: {exc}")
    elif isinstance(kills, BaseException):
        raise kills
    elif getattr(kills, "incomplete", False):
        gaps.append("more Killing events than one listing reads: a restart by a probe may be shown without its cause")
    usage = metrics.get("usage") or {}
    if metrics.get("gap"):
        gaps.append(metrics["gap"])
    elif pods and not any(f"{p.get('namespace')}/{p.get('name')}" in usage for p in pods):
        gaps.append("metrics.k8s.io returned no usage for these pods; usage against limits was not checked.")

    findings = []
    for dep in deployments:
        findings.extend(health_rules.deployment_findings(dep))
    for view in [*others, *([workload] if workload is not None else [])]:
        findings.extend(health_rules.workload_findings(view))
    if node is not None:
        findings.extend(health_rules.node_findings(node))
    for pod in pods:
        findings.extend(health_rules.pod_findings(pod, kills))
    findings.extend(health_rules.usage_findings(pods, usage))

    await _pending_scheduling(ctx, findings, pods, gaps)
    _starting_replicas(findings, pods, datetime.now(timezone.utc))

    templates = {(d["namespace"], d["name"]): d for d in deployments}
    await _oom_suggestions(ctx, findings, pods, templates)

    limits = stated_limits(request_only(ctx).prompt)
    # What the report shows of them; its `summary` counts all.
    shown = health_rules.sort_findings(findings)[: limits.get("findings")]
    if options(ctx).get("include_logs", True):
        get_log = ctx.tool("get_pod_log")
        # A crash loop's previous log, and a probe-killed container's (a slow start mostly shows as running,
        # restarted now and then, not as CrashLoopBackOff): what it was doing when it was stopped.
        wanted = [
            f for f in shown
            if f["kind"] == "Pod" and (str(f["reason"]).startswith("CrashLoopBackOff") or f.get("killed_by") in ("startup_probe", "liveness_probe"))
        ]
        chars, until = 0, time.monotonic() + _LOGS_SECONDS
        while wanted and chars < _LOGS_CHARS and time.monotonic() < until:
            batch, wanted = wanted[:_LOGS_AT_ONCE], wanted[_LOGS_AT_ONCE:]
            for finding, tail in zip(batch, await asyncio.gather(*(get_log(f["namespace"], f["name"], f.get("container"), True, limits.get("log_lines")) for f in batch))):
                if tail:
                    finding["previous_log_tail"] = untrusted_block(tail)
                    chars += len(tail)
        if wanted:
            gaps.append(f"the previous logs of {len(wanted)} more failing container(s) were not read; ask for the logs of one of them")

    # The configured requests/limits of the workloads that have a problem: what a follow-up change
    # request has to name a concrete value against (an OOM kill says nothing about the limit hit).
    flagged_keys = _flagged_keys(shown, pods)
    flagged = [
        d for d in deployments
        if scope == "deployment" or (d["namespace"], d["name"]) in flagged_keys
    ]
    if workload is not None:
        flagged = [workload]
    container_resources = {
        f"{d['namespace']}/{d['name']}": [
            {"container": c["name"], **(c.get("resources") or {})} for c in (d.get("template") or {}).get("containers") or []
        ]
        for d in flagged
    }
    unhealthy_pods = {(f["namespace"], f["name"]) for f in findings if f["kind"] == "Pod" and f["severity"] != "info"}
    degraded = {(f["kind"], f["namespace"], f["name"]) for f in findings if f["kind"] in _REPLICATED and f["severity"] != "info"}
    deployments_degraded = sum(1 for kind, _, _ in degraded if kind == "Deployment")
    for f in findings:
        f.pop("pending", None)
        f.pop("missing", None)
        f.pop("in_order", None)
    groups = _event_groups(events)
    nodes = None
    if event_context.needs_nodes(groups):
        try:
            nodes = {n.get("name") for n in await ctx.tool("list_nodes")()}
        except Exception as exc:  # noqa: BLE001 — without nodes, no event is called over on a node's account
            gaps.append(f"nodes could not be listed to tell which events are over: {exc}")
    # A missing pod proves it is gone only when every pod of the scope was listed.
    pod_index = None if incomplete else {(p.get("namespace"), p.get("name")): p for p in pods}
    ongoing, settled = _digest(groups, pod_index, nodes)
    pod_rows = _pod_rows(pods, usage, unhealthy_pods)
    report = {
        "scope": {
            "type": scope,
            "namespace": namespace,
            "deployment": target.get("name") if scope == "deployment" else None,
            **({"kind": target["kind"], "name": target["name"]} if scope in ("workload", "node") else {}),
        },
        "as_of": datetime.now(timezone.utc).isoformat(),
        "summary": {
            "deployments": len(deployments),
            "deployments_degraded": deployments_degraded,
            # StatefulSets and DaemonSets: those of the namespace or cluster, or the one asked about.
            "workloads": len(others) + (1 if workload is not None and workload.get("kind") in _REPLICATED else 0),
            "workloads_degraded": len(degraded) - deployments_degraded,
            "pods": len(pods),
            "pods_unhealthy": len(unhealthy_pods),
            "findings": len(findings),
            "warning_events": len(ongoing),
            "settled_events": len(settled),
        },
        # The numbers the request asks for; {} when it asks for none.
        "limits": limits,
        "findings": shown,
        "findings_omitted": len(findings) - len(shown),
        "pods": pod_rows[: limits.get("pods")],
        "pods_omitted": len(pod_rows[limits["pods"] :]) if "pods" in limits else 0,
        "warning_events": ongoing[: limits.get("events")],
        # Warning events the cluster shows are over (the pod is gone or started, the node is gone): not current
        # problems, kept so a reader can see what happened.
        "settled_events": settled[: limits.get("events")],
        "container_resources": container_resources,
        "gaps": gaps,
    }
    return finish({"report": _carried(report)})
