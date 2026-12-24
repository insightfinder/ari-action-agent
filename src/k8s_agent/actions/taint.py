"""`taint`: add, change or remove taints on a node (`kubectl taint nodes`).

`key=value:effect` (or `key:effect`) adds or changes, `key-` or `key:effect-` (or a stated key with a word such as
remove) removes, each as written in the request. The node's taints are written back whole (a taint list has no merge
key), so a change made to them since the proposal is drift and refuses the apply.

A NoExecute taint evicts every pod on the node that does not tolerate it, and, after its `tolerationSeconds`, every pod
whose toleration is limited in time (every pod carries a 300 second one for not-ready and unreachable nodes): the
proposal names them with the delay, `high`, and `critical` when one of them has no controller to recreate it or is
the agent's own; it is not reversible. The check after the write waits for those pods to leave and reports any still
there.
"""

import re

from ..stepkit import name_list
from ..tools import governance, operations, policy
from . import planned
from .planned import PlannedAction, Refuse, meta, stated

EFFECTS = ("NoSchedule", "PreferNoSchedule", "NoExecute")
_REMOVE_WORD = r"(?:\b(?:remove|delete|drop|untaint|clear|take\s+off|lift)\b|删除|去掉|移除|去除)"
_TAINT_WORDS = (
    re.compile(
        r"(?i)(?P<verb>\bkubectl\s+taint\b|(?:^|[.;,!?]\s*|\b(?:please|can\s+you|could\s+you|to|and|then)\s+)(?:un)?taint\b"
        r"|\b(?:add|set|put|apply|remove|delete|drop|change|update|clear|lift)\s+(?:the\s+|a\s+|an?\s+|its\s+)?(?:[\w./:=-]+\s+){0,2}taints?\b)"
    ),
    re.compile(r"(?P<verb>(?:加|添加|增加|设置|修改|删除|去掉|移除)(?:一个|个)?污点|打污点)"),
)


def _matching(pod: dict, taint: dict) -> list[dict]:
    """The pod's tolerations that match the taint."""
    out = []
    for t in (pod.get("spec") or {}).get("tolerations") or []:
        if not isinstance(t, dict) or (t.get("effect") and t.get("effect") != taint.get("effect")):
            continue
        if t.get("operator") == "Exists":
            if not t.get("key") or t.get("key") == taint.get("key"):
                out.append(t)
        elif t.get("key") == taint.get("key") and (t.get("value") or "") == (taint.get("value") or ""):
            out.append(t)
    return out


def _value_written(prompt: str, key: str) -> str | None:
    """The value the request writes for the taint: "key=value", or "key dedicated and value gpu" in words."""
    k = re.escape(key)
    m = (re.search(rf"(?<![\w./-]){k}=([^\s:,;]+)", prompt or "")
         or re.search(rf"(?i)(?<![\w./-]){k}\s*,?\s+(?:and\s+)?(?:with\s+)?(?:the\s+|a\s+)?value\s+(?:of\s+)?([\w.-]*\w)", prompt or ""))
    return m.group(1) if m else None


def tolerates(pod: dict, taint: dict) -> bool:
    """Whether one of the pod's tolerations matches the taint."""
    return bool(_matching(pod, taint))


def eviction_delay(pod: dict, taints: list[dict]) -> int | None:
    """When the NoExecute taints evict the pod, as the node's taint manager decides it: at once (0) when one of the
    taints has no matching toleration, after the shortest `tolerationSeconds` of the matching tolerations when they
    have one, never (None) otherwise."""
    seconds: list[int] = []
    for taint in taints:
        matching = _matching(pod, taint)
        if not matching:
            return 0
        for t in matching:
            value = t.get("tolerationSeconds")
            if isinstance(value, int) and not isinstance(value, bool):
                seconds.append(max(value, 0))
    return min(seconds) if seconds else None


def _effect_written(prompt: str, effect: str) -> bool:
    """Whether the request writes the effect, also as kubectl removes a taint ("dedicated=gpu:NoSchedule-")."""
    return re.search(rf"(?i)(?<![\w-]){effect}(?:-(?![\w-])|(?![\w-]))", prompt or "") is not None


def _removal_asked(prompt: str, key: str) -> bool:
    """Whether a removal word comes right before the key in one clause ("remove taint dedicated"), with no other
    verb or conjunction between them."""
    pattern = rf"(?i){_REMOVE_WORD}(?P<between>[^.;,\n]{{0,40}}?)(?<![\w./-]){re.escape(key)}(?![\w./-])"
    return any(not re.search(r"(?i)\b(?:and|then|add|set|put|apply)\b", m.group("between")) for m in re.finditer(pattern, prompt or ""))


