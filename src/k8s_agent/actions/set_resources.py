"""`set_resources`: CPU/memory requests and/or limits of one container — only the fields the request states, each
written as asked. Refused only when the change is impossible or undefined (a request above its limit, a value not
stated, nothing to change). What only makes it risky is a risk on the proposal: a value above what the best
eligible node can give (`capacity.resource_cap`), and a lowered value (`decrease_check`, shared with `resize_pod`;
`critical` below 1.2 x the container's current memory usage).
A StatefulSet's or DaemonSet's pod template takes the same change: bound to the workload's uid, its pods
rolled by its own controller (a StatefulSet one at a time, a DaemonSet node by node; `rollout_effects` says what
that costs), verified by its controller's counts and the values on its new pods (`rollout.wait_workload_rollout`)."""

import math
import re

from ..stepkit import refusal
from ..tools import amounts, capacity, governance, ownership, policy, quantities
from .base import DeploymentAction, Operation, with_uid
from .planned import stated
from .rollout_restart import not_ready_pods, rollout_blocked, rollout_effects, which_pods

_FIELDS = (("requests", "cpu"), ("requests", "memory"), ("limits", "cpu"), ("limits", "memory"))


def _same_quantity(resource: str, have, want) -> bool:
    try:
        return have is not None and quantities.to_units(resource, have) == quantities.to_units(resource, want)
    except (ValueError, TypeError):
        return False


def surge_pods(dep: dict) -> int:
    """How many pods a rollout of the workload runs beside the old ones (Recreate: how many it needs room for at once)."""
    if (dep.get("kind") or "Deployment") != "Deployment":
        # A StatefulSet replaces a pod in place of the old one and a DaemonSet one per node: no pod is added.
        return 0
    replicas = dep["replicas"] or 0
    if not replicas:
        return 0
    surge = str(dep["strategy"].get("max_surge", "25%"))
    if dep["strategy"].get("type") == "Recreate":
        return replicas
    if surge.endswith("%"):
        return max(1, math.ceil(replicas * float(surge[:-1]) / 100))
    return max(1, int(surge))


_surge_pods = surge_pods


_KINDS = governance.WORKLOAD_KINDS


def _kind(action: dict) -> str:
    return action.get("workload_kind") or "Deployment"


def _name(action: dict) -> str | None:
    return action.get("workload") or action.get("deployment")


def _containers(state: dict) -> list[dict]:
    return (state.get("workload") or state["deployment"])["template"]["containers"]


