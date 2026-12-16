"""`autoscale`: create a HorizontalPodAutoscaler for a workload (`kubectl autoscale`).

The bounds come from the request, each backed by its own words: the maximum always, the minimum when it gives one
(the HPA's default, 1, otherwise), the CPU and memory utilization targets it gives (with neither, the HPA
controller's default, 80% CPU). Another metric, or an absolute amount, goes the generic way. The HPA takes the workload's name unless the request names it.

Refused when it could not work or is not asked: the workload has no scale subresource; another object controls it
(a Deployment's ReplicaSet, an operator's StatefulSet: its controller sets the replica count back; as for `scale`, a
Deployment is not judged by its owner); an HPA or a KEDA
ScaledObject already scales it (change its bounds with `set_autoscaler_bounds`, or delete it, instead); an HPA of
that name exists; a container's pods have no request for the resource a target is about (utilization is a share of the
request, so the HPA could never compute it; a limit, or a LimitRange of the namespace, gives pods a request too); min
above max. Not having a metrics API is a risk: the HPA is created and waits
for one. The check after the write reads the HPA's conditions.
"""

import re

from ..tools import policy
from ..tools.client import clean_value
from . import planned
from .base import API_VERSIONS, extracted_int
from .planned import PlannedAction, Refuse, meta, nested, pod_spec_path

DEFAULT_CPU_PERCENT = 80
_HPA_VERSION = "autoscaling/v2"
_AUTOSCALE_WORDS = (
    re.compile(
        r"(?i)(?P<verb>\bkubectl\s+autoscale\b|\bautoscale\b|\b(?:add|create|put|attach|set\s+up|enable|turn\s+on|configure)\s+(?:an?\s+|the\s+)?"
        r"(?:hpa|horizontal\s*pod\s*autoscaler|autoscal(?:er|ing))\b"
        # "give deployment web an autoscaler with min 2 and max 6", "scale deployment web automatically between 2 and 6"
        rf"|\bgive\b(?!\s+(?:me|us)\b)(?={policy._IN}{{0,160}}\s(?:an?|the)\s+(?:[\w-]+\s+)?(?:hpa|horizontal\s*pod\s*autoscaler|autoscal(?:er|ing))\b)"
        rf"|\bscale\b(?={policy._IN}{{0,160}}\bautomatically\b))"
    ),
    re.compile(r"(?P<verb>(?:开启|启用|配置|添加|创建)(?:水平)?自动扩缩容|(?:创建|添加)\s*hpa)"),
)


# "from 2 to 6", "between 2 and 6", "2 to 6 replicas": the bounds of a new autoscaler. There is no current value the first
# number could be, as there is in a request to change a count.
_RANGE = re.compile(
    r"(?i)(?:\b(?:from|between)\s+(\d+)\s*(?:to|and|-|–)\s*(\d+)(?![\w.]|\s*(?:%|percent))"
    r"|(?<![\w.-])(\d+)\s*(?:to|-|–)\s*(\d+)\s+(?:replicas?|pods?|instances?)\b)"
)
_MINIMUM = re.compile(r"(?i)(?:(?<![\w])min(?:imum)?(?:[\s-]*replicas?)?|\bat\s+least)\s*(?:[=:]|\bof\b|\bis\b|\bto\b)?\s*(\d+)(?![\w.%])")
_PERCENT = re.compile(r"(?i)(?<![\w.])(\d{1,3})\s*(?:%|percent\b)")
_RESOURCE = re.compile(r"(?i)(?<![\w-])(?:(cpu)|(memory|mem))(?![\w-])")


def _range(prompt: str) -> tuple[int, int] | None:
    m = _RANGE.search(prompt or "")
    return (int(m.group(1) or m.group(3)), int(m.group(2) or m.group(4))) if m else None


def _percents(prompt: str) -> tuple[dict, set[int]]:
    """`(targets, every percentage written)`: `targets` is the percentage the request writes for "cpu" and "memory", from the
    parts of it that name one of them and one percentage ("70% cpu and memory at 80%")."""
    targets: dict[str, int] = {}
    for part in re.split(r"(?i)[,;\n]|\.(?:\s|$)|\b(?:and|plus|or)\b", prompt or ""):
        named = {"cpu" if m.group(1) else "memory" for m in _RESOURCE.finditer(part)}
        numbers = {int(m.group(1)) for m in _PERCENT.finditer(part)}
        if len(named) == 1 and len(numbers) == 1:
            targets[named.pop()] = numbers.pop()
    return targets, {int(m.group(1)) for m in _PERCENT.finditer(prompt or "")}


