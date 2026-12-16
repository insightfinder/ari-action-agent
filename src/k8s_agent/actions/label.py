"""`label` and `annotate`: add, overwrite or remove labels or annotations on any object the API server serves
(`kubectl label`, `kubectl annotate`).

Every key and value comes from the request as written: `key=value` sets, `key-` (or a stated key with a word
such as remove) removes. A key that already holds the value, or a removal of a key that is not there, is nothing to
do; a request with nothing to do is refused. Overwriting a value is a risk, not a refusal. The write is a merge patch
of `metadata.labels` or `metadata.annotations` alone, so nothing read from the object is written back.

Labels are read by selectors, so a label change on a pod, a node or a namespace says which selectors start or stop
matching it and what follows: a Service that stops sending a pod traffic, a ReplicaSet that orphans its pod and
starts another, a DaemonSet that leaves or comes to a node, a NetworkPolicy that stops or starts applying.
"""

import re

from ..tools import policy
from . import planned
from .planned import PlannedAction, Refuse, meta, ref, selects, stated

_REMOVE_WORDS = re.compile(r"(?i)\b(?:remove|delete|drop|unset|clear|take\s+off|without)\b|删除|去掉|移除|去除")
_LABEL_WORDS = (
    re.compile(r"(?i)(?:^|[.;,!?]\s*|\b(?:please|can\s+you|could\s+you|to|and|then)\s+)(?P<verb>(?:re|un)?label)\b"),
    re.compile(
        r"(?i)(?P<verb>\bkubectl\s+label\b"
        rf"|\b(?:add|set|put|apply|attach|remove|delete|drop|clear|change|update|overwrite|give)\s+{planned.NAMED}labels?\b(?!\s+selectors?\b)"
        # "give deployment web in namespace shop the label team=a", "make sure it has the label team=a"
        rf"|\bgive\b(?!\s+(?:me|us)\b)(?={policy._IN}{{0,160}}\s(?:the|an?|these)\s+(?:[\w./:=-]+\s+){{0,2}}?labels?\b)"
        rf"|\b(?:make\s+sure|ensure)\b(?={policy._IN}{{0,160}}\bha(?:s|ve)\s+(?:the|an?|these)\s+(?:[\w./:=-]+\s+){{0,2}}?labels?\b)"
        # "tag deployment web with the label team=a"
        r"|\btag\b(?=[^\n]{0,80}\bwith\s+(?:the\s+|a\s+)?labels?\b))"
    ),
    re.compile(r"(?P<verb>(?:打|加|添加|增加|设置|修改|删除|去掉|移除)(?:一个|个)?标签)"),
)
_ANNOTATE_WORDS = (
    re.compile(r"(?i)(?:^|[.;,!?]\s*|\b(?:please|can\s+you|could\s+you|to|and|then)\s+)(?P<verb>annotate)\b"),
    re.compile(
        r"(?i)(?P<verb>\bkubectl\s+annotate\b"
        rf"|\b(?:add|set|put|apply|attach|remove|delete|drop|clear|change|update|overwrite|give)\s+{planned.NAMED}annotations?\b"
        rf"|\bgive\b(?!\s+(?:me|us)\b)(?={policy._IN}{{0,160}}\s(?:the|an?|these)\s+(?:[\w./:=-]+\s+){{0,2}}?annotations?\b)"
        rf"|\b(?:make\s+sure|ensure)\b(?={policy._IN}{{0,160}}\bha(?:s|ve)\s+(?:the|an?|these)\s+(?:[\w./:=-]+\s+){{0,2}}?annotations?\b))"
    ),
    re.compile(r"(?P<verb>(?:加|添加|增加|设置|修改|删除|去掉|移除)(?:一个|个)?注解)"),
)
# Objects whose pods carry labels that selectors read, in the pod's namespace.
_POD_SELECTORS = ("Service", "ReplicaSet", "StatefulSet", "DaemonSet", "Job", "PodDisruptionBudget", "NetworkPolicy")
_WORKLOADS = ("Deployment", "StatefulSet", "DaemonSet", "ReplicaSet", "Job", "CronJob")
_POD_SECURITY = "pod-security.kubernetes.io/"
# Annotation keys a controller reads or keeps.
_CONTROLLED_ANNOTATIONS = {
    "kustomize.toolkit.fluxcd.io/reconcile": "Flux reads it: \"disabled\" stops Flux reconciling this object",
    "helm.toolkit.fluxcd.io/driftDetection": "Flux reads it to decide whether it corrects drift on this object",
    "deployment.kubernetes.io/revision": "the Deployment controller numbers its ReplicaSets with it and sets the next number when it makes this one current again",
    "kubectl.kubernetes.io/last-applied-configuration": "kubectl apply reads it to compute its next patch",
}


