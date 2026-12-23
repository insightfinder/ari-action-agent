"""`set_env` and `set_service_account`: the pod template of a Deployment, StatefulSet, DaemonSet or CronJob
(`kubectl set env`, `kubectl set serviceaccount`).

`set_env` adds, changes or removes environment variables of the template's containers (all of them, init containers
included, or the one the request names). A value is either a literal the request writes, a reference to a Secret key (`secretKeyRef`,
the value never leaves the cluster), a reference to a ConfigMap key, or a Secret key's value copied in when the
approved change runs (`$secretRef`). A literal that looks like a credential is refused by the generic layer (it
could not be shown to the approver as it is): such a value comes from a Secret. The write is a strategic merge
patch of the named variables only, so nothing read from the template is written back. A variable that changes from a
literal to a reference (or back) has its other form set to null in the patch, which removes it.

`set_service_account` sets `serviceAccountName`. A ServiceAccount that does not exist is a risk (the pods cannot
be created until it does), not a refusal.

Both roll the workload's pods (a CronJob's next runs); `apply` watches the rollout. Refused where the controller would
not roll out the change (a paused Deployment, an `OnDelete` update strategy), as set_image is.
"""

import re

from ..tools import policy, views
from . import planned
from .planned import PlannedAction, Refuse, nested, pod_spec_path, stated, wrap
from .rollout_restart import rollout_blocked
from .set_resources import main_container, spoken_beside

