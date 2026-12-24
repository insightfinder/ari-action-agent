"""`set_subject`: add subjects to, or remove them from, a RoleBinding or ClusterRoleBinding (`kubectl set subject`).

A subject is a User, a Group or a ServiceAccount (with its namespace: the binding's own, for a RoleBinding, when the
request names none). Names come from the request as written. Adding a subject grants it what the binding's role
allows: `high`, and `critical` for cluster-admin, a role with a wildcard rule or escalation verbs, or a subject that
stands for every user (`operations.EVERYONE`: User system:anonymous, Group system:authenticated / unauthenticated /
serviceaccounts), as create_rolebinding rates them. The direction (add or remove) must be the one the request's own
words ask for.
Removing one takes those permissions away, `critical` when it is the agent's own ServiceAccount. The binding's
subject list is written back whole (it has no merge key), so a change made to it since the proposal is drift.
"""

import re

from ..tools import operations, policy
from . import planned
from .planned import PlannedAction, Refuse, stated

KINDS = ("RoleBinding", "ClusterRoleBinding")
SUBJECT_KINDS = ("User", "Group", "ServiceAccount")
_SUBJECT_LABELS = {"User": ("user", "users"), "Group": ("group", "groups"),
                   "ServiceAccount": ("serviceaccount", "serviceaccounts", "service account", "service-account", "sa")}
_RBAC = "rbac.authorization.k8s.io"
_BINDING = r"(?:cluster\s*role\s*binding|clusterrolebinding|role\s*binding|rolebinding)s?\b"
_SUBJECT_WORDS = (
    re.compile(
        rf"(?i)(?P<verb>\bkubectl\s+set\s+subject\b|\bset\s+(?:the\s+)?subjects?\b"
        rf"|\b(?:add|grant|bind|remove|delete|drop|revoke|unbind)\b(?=[^.\n]{{0,80}}\b(?:to|from|of|in|on)\s+(?:the\s+)?{_BINDING}))"
    ),
)
# The direction the request's own words ask for. `kubectl set subject` and "set subjects" add (kubectl has no removal).
_ADD_WORDS = (
    re.compile(
        rf"(?i)(?P<verb>\bkubectl\s+set\s+subject\b|\bset\s+(?:the\s+)?subjects?\b"
        rf"|\b(?:add|grant|bind)\b(?=[^.\n]{{0,80}}\b(?:to|in|on|as\s+(?:an?\s+)?(?:new\s+)?subjects?\s+(?:of|for))\s+(?:the\s+)?{_BINDING}))"
    ),
)
_REMOVE_WORDS = (
    re.compile(
        rf"(?i)(?P<verb>\b(?:remove|delete|drop|revoke|unbind|take\s+away)\b(?=[^.\n]{{0,80}}\b(?:from|of|in|on)\s+(?:the\s+)?{_BINDING})"
        r"|删除|移除|去掉|撤销)"
    ),
)


def _same(a: dict, b: dict) -> bool:
    return a.get("kind") == b.get("kind") and a.get("name") == b.get("name") and (a.get("namespace") or None) == (b.get("namespace") or None)


def _text(subject: dict) -> str:
    where = f"{subject['namespace']}/" if subject.get("namespace") else ""
    return f"{subject['kind']} {where}{subject['name']}"


