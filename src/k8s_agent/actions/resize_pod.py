"""`resize_pod`: change CPU/memory requests and/or limits of one container of ONE running pod in place, through
the `pods/resize` subresource. The pod is not recreated: same name, uid, IP and node (verified live on test,
2026-11-24; docs/MEMORY.md). Whether the container restarts is the container's own `resizePolicy`.

Compared with `set_resources` (which patches the Deployment's template and so rolls every pod), this is for
relief on a running pod without a rollout. What it covers:

- One pod per proposal: the one the request names verbatim, or the Deployment's only active pod. A change
  across several pods that failed half way would be neither drift-free nor at target, so a retried apply
  could not tell what to do.
- Supported only when the cluster says it can, judged by features and not by version numbers (`tools/features.py`):
  the API server serves `pods/resize` (live discovery) and the InPlacePodVerticalScaling gate is on, on the API
  server and on the kubelet of the pod's own node, each read from that component's `kubernetes_feature_enabled`
  metric (the static table of gate stages by version decides only where a metric cannot be read). That is beta and
  on by default in 1.33-1.34, GA from 1.35, alpha (off unless set) before; a node group that lags the control plane
  is judged by its own kubelet. All re-checked at apply, and the proposal records the evidence.
- Chosen only when the request itself asks for an in-place change (`policy.asks_in_place`); a request that
  just names a pod while asking for a Deployment change is planned as `set_resources`.
- A memory change on a container whose memory `resizePolicy` is not `RestartContainer` is a risk, not a refusal:
  a process that sizes its heap at start (the InsightFinder JVMs use -XX:MaxRAMPercentage) never uses a limit raised
  under `NotRequired`, and a limit lowered under it can OOM-kill the running process. The views strip env on
  purpose, so the runtime is not guessed. What Kubernetes itself refuses stays refused (`features.resize_rules`):
  1.33's API server rejects a memory limit decrease unless the policy is `RestartContainer` (from 1.34 it is allowed,
  with the kubelet's best-effort check that usage is below the new limit; otherwise the resize stays in progress).
- Values are applied as asked. A request increase beyond the free capacity of the pod's own node is a `high`
  risk: the kubelet leaves the resize pending as Infeasible or Deferred (a rollout can land elsewhere; this
  cannot). A lowered value is a risk too (`set_resources.decrease_check`, `critical` below 1.2 x the pod's own
  memory usage); the caller's guardrail decides what is allowed. The usage check is not repeated at approval.
- The QoS class cannot change in place (the API rejects it), so such a change is refused up front.
- Refused: the feature is not available on the API server or the pod's kubelet (above), and a memory limit
  decrease the API server's version rejects (above). Everything else the cluster would accept is proposed, with
  the risks it carries.

The Deployment's template keeps its old values, so the resize lasts until the pod is replaced; the
persistence hint says where to change it in Git for good.
"""

from ..stepkit import refusal
from ..tools import governance, policy, quantities
from .base import ActionSpec, Operation, target_of, with_uid
from .set_resources import (
    changed_resource_paths,
    decrease_check,
    decreases,
    own_pod_usage,
    pick_container,
    request_over_limit,
    requested_values,
    stated_values,
)

_RESIZE_CONDITIONS = ("PodResizePending", "PodResizeInProgress")


def qos_class(resources: dict) -> str:
    """Kubernetes' QoS class from the `{requests, limits}` of every container, init containers included (a request
    defaults to its limit)."""
    any_set = False
    guaranteed = True
    for res in resources.values():
        requests, limits = res.get("requests") or {}, res.get("limits") or {}
        if requests or limits:
            any_set = True
        for resource in ("cpu", "memory"):
            limit = limits.get(resource)
            request = requests.get(resource, limit)
            if limit is None or request is None or quantities.to_units(resource, request) != quantities.to_units(resource, limit):
                guaranteed = False
    if not any_set:
        return "BestEffort"
    return "Guaranteed" if guaranteed else "Burstable"


def _node_free(node: dict, pods: list[dict], resource: str) -> int:
    allocatable = quantities.to_units(resource, (node.get("allocatable") or {}).get(resource) or "0")
    used = 0
    for pod in pods:
        if pod.get("node_name") != node.get("name") or pod.get("deleting"):
            continue
        for requests in pod.get("requests") or []:
            if requests.get(resource):
                used += quantities.to_units(resource, requests[resource])
    return allocatable - used