class SetResources(DeploymentAction):
    name = "set_resources"
    workload_kinds = _KINDS
    target_kinds = _KINDS
    prompt_line = (
        "change CPU and/or memory requests and/or limits of one container. Report only the fields the request names."
    )
    needs_capacity = True

    async def load_state(self, ctx, target):
        if target["kind"] == "Deployment":
            state = await super().load_state(ctx, target)
        else:
            state = {"workload": await ctx.tool("get_workload")(target["kind"], target["namespace"], target["name"])}
        w = state["workload"]
        pods = await ctx.tool("list_pods")(w["namespace"], w.get("label_selector") or w.get("selector") or None, True)
        own = [f"{p['namespace']}/{p['name']}" for p in pods if not p.get("deleting") and governance.owned_by(p, w.get("kind") or "Deployment", w["name"])]
        state["usage"] = await own_pod_usage(ctx, w["namespace"], own)
        state["not_ready"] = await not_ready_pods(ctx, w)
        return state

    def target(self, action):
        return {"kind": _kind(action), "namespace": action.get("namespace"), "name": _name(action)}

    def plan(self, ctx, state, change, env):
        return _plan_resources(ctx, state["workload"], change, env["nodes"], env["pods"], env["headroom"], state.get("usage"), state.get("not_ready"))

    def operations(self, action):
        resources = {
            side: dict(values)
            for side, values in (action.get("resources") or {}).items()
            if side in ("requests", "limits") and values
        }
        if not resources:
            raise ValueError("set_resources needs at least one requests/limits value")
        # Strategic merge: containers merge by name and `resources` maps merge key by key, so only the named
        # fields of the named container change.
        return [
            Operation(
                verb="patch",
                kind=_kind(action),
                resource=_kind(action),
                name=_name(action),
                namespace=action.get("namespace"),
                body=with_uid(
                    {"spec": {"template": {"spec": {"containers": [{"name": action["container"], "resources": resources}]}}}},
                    action.get("deployment_uid") or action.get("uid"),
                ),
                patch_type="strategic",
            )
        ]

    def summarize(self, op, raw, action):
        containers = (((raw.get("spec") or {}).get("template") or {}).get("spec") or {}).get("containers") or []
        target = next((c for c in containers if c.get("name") == action.get("container")), {})
        res = target.get("resources") or {}
        return {
            **super().summarize(op, raw, action),
            "container": action.get("container"),
            "resources": {
                side: {k: str(v) for k, v in (res.get(side) or {}).items() if k in ("cpu", "memory")}
                for side in ("requests", "limits")
            },
        }

    def patch_action(self, proposal):
        if _kind(proposal) != "Deployment":
            return {
                **{k: proposal.get(k) for k in ("action", "namespace", "deployment", "workload")},
                "workload_kind": _kind(proposal),
                "container": proposal["container"],
                "resources": proposal["resources"],
                "uid": (proposal.get("snapshot") or {}).get("uid"),
            }
        return {
            **{k: proposal.get(k) for k in ("action", "namespace", "deployment")},
            "container": proposal["container"],
            "resources": proposal["resources"],
            "deployment_uid": (proposal.get("snapshot") or {}).get("deployment_uid"),
        }

    def snapshot(self, state):
        w = state["workload"]
        if (w.get("kind") or "Deployment") == "Deployment":
            return super().snapshot(state)
        return {"uid": w.get("uid"), "container_resources": {c["name"]: c["resources"] for c in w["template"]["containers"]}}

    def changed_object(self, action, state):
        w = state["workload"]
        return {"labels": w.get("labels") or {}, "annotations": w.get("annotations") or {}}

    def drift(self, proposal, state):
        w = state["workload"]
        if (w.get("kind") or "Deployment") == "Deployment":
            changes = super().drift(proposal, state)
            if w.get("paused"):
                changes.append("it is paused now, so its controller would not roll out the change")
        else:
            uid = proposal["snapshot"].get("uid")
            changes = [f"{w['kind']} {w['name']} was deleted and created again (new uid)"] if uid and w.get("uid") != uid else []
        container = proposal.get("container")
        now = next((c["resources"] for c in _containers(state) if c["name"] == container), None)
        then = (proposal["snapshot"].get("container_resources") or {}).get(container)
        if now != then:
            changes.append(f"container {container} resources changed since the proposal")
        return changes

    def at_target(self, action, state):
        current = next((c["resources"] for c in _containers(state) if c["name"] == action["container"]), None)
        if current is None:
            return False
        return all(
            _same_quantity(resource, (current.get(side) or {}).get(resource), value)
            for side, values in (action.get("resources") or {}).items()
            for resource, value in (values or {}).items()
        )

    def written_fields(self, action, proposal):
        then = (proposal["snapshot"].get("container_resources") or {}).get(action["container"])
        paths = changed_resource_paths(["f:spec", "f:template", "f:spec"], action["container"], action.get("resources"), then)
        return {"kind": _kind(action), "namespace": action.get("namespace"), "name": _name(action), "paths": paths}

    def verify_target(self, action):
        return {"kind": "resources", "container": action["container"], "resources": action["resources"]}

    async def verify(self, ctx, action, proposal, before, applied_at, max_wait):
        if _kind(action) == "Deployment":
            return await super().verify(ctx, action, proposal, before, applied_at, max_wait)
        return await ctx.tool("wait_workload_rollout")(
            _kind(action), action["namespace"], _name(action), applied_at, max_wait, target=self.verify_target(action)
        )

    def base_tier(self, facts):
        return "medium"  # every resource change restarts pods