class SetSubject(PlannedAction):
    name = "set_subject"
    request_family = "set_subject"
    prompt_line = "add subjects (users, groups, ServiceAccounts) to a RoleBinding or ClusterRoleBinding, or remove them (kubectl set subject)."
    extract_fields = planned.OBJECT_FIELDS + (
        '"subjects": [{"kind": "User" | "Group" | "ServiceAccount", "name": "<name as written>", "namespace": "<a ServiceAccount\'s namespace as written, or null>"}], '
        '"remove": <true when the subjects are removed>, '
    )
    not_asked = "The request does not ask to change the subjects of {kind} {name}."

    def accepts(self, prompt: str) -> bool:
        return policy._asks(_SUBJECT_WORDS, prompt, reported=True)

    async def plan_request(self, ctx, target: dict, params: dict) -> dict:
        prompt = ctx.prompt
        binding, where = await planned.named_object(ctx, target, params)
        if where["kind"] not in KINDS:
            raise Refuse(f"Subjects are set on a RoleBinding or ClusterRoleBinding, not on a {where['kind']}.")
        asked = params.get("subjects")
        if not isinstance(asked, list) or not asked:
            raise Refuse(f"The request does not say which subject to add to or remove from {where['kind']} {where['name']}.")
        remove = bool(params.get("remove"))
        adds, removes = policy._asks(_ADD_WORDS, prompt, reported=True), policy._asks(_REMOVE_WORDS, prompt, reported=True)
        if adds and removes:
            raise Refuse(f"The request asks both to add and to remove subjects of {where['kind']} {where['name']}: ask for one at a time.")
        if remove and not removes:
            raise Refuse("The request does not ask for a subject to be removed.")
        if not remove and not adds:
            raise Refuse("The request does not ask for a subject to be added.")
        subjects = []
        for item in asked:
            kind, name = (item or {}).get("kind"), (item or {}).get("name")
            if kind not in SUBJECT_KINDS:
                raise Refuse(f"{kind!r} is not a subject kind (one of {', '.join(SUBJECT_KINDS)}).")
            if not isinstance(name, str) or not name or not stated(prompt, name):
                raise Refuse(f"The request does not name the {kind} {name!r} as written.")
            # A name the request writes as another kind of subject ("--user=alice" given as a Group) is refused.
            elsewhere = [k for k in SUBJECT_KINDS if k != kind and policy.labelled(prompt, _SUBJECT_LABELS[k], name)]
            if elsewhere and not policy.labelled(prompt, _SUBJECT_LABELS[kind], name):
                raise Refuse(f"The request names {name} as a {elsewhere[0]}, not a {kind}.")
            subject = {"kind": kind, "name": name}
            if kind == "ServiceAccount":
                namespace = item.get("namespace")
                if namespace and not stated(prompt, namespace):
                    raise Refuse(f"The request does not name the namespace {namespace!r} as written.")
                namespace = namespace or where["namespace"]
                if not namespace:
                    raise Refuse(f"The request does not say which namespace ServiceAccount {name} is in.")
                subject["namespace"] = namespace
            else:
                subject["apiGroup"] = _RBAC
            subjects.append(subject)
        current = [dict(s) for s in binding.get("subjects") or []]
        if remove:
            new = [s for s in current if not any(_same(s, x) for x in subjects)]
            changed = [s for s in current if s not in new]
        else:
            changed = [s for s in subjects if not any(_same(s, c) for c in current)]
            new = current + changed
        what = planned.ref(where["kind"], where["namespace"], where["name"])
        if not changed:
            raise Refuse(f"{what} already {'lacks' if remove else 'has'} these subjects: there is nothing to change.")
        role_ref = binding.get("roleRef") or {}
        role_text = f"{role_ref.get('kind')} {role_ref.get('name')}"
        risks = []
        if remove:
            identity = operations.self_identity()
            own = [s for s in changed if s["kind"] == "ServiceAccount" and identity.get("namespace") and s.get("namespace") == identity["namespace"]
                   and (not identity.get("names") or s["name"] in identity["names"])]
            risks.append({"level": "critical" if own else "medium",
                          "message": f"{', '.join(_text(s) for s in changed)} lose(s) what {role_text} allows" + (": that includes the agent's own ServiceAccount." if own else ".")})
        else:
            role_ns = where["namespace"] if role_ref.get("kind") == "Role" else None
            role = await planned.read(ctx, role_ref.get("kind") or "ClusterRole", role_ns, role_ref.get("name") or "") if role_ref.get("name") else None
            scope = f"namespace {where['namespace']}" if where["kind"] == "RoleBinding" else "the whole cluster"
            # The same table as create_rolebinding and a generic binding: cluster-admin, a role with a wildcard or
            # escalation, a subject that stands for everyone.
            # Binding cluster-admin or everyone is rated (as its own risk) by the generic layer, from the subject list the
            # patch writes; the role's rules are read here.
            binding = operations.rbac_binding_risks(role_ref, changed, scope)
            rules = operations.rbac_rule_risks((role or {}).get("rules"), f"{role_text}, which it binds,")
            critical = any(r["level"] == "critical" for r in binding + rules)
            message = f"It grants {', '.join(_text(s) for s in changed)} everything {role_text} allows"
            message += " in namespace " + where["namespace"] if where["kind"] == "RoleBinding" else " across the cluster"
            risks.append({"level": "critical" if critical else "high", "message": message + "."})
            risks += rules
            if role is None and role_ref.get("name"):
                risks.append({"level": "medium", "message": f"{role_text} does not exist (or could not be read): the binding grants nothing until it does."})
        return {
            # An empty list is sent as null: the API server drops an empty subject list, and null says the same.
            "operations": [planned.operation(where, "patch", {"subjects": new or None}, "merge")],
            "action_name": f"{'remove' if remove else 'add'} {', '.join(_text(s) for s in changed)} {'from' if remove else 'to'} {what}",
            "before": {"subjects": [_text(s) for s in current]},
            "after": {"subjects": [_text(s) for s in new]},
            "risks": risks,
            "risk_tier": "high" if not remove else "medium",
            "target": {"kind": where["kind"], "namespace": where["namespace"], "name": where["name"]},
        }