async def _unrequested(ctx, namespace: str, containers: list[dict], resource: str) -> list[str]:
    """The containers whose pods have no request for `resource`. The API server gives a pod's container the limit as its
    request when it states only that, and a LimitRange of the namespace gives one to a container that states neither."""
    missing = [c.get("name") for c in containers if not any(((c.get("resources") or {}).get(part) or {}).get(resource) for part in ("requests", "limits"))]
    if missing:
        for found in await planned.listing(ctx, "LimitRange", namespace, quiet=True):
            for item in (found.get("spec") or {}).get("limits") or []:
                if item.get("type") == "Container" and any((item.get(part) or {}).get(resource) for part in ("defaultRequest", "default")):
                    return []
    return missing


def _targets(ref: dict, kind: str, name: str) -> bool:
    return (ref.get("kind") or "Deployment") == kind and ref.get("name") == name


class Autoscale(PlannedAction):
    name = "autoscale"
    verbs = ("create",)
    request_family = "autoscale"
    workload_kinds = ("Deployment", "StatefulSet")
    prompt_line = "create a HorizontalPodAutoscaler for a workload (kubectl autoscale: min, max, CPU and memory utilization targets)."
    # Any other metric, an absolute amount and the scaling behaviour: no field here, the generic path writes them.
    beyond = re.compile(
        r"(?i)\b(?:requests?\s+per\s+second|rps|qps|queue\s+(?:length|depth|size)|latency|(?:custom|external|pods?|object)\s+metrics?|prometheus)\b"
        r"|\bstabili[sz]ation\b|\bcool\s*-?\s*down\b|\bscal(?:e|ing)[\s-]?(?:down|up)\s+(?:polic|behaviou?r|window|delay|rate)|\bbehaviou?r\b"
        r"|\b(?:memory|mem)\b[^.,;\n]{0,30}?\b\d+(?:\.\d+)?\s*[kmgt]i?b?\b|\bcpu\b[^.,;\n]{0,30}?\b\d+m\b|\b\d+(?:\.\d+)?\s*(?:[kmgt]i?b?\s+(?:of\s+)?(?:memory|mem)|m\s+(?:of\s+)?cpu)\b"
    )
    extract_fields = planned.OBJECT_FIELDS + (
        '"min": <int or null>, "min_quote": "<verbatim or null>", "max": <int or null>, "max_quote": "<verbatim or null>", '
        '"cpu_percent": <int or null>, "cpu_percent_quote": "<verbatim words stating the CPU target, or null>", "memory_percent": <int or null: the memory utilization target>, '
        '"hpa_name": "<the autoscaler\'s name only when the request names one, or null>", '
    )
    not_asked = "The request does not ask to autoscale {kind} {name}."

    def accepts(self, prompt: str) -> bool:
        return policy._asks(_AUTOSCALE_WORDS, prompt, reported=True)

    async def plan_request(self, ctx, target: dict, params: dict) -> dict:
        prompt = ctx.prompt
        obj, where = await planned.named_object(ctx, target, params)
        kind, namespace, name = where["kind"], where["namespace"], where["name"]
        what = planned.ref(kind, namespace, name)
        try:
            scale = await planned.read(ctx, kind, namespace, name, where.get("apiVersion"), "scale")
        except Refuse:
            raise Refuse(f"A {kind} has no scale subresource, so an autoscaler cannot scale it.") from None
        # As `scale` judges it: a Deployment is scaled whatever owns it; any other kind's controller sets its count back.
        owner = planned.controller_of(obj) if kind != "Deployment" else None
        if owner:
            # The autoscaler and the controller would undo each other's replica count.
            raise Refuse(f"{owner.get('kind')} {owner.get('name')} controls {what} and sets its replica count: autoscale the {owner.get('kind')} instead.")
        maximum = extracted_int(params.get("max"))
        if maximum is None or not policy.quote_in_prompt(params.get("max_quote"), prompt, maximum):
            raise Refuse(f"The request does not state the maximum replica count for the autoscaler of {what}.")
        minimum = extracted_int(params.get("min"))
        ranged = minimum is not None and _range(prompt) == (minimum, maximum)
        if minimum is None and (_range(prompt) or _MINIMUM.search(prompt)):
            raise Refuse(f"The request writes a minimum for the autoscaler of {what} that was not read from it. State it as \"min N, max M\".")
        if params.get("min") is not None and not ranged and (minimum is None or not policy.quote_in_prompt(params.get("min_quote"), prompt, minimum)):
            raise Refuse(f"The request does not state the minimum replica count for the autoscaler of {what} as written.")
        cpu = extracted_int(params.get("cpu_percent"))
        if params.get("cpu_percent") is not None and (cpu is None or not policy.quote_in_prompt(params.get("cpu_percent_quote"), prompt, cpu)):
            raise Refuse(f"The request does not state the CPU target for the autoscaler of {what} as written.")
        if maximum < 1 or (minimum is not None and minimum < 1):
            raise Refuse("An autoscaler's bounds are at least 1.")
        # Each value bound to its own field by the words it is quoted from ("cpu 80%" is never the maximum).
        given = {"max": maximum, "min": minimum, "cpu": cpu}
        for field, label in (("max", "maximum replica count"), ("min", "minimum replica count"), ("cpu", "CPU target")):
            if given[field] is None or (ranged and field != "cpu"):
                continue
            quote = params.get("cpu_percent_quote" if field == "cpu" else f"{field}_quote")
            others = [w for f, words in policy.BOUND_WORDS.items() if f != field for w in words]
            same = any(given.get(f) == given[field] for f in policy.BOUND_WORDS if f != field)
            if not policy.quote_binds(quote, policy.BOUND_WORDS[field], others, same):
                raise Refuse(f"The request does not state the {label} for the autoscaler of {what}: {quote!r} is about another field.")
        if minimum is not None and minimum > maximum:
            raise Refuse(f"The minimum ({minimum}) is above the maximum ({maximum}).")
        if cpu is not None and cpu < 1:
            raise Refuse("A CPU utilization target is at least 1%.")
        memory = extracted_int(params.get("memory_percent"))
        stated_targets, percents = _percents(prompt)
        if params.get("memory_percent") is not None and (memory is None or memory < 1 or stated_targets.get("memory") != memory):
            raise Refuse(f"The request does not state the memory target for the autoscaler of {what} as written (\"memory at 80%\").")
        if cpu is not None and "memory" in stated_targets and stated_targets.get("cpu") != cpu:
            raise Refuse(f"The request does not state {cpu}% as the CPU target for the autoscaler of {what}: it writes {stated_targets['memory']}% for memory.")
        unread = sorted(percents - {cpu, memory})
        if unread:
            raise Refuse(f"The request writes {', '.join(f'{n}%' for n in unread)}, which was read as no target of the autoscaler. State each target with its resource (\"cpu at 70%\", \"memory at 80%\").")
        hpa_name = params.get("hpa_name") or name
        if params.get("hpa_name") and (not planned.dns_subdomain(hpa_name) or not planned.stated(prompt, hpa_name)):
            raise Refuse(f"The request does not name the autoscaler {hpa_name!r} as written.")

        for hpa in await planned.listing(ctx, "HorizontalPodAutoscaler", namespace):
            if _targets((hpa.get("spec") or {}).get("scaleTargetRef") or {}, kind, name):
                raise Refuse(f"HorizontalPodAutoscaler {meta(hpa).get('name')} already scales {what}: change its bounds (set_autoscaler_bounds) or delete it instead.")
            if meta(hpa).get("name") == hpa_name:
                raise Refuse(f"A HorizontalPodAutoscaler named {hpa_name} already exists in namespace {namespace}.")
        for so in await planned.listing(ctx, "ScaledObject", namespace, quiet=True):
            if _targets((so.get("spec") or {}).get("scaleTargetRef") or {}, kind, name):
                raise Refuse(f"KEDA ScaledObject {meta(so).get('name')} already scales {what}: change its bounds (set_autoscaler_bounds) or delete it instead.")
        containers = [c for c in nested(obj, pod_spec_path(kind)).get("containers") or [] if isinstance(c, dict)]
        # With no target at all the controller's default is one for CPU.
        for resource, shown_as, used in (("cpu", "CPU", cpu is not None or memory is None), ("memory", "memory", memory is not None)):
            missing = await _unrequested(ctx, namespace, containers, resource) if used else []
            if missing:
                raise Refuse(
                    f"Container(s) {', '.join(missing)} of {what} have no {shown_as} request: {shown_as} utilization is a share of the request, so the "
                    f"autoscaler could never compute it. Set a {shown_as} request first (set_resources)."
                )

        risks, notes = [], []
        top = await ctx.tool("kube_read")({"verb": "top", "kind": "pods", "namespace": namespace, "limit": 1})
        if top.get("metrics_api") is False or "error" in top:
            risks.append({"level": "high", "message": f"The cluster's metrics API does not answer ({clean_value(top.get('error'))}): the autoscaler is created but cannot scale until it does."})
        current = (scale.get("spec") or {}).get("replicas")
        low = minimum if minimum is not None else 1
        if current is not None and current < low:
            risks.append({"level": "medium", "message": f"{what} has {current} replica(s), below the minimum: the autoscaler scales it up to {low} at once."})
        if current is not None and current > maximum:
            risks.append({"level": "high", "message": f"{what} has {current} replicas, above the maximum: the autoscaler scales it down to {maximum}."})
        risks.append({"level": "medium", "message": f"From now on the autoscaler sets the replica count of {what}; a manual scale is overwritten."})
        if minimum is None:
            notes.append("No minimum was stated: the autoscaler's default, 1, applies.")
        if cpu is None and memory is None:
            notes.append(f"No CPU target was stated: the autoscaler controller's default, {DEFAULT_CPU_PERCENT}% of the CPU request, applies.")
        api_version = where.get("apiVersion") or API_VERSIONS.get(kind)
        if not api_version:
            raise Refuse(f"The API version of {what} could not be read.")
        spec = {"scaleTargetRef": {"apiVersion": api_version, "kind": kind, "name": name}, "maxReplicas": maximum}
        if minimum is not None:
            spec["minReplicas"] = minimum
        metrics = [{"type": "Resource", "resource": {"name": resource, "target": {"type": "Utilization", "averageUtilization": value}}}
                   for resource, value in (("cpu", cpu), ("memory", memory)) if value is not None]
        if metrics:
            spec["metrics"] = metrics
        cpu_shown = cpu if cpu is not None or memory is not None else DEFAULT_CPU_PERCENT
        target_text = ", ".join(f"{label} {value}%" for label, value in (("CPU", cpu_shown), ("memory", memory)) if value is not None)
        body = {"apiVersion": _HPA_VERSION, "kind": "HorizontalPodAutoscaler", "metadata": {"name": hpa_name, "namespace": namespace}, "spec": spec}
        op = {"verb": "create", "apiVersion": _HPA_VERSION, "kind": "HorizontalPodAutoscaler", "namespace": namespace, "name": hpa_name, "body": body}
        return {
            "operations": [op],
            "action_name": f"autoscale {what}: min {low}, max {maximum}, {target_text}",
            "before": {"replicas": current, "autoscaler": None},
            "after": {"autoscaler": hpa_name, "min": low, "max": maximum, "cpu_percent": cpu_shown, **({"memory_percent": memory} if memory is not None else {})},
            "risks": risks,
            "notes": notes,
            "risk_tier": "medium",
            "target": {"kind": kind, "namespace": namespace, "name": name},
            "check": {"namespace": namespace, "hpa": hpa_name},
        }

    async def check(self, ctx, sealed: dict, verification: dict, deadline: float) -> dict | None:
        wanted = sealed.get("check") or {}

        async def probe():
            hpa = await planned.read(ctx, "HorizontalPodAutoscaler", wanted["namespace"], wanted["hpa"], _HPA_VERSION) or {}
            conditions = {c.get("type"): c for c in (hpa.get("status") or {}).get("conditions") or []}
            settled = "AbleToScale" in conditions and "ScalingActive" in conditions
            return settled, conditions

        settled, conditions = await planned.wait_for(deadline, probe)
        shown = {t: {"status": c.get("status"), "reason": c.get("reason"), "message": clean_value(c.get("message"))} for t, c in conditions.items()}
        if not settled:
            return {"status": "applied_unverified", "conditions": shown, "detail": f"HorizontalPodAutoscaler {wanted['hpa']} reported no AbleToScale and ScalingActive conditions when the check ended."}
        if conditions["AbleToScale"].get("status") == "True" and conditions["ScalingActive"].get("status") == "True":
            return {"status": "succeeded", "conditions": shown}
        return {"status": "applied_unverified", "conditions": shown,
                "detail": f"HorizontalPodAutoscaler {wanted['hpa']} exists but cannot scale yet: {shown.get('ScalingActive', {}).get('reason') or shown.get('AbleToScale', {}).get('reason')}."}