def resize_conditions(pod: dict) -> list[dict]:
    return [c for c in pod.get("conditions") or [] if c.get("type") in _RESIZE_CONDITIONS and c.get("status") == "True"]


def _same(resource: str, have, want) -> bool:
    try:
        return have is not None and quantities.to_units(resource, have) == quantities.to_units(resource, want)
    except (ValueError, TypeError):
        return False


def matches(resources: dict | None, approved: dict) -> bool:
    """`resources` (`{requests, limits}`) holds every approved value."""
    resources = resources or {}
    return all(
        _same(resource, (resources.get(side) or {}).get(resource), value)
        for side, values in (approved or {}).items()
        for resource, value in (values or {}).items()
    )


class ResizePod(ActionSpec):
    name = "resize_pod"
    target_kinds = ("Pod",)
    prompt_line = (
        "change CPU and/or memory requests and/or limits of one container of ONE running pod IN PLACE (the pod "
        "is not recreated and the Deployment is not rolled out). Only when the request explicitly asks for an "
        "in-place change / pod resize / no rollout / no restart; naming a pod alone is not enough — otherwise "
        "use set_resources. "
        "Report only the fields the request names, and the pod name exactly as written in the request."
    )
    needs_capacity = True
    rbac_rule = 'patch on "pods/resize" (core API group; the oncallari chart grants it from 0.3.14)'
    fallback = "set_resources"

    def accepts(self, prompt):
        """Only a request that itself asks for an in-place change; naming a pod is not enough (on-call prompts
        quote pod names from health findings while asking for the Deployment's memory to change)."""
        return policy.asks_in_place(prompt)

    # ------------------------------------------------------------ target and state

    async def resolve_target(self, ctx, dep, change):
        pods = await ctx.tool("list_pods")(dep["namespace"], dep.get("label_selector") or dep.get("selector") or None, True)
        own = sorted(p["name"] for p in pods if not p.get("deleting") and governance.deployment_of(p) == dep["name"])
        named = str(change.get("pod") or "").strip()
        if not named:
            # The model left the pod out (it picked set_resources and was redirected, see propose_change): one
            # of the Deployment's pods written verbatim in the request is the one meant.
            quoted = [name for name in own if name in (ctx.prompt or "")]
            named = quoted[0] if len(quoted) == 1 else ""
        if named:
            if named not in own or named not in (ctx.prompt or ""):
                return None, refusal(
                    f"Pod {named!r} is not a running pod of {dep['namespace']}/{dep['name']} named in the request; "
                    "its pods are: " + (", ".join(own) or "none"),
                    pods=own,
                )
            return {"kind": "Pod", "namespace": dep["namespace"], "name": named}, None
        if len(own) == 1:
            return {"kind": "Pod", "namespace": dep["namespace"], "name": own[0]}, None
        return None, refusal(
            f"{dep['namespace']}/{dep['name']} has {len(own)} running pods; an in-place resize changes one pod per "
            "request, so name the pod (or ask for the Deployment's CPU/memory to be changed, which rolls every pod). "
            "Pods: " + (", ".join(own) or "none"),
            pods=own,
        )

    async def load_state(self, ctx, target):
        pod = await ctx.tool("get_pod")(target["namespace"], target["name"])
        dep = node = held_by = None
        if pod:
            # The ReplicaSet's own controller, not its name, says whose pod it is.
            owner, held_by = await governance.confirmed_deployment_of(ctx, pod)
            if owner:
                dep = await ctx.tool("get_deployment")(target["namespace"], owner)
            node = next((n for n in await ctx.tool("list_nodes")() if n.get("name") == pod.get("node_name")), None)
        # The kubelet that runs the pod does the resize, so its gate (read from that node) decides, not the cluster's.
        support = await ctx.tool("get_resize_support")(
            (pod or {}).get("node_name"), (node or {}).get("kubelet_version"), bool(ctx.confirmed)
        )
        usage = await own_pod_usage(ctx, target["namespace"], [f"{target['namespace']}/{target['name']}"]) if pod else None
        return {"pod": pod, "deployment": dep, "held_by": held_by, "node": node, "support": support, "usage": usage}

    def target(self, action):
        return {"kind": "Pod", "namespace": action.get("namespace"), "name": action.get("pod")}

    # ------------------------------------------------------------ plan

    def plan(self, ctx, state, change, env):
        pod, node, support = state["pod"], state.get("node"), state.get("support") or {}
        dep = state.get("deployment") or {}
        if pod is None:
            return None, refusal("The pod no longer exists; ask again.")
        if not state.get("deployment"):
            return None, refusal(
                f"Pod {pod['namespace']}/{pod['name']} is not a Deployment's pod (owner: {state.get('held_by') or 'none'}); "
                "the typed resize_pod action handles a Deployment's pods, and other pods are changed through a generic "
                "operation. Nothing was proposed."
            )
        unsupported = support_problem(support)
        if unsupported:
            return None, refusal(
                f"In-place resize is not available for pod {pod['namespace']}/{pod['name']}: {unsupported}. Ask for "
                "the Deployment's CPU/memory to be changed instead (that rolls its pods).",
                server_version=support.get("server_version"),
                kubelet_version=(node or {}).get("kubelet_version"),
                evidence=support.get("evidence") or [],
            )
        if pod.get("phase") != "Running" or pod.get("deleting"):
            return None, refusal(f"Pod {pod['namespace']}/{pod['name']} is not running ({pod.get('phase')}); only a running pod is resized in place.")
        busy = resize_conditions(pod)
        if busy:
            first = busy[0]
            return None, refusal(
                f"Pod {pod['namespace']}/{pod['name']} already has a resize under way ({first['type']}"
                + (f", {first.get('reason')}" if first.get("reason") else "")
                + "); ask again once it has finished."
            )

        name, refused = pick_container(ctx.prompt, change, (pod.get("resources") or {}).keys(), pod.get("default_container"))
        if refused:
            return None, refused
        resize_policy = (pod.get("resize_policy") or {}).get(name) or {"cpu": "NotRequired", "memory": "NotRequired"}
        current = (pod.get("resources") or {}).get(name) or {}
        stated, refused = requested_values(ctx, change, current)
        if refused:
            return None, refused
        requested = {field: asked.units for field, asked in stated.items()}
        requested_fmt, stated_notes = stated_values(stated)
        version_risks, refused = _memory_rules(name, resize_policy, current, requested, support)
        if refused:
            return None, refused
        version_risks += _reporting_risks(support)
        for resource in ("cpu", "memory"):
            problem = request_over_limit(resource, current, requested)
            if problem:
                return None, refusal(problem)
        before = {f"{s}.{r}": (current.get(s) or {}).get(r) for (s, r) in requested}
        if all(_same(k.split(".")[1], v, quantities.format_units(k.split(".")[1], requested[tuple(k.split("."))])) for k, v in before.items()):
            return None, refusal("The container already has those values; nothing to change.")

        patch_resources: dict = {}
        for (side, resource), amount in requested.items():
            patch_resources.setdefault(side, {})[resource] = quantities.format_units(resource, amount)

        after_all = {c: dict(r) for c, r in (pod.get("resources") or {}).items()}
        after_all[name] = {side: {**(current.get(side) or {}), **(patch_resources.get(side) or {})} for side in ("requests", "limits")}
        init = pod.get("init_resources") or {}
        qos_now, qos_after = qos_class({**(pod.get("resources") or {}), **init}), qos_class({**after_all, **init})
        if qos_now != qos_after:
            return None, refusal(
                f"That would change the pod's QoS class from {qos_now} to {qos_after}, which an in-place resize cannot "
                "do. Change the values so the class stays the same, or ask for the Deployment's CPU/memory to be "
                "changed instead."
            )

        risks = [*version_risks, *decrease_check(name, current, requested, state.get("usage"))]

        if node is not None:
            for resource in ("cpu", "memory"):
                new = requested.get(("requests", resource))
                old = (current.get("requests") or {}).get(resource)
                delta = new - quantities.to_units(resource, old) if new is not None and old else (new or 0)
                if delta > 0:
                    free = _node_free(node, env.get("pods") or [], resource)
                    if delta > free:
                        risks.append(
                            {
                                "level": "high",
                                "message": (
                                    f"The pod's node {node['name']} has {quantities.format_units(resource, max(free, 0))} "
                                    f"{resource} left unrequested; raising the request by {quantities.format_units(resource, delta)} "
                                    "leaves the resize pending on that node (Infeasible or Deferred). Changing the "
                                    "Deployment's CPU/memory instead lets a rollout place pods on other nodes."
                                ),
                            }
                        )

        changed = sorted({resource for _side, resource in requested})
        restart = [r for r in changed if resize_policy.get(r) == "RestartContainer"]
        applied_fmt = {f"{s}.{r}": quantities.format_units(r, a) for (s, r), a in requested.items()}
        template = next((c["resources"] for c in (dep.get("template") or {}).get("containers") or [] if c["name"] == name), {})
        action = {
            "action": "resize_pod",
            "namespace": pod["namespace"],
            "deployment": dep.get("name"),
            "pod": pod["name"],
            "container": name,
            "resources": patch_resources,
        }
        notes = [
            *stated_notes,
            (
                f"Container {name} restarts in place for this resize (resizePolicy {', '.join(f'{r}: RestartContainer' for r in restart)}); "
                "the pod keeps its name, uid, IP and node."
                if restart
                else f"Container {name} is resized without a restart (resizePolicy NotRequired); the pod keeps its name, uid, IP and node."
            ),
            "The Deployment's pod template is not changed: other pods and new pods keep the template's values.",
            "Checked on this cluster: " + "; ".join(support.get("evidence") or ["no feature evidence"]) + ".",
        ]
        facts = {
            "before": before,
            "after": applied_fmt,
            "requested": requested_fmt,
            "clamped": [],
            "scale_down": False,
            "high_replicas": False,
            "new_pods": 0,
            "restart": restart,
            "notes": notes,
            "risks": risks,
            "changed_object": {
                "kind": "Deployment",
                "name": dep.get("name"),
                "labels": dep.get("labels") or {},
                "annotations": dep.get("annotations") or {},
            },
            # What would have to change in Git to keep it: the Deployment template's fields. A field the template
            # already holds (a resize back to the template's value) is not listed; with none left, the hint says
            # there is nothing to persist.
            "rendered_changes": [
                {
                    "object": f"Deployment {pod['namespace']}/{dep.get('name')} container {name}",
                    "field": f"resources.{k}",
                    "from": (template.get(k.split(".")[0]) or {}).get(k.split(".")[1]),
                    "to": v,
                }
                for k, v in applied_fmt.items()
                if not _same(k.split(".")[1], (template.get(k.split(".")[0]) or {}).get(k.split(".")[1]), v)
            ],
            "action_name": (
                f"Resize pod {pod['namespace']}/{pod['name']} ({name}) in place: "
                + ", ".join(f"{k} {before.get(k)} -> {v}" for k, v in applied_fmt.items())
            ),
        }
        if not facts["rendered_changes"]:
            facts["nothing_to_persist"] = (
                "Nothing to persist: the Deployment's template already holds these values (this resize brings the pod "
                "back to them)."
            )
        return (action, facts), None

    # ------------------------------------------------------------ write

    def operations(self, action):
        resources = {side: dict(values) for side, values in (action.get("resources") or {}).items() if side in ("requests", "limits") and values}
        if not resources:
            raise ValueError("resize_pod needs at least one requests/limits value")
        return [
            Operation(
                verb="patch",
                kind="Pod",
                subresource="resize",
                resource="Pod.Resize",
                name=action["pod"],
                namespace=action.get("namespace"),
                # Bound to the approved pod: pods/resize rejects another pod's uid (422, "field is immutable").
                # The dry run at proposal time has no uid to bind to.
                body=with_uid({"spec": {"containers": [{"name": action["container"], "resources": resources}]}}, action.get("pod_uid")),
                patch_type="strategic",
            )
        ]

    def summarize(self, op, raw, action):
        meta = raw.get("metadata") or {}
        containers = (raw.get("spec") or {}).get("containers") or []
        target = next((c for c in containers if c.get("name") == action.get("container")), {})
        res = target.get("resources") or {}
        return {
            "resource": op.resource,
            "name": meta.get("name"),
            "container": action.get("container"),
            "resources": {
                side: {k: str(v) for k, v in (res.get(side) or {}).items() if k in ("cpu", "memory")}
                for side in ("requests", "limits")
            },
        }

    def patch_action(self, proposal):
        return {
            **{k: proposal.get(k) for k in ("action", "namespace", "deployment", "pod", "container")},
            "resources": proposal["resources"],
            "pod_uid": (proposal.get("snapshot") or {}).get("pod_uid"),
        }

    # ------------------------------------------------------------ approval-time checks

    def snapshot(self, state):
        pod = state.get("pod") or {}
        return {
            "pod_uid": pod.get("uid"),
            "node": pod.get("node_name"),
            "container_resources": pod.get("resources"),
            "resize_policy": pod.get("resize_policy"),
            # Not compared at apply (the support check is re-run there): what the proposal was judged on, for the approver.
            "features": _evidence(state.get("support") or {}),
        }

    def drift(self, proposal, state):
        snapshot = proposal["snapshot"]
        pod = state.get("pod")
        name = target_of(proposal)["name"]
        if pod is None:
            return [f"pod {name} no longer exists (replaced or removed)"]
        changes = []
        if pod.get("uid") != snapshot.get("pod_uid"):
            changes.append(f"pod {name} was replaced (new uid)")
        owner = (state.get("deployment") or {}).get("name")
        if owner != proposal.get("deployment"):
            changes.append(
                f"pod {name} no longer belongs to Deployment {proposal.get('deployment')} "
                f"(now: {state.get('held_by') or ('Deployment ' + owner if owner else 'no Deployment')})"
            )
        if (pod.get("resize_policy") or {}) != (snapshot.get("resize_policy") or {}):
            changes.append("the container resizePolicy changed since the proposal")
        container = proposal.get("container")
        if ((pod.get("resources") or {}).get(container)) != ((snapshot.get("container_resources") or {}).get(container)):
            changes.append(f"container {container} resources changed since the proposal")
        unsupported = support_problem(state.get("support") or {})
        if unsupported:
            changes.append(f"in-place resize is no longer available ({unsupported})")
        return changes

    def at_target(self, action, state):
        pod = state.get("pod")
        return bool(pod) and matches((pod.get("resources") or {}).get(action["container"]), action.get("resources"))

    def written_fields(self, action, proposal):
        then = ((proposal.get("snapshot") or {}).get("container_resources") or {}).get(action["container"])
        paths = changed_resource_paths(["f:spec"], action["container"], action.get("resources"), then)
        # Written through the resize subresource; recorded on the pod's own fields.
        return {"kind": "Pod", "namespace": action.get("namespace"), "name": action["pod"], "paths": paths}

    def verify_target(self, action):
        return {"kind": "pod_resources", "pod": action["pod"], "container": action["container"], "resources": action["resources"]}

    async def verify(self, ctx, action, proposal, before, applied_at, max_wait):
        # Under RestartContainer the container restarts once; the verifier waits for that restart (counted from
        # just before this write) so an old container still reporting ready is never taken as the result.
        pod = (before or {}).get("pod") or {}
        policy_ = ((pod.get("resize_policy") or {}).get(action["container"])) or {}
        changed = {r for values in (action.get("resources") or {}).values() for r in (values or {})}
        restarts_before = None
        if before and any(policy_.get(r) == "RestartContainer" for r in changed):
            status = next((c for c in pod.get("containers") or [] if c.get("name") == action["container"]), {})
            restarts_before = status.get("restart_count") or 0
        return await ctx.tool("wait_resize")(
            action["namespace"], action["pod"], action["container"], action["resources"], proposal["snapshot"].get("pod_uid"),
            max_wait, restarts_before,
        )

    def base_tier(self, facts):
        return "medium" if facts.get("restart") else "low"

    def changed_object(self, action, state):
        dep = state.get("deployment") or {}
        return {"labels": dep.get("labels") or {}, "annotations": dep.get("annotations") or {}}

    def lifetime_risk(self, ownership):
        return "info"

    def lifetime_notice(self, ownership, chain):
        return (
            "An in-place resize changes this one pod only; the Deployment's template keeps its old values, so the "
            "change lasts until this pod is replaced (a rollout, including one from an image update, an eviction or "
            "a node drain), and pods created meanwhile start with the template's values. To keep it, change it "
            "where the Deployment's values come from (see the persistence hint)."
        )