class _MetadataAction(PlannedAction):
    field = ""
    noun = ""
    # Only metadata is written: a spec change since the proposal does not touch it.
    generation_free = True
    workload_kinds = ("Deployment", "StatefulSet", "DaemonSet", "CronJob", "Node")

    def _check_value(self, key: str, value: str) -> None:
        return None

    async def _effects(self, ctx, obj: dict, where: dict, before: dict, after: dict) -> tuple[list[dict], list[str]]:
        return [], []

    async def plan_request(self, ctx, target: dict, params: dict) -> dict:
        prompt = ctx.prompt
        obj, where = await planned.named_object(ctx, target, params)
        pairs = params.get(self.field)
        if isinstance(pairs, dict):
            pairs = [{"key": k, "value": v} for k, v in pairs.items()]
        if not isinstance(pairs, list) or not pairs:
            raise Refuse(f"The request does not say which {self.noun} to set or remove on {ref(where['kind'], where['namespace'], where['name'])}.")
        current = dict(meta(obj).get(self.field) or {})
        patch, done, risks = {}, [], []
        for pair in pairs:
            if not isinstance(pair, dict):
                raise Refuse(f"A {self.noun} change was not understood.")
            key, value = pair.get("key"), pair.get("value")
            if not planned.qualified_key(key):
                raise Refuse(f"{key!r} is not a valid {self.noun} key (an optional DNS prefix and '/', then up to 63 letters, digits, '-', '_' or '.').")
            if value is None or pair.get("remove"):
                if not (stated(prompt, f"{key}-") or (stated(prompt, key) and _REMOVE_WORDS.search(prompt or ""))):
                    raise Refuse(f"The request does not ask for the {self.noun} {key} to be removed as written ('{key}-', or remove {key}).")
                if key in current:
                    patch[key] = None
                    done.append(f"remove {key}")
                continue
            if not isinstance(value, (str, int, float)) or isinstance(value, bool):
                raise Refuse(f"The value of {self.noun} {key} was not understood.")
            value = str(value)
            self._check_value(key, value)
            # Beside its own key (key=value, "key value"): a value the request gives another key is not this one's.
            if not planned.written_beside(prompt, key, value, self.noun):
                raise Refuse(f"The request does not state the {self.noun} {key}={planned.shown(value, key)} as written.")
            if current.get(key) == value:
                continue
            if key in current:
                risks.append({"level": "medium", "message": f"It overwrites the {self.noun} {key} (now {planned.shown(current[key], key)})."})
            patch[key] = value
            done.append(f"{key}={planned.shown(value, key)}")
        what = ref(where["kind"], where["namespace"], where["name"])
        if not patch:
            raise Refuse(f"{what} already has the {self.noun}s the request asks for: there is nothing to change.")
        after = {k: v for k, v in {**current, **patch}.items() if v is not None}
        effects, notes = await self._effects(ctx, obj, where, current, after)
        changed = sorted(patch)
        return {
            "operations": [planned.operation(where, "patch", {"metadata": {self.field: patch}}, "merge")],
            "action_name": f"{self.name} {what}: {', '.join(done)}",
            "before": {self.field: {k: planned.shown(current[k], k) for k in changed if k in current}},
            "after": {self.field: {k: planned.shown(after[k], k) for k in changed if k in after}},
            "risks": risks + effects,
            "notes": notes,
            "risk_tier": "low",
            "target": {"kind": where["kind"], "namespace": where["namespace"], "name": where["name"]},
            "objects": [obj],
        }