def changed_resource_paths(prefix: list[str], container: str, approved: dict | None, then: dict | None) -> list[list[str]]:
    """The `ownership` paths of the approved requests/limits of `container` (under `prefix`, the pod spec) that
    differ from what the snapshot held (`then`, a container's resources view)."""
    then = then or {}
    return [
        [*prefix, "f:containers", ownership.keyed(container), "f:resources", f"f:{side}", f"f:{resource}"]
        for side, values in (approved or {}).items()
        for resource, value in (values or {}).items()
        if not _same_quantity(resource, (then.get(side) or {}).get(resource), value)
    ]


def pick_container(prompt: str, change: dict, names, default: str | None = None) -> tuple[str | None, dict | None]:
    """The container the request is about: the only one, or the one `meant_container` reads."""
    names = sorted(names)
    name = change.get("container")
    if len(names) == 1 and name in (None, "", names[0]):
        return names[0], None
    meant = meant_container(prompt, name, names, default)
    if meant:
        return meant, None
    return None, refusal("Which container to change is not clear; name one of: " + ", ".join(names), containers=names)


_CONTAINER = r"(?:(?:init[\s-]?)?containers?|sidecars?)"
_LEFT_ALONE_BEFORE = re.compile(
    r"(?i)(?<![\w-])(?:(?<!why )not|don['’]?t|never|without|except(?:ing)?|exclud(?:e|ing)|leav(?:e|ing)|keep(?:ing)?|skip(?:ping)?|spar(?:e|ing)|ignor(?:e|ing)|instead\s+of|"
    r"rather\s+than|other\s+than|apart\s+from|besides|hands\s+off|unlike)"
    rf"(?:\s+(?:on|in|to|for|of|the|its|any|that|those|both|touch\w*|chang\w*|modify\w*|rais\w*|set(?:ting)?|{_CONTAINER}|%s|and|or))*\s+[\"'`]?$"
)
_LEFT_ALONE_AFTER = re.compile(
    rf"(?i)[\"'`]?(?:\s+{_CONTAINER})?\s+(?:stays?|remains?|(?:should|must|can|may|has\s+to)\s+(?:stay|remain|be\s+(?:left|kept))|(?:should|must|shall)(?:\s+not|n['’]t)\s+(?:be\s+)?(?:chang|touch|modif)\w*)(?![\w-])"
)
_FINE_AFTER = re.compile(
    rf"(?i)[\"'`]?(?:\s+{_CONTAINER})?\s+(?:is|looks|seems|already\s+has|has)\s+(?:already\s+)?(?:fine|ok|okay|healthy|good|enough|unaffected|not\s+affected)(?![\w-])"
)


def spoken_beside(prompt: str, names) -> tuple[set[str], set[str]]:
    """The containers the request names only to leave them alone ("not on the proxy container"), and those it says are fine
    ("the proxy is healthy"): neither is the one to change."""
    text, names = prompt or "", list(names)
    before = re.compile(_LEFT_ALONE_BEFORE.pattern % ("|".join(map(re.escape, names)) or "(?!)"))
    out, fine = set(), set()
    for name in names:
        said = set()
        for m in re.finditer(rf"(?i)(?<![\w./-]){re.escape(name)}(?![\w-]|[:/]\w|\.\w)", text):
            clause = re.split(r"[.;:,!?](?=\s)|\n", text[max(0, m.start() - 200) : m.start()])[-1]
            alone = before.search(clause) or _LEFT_ALONE_AFTER.match(text, m.end())
            said.add("out" if alone else "fine" if _FINE_AFTER.match(text, m.end()) else "meant")
        if said and "meant" not in said:
            (out if said == {"out"} else fine).add(name)
    return out, fine