KINDS = ("Deployment", "StatefulSet", "DaemonSet", "CronJob")
_ENV_NAME = re.compile(r"[-._a-zA-Z][-._a-zA-Z0-9]*")
_REMOVE_WORDS = re.compile(r"(?i)\b(?:remove|delete|drop|unset|clear)\b|删除|去掉|移除")
_SECRET_WORDS = ("secret", "secretKeyRef")
_CONFIGMAP_WORDS = ("configmap", "config map", "configMapKeyRef", "cm")
_COPY_WORDS = re.compile(r"(?i)\bcop(?:y|ied|ies)\b|\binline\b|复制|拷贝")
_ENV_NOUN = r"(?:the\s+|an?\s+|its\s+)?(?:env(?:ironment)?\s+var(?:iable)?s?|env)\b"
_VARIABLE = r"(?:env(?:ironment)?\s+var(?:iable)?s?)\b"
_VARIABLE_NAME = r"(?!(?:the|an?|its|new|all|every|any|some|this|that|these|those|following)\b)[A-Za-z_][A-Za-z0-9_.-]*"
_ENV_WORDS = (
    # Setting needs a NAME=value, a NAME- or a Secret or ConfigMap to take it from, so "set env" alone is not a request
    # for this action.
    re.compile(
        rf"(?i)(?P<verb>\bkubectl\s+set\s+env\b|\b(?:add|set|put|change|update)\s+{_ENV_NOUN})"
        r"(?=[^\n]*(?:[A-Za-z_][A-Za-z0-9_.-]*(?:=|-(?:\s|$))|\bfrom\s+(?:the\s+)?(?:secret|configmap|config\s+map)\b))"
    ),
    # "set the environment variable LOG_LEVEL to debug", "set E2E_MODE to debug on deployment web": a name and the value
    # it is set to; without the env noun only an upper-case name with an underscore counts as one.
    re.compile(rf"(?i)(?P<verb>\b(?:set|change|update)\s+{_ENV_NOUN})\s+[A-Za-z_][A-Za-z0-9_.-]*\s+to\b"),
    re.compile(r"(?P<verb>\b(?i:set|change|update))\s+[A-Z][A-Z0-9]*_[A-Z0-9_]+\s+to\b"),
    re.compile(rf"(?i)(?P<verb>\b(?:copy|put)\b)(?=[^\n]{{0,80}}\binto\s+(?:the\s+)?{_ENV_NOUN})"),
    re.compile(rf"(?i)(?P<verb>\b(?:remove|delete|drop|unset)\s+{_ENV_NOUN})(?=\s+[A-Za-z_])"),
    # "add the environment variable LOG_LEVEL with value debug", "set the LOG_LEVEL environment variable to debug", "remove
    # the LOG_LEVEL environment variable", "give deployment web the environment variable LOG_LEVEL=debug".
    re.compile(
        rf"(?i)(?P<verb>\b(?:add|set|put|create|define|change|update)\s+{_ENV_NOUN})\s+(?:called\s+|named\s+)?{_VARIABLE_NAME}\s*,?\s+(?:and\s+)?(?:with\s+|its\s+)?"
        r"(?:the\s+|a\s+)?(?:value|set\s+to|to|as)\b"
    ),
    re.compile(
        rf"(?i)(?P<verb>\b(?:add|set|put|change|update)\b)\s+(?:the\s+|an?\s+|its\s+)?{_VARIABLE_NAME}\s+{_VARIABLE}(?={policy._IN}{{0,80}}(?:\bto\b|=|\bvalue\b|\bas\b))"
    ),
    re.compile(rf"(?i)(?P<verb>\b(?:remove|delete|drop|unset|clear)\b)\s+(?:the\s+|its\s+)?{_VARIABLE_NAME}\s+{_VARIABLE}"),
    re.compile(rf"(?i)(?P<verb>\bgive\b)(?!\s+(?:me|us)\b)(?={policy._IN}{{0,160}}\s(?:the|an?)\s+{_VARIABLE}\s+{_VARIABLE_NAME})"),
    re.compile(r"(?P<verb>(?:设置|添加|增加|修改|删除|去掉)(?:一个|个)?环境变量)"),
)
_SA_WORDS = (
    re.compile(
        r"(?i)(?P<verb>\bkubectl\s+set\s+(?:serviceaccount|sa)\b|\bset\s+(?:the\s+)?(?:serviceaccount|service\s+account|sa)\b"
        r"|\b(?:change|switch|update|use)\s+(?:the\s+|its\s+)?(?:serviceaccount|service\s+account)\b|\brun\s+as\s+(?:the\s+)?(?:serviceaccount|service\s+account)\b"
        # "switch deployment web to the service account builder", "have deployment web use the service account builder"
        rf"|\b(?:switch|change|move|set|update)\b(?={policy._IN}{{0,160}}\bto\s+(?:use\s+|run\s+as\s+)?(?:the\s+)?(?:serviceaccount|service\s+account)\b)(?!{policy._IN}{{0,80}}\bbindings?\b)"
        rf"|\b(?:have|make|let)\b(?={policy._IN}{{0,160}}\b(?:use|run\s+(?:as|with|under))\s+(?:the\s+)?(?:serviceaccount|service\s+account)\b))"
    ),
    re.compile(r"(?P<verb>(?:设置|修改|更换|切换)(?:成|为)?服务账号)"),
)


def _ref_text(entry: dict) -> str:
    source = entry.get("valueFrom") or {}
    if "secretKeyRef" in source:
        return f"from Secret {source['secretKeyRef'].get('name')} key {source['secretKeyRef'].get('key')}"
    if "configMapKeyRef" in source:
        return f"from ConfigMap {source['configMapKeyRef'].get('name')} key {source['configMapKeyRef'].get('key')}"
    if source:
        return "from " + ", ".join(sorted(source))
    if isinstance(entry.get("value"), dict):
        ref = entry["value"].get("$secretRef") or {}
        return f"the value of Secret {ref.get('name')} key {ref.get('key')}, copied in when it runs"
    return planned.shown(entry.get("value"), str(entry.get("name") or "value"))


def _containers(pod_spec: dict) -> list[tuple[str, dict]]:
    """Every container whose environment the template sets, with the list it is in: the app's and the init containers, as
    `kubectl set env` takes them."""
    return [(group, c) for group in ("containers", "initContainers") for c in pod_spec.get(group) or [] if isinstance(c, dict)]