def _label(taint: dict) -> str:
    value = f"={taint['value']}" if taint.get("value") else ""
    return f"{taint['key']}{value}:{taint['effect']}"


def _same(a: dict, b: dict) -> bool:
    return a.get("key") == b.get("key") and a.get("effect") == b.get("effect")


class Taint(PlannedAction):
    name = "taint"
    request_family = "taint"
    workload_kinds = ("Node",)
    prompt_line = "add, change or remove taints on a node (kubectl taint: key=value:effect adds, key- or key:effect- removes)."
    extract_fields = planned.OBJECT_FIELDS + (
        '"taints": [{"key": "<taint key as written>", "value": "<value as written, or null>", '
        '"effect": "NoSchedule" | "PreferNoSchedule" | "NoExecute" | null, "remove": <true when the taint is removed>}], '
    )
    not_asked = "The request does not ask to taint node {name}."

    def accepts(self, prompt: str) -> bool:
        return policy._asks(_TAINT_WORDS, prompt, reported=True)

    async def plan_request(self, ctx, target: dict, params: dict) -> dict:
        prompt = ctx.prompt
        node, where = await planned.named_object(ctx, target, params, default_kind="Node")
        if where["kind"] != "Node":
            raise Refuse(f"Taints are set on nodes, not on a {where['kind']}.")
        asked = params.get("taints")
        if not isinstance(asked, list) or not asked:
            raise Refuse(f"The request does not say which taint to add or remove on node {where['name']}.")
        current = [dict(t) for t in (node.get("spec") or {}).get("taints") or []]
        wanted = [dict(t) for t in current]
        done, added, absent = [], [], []
        for item in asked:
            if not isinstance(item, dict):
                raise Refuse("A taint change was not understood.")
            key, value, effect = item.get("key"), item.get("value"), item.get("effect")
            if not planned.qualified_key(key):
                raise Refuse(f"{key!r} is not a valid taint key.")
            if effect is not None and effect not in EFFECTS:
                raise Refuse(f"{effect!r} is not a taint effect (one of {', '.join(EFFECTS)}).")
            if effect is not None and not _effect_written(prompt, effect):
                raise Refuse(f"The request does not state the effect {effect} as written.")
            if item.get("remove"):
                # "key-", "key:Effect-" and "key=value:Effect-", as kubectl taint takes them.
                written = effect and re.search(rf"(?i)(?<![\w./-]){re.escape(key)}(?:=[^\s:]*)?:{effect}-(?![\w-])", prompt or "")
                if not (written or stated(prompt, f"{key}-") or _removal_asked(prompt, key)):
                    raise Refuse(f"The request does not ask for the taint {key} to be removed as written ('{key}-', or remove {key}).")
                gone = [t for t in wanted if t.get("key") == key and (effect is None or t.get("effect") == effect)]
                if gone:
                    wanted = [t for t in wanted if t not in gone]
                    done.append("remove " + ", ".join(_label(t) for t in gone))
                else:
                    absent.append(f"{key}:{effect}" if effect else key)
                continue
            if effect is None:
                raise Refuse(f"The request does not say the effect of the taint {key} ({', '.join(EFFECTS)}).")
            if value is not None:
                value = str(value)
                if not planned.label_value(value):
                    raise Refuse(f"{value!r} is not a valid taint value.")
                # Beside its own key (key=value[:effect], "key value"): a value the request gives another taint is not this one's.
                if not planned.written_beside(prompt, key, value, "taint"):
                    raise Refuse(f"The request does not state the taint {key}={value} as written.")
            elif not (stated(prompt, f"{key}:{effect}") or stated(prompt, key)):
                raise Refuse(f"The request does not state the taint key {key} as written.")
            elif _value_written(prompt, key):
                raise Refuse(f"The request gives the taint {key} the value {_value_written(prompt, key)}, which was not read with it. State it as {key}=value:{effect}.")
            taint = {"key": key, "effect": effect, **({"value": value} if value else {})}
            existing = next((t for t in wanted if _same(t, taint)), None)
            if existing is not None and (existing.get("value") or None) == (taint.get("value") or None):
                continue
            if existing is not None:
                wanted[wanted.index(existing)] = taint
            else:
                wanted.append(taint)
            added.append(taint)
            done.append(_label(taint))
        # An effect the request writes and no change carries: a removal would take off more than asked, an addition less.
        left_out = [e for e in EFFECTS if _effect_written(prompt, e) and e not in {item.get("effect") for item in asked}]
        if left_out:
            raise Refuse(f"The request writes the effect {', '.join(left_out)}, which none of the taint changes read from it has. State each taint as key=value:effect (key:effect- to remove it).")
        if wanted == current:
            if absent:
                raise Refuse(f"Node {where['name']} has no taint {', '.join(absent)} to remove: there is nothing to change.")
            raise Refuse(f"Node {where['name']} already has the taints the request asks for: there is nothing to change.")

        risks, evicted = [], []
        for taint in added:
            if taint["effect"] == "NoSchedule":
                risks.append({"level": "medium", "message": f"New pods that do not tolerate {_label(taint)} are no longer scheduled on node {where['name']}."})
            elif taint["effect"] == "PreferNoSchedule":
                risks.append({"level": "low", "message": f"The scheduler avoids node {where['name']} for pods that do not tolerate {_label(taint)}."})
        no_execute = [t for t in added if t["effect"] == "NoExecute"]
        if no_execute:
            pods = await planned.listing(ctx, "Pod", None, field_selector=f"spec.nodeName={where['name']}")
            identity = operations.self_identity()
            for pod in pods:
                if (pod.get("status") or {}).get("phase") in ("Succeeded", "Failed") or meta(pod).get("deletionTimestamp"):
                    continue
                delay = eviction_delay(pod, no_execute)
                if delay is None:
                    continue
                m = meta(pod)
                controller = planned.controller_of(pod)
                evicted.append({"namespace": m.get("namespace"), "name": m.get("name"), "controller": f"{controller['kind']}/{controller['name']}" if controller else None,
                                "own": governance.is_agent_pod(m.get("namespace"), m.get("name"), identity), "after_seconds": delay})
            if evicted:
                def listed(pods):
                    return ", ".join(f"{p['namespace']}/{p['name']}" for p in pods[:20]) + (f" and {len(pods) - 20} more" if len(pods) > 20 else "")

                now, later = [p for p in evicted if not p["after_seconds"]], sorted((p for p in evicted if p["after_seconds"]), key=lambda p: p["after_seconds"])
                bare = [p for p in evicted if not p["controller"]]
                own = [p for p in evicted if p["own"]]
                level = "critical" if bare or own else "high"
                message = f"The NoExecute taint evicts {len(evicted)} pod(s)"
                if now:
                    message += f"; {len(now)} do not tolerate it: {listed(now)}"
                if later:
                    message += f"; {len(later)} tolerate it only for a time and are evicted when their tolerationSeconds pass (the shortest {later[0]['after_seconds']}s): {listed(later)}"
                message += "."
                if bare:
                    message += f" {len(bare)} of them have no controller and are not recreated: {name_list(p['name'] for p in bare)}."
                if own:
                    message += " The agent's own pod is among them."
                risks.append({"level": level, "message": message})
            else:
                risks.append({"level": "medium", "message": f"Every pod on node {where['name']} tolerates the NoExecute taint for good; new pods that do not are kept off it."})
        removed = [t for t in current if not any(_same(t, w) for w in wanted)]
        notes = []
        if removed:
            notes.append(f"Removed taints let pods that do not tolerate them schedule on node {where['name']} again.")
        return {
            # An empty list is sent as null: the API server drops an empty taint list, and null says the same.
            "operations": [planned.operation(where, "patch", {"spec": {"taints": wanted or None}}, "merge")],
            "action_name": f"taint node {where['name']}: {', '.join(done)}",
            "before": {"taints": [_label(t) for t in current]},
            "after": {"taints": [_label(t) for t in wanted]},
            "risks": risks,
            "notes": notes,
            "risk_tier": "medium",
            "reversible": not evicted,
            "touches_agent_itself": any(p["own"] for p in evicted),
            "target": {"kind": "Node", "namespace": None, "name": where["name"]},
            "check": {"node": where["name"], "evicts": [{"namespace": p["namespace"], "name": p["name"], "after_seconds": p["after_seconds"]} for p in evicted]},
        }

    async def check(self, ctx, sealed: dict, verification: dict, deadline: float) -> dict | None:
        wanted = (sealed.get("check") or {}).get("evicts") or []
        if not wanted:
            return None
        node = sealed["check"]["node"]

        async def probe():
            pods = await planned.listing(ctx, "Pod", None, field_selector=f"spec.nodeName={node}")
            here = {(meta(p).get("namespace"), meta(p).get("name")) for p in pods if not meta(p).get("deletionTimestamp")}
            left = [p for p in wanted if (p["namespace"], p["name"]) in here]
            return not left, left

        gone, left = await planned.wait_for(deadline, probe)
        if gone:
            return {"status": "succeeded", "evicted": len(wanted)}
        return {"status": "in_progress", "evicted": len(wanted) - len(left), "still_on_node": left,
                "detail": f"{len(left)} pod(s) the NoExecute taint evicts were still on node {node} when the check ended (a toleration's tolerationSeconds, or a slow shutdown)."}