def meant_container(prompt: str, chosen: str | None, names, default: str | None) -> str | None:
    """Of several containers, the one the request is about: the model's choice where the request writes that name, the one it
    calls the main container (`main_container`), or the only one it does not leave alone. None when that is not clear."""
    out, fine = spoken_beside(prompt, names)
    if chosen in names and stated(prompt, chosen) and chosen not in out | fine:
        return chosen
    main = main_container(prompt, None if chosen in out | fine else chosen, names, default)
    if main and main not in out:
        return main
    left = [n for n in names if n not in out]
    return left[0] if out and len(left) == 1 and left[0] not in fine and (not chosen or chosen in names) else None


_MAIN_CONTAINER = re.compile(r"(?i)(?<![\w-])(main|primary|app(?:lication)?)[\s-]container(?![\w-])")


def main_container(prompt: str, chosen: str | None, names, default: str | None) -> str | None:
    """The container a request calls the main, primary or app container, not by its name: the one with that word as its
    name, else the `default` of the pod's default-container annotation, else the only one named main, primary or app. None
    when that is not clear, when the request only says to leave it alone, or when the model chose another one."""
    said = [m.group(1).lower() for m in _MAIN_CONTAINER.finditer(_NOT_ASKED.sub(" ", prompt or ""))]
    if not said:
        return None
    called = [n for n in names if n in ("main", "primary", "app")]
    if said[0] in names:
        container = said[0]
    elif default in names:
        container = default
    else:
        container = called[0] if len(called) == 1 else None
    # The model may repeat the request's word where it was asked for a name.
    word = re.sub(r"(?i)[\s-]container$", "", chosen or "").lower()
    return container if chosen == container or word in ("", *said) else None


_CONTAINER_WORD = r"(?:init(?:[\s-]?containers?)?|sidecars?|containers?)"
# What is not asked of the init container: "do not change the init container", "wait for it to finish", "after it ran".
_NOT_ASKED = re.compile(r"(?i)(?<![\w-])(?:not|\w+n['’]t|never|leave|leaving|keep|keeping|without|except|wait|waiting|after|before|once|until|because|since|while|when|as)(?![\w-])[^.;,\n]*")
_INIT_CONTAINER = re.compile(r"(?i)(?<![\w-])init[\s-]?containers?(?![\w-])")
_CHANGES = re.compile(r"(?i)(?<![\w-])(?:give|update|change|set|raise|increase|lower|reduce|bump|double|halve|cap|limit|use|needs?|to\s+\d\S*)(?![\w-])")


def _called_container(prompt: str, name: str) -> bool:
    n, quoted = re.escape(name), "[`'\"]?"
    return re.search(rf"(?i)(?<![\w-])(?:{_CONTAINER_WORD}\s+(?:called\s+|named\s+)?{quoted}{n}(?![\w-])|{n}{quoted}\s+{_CONTAINER_WORD}(?![\w-]))", prompt) is not None


def init_container_meant(prompt: str, change: dict, template: dict | None) -> bool:
    """Whether the request is about an init container or a native sidecar of the template, which the actions that change
    one container do not reach: the model named one, or a part of the request that asks for a change calls one a container
    and the request none of the others. An init container it only speaks of, or says to leave alone, is not meant."""
    init = (template or {}).get("init_container_names") or []
    if not init:
        return False
    if change.get("container") in init:
        return True
    if any(_called_container(prompt, c["name"]) for c in template.get("containers") or []):
        return False
    parts = [p for p in re.split(r"[.;,!?](?=\s|$)|\n", _NOT_ASKED.sub(" ", prompt or "")) if _CHANGES.search(p)]
    return any(_called_container(p, name) for p in parts for name in init) or any(_INIT_CONTAINER.search(p) for p in parts)


# The words that name each field in a quote, for `policy.quote_binds`.
_SIDE_WORDS = {"requests": ("request", "requests", "requested", "req"), "limits": ("limit", "limits", "lim")}
_RESOURCE_WORDS = {"cpu": ("cpu", "cpus", "core", "cores", "millicore", "millicores", "vcpu", "vcpus"), "memory": ("memory", "mem", "ram")}


