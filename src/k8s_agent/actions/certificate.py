"""`certificate_approve` / `certificate_deny`: approve or deny CertificateSigningRequests through their `approval`
subresource, as `kubectl certificate approve` / `deny` do.

- Proposed only when the request itself asks to approve or deny a certificate request and names it (`accepts`).
- The proposal shows who asked (username and groups), the signer, the usages and the subject the request asks for
  (common name, organizations, alternative names), parsed from the request itself.
- Approving a `kubernetes.io/kube-apiserver-client` request for a privileged identity is `critical`: an organization
  (group) that is `system:masters` or is bound to cluster-admin, a common name (user) bound to cluster-admin, or a
  `system:` common name. Any other approval is
  `high` (a signed certificate cannot be withdrawn; it works until it expires). A deny is final too.
- A request already approved or denied is refused (nothing would change, or a denied one cannot be approved).
- The approval re-check refuses when the request changed after the proposal (its conditions included). Verified from the
  request's conditions; an approved one also says whether its signer has issued the certificate yet.
"""

import asyncio
import re
import time
from datetime import datetime, timezone

from ..tools import policy
from .planned import Refuse, stated
from .request_level import RequestAction, strings

_CERT_WORDS = r"(?:csrs?|certificatesigningrequests?|certificate\s+signing\s+requests?|certificates?|certs?)"
_CLIENT_SIGNER = "kubernetes.io/kube-apiserver-client"
_PRIVILEGED_GROUPS = ("system:masters", "kubeadm:cluster-admins")
ISSUE_WAIT_SECONDS = 30
POLL_SECONDS = 3


def _subject_text(facts: dict) -> str:
    subject = facts.get("subject") or {}
    parts = [f"CN={', '.join(subject.get('common_name') or []) or '-'}", f"O={', '.join(subject.get('organizations') or []) or '-'}"]
    for key, label in (("dns_names", "DNS"), ("ip_addresses", "IP"), ("emails", "email"), ("uris", "URI")):
        if subject.get(key):
            parts.append(f"{label}={', '.join(subject[key])}")
    return "; ".join(parts) if subject else facts.get("subject_error") or "unknown"