class Label(_MetadataAction):
    name = "label"
    touched_words = "labels"
    field = "labels"
    noun = "label"
    request_family = "label"
    prompt_line = "add, change or remove labels on an object (kubectl label: key=value sets, key- removes)."
    extract_fields = planned.OBJECT_FIELDS + '"labels": [{"key": "<label key as written>", "value": "<value as written; null to remove the label>"}], '
    not_asked = "The request does not ask to label {kind} {name}."

    def accepts(self, prompt: str) -> bool:
        return policy._asks(_LABEL_WORDS, prompt, reported=True)

    def _check_value(self, key: str, value: str) -> None:
        if not planned.label_value(value):
            raise Refuse(f"{value!r} is not a valid label value (up to 63 letters, digits, '-', '_' or '.', starting and ending with a letter or digit).")

    async def _effects(self, ctx, obj, where, before, after):
        kind = where["kind"]
        if kind == "Pod":
            return await _pod_selectors(ctx, obj, where, before, after), []
        if kind == "Node":
            return await _node_selectors(ctx, where, before, after)
        if kind == "Namespace":
            return await _namespace_selectors(ctx, where, before, after), []
        if kind in _WORKLOADS:
            return [], [f"Only the {kind}'s own labels change: its pods' labels (the pod template) do not, and no selector reads these."]
        return [], []


class Annotate(_MetadataAction):
    name = "annotate"
    touched_words = "annotations"
    field = "annotations"
    noun = "annotation"
    request_family = "annotate"
    prompt_line = "add, change or remove annotations on an object (kubectl annotate: key=value sets, key- removes)."
    extract_fields = planned.OBJECT_FIELDS + '"annotations": [{"key": "<annotation key as written>", "value": "<value exactly as written; null to remove it>"}], '
    not_asked = "The request does not ask to annotate {kind} {name}."

    def accepts(self, prompt: str) -> bool:
        return policy._asks(_ANNOTATE_WORDS, prompt, reported=True)

    async def _effects(self, ctx, obj, where, before, after):
        risks = []
        for key in sorted(set(before) | set(after)):
            if before.get(key) == after.get(key):
                continue
            if key in _CONTROLLED_ANNOTATIONS:
                risks.append({"level": "high", "message": f"Annotation {key}: {_CONTROLLED_ANNOTATIONS[key]}."})
            elif "kubernetes.io/" in key or "k8s.io/" in key or "fluxcd.io/" in key:
                risks.append({"level": "medium", "message": f"Annotation {key} belongs to a Kubernetes or Flux component, which may read or overwrite it."})
        return risks, []


def _selector_of(kind: str, obj: dict) -> dict | None:
    spec = obj.get("spec") or {}
    if kind == "Service":
        return spec.get("selector")
    if kind == "NetworkPolicy":
        return spec.get("podSelector")
    return spec.get("selector")


async def _pod_selectors(ctx, pod: dict, where: dict, before: dict, after: dict) -> list[dict]:
    own = planned.controller_of(pod) or {}
    risks = []
    for kind in _POD_SELECTORS:
        for obj in await planned.listing(ctx, kind, where["namespace"], quiet=True):
            selector = _selector_of(kind, obj)
            was, now = selects(selector, before), selects(selector, after)
            if was == now:
                continue
            name = meta(obj).get("name")
            ours = own.get("uid") == meta(obj).get("uid") or (own.get("kind") == kind and own.get("name") == name)
            if kind == "Service":
                risks.append({"level": "high" if was else "medium", "message": f"Service {name} {'stops selecting this pod: it no longer receives the Service' + chr(39) + 's traffic' if was else 'starts selecting this pod and sends it traffic'}."})
            elif kind == "NetworkPolicy":
                risks.append({"level": "high", "message": f"NetworkPolicy {name} {'stops' if was else 'starts'} applying to this pod."})
            elif kind == "PodDisruptionBudget":
                risks.append({"level": "medium", "message": f"PodDisruptionBudget {name} {'stops' if was else 'starts'} counting this pod."})
            elif was and ours:
                risks.append({"level": "high", "message": f"{kind} {name} stops selecting its own pod: the pod is orphaned and keeps running, and {kind} {name} creates a replacement."})
            elif now and not own:
                risks.append({"level": "high", "message": f"{kind} {name} starts selecting this pod and may adopt it (and then remove a pod to keep its count)."})
    return risks