def requested_values(ctx, change: dict, current: dict | None) -> tuple[dict | None, dict | None]:
    """`{(side, resource): amounts.Asked}` for every CPU/memory field the request states with a quoted value, or a
    refusal. A change from the value now ("by 512Mi", "double") is worked out here from `current`, the container's
    resources (a request left out is its limit). Shared by `set_resources` and `resize_pod`, so both accept exactly
    the same requests."""
    requested_raw = change.get("resources") if isinstance(change.get("resources"), dict) else {}
    now = {"requests": capacity.effective_requests(current), "limits": (current or {}).get("limits") or {}}
    requested: dict = {}
    quotes: dict = {}
    for side, resource in _FIELDS:
        values = requested_raw.get(side)
        entry = values.get(resource) if isinstance(values, dict) else None
        if entry is None or entry == "" or entry == {}:
            continue
        if isinstance(entry, (str, int, float)) and not isinstance(entry, bool):
            entry = {"value": str(entry), "quote": None}  # a bare value has no quote: refused below
        if not isinstance(entry, dict):
            return None, refusal(f"{resource} {side} was not given as a value; nothing was proposed.")
        value, quote = entry.get("value"), entry.get("quote")
        if value is None and not quote:
            continue
        have = now[side].get(resource)
        wanted, why = amounts.asked(
            ctx.prompt, quote, value, quantities.to_units(resource, have) if have else None, resource, f"the {resource} {side[:-1]}"
        )
        if wanted is None or not wanted.relative:
            problem = quantities.memory_request_problem(value) if resource == "memory" and value is not None else None
            if problem:
                return None, refusal(f"{resource} {side}: {problem}")
        if wanted is None:
            if why:
                return None, refusal(f"{resource} {side}: {why} Nothing was proposed.")
            if policy.quote_in_prompt(quote, ctx.prompt, value, resource):
                return None, refusal(f"{resource} {side} value {value!r} is not a valid Kubernetes quantity.")
            return None, refusal(
                f"{resource} {side} was not explicitly requested with a value; CPU and memory are changed only "
                "when the request states the value for each field."
            )
        if wanted.units <= 0:
            return None, refusal(f"{resource} {side} must be greater than zero.")
        requested[(side, resource)] = wanted
        quotes[(side, resource)] = quote
    if not requested:
        return None, refusal("No CPU or memory value was requested.")
    # Each value bound to its own field by the words it is quoted from: "memory limit to 1536Mi" never sets a request.
    for (side, resource), quote in quotes.items():
        other_side, other_resource = ("limits" if side == "requests" else "requests"), ("memory" if resource == "cpu" else "cpu")
        wanted = requested[(side, resource)]
        if not policy.quote_binds(quote, _SIDE_WORDS[side], _SIDE_WORDS[other_side], wanted.same_as(requested.get((other_side, resource)))):
            return None, refusal(f"{resource} {side}: the words it is quoted from ({quote!r}) set the {other_side[:-1]}, not the {side[:-1]}; nothing was proposed.")
        # One factor for both ("double the CPU and memory limits") is each resource's own.
        both = requested.get((side, other_resource))
        if not policy.quote_binds(quote, _RESOURCE_WORDS[resource], _RESOURCE_WORDS[other_resource], bool(both and both.relative and wanted.relative and both.words == wanted.words)):
            return None, refusal(f"{resource} {side}: the words it is quoted from ({quote!r}) are about {other_resource}, not {resource}; nothing was proposed.")
    return requested, None


def stated_values(requested: dict) -> tuple[dict, list[str]]:
    """The proposal's `requested` (the value of each field; for one stated as a change from the value now, its words,
    with the sums under `computed`) and the notes that say how each was read."""
    shown = {f"{s}.{r}": a.words if a.relative else quantities.format_units(r, a.units) for (s, r), a in requested.items()}
    sums = [f"{s}.{r}: {a.computed}" for (s, r), a in requested.items() if a.relative]
    if sums:
        shown["computed"] = "; ".join(sums)
    return shown, list(dict.fromkeys(a.note for a in requested.values() if a.note))


