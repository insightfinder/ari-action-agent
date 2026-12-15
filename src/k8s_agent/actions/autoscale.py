"""`autoscale`: create a HorizontalPodAutoscaler for a workload (`kubectl autoscale`).

The bounds come from the request, each backed by its own words: the maximum always, the minimum when it gives one
(the HPA's default, 1, otherwise), the CPU utilization target when it gives one (the HPA controller's default, 80%,
otherwise). The HPA takes the workload's name unless the request names it.

Refused when it could not work or is not asked: the workload has no scale subresource; another object controls it
(a Deployment's ReplicaSet, an operator's StatefulSet: its controller sets the replica count back; as for `scale`, a
Deployment is not judged by its owner); an HPA or a KEDA
ScaledObject already scales it (change its bounds with `set_autoscaler_bounds`, or delete it, instead); an HPA of
that name exists; a container of the pod template has no CPU request (CPU utilization is a share of the request, so
the HPA could never compute it); min above max. Not having a metrics API is a risk: the HPA is created and waits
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
        r"(?:hpa|horizontal\s*pod\s*autoscaler|autoscal(?:er|ing))\b)"
    ),
    re.compile(r"(?P<verb>(?:开启|启用|配置|添加|创建)(?:水平)?自动扩缩容|(?:创建|添加)\s*hpa)"),
)


def _targets(ref: dict, kind: str, name: str) -> bool:
    return (ref.get("kind") or "Deployment") == kind and ref.get("name") == name


class Autoscale(PlannedAction):
    name = "autoscale"
    verbs = ("create",)
    request_family = "autoscale"
    workload_kinds = ("Deployment", "StatefulSet")
    prompt_line = "create a HorizontalPodAutoscaler for a workload (kubectl autoscale: min, max, CPU target)."
    extract_fields = planned.OBJECT_FIELDS + (
        '"min": <int or null>, "min_quote": "<verbatim or null>", "max": <int or null>, "max_quote": "<verbatim or null>", '
        '"cpu_percent": <int or null>, "cpu_percent_quote": "<verbatim words stating the CPU target, or null>", '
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
        if params.get("min") is not None and (minimum is None or not policy.quote_in_prompt(params.get("min_quote"), prompt, minimum)):
            raise Refuse(f"The request does not state the minimum replica count for the autoscaler of {what} as written.")
        cpu = extracted_int(params.get("cpu_percent"))
        if params.get("cpu_percent") is not None and (cpu is None or not policy.quote_in_prompt(params.get("cpu_percent_quote"), prompt, cpu)):
            raise Refuse(f"The request does not state the CPU target for the autoscaler of {what} as written.")
        if maximum < 1 or (minimum is not None and minimum < 1):
            raise Refuse("An autoscaler's bounds are at least 1.")
        # Each value bound to its own field by the words it is quoted from ("cpu 80%" is never the maximum).
        given = {"max": maximum, "min": minimum, "cpu": cpu}
        for field, label in (("max", "maximum replica count"), ("min", "minimum replica count"), ("cpu", "CPU target")):
            if given[field] is None:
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
        missing = [c.get("name") for c in containers if not ((c.get("resources") or {}).get("requests") or {}).get("cpu")]
        if missing:
            raise Refuse(
                f"Container(s) {', '.join(missing)} of {what} have no CPU request: CPU utilization is a share of the request, so the "
                "autoscaler could never compute it. Set a CPU request first (set_resources)."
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
        if cpu is None:
            notes.append(f"No CPU target was stated: the autoscaler controller's default, {DEFAULT_CPU_PERCENT}% of the CPU request, applies.")
        api_version = where.get("apiVersion") or API_VERSIONS.get(kind)
        if not api_version:
            raise Refuse(f"The API version of {what} could not be read.")
        spec = {"scaleTargetRef": {"apiVersion": api_version, "kind": kind, "name": name}, "maxReplicas": maximum}
        if minimum is not None:
            spec["minReplicas"] = minimum
        if cpu is not None:
            spec["metrics"] = [{"type": "Resource", "resource": {"name": "cpu", "target": {"type": "Utilization", "averageUtilization": cpu}}}]
        body = {"apiVersion": _HPA_VERSION, "kind": "HorizontalPodAutoscaler", "metadata": {"name": hpa_name, "namespace": namespace}, "spec": spec}
        op = {"verb": "create", "apiVersion": _HPA_VERSION, "kind": "HorizontalPodAutoscaler", "namespace": namespace, "name": hpa_name, "body": body}
        return {
            "operations": [op],
            "action_name": f"autoscale {what}: min {low}, max {maximum}, CPU {cpu if cpu is not None else DEFAULT_CPU_PERCENT}%",
            "before": {"replicas": current, "autoscaler": None},
            "after": {"autoscaler": hpa_name, "min": low, "max": maximum, "cpu_percent": cpu if cpu is not None else DEFAULT_CPU_PERCENT},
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