def _expression_matches(expression: dict, values: dict) -> bool:
    """One requirement of a node selector term against a node's labels (or its fields)."""
    key, operator, wanted = expression.get("key"), expression.get("operator"), expression.get("values") or []
    have = values.get(key)
    if operator == "In":
        return have in wanted
    if operator == "NotIn":
        return key not in values or have not in wanted
    if operator == "Exists":
        return key in values
    if operator == "DoesNotExist":
        return key not in values
    try:
        return (int(have) > int(wanted[0])) if operator == "Gt" else (int(have) < int(wanted[0])) if operator == "Lt" else False
    except (TypeError, ValueError, IndexError):
        return False


def _selects_node(pod_spec: dict, node: str, labels: dict) -> bool:
    """Whether a pod of this spec may be placed on the node by its labels: the nodeSelector and the required node affinity
    both hold (its terms are alternatives; within one, every requirement must hold)."""
    if pod_spec.get("nodeSelector") and not selects(pod_spec["nodeSelector"], labels):
        return False
    required = planned.nested(pod_spec, ("affinity", "nodeAffinity")).get("requiredDuringSchedulingIgnoredDuringExecution")
    if not isinstance(required, dict):
        return True
    for term in required.get("nodeSelectorTerms") or []:
        expressions, fields = term.get("matchExpressions") or [], term.get("matchFields") or []
        if (expressions or fields) and all(_expression_matches(e, labels) for e in expressions) and all(_expression_matches(e, {"metadata.name": node}) for e in fields):
            return True
    return False


async def _node_selectors(ctx, where: dict, before: dict, after: dict) -> tuple[list[dict], list[str]]:
    risks = []
    for ds in await planned.listing(ctx, "DaemonSet", None, quiet=True):
        spec = planned.nested(ds, planned.pod_spec_path("DaemonSet"))
        was, now = _selects_node(spec, where["name"], before), _selects_node(spec, where["name"], after)
        if was != now:
            name = f"{meta(ds).get('namespace')}/{meta(ds).get('name')}"
            if was:
                risks.append({"level": "high", "message": f"DaemonSet {name} selects nodes by label: its pod on this node is removed."})
            else:
                risks.append({"level": "medium", "message": f"DaemonSet {name} selects nodes by label: it starts a pod on this node."})
    notes = ["Pods already on the node stay, except those of a DaemonSet that no longer selects it: for any other pod a nodeSelector or required node affinity is checked when it is scheduled, not after."]
    return risks, notes


def _namespace_selectors_in(policy_obj: dict) -> list[dict]:
    spec = policy_obj.get("spec") or {}
    peers = [p for rule in spec.get("ingress") or [] for p in rule.get("from") or []]
    peers += [p for rule in spec.get("egress") or [] for p in rule.get("to") or []]
    return [p["namespaceSelector"] for p in peers if isinstance(p, dict) and p.get("namespaceSelector")]


async def _namespace_selectors(ctx, where: dict, before: dict, after: dict) -> list[dict]:
    risks = []
    for key in sorted(set(before) | set(after)):
        if key.startswith(_POD_SECURITY) and before.get(key) != after.get(key):
            risks.append({"level": "high", "message": f"Label {key} sets the Pod Security level this namespace enforces, audits or warns about: pods it admits change."})
    for np in await planned.listing(ctx, "NetworkPolicy", None, quiet=True):
        for selector in _namespace_selectors_in(np):
            was, now = selects(selector, before), selects(selector, after)
            if was != now:
                name = f"{meta(np).get('namespace')}/{meta(np).get('name')}"
                risks.append({"level": "high", "message": f"NetworkPolicy {name} {'stops' if was else 'starts'} allowing traffic with this namespace's pods."})
                break
    return risks