def request_over_limit(resource: str, current: dict, applied: dict) -> str | None:
    """Why the result would have a request above its limit (new or current values), or None."""
    req = applied.get(("requests", resource))
    lim = applied.get(("limits", resource))
    cur_req = (current.get("requests") or {}).get(resource)
    cur_lim = (current.get("limits") or {}).get(resource)
    eff_req = req if req is not None else (quantities.to_units(resource, cur_req) if cur_req else None)
    eff_lim = lim if lim is not None else (quantities.to_units(resource, cur_lim) if cur_lim else None)
    if eff_req is not None and eff_lim is not None and eff_req > eff_lim:
        which = "new request" if req is not None else "current request"
        against = "new limit" if lim is not None else "current limit"
        return (
            f"{resource}: the {which} ({quantities.format_units(resource, eff_req)}) would exceed the {against} "
            f"({quantities.format_units(resource, eff_lim)}). Request both together, or a value that fits."
        )
    return None


def decreases(current: dict, new: dict) -> list[tuple[str, str, int | None, int]]:
    """`[(side, resource, old units or None, new units)]` for every field of `new` (`{(side, resource): units}`)
    that leaves the container with less than it has: a lower value, a limit where there was none (unbounded
    before), or a request below the limit it defaulted to."""
    out = []
    for (side, resource), amount in new.items():
        limit = (current.get("limits") or {}).get(resource)
        old = (current.get(side) or {}).get(resource)
        if old is None and side == "requests":
            old = limit  # a request left out defaults to the limit
        old_units = quantities.to_units(resource, old) if old is not None else None
        if old_units is None and side == "requests":
            continue  # no request and no limit: nothing was reserved, so none is taken away
        if old_units is None or amount < old_units:
            out.append((side, resource, old_units, amount))
    return out


def peak_usage(usage: dict | None, container: str) -> tuple[dict, str | None]:
    """`({"cpu": millicores or None, "memory": bytes or None, "pods": n}, gap or None)`: the highest usage
    metrics.k8s.io reports now for `container` across `usage["pods"]` (`namespace/name` keys). It is a current
    sample, not the peak over time."""
    usage = usage or {}
    if usage.get("gap"):
        return {"cpu": None, "memory": None, "pods": 0}, usage["gap"]
    by_pod = usage.get("usage") or {}
    peak: dict = {"cpu": None, "memory": None, "pods": 0}
    for key in usage.get("pods") or []:
        sample = (by_pod.get(key) or {}).get(container)
        if not sample:
            continue
        peak["pods"] += 1
        for resource in ("cpu", "memory"):
            try:
                value = quantities.to_units(resource, sample[resource]) if sample.get(resource) else None
            except (ValueError, TypeError):
                value = None
            if value is not None and (peak[resource] is None or value > peak[resource]):
                peak[resource] = value
    if not peak["pods"]:
        return peak, f"metrics.k8s.io reports no usage for container {container} in {len(usage.get('pods') or [])} pod(s)"
    return peak, None


def _usage_text(resource: str, amount: int) -> str:
    """A usage sample as people read it: memory rounded up to whole Mi (metrics-server reports Ki)."""
    if resource == "memory":
        return quantities.format_memory(math.ceil(amount / quantities.MI) * quantities.MI)
    return quantities.format_cpu(amount)