def _evidence(support: dict) -> dict:
    """The feature evidence a proposal records: strings, booleans and nulls only (it travels as an A2A artifact)."""
    def state(entry):
        entry = entry or {}
        return {k: entry.get(k) for k in ("enabled", "stage", "source", "version", "note") if entry.get(k) is not None}

    return {
        "gate": "InPlacePodVerticalScaling",
        "pods_resize_served": support.get("served"),
        "server_version": support.get("server_version"),
        "kubelet_version": support.get("kubelet_version"),
        "node": support.get("node"),
        "api_server": state(support.get("api_server")),
        "kubelet": state(support.get("kubelet")),
        "evidence": list(support.get("evidence") or []),
    }


def support_problem(support: dict) -> str | None:
    """Why this pod cannot be resized in place, or None: `tools/features.resize_support` found the feature served and on
    on both the API server and the pod's kubelet, or says what is missing."""
    if support.get("supported"):
        return None
    return support.get("reason") or "the cluster does not report in-place resize as available"


def _memory_rules(name: str, resize_policy: dict, current: dict, requested: dict, support: dict) -> tuple[list[dict], dict | None]:
    """`(risks, refusal)` for a memory change under this cluster's versions (`features.resize_rules`). A container
    whose memory resizePolicy is RestartContainer restarts to take the value, which is the safe path for any
    process, and has no rule. Otherwise the new value reaches the running process's cgroup without a restart: always
    a risk, and a lowered limit is refused only where the API server itself rejects it (1.33: a memory limit decrease
    needs RestartContainer; from 1.34 it is allowed, best effort in the kubelet)."""
    if not any(resource == "memory" for _side, resource in requested) or resize_policy.get("memory") == "RestartContainer":
        return [], None
    rules = support.get("rules") or {}
    shown = resize_policy.get("memory") or "NotRequired"
    lowered = [(old, new) for side, resource, old, new in decreases(current, requested) if side == "limits" and resource == "memory"]
    if rules.get("memory_limit_decrease_rejected_without_restart") and any(old is not None for old, _new in lowered):
        return [], refusal(
            f"The API server ({support.get('server_version') or 'of unknown version'}) rejects lowering a container's memory "
            f"limit in place unless its memory resizePolicy is RestartContainer (Kubernetes 1.33 and earlier; from 1.34 it "
            f"is allowed). Container {name} has memory resizePolicy {shown}. Ask for the Deployment's memory to be changed "
            "instead (that rolls its pods), or change the container's resizePolicy first.",
            resize_policy=resize_policy,
            server_version=support.get("server_version"),
        )
    risks = [{
        "level": "medium",
        "message": (
            f"Container {name} has memory resizePolicy {shown}: a memory change is applied to the running process without a "
            "restart. A process that sizes its heap at start (a JVM with -XX:MaxRAMPercentage, for example) never uses a "
            "raised limit, and a lowered limit can OOM-kill it."
        ),
    }]
    if lowered:
        later = "" if not rules.get("kubelet_may_not_apply_memory_decrease") else (
            f" The pod's node runs kubelet {support.get('kubelet_version')}, older than the release (1.34) that documents "
            "lowering a memory limit in place, so it may leave the resize pending."
        )
        risks.append({
            "level": "high",
            "message": (
                "Lowering a memory limit without a restart is best effort in Kubernetes: the kubelet applies it only while the "
                "container's current memory usage is below the new limit and otherwise leaves the resize in progress, and "
                "it does not guarantee that the process is not OOM-killed." + later
            ),
        })
    return risks, None


def _reporting_risks(support: dict) -> list[dict]:
    """Before 1.33 a resize's progress is in `status.resize`, not in the PodResizePending and PodResizeInProgress
    conditions this agent reads."""
    rules = support.get("rules")
    if rules is None or rules.get("progress_in_conditions"):
        return []
    return [{
        "level": "medium",
        "message": (
            f"This cluster ({support.get('server_version')}, kubelet {support.get('kubelet_version')}) is older than 1.33, "
            "where a resize's progress is reported in status.resize and not in the pod conditions this agent reads: a "
            "resize that is pending or infeasible is noticed only when the verification times out."
        ),
    }]