def _replacing(entry: dict, was: dict | None) -> dict:
    """`entry` as a strategic merge patch writes it over `was`: env items merge by name, so the form `entry` does not
    use (`value` or `valueFrom`) is set to null, which removes it; an item with both is invalid."""
    if not was:
        return entry
    other = "value" if "valueFrom" in entry else "valueFrom"
    return {**entry, other: None} if was.get(other) is not None else entry


def parse_env(prompt: str, asked: list, namespace: str) -> tuple[list[dict], bool]:
    """The env entries the request asks for, each checked against its words: `(entries, reads_a_secret)`. An entry is
    a literal `value`, a `valueFrom` reference, a `$secretRef` copy, or `{"name", "$patch": "delete"}`."""
    entries, secrets_read = [], False
    for item in asked:
        if not isinstance(item, dict):
            raise Refuse("An environment variable change was not understood.")
        name = item.get("name")
        if not isinstance(name, str) or not _ENV_NAME.fullmatch(name):
            raise Refuse(f"{name!r} is not a valid environment variable name.")
        if not stated(prompt, name) and not stated(prompt, f"{name}-"):
            raise Refuse(f"The request does not name the variable {name} as written.")
        if item.get("remove"):
            if not (stated(prompt, f"{name}-") or _REMOVE_WORDS.search(prompt or "")):
                raise Refuse(f"The request does not ask for {name} to be removed as written ('{name}-', or remove {name}).")
            entries.append({"name": name, "$patch": "delete"})
            continue
        source, key = item.get("secret") or item.get("configmap"), item.get("key")
        if source:
            # The kind of source the request writes beside the name ("from secret db" is never a ConfigMap db).
            own, other = (_SECRET_WORDS, _CONFIGMAP_WORDS) if item.get("secret") else (_CONFIGMAP_WORDS, _SECRET_WORDS)
            if policy.labelled(prompt, other, source) and not policy.labelled(prompt, own, source):
                raise Refuse(f"The request names {source} as a {other[0]}, not a {own[0]}.")
            if item.get("secret") and item.get("copy") and not _COPY_WORDS.search(prompt or ""):
                raise Refuse(f"The request does not ask for the value of Secret {source} to be copied into {name}; a secretKeyRef keeps it in the Secret.")
            if not planned.dns_subdomain(source) or not stated(prompt, source):
                raise Refuse(f"The request does not name the {'Secret' if item.get('secret') else 'ConfigMap'} {source!r} as written.")
            if not isinstance(key, str) or not key or not stated(prompt, key):
                raise Refuse(f"The request does not name the key of {source} as written.")
            if item.get("secret"):
                secrets_read = True
                if item.get("copy"):
                    entries.append({"name": name, "value": {"$secretRef": {"namespace": namespace, "name": source, "key": key}}})
                else:
                    entries.append({"name": name, "valueFrom": {"secretKeyRef": {"name": source, "key": key}}})
            else:
                entries.append({"name": name, "valueFrom": {"configMapKeyRef": {"name": source, "key": key}}})
            continue
        value = item.get("value")
        if not isinstance(value, (str, int, float)) or isinstance(value, bool):
            raise Refuse(f"The request does not give a value for {name} (a literal, or a Secret or ConfigMap key).")
        value = str(value)
        # Beside its own variable (NAME=value, "NAME to value"): a value the request gives another variable is not this one's.
        if not planned.written_beside(prompt, name, value, _VARIABLE):
            raise Refuse(f"The request does not state the value of {name} as written.")
        entries.append({"name": name, "value": value})
    return entries, secrets_read