def decrease_check(container: str, current: dict, new: dict, usage: dict | None) -> list[dict]:
    """The risks of lowering a container's CPU/memory (empty when nothing is lowered).

    Any decrease is a `high` risk. A memory request or limit below `policy.DECREASE_USAGE_MARGIN` times the
    container's current memory usage, or lowered while that usage cannot be read, is a `critical` risk: a memory
    limit below what the process uses OOM-kills it, a rollout of such pods stalls (or, under Recreate, leaves
    nothing running), and the agent does not undo a failed change."""
    lowered = decreases(current, new)
    if not lowered:
        return []
    peak, gap = peak_usage(usage, container)
    margin = policy.DECREASE_USAGE_MARGIN
    critical: list[dict] = []
    for side, resource, _old, amount in lowered:
        if resource != "memory":
            continue
        if peak["memory"] is None:
            critical.append({"level": "critical", "message": (
                f"This lowers the memory {side[:-1]} of container {container} while its current memory usage cannot "
                f"be read ({gap or 'no memory sample'}): whether the new value is enough is unknown."
            )})
            continue
        floor = math.ceil(peak["memory"] * margin / quantities.MI) * quantities.MI
        if amount < floor:
            critical.append({"level": "critical", "message": (
                f"A memory {side[:-1]} of {quantities.format_memory(amount)} is below {margin:g} x the current memory usage of "
                f"container {container} ({_usage_text('memory', peak['memory'])}, the highest of {peak['pods']} pod(s)): "
                f"it can be OOM-killed. {quantities.format_memory(floor)} would leave that margin."
            )})
    used = ", ".join(
        f"{r} {_usage_text(r, peak[r])}" for r in ("cpu", "memory") if peak[r] is not None
    ) or "unknown"
    fields = ", ".join(
        f"{side}.{resource} {quantities.format_units(resource, old) if old is not None else 'unset (no limit)'} -> "
        f"{quantities.format_units(resource, amount)}"
        for side, resource, old, amount in lowered
    )
    message = (
        f"This lowers {fields} of container {container}. Current usage: {used} (highest of {peak['pods']} pod(s), a "
        "current sample, not the peak over time). Less memory than a load peak needs OOM-kills the container; a lower "
        "CPU limit throttles it, which can fail its probes. The agent reports a failed change but does not undo it."
    )
    cpu_limit = next((amount for side, r, _o, amount in lowered if side == "limits" and r == "cpu"), None)
    if cpu_limit is not None and peak["cpu"] is not None and cpu_limit < peak["cpu"]:
        message += f" The new CPU limit is below the current CPU usage ({_usage_text('cpu', peak['cpu'])})."
    return [*critical, {"level": "high", "message": message}]


async def own_pod_usage(ctx, namespace: str, pod_keys: list[str]) -> dict:
    """What `decrease_check` reads: metrics.k8s.io now (or its gap) for these `namespace/name` pods."""
    return {"pods": pod_keys, **(await ctx.tool("get_pod_metrics")(namespace))}