class _Certificate(RequestAction):
    request_family = "certificate"
    verbs = ("patch",)
    condition = ""
    word = ""
    extract_fields = '"names": ["<each certificate signing request name exactly as written>"], "reason": "<the reason as written, or null>"'

    def accepts(self, prompt):
        pattern = re.compile(rf"(?i)(?P<verb>\b{self.word}\b)(?=[^.\n]{{0,60}}\b{_CERT_WORDS}\b)|kubectl\s+certificate\s+(?P<sub>{self.word})")
        return policy._asks((pattern,), prompt, reported=True)

    async def plan_request(self, ctx, target, params):
        p, prompt = params, ctx.prompt or ""
        names = strings(p.get("names"))
        if not names or [n for n in names if not stated(prompt, n)]:
            raise Refuse(f"Which certificate signing request to {self.word} is not named in the request as it is. Nothing was proposed.")
        reason = str(p.get("reason") or "")
        if reason and reason not in prompt:
            raise Refuse("The reason is not written in the request as it is. Nothing was proposed.")
        found = await ctx.tool("inspect_objects")({"kind": "CertificateSigningRequest", "apiVersion": "certificates.k8s.io/v1", "names": names})
        if found.get("error"):
            raise Refuse(f"Nothing was proposed: {found['error']}.")
        if found["missing"]:
            raise Refuse(f"CertificateSigningRequest {', '.join(found['missing'])} does not exist. Nothing was proposed.")
        objects = found["objects"]
        decided = [(o["name"], c["type"]) for o in objects for c in o["conditions"] if c.get("type") in ("Approved", "Denied") and c.get("status") == "True"]
        if decided:
            raise Refuse("Already decided, so nothing was proposed: " + ", ".join(f"{n} is {t}" for n, t in decided)
                           + (". A denied request cannot be approved; ask for a new one." if any(t == "Denied" for _, t in decided) else "."))
        bindings = await self._cluster_admins(ctx) if self.condition == "Approved" else {"groups": set(), "users": set()}
        now = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        message = f"This CSR was {self.condition.lower()} by ari-k8s-agent after a person approved the proposal" + (f": {reason}" if reason else ".")
        ops, risks, shown = [], [], []
        for obj in objects:
            facts = obj.get("facts") or {}
            conditions = [dict(c) for c in obj["conditions"]]
            new = {"type": self.condition, "status": "True", "reason": f"AriK8sAgent{self.condition}", "message": message, "lastUpdateTime": now}
            # metadata.uid is immutable: a request deleted and made again under the same name rejects the patch.
            ops.append({"verb": "patch", "apiVersion": "certificates.k8s.io/v1", "kind": "CertificateSigningRequest", "name": obj["name"],
                        "subresource": "approval", "patch_type": "merge",
                        "body": {"metadata": {"uid": obj["uid"]}, "status": {"conditions": [*conditions, new]}}})
            shown.append({"name": obj["name"], "requester": facts.get("username"), "requester_groups": facts.get("groups"), "signer": facts.get("signer"),
                          "usages": facts.get("usages"), "subject": _subject_text(facts), "expiration_seconds": facts.get("expiration_seconds")})
            risks += self._risks(obj["name"], facts, bindings)
        return {
            "operations": ops,
            "action_name": f"{self.word.capitalize()} CertificateSigningRequest {', '.join(names)}",
            "before": {"requests": shown},
            "after": {"condition": self.condition},
            "risks": risks,
            "notes": [] if self.condition == "Denied" else ["The signer issues the certificate after the approval; it is valid until it expires and cannot be withdrawn."],
            "touches_secrets": self.condition == "Approved",
            "gitops": {"nothing_to_persist": "Nothing to persist: a certificate request is not kept in Git."},
            # The conditions each request had, sealed for the approval's re-check (`sealed_drift`).
            "snapshot": {"conditions": {o["name"]: sorted(c.get("type") for c in o["conditions"]) for o in objects}},
        }

    async def _cluster_admins(self, ctx) -> dict:
        """`{"groups", "users"}` a ClusterRoleBinding binds to cluster-admin: a client certificate whose organization is
        one of the groups, or whose common name is one of the users, is an administrator."""
        found = await ctx.tool("inspect_objects")({"kind": "ClusterRoleBinding", "apiVersion": "rbac.authorization.k8s.io/v1", "all": True})
        admins = {"groups": set(), "users": set()}
        for binding in found.get("objects") or []:
            facts = binding.get("facts") or {}
            if (facts.get("role_ref") or {}).get("name") == "cluster-admin" and (facts.get("role_ref") or {}).get("kind") == "ClusterRole":
                admins["groups"] |= {s.get("name") for s in facts.get("subjects") or [] if s.get("kind") == "Group"}
                admins["users"] |= {s.get("name") for s in facts.get("subjects") or [] if s.get("kind") == "User"}
        return admins

    def _risks(self, name: str, facts: dict, admins: dict) -> list[dict]:
        subject = facts.get("subject") or {}
        who = f"CertificateSigningRequest {name} (signer {facts.get('signer')}, subject {_subject_text(facts)}, requested by {facts.get('username')})"
        if self.condition == "Denied":
            return [{"level": "medium", "message": f"{who} is denied for good: the requester must ask again."}]
        risks = [{"level": "high", "message": f"Approving {who} lets its signer issue a certificate that works until it expires and cannot be withdrawn."}]
        if facts.get("signer") == _CLIENT_SIGNER:
            groups = sorted(set(subject.get("organizations") or []) & (set(_PRIVILEGED_GROUPS) | admins["groups"]))
            users = sorted(set(subject.get("common_name") or []) & admins["users"])
            system = [cn for cn in subject.get("common_name") or [] if cn.startswith("system:")]
            if users:
                risks.append({"level": "critical", "message": f"It is a client certificate for the API server as user {', '.join(users)}, whom a ClusterRoleBinding binds to cluster-admin: its holder administers the cluster."})
            if groups:
                risks.append({"level": "critical", "message": f"It is a client certificate for the API server in privileged group(s) {', '.join(groups)}: its holder administers the cluster."})
            if system:
                risks.append({"level": "critical", "message": f"It is a client certificate for the API server as {', '.join(system)}, a Kubernetes system identity."})
            if not subject:
                risks.append({"level": "critical", "message": f"It is a client certificate for the API server whose subject could not be read: {facts.get('subject_error')}."})
        return risks

    def sealed_drift(self, ops, snapshot, observed):
        approved = snapshot.get("conditions") or {}
        changes = []
        for op, now in zip(ops, observed):
            current = sorted(c.get("type") for c in ((now.get("object") or {}).get("status") or {}).get("conditions") or [])
            if now.get("exists") and current != approved.get(op["name"]):
                changes.append(f"CertificateSigningRequest {op['name']} changed after the proposal: approved, denied or failed by someone else (conditions now: {', '.join(current) or 'none'})")
        return changes

    # The condition this proposal writes carries its own reason and time: finding it is finding this proposal's write.
    in_place_is_own = True

    def in_place(self, ops, observed):
        return all(self._written(op, now) for op, now in zip(ops, observed))

    def _written(self, op: dict, now: dict) -> bool:
        mine = ((op.get("body") or {}).get("status") or {}).get("conditions", [{}])[-1]
        return any({k: c.get(k) for k in ("type", "status", "reason", "lastUpdateTime")} == {k: mine.get(k) for k in ("type", "status", "reason", "lastUpdateTime")}
                   for c in ((now.get("object") or {}).get("status") or {}).get("conditions") or [])

    def _has(self, now: dict) -> bool:
        return any(c.get("type") == self.condition and c.get("status") == "True"
                   for c in ((now.get("object") or {}).get("status") or {}).get("conditions") or [])

    async def check(self, ctx, sealed, verification, deadline):
        ops = sealed["operations"]
        deadline = min(deadline, time.monotonic() + ISSUE_WAIT_SECONDS)
        while True:
            observed = await ctx.tool("observe_operations")(ops)
            missing = [op["name"] for op, now in zip(ops, observed) if not self._has(now)]
            if missing:
                return {"status": "applied_unverified", "detail": f"No {self.condition} condition on: {', '.join(missing)}."}
            issued = {op["name"]: bool(((now.get("object") or {}).get("status") or {}).get("certificate")) for op, now in zip(ops, observed)}
            if self.condition == "Denied" or all(issued.values()) or time.monotonic() >= deadline:
                out = {"status": "succeeded"}
                if self.condition == "Approved":
                    out["certificate_issued"] = issued
                return out
            await asyncio.sleep(POLL_SECONDS)


class CertificateApprove(_Certificate):
    name = "certificate_approve"
    condition = "Approved"
    word = "approve"
    prompt_line = "approve CertificateSigningRequests (kubectl certificate approve) named in the request."


class CertificateDeny(_Certificate):
    name = "certificate_deny"
    condition = "Denied"
    word = "deny"
    prompt_line = "deny CertificateSigningRequests (kubectl certificate deny) named in the request."