class _TemplateAction(PlannedAction):
    workload_kinds = KINDS

    async def _workload(self, ctx, target, params):
        obj, where = await planned.named_object(ctx, target, params)
        if where["kind"] not in KINDS:
            raise Refuse(f"A {where['kind']} has no pod template this action changes (it changes a {', '.join(KINDS)}).")
        if where["kind"] != "CronJob":
            # Where the controller would roll out nothing (a paused Deployment, OnDelete), the change would land in
            # the template and replace no pod.
            spec = obj.get("spec") or {}
            strategy = spec.get("strategy") if where["kind"] == "Deployment" else spec.get("updateStrategy")
            view = {"kind": where["kind"], "namespace": where["namespace"], "name": where["name"], "paused": bool(spec.get("paused")),
                    "strategy": {"type": (strategy or {}).get("type")}}
            blocked = rollout_blocked(view, self.change_words)
            if blocked:
                raise Refuse(blocked)
        return obj, where

    def _rolls(self, kind: str) -> tuple[str, str]:
        if kind == "CronJob":
            return "low", "The CronJob's next Jobs use the new template; running Jobs keep the old one."
        return "medium", f"Every pod of the {kind} is replaced with the new template."


class SetEnv(_TemplateAction):
    name = "set_env"
    change_words = "an environment variable change"
    request_family = "set_env"
    prompt_line = "add, change or remove environment variables of a workload's containers (kubectl set env)."
    extract_fields = planned.OBJECT_FIELDS + (
        '"container": "<container name as written, or null for every container>", '
        '"env": [{"name": "<variable name as written>", "value": "<literal value exactly as written, or null>", '
        '"secret": "<Secret name when the value comes from a Secret, or null>", "configmap": "<ConfigMap name when it comes from one, or null>", '
        '"key": "<the Secret or ConfigMap key, or null>", "copy": <true only when the request asks to copy the Secret value itself into the variable>, '
        '"remove": <true when the variable is removed>}], '
    )
    not_asked = "The request does not ask to set an environment variable of {kind} {name}."

    def accepts(self, prompt: str) -> bool:
        return policy._asks(_ENV_WORDS, prompt, reported=True)

    async def plan_request(self, ctx, target: dict, params: dict) -> dict:
        prompt = ctx.prompt
        obj, where = await self._workload(ctx, target, params)
        path = pod_spec_path(where["kind"])
        containers = _containers(nested(obj, path))
        container = params.get("container")
        names = [c.get("name") for group, c in containers if group == "containers"]
        annotations = nested(obj, (*path[:-1], "metadata")).get("annotations") or {}
        left_alone, _ = spoken_beside(prompt, [c.get("name") for _, c in containers])
        if container in left_alone:
            container = None
        named = container in [c.get("name") for _, c in containers] and stated(prompt, container)
        main = None if named else main_container(prompt, container, names, annotations.get(views.DEFAULT_CONTAINER))
        if main and main not in left_alone:
            chosen = [(group, c) for group, c in containers if c.get("name") == main]
        elif container:
            if not stated(prompt, container):
                raise Refuse(f"The request does not name the container {container!r} as written.")
            if container not in [c.get("name") for _, c in containers]:
                raise Refuse(f"{planned.ref(where['kind'], where['namespace'], where['name'])} has no container {container} (it has: {', '.join(c.get('name') for _, c in containers)}).")
            chosen = [(group, c) for group, c in containers if c.get("name") == container]
        else:
            chosen = [(group, c) for group, c in containers if c.get("name") not in left_alone]
            if not chosen:
                raise Refuse("The request leaves every container of the workload as it is, so there is nothing to change.")
        asked = params.get("env")
        if not isinstance(asked, list) or not asked:
            raise Refuse("The request does not say which environment variable to set or remove.")
        entries, secrets_read = parse_env(prompt, asked, where["namespace"])
        patch, done, before, after = {}, [], {}, {}
        for group, c in chosen:
            current = {e.get("name"): e for e in c.get("env") or [] if isinstance(e, dict)}
            changes = []
            for entry in entries:
                was = current.get(entry["name"])
                if entry.get("$patch") == "delete":
                    if was is not None:
                        changes.append(entry)
                elif was is None or {k: v for k, v in was.items() if k != "name"} != {k: v for k, v in entry.items() if k != "name"}:
                    changes.append(_replacing(entry, was))
            if not changes:
                continue
            patch.setdefault(group, []).append({"name": c.get("name"), "env": changes})
            for entry in changes:
                label = f"{c.get('name')}.{entry['name']}"
                if entry["name"] in current:
                    before[label] = _ref_text(current[entry["name"]])
                after[label] = None if entry.get("$patch") == "delete" else _ref_text(entry)
                done.append(f"{entry['name']}-" if entry.get("$patch") == "delete" else f"{entry['name']}={after[label]}")
        what = planned.ref(where["kind"], where["namespace"], where["name"])
        if not patch:
            raise Refuse(f"{what} already has the environment the request asks for: there is nothing to change.")
        level, roll = self._rolls(where["kind"])
        risks = [{"level": level, "message": roll}]
        for entry in entries:
            if isinstance(entry.get("value"), dict):
                risks.append({"level": "high", "message": f"{entry['name']} gets the Secret's value itself, written into the pod template where anyone who can read the {where['kind']} sees it; a secretKeyRef keeps it in the Secret."})
        return {
            "operations": [planned.operation(where, "patch", wrap(path, patch), "strategic")],
            "action_name": f"set env on {what}: {', '.join(dict.fromkeys(done))}",
            "before": {"env": before},
            "after": {"env": after},
            "risks": risks,
            "risk_tier": "medium",
            "touches_secrets": secrets_read,
            "target": {"kind": where["kind"], "namespace": where["namespace"], "name": where["name"]},
        }