def _plan_resources(ctx, dep, change, nodes, pods, headroom, usage=None, not_ready=None):
    # A paused Deployment, or a workload under OnDelete, would take the new template and replace no pod: ineffective.
    blocked = rollout_blocked(dep, "a CPU/memory change")
    if blocked:
        return None, refusal(blocked)
    containers = {c["name"]: c for c in dep["template"]["containers"]}
    name, refused = pick_container(ctx.prompt, change, containers, dep["template"].get("default_container"))
    if refused:
        return None, refused
    asked_for, refused = requested_values(ctx, change, containers[name]["resources"])
    if refused:
        return None, refused
    requested = {field: asked.units for field, asked in asked_for.items()}

    wanted: dict = {}
    for (_side, resource), amount in requested.items():
        wanted[resource] = max(wanted.get(resource, 0), amount)
    cap = capacity.resource_cap(nodes, pods, dep["template"], headroom, container=name, wanted=wanted)
    # The requested value is written as asked; one above what the best eligible node can give is a critical risk.
    # `clamped` is part of the proposal shape and always empty.
    applied: dict = {}
    clamped: list = []
    fit_risks: list[dict] = []
    if cap is None:
        fit_risks.append({"level": "critical", "message": (
            "No Ready, schedulable node matches this pod's nodeSelector, affinity and tolerations: new pods stay "
            "Pending unless Cluster Autoscaler adds a matching node."
        )})
    for (side, resource), amount in requested.items():
        limit = cap[resource]["cap"] if cap is not None else None
        if limit is not None and amount > limit:
            fit_risks.append({"level": "critical", "message": (
                f"{side}.{resource} {quantities.format_units(resource, amount)} is more than the largest eligible node "
                f"({cap[resource]['node']}, {cap[resource]['instance_type']}) can give container {name}: at most "
                f"{quantities.format_units(resource, max(limit, 0))} (allocatable {cap[resource]['allocatable']} minus "
                f"DaemonSet requests {cap[resource]['daemonset_requests']}, times (1 - headroom {cap['headroom']:.0%}), "
                f"minus the pod's other containers' requests {cap[resource]['other_containers_requests']}). "
                + (
                    "New pods stay Pending unless Cluster Autoscaler adds a larger node."
                    if side == "requests" or not (requested.get(("requests", resource)) or (containers[name]["resources"].get("requests") or {}).get(resource))
                    else "Pods are scheduled by their requests, but no node can honour a limit this high: the node runs out first."
                )
            )})
        applied[(side, resource)] = int(amount) if resource == "cpu" else amount

    current = containers[name]["resources"]
    for resource in ("cpu", "memory"):
        problem = request_over_limit(resource, current, applied)
        if problem:
            return None, refusal(problem, clamped=clamped)
    risks = fit_risks + decrease_check(name, current, applied, usage)
    # Recreate stops every pod before the new ones start: the same `high` risk as a restart of it.
    risks.extend(rollout_effects(dep, not_ready)[0])

    patch_resources: dict = {}
    for (side, resource), amount in applied.items():
        patch_resources.setdefault(side, {})[resource] = quantities.format_units(resource, amount)
    requested_fmt, notes = stated_values(asked_for)
    applied_fmt = {f"{s}.{r}": quantities.format_units(r, a) for (s, r), a in applied.items()}
    before = {f"{s}.{r}": current.get(s, {}).get(r) for (s, r) in applied}
    if all(before.get(k) and quantities.to_units(k.split(".")[1], before[k]) == applied[tuple(k.split("."))] for k in before):
        return None, refusal("The container already has those values; nothing to change.")

    kind = dep.get("kind") or "Deployment"
    action = {
        "action": "set_resources",
        "namespace": dep["namespace"],
        "deployment": dep["name"] if kind == "Deployment" else None,
        "container": name,
        "resources": patch_resources,
    }
    if kind != "Deployment":
        action.update(workload_kind=kind, workload=dep["name"])
    # What each pod reserves before and after: a raised limit raises it too where the container states no request.
    reserved = capacity.effective_requests(current)
    new_requests = capacity.effective_requests({side: {**(current.get(side) or {}), **patch_resources.get(side, {})} for side in ("requests", "limits")})
    raised = any(quantities.to_units(r, v) > (quantities.to_units(r, reserved[r]) if r in reserved else 0) for r, v in new_requests.items())
    facts = {
        "before": before,
        "after": applied_fmt,
        "requested": requested_fmt,
        "clamped": clamped,
        "cap": {
            "cpu": quantities.format_cpu(max(cap["cpu"]["cap"], 0)),
            "memory": quantities.format_memory(max(cap["memory"]["cap"], 0)),
            "headroom": cap["headroom"],
            "candidate_nodes": cap["candidate_nodes"],
            "note": cap["zero_node_groups_note"],
        }
        if cap is not None
        else None,
        "scale_down": False,
        "high_replicas": False,
        "new_pods": _surge_pods(dep) if raised else 0,
        "rolls_pods": True,
        "roll_message": f"Changing CPU/memory triggers a rolling restart of {which_pods(dep)}.",
        "risks": risks,
        "notes": notes,
        "per_pod_override": {"container": name, "requests": new_requests},
        "changed_object": {"kind": kind, "name": dep["name"], "labels": dep.get("labels") or {}, "annotations": dep.get("annotations") or {}},
        "rendered_changes": [
            {
                "object": f"{kind} {dep['namespace']}/{dep['name']} container {name}",
                "field": f"resources.{k}",
                "from": before.get(k),
                "to": v,
            }
            for k, v in applied_fmt.items()
        ],
        "action_name": f"Set {', '.join(f'{k} {v}' for k, v in applied_fmt.items())} on {'' if kind == 'Deployment' else kind + ' '}{dep['namespace']}/{dep['name']} ({name})",
    }
    return (action, facts), None
