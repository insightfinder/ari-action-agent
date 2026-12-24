"""`set_selector`: replace a Service's selector (`kubectl set selector`).

Every pair comes from the request, the value beside its key ("app=web", "app: web", "label app with value web"), and the new selector is exactly those pairs (keys the old
selector had and the request does not name are removed, as kubectl does). A Deployment's, StatefulSet's, DaemonSet's
or Job's selector cannot be changed after it is created, so only a Service is offered.

The proposal says which pods the Service selects now and would select after: none (its traffic fails), none of the
same pods (its traffic moves entirely), or a selector on a Service that had none (the endpoints controller takes over
endpoints someone kept by hand). The check after the write reads the Service's EndpointSlices.
"""

import re

from ..stepkit import name_list
from ..tools import policy
from . import planned
from .planned import PlannedAction, Refuse, meta, selects

_SELECTOR_WORDS = (
    re.compile(
        r"(?i)(?P<verb>\bkubectl\s+set\s+selector\b|\b(?:set|change|update|replace|point)\s+(?:the\s+|its\s+)?(?:service(?:'s)?\s+)?(?:label\s+)?selector\b)"
    ),
    re.compile(r"(?P<verb>(?:设置|修改|更换)(?:服务的?)?选择器)"),
)



class SetSelector(PlannedAction):
    name = "set_selector"
    request_family = "set_selector"
    prompt_line = "replace the selector of a Service (kubectl set selector: key=value pairs)."
    extract_fields = planned.OBJECT_FIELDS + '"selector": [{"key": "<label key as written>", "value": "<value as written>"}], '
    not_asked = "The request does not ask to set the selector of {kind} {name}."

    def accepts(self, prompt: str) -> bool:
        return policy._asks(_SELECTOR_WORDS, prompt, reported=True)

    async def plan_request(self, ctx, target: dict, params: dict) -> dict:
        prompt = ctx.prompt
        service, where = await planned.named_object(ctx, target, params, default_kind="Service")
        if where["kind"] != "Service":
            raise Refuse(f"A {where['kind']}'s selector cannot be changed after it is created; only a Service's can.")
        spec = service.get("spec") or {}
        if spec.get("type") == "ExternalName":
            raise Refuse(f"Service {where['name']} is an ExternalName Service, which selects no pods.")
        pairs = params.get("selector")
        if isinstance(pairs, dict):
            pairs = [{"key": k, "value": v} for k, v in pairs.items()]
        if not isinstance(pairs, list) or not pairs:
            raise Refuse(f"The request does not give the new selector of Service {where['name']} (key=value pairs).")
        new = {}
        for pair in pairs:
            key, value = (pair or {}).get("key"), (pair or {}).get("value")
            if not planned.qualified_key(key) or not isinstance(value, str) or not planned.label_value(value):
                raise Refuse(f"{key}={value} is not a valid selector pair.")
            if not planned.written_beside(prompt, key, value, "label"):
                raise Refuse(f"The request does not state the selector pair {key}={value} as written.")
            new[key] = value
        old = dict(spec.get("selector") or {})
        if old == new:
            raise Refuse(f"Service {where['name']} already has this selector: there is nothing to change.")
        pods = [p for p in await planned.listing(ctx, "Pod", where["namespace"]) if not meta(p).get("deletionTimestamp")]
        before = sorted(meta(p).get("name") for p in pods if selects(old, meta(p).get("labels") or {}))
        after = sorted(meta(p).get("name") for p in pods if selects(new, meta(p).get("labels") or {}))
        risks = []
        if not after:
            risks.append({"level": "high", "message": f"No pod in namespace {where['namespace']} matches the new selector: Service {where['name']} has no endpoints and its traffic fails."})
        elif before and not set(before) & set(after):
            risks.append({"level": "high", "message": f"The new selector matches none of the pods the Service sends traffic to now: all of its traffic moves to {name_list(after)}."})
        else:
            risks.append({"level": "medium", "message": f"The Service's traffic goes to the pods the new selector matches: {name_list(after)}."})
        if not old:
            risks.append({"level": "high", "message": f"Service {where['name']} has no selector now (its endpoints are kept by hand or by another controller); with one, the endpoints controller manages them."})
        body = {"spec": {"selector": {**{k: None for k in old if k not in new}, **new}}}
        selector_text = ",".join(f"{k}={v}" for k, v in new.items())
        return {
            "operations": [planned.operation(where, "patch", body, "merge")],
            "action_name": f"set selector of Service {where['namespace']}/{where['name']} to {selector_text}",
            "before": {"selector": old, "pods": before},
            "after": {"selector": new, "pods": after},
            "risks": risks,
            "risk_tier": "medium",
            "target": {"kind": "Service", "namespace": where["namespace"], "name": where["name"]},
            "check": {"service": where["name"], "namespace": where["namespace"], "pods": len(after)},
        }

    async def check(self, ctx, sealed: dict, verification: dict, deadline: float) -> dict | None:
        wanted = sealed.get("check") or {}
        return await planned.check_endpoints(ctx, wanted["namespace"], wanted["service"], wanted.get("pods") or 0, deadline)