class SetServiceAccount(_TemplateAction):
    name = "set_service_account"
    change_words = "a ServiceAccount change"
    request_family = "set_service_account"
    prompt_line = "set the ServiceAccount a workload's pods run as (kubectl set serviceaccount)."
    extract_fields = planned.OBJECT_FIELDS + '"service_account": "<ServiceAccount name as written>", '
    not_asked = "The request does not ask to set the ServiceAccount of {kind} {name}."

    def accepts(self, prompt: str) -> bool:
        return policy._asks(_SA_WORDS, prompt, reported=True)

    async def plan_request(self, ctx, target: dict, params: dict) -> dict:
        obj, where = await self._workload(ctx, target, params)
        account = params.get("service_account")
        if not planned.dns_subdomain(account) or not stated(ctx.prompt, account):
            raise Refuse(f"The request does not name the ServiceAccount {account!r} as written.")
        path = pod_spec_path(where["kind"])
        spec = nested(obj, path)
        current = spec.get("serviceAccountName") or spec.get("serviceAccount") or "default"
        what = planned.ref(where["kind"], where["namespace"], where["name"])
        if current == account:
            raise Refuse(f"{what} already runs as ServiceAccount {account}: there is nothing to change.")
        level, roll = self._rolls(where["kind"])
        risks = [{"level": level, "message": roll}]
        if await planned.read(ctx, "ServiceAccount", where["namespace"], account) is None:
            risks.append({"level": "high", "message": f"ServiceAccount {account} does not exist in namespace {where['namespace']}: no new pod can be created until it does."})
        body = {"serviceAccountName": account}
        if spec.get("serviceAccount"):
            # The deprecated field, when set, must agree with serviceAccountName.
            body["serviceAccount"] = account
        return {
            "operations": [planned.operation(where, "patch", wrap(path, body), "strategic")],
            "action_name": f"set serviceaccount of {what} to {account}",
            "before": {"serviceAccountName": current},
            "after": {"serviceAccountName": account},
            "risks": risks,
            "risk_tier": "medium",
            "target": {"kind": where["kind"], "namespace": where["namespace"], "name": where["name"]},
            "notes": [f"The pods get the permissions bound to ServiceAccount {account} and lose those of {current}."],
        }
