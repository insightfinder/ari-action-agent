"""How privileged the holder of a client certificate would be, for the code that rates the approval of a
CertificateSigningRequest (the typed `certificate_approve` and a generic patch of a request's `approval`).

A certificate the API server accepts as a client certificate authenticates as its common name (the user) and its
organizations (the groups). `privileged_subjects` reads which users and groups the ClusterRoleBindings bind to
cluster-admin or to a ClusterRole whose rules grant a wildcard or the escalate, bind or impersonate verbs;
`client_certificate_risks` rates one request against them.
"""

from . import operations

CLIENT_SIGNERS = ("kubernetes.io/kube-apiserver-client", "kubernetes.io/kube-apiserver-client-kubelet")
PRIVILEGED_GROUPS = ("system:masters", "kubeadm:cluster-admins")


def privileged_subjects(bindings, roles: dict) -> dict:
    """`{"groups", "users"}` (each a mapping of a name to the ClusterRole that makes it privileged) that the
    ClusterRoleBindings `bindings` (their `role_ref` and `subjects`) bind to cluster-admin, or to a ClusterRole in
    `roles` (name to its rules) that grants a wildcard or the escalate, bind or impersonate verbs."""
    out: dict = {"groups": {}, "users": {}}
    for binding in bindings or []:
        ref = binding.get("role_ref") or {}
        if ref.get("kind") != "ClusterRole":
            continue
        if ref.get("name") != "cluster-admin" and not any(r["level"] == "critical" for r in operations.rbac_rule_risks(roles.get(ref.get("name")), "")):
            continue
        for subject in binding.get("subjects") or []:
            if subject.get("kind") == "Group":
                out["groups"].setdefault(subject.get("name"), ref["name"])
            elif subject.get("kind") == "User":
                out["users"].setdefault(subject.get("name"), ref["name"])
    return out


def _roles(bound: dict, names: list[str], before: str = "", after: str = "") -> str:
    """The roles `names` are bound to, said as cluster-admin or as a ClusterRole with wildcard or escalation rights."""
    roles = sorted({bound[n] for n in names if n in bound})
    if not roles:
        return ""
    return before + ", ".join("cluster-admin" if r == "cluster-admin" else f"ClusterRole {r}, which grants a wildcard or escalation rights" for r in roles) + after


def client_certificate_risks(who: str, signer: str | None, subject: dict | None, privileged: dict, subject_error: str | None = None) -> list[dict]:
    """The `critical` risks of approving the request `who` describes: empty unless the signer issues API server client
    certificates. `subject` is `{"common_name", "organizations"}` as parsed from the request (None when it could
    not be), `privileged` is `privileged_subjects`' answer."""
    if signer not in CLIENT_SIGNERS:
        return []
    if not subject:
        return [{"level": "critical", "message": f"{who} is a client certificate for the API server whose subject could not be read: {subject_error}."}]
    risks = []
    users = sorted(set(subject.get("common_name") or []) & set(privileged["users"]))
    groups = sorted(set(subject.get("organizations") or []) & (set(PRIVILEGED_GROUPS) | set(privileged["groups"])))
    system = [cn for cn in subject.get("common_name") or [] if cn.startswith("system:")]
    if users:
        risks.append({"level": "critical", "message": f"It is a client certificate for the API server as user {', '.join(users)}, whom a ClusterRoleBinding binds to {_roles(privileged['users'], users)}: its holder administers the cluster."})
    if groups:
        risks.append({"level": "critical", "message": f"It is a client certificate for the API server in privileged group(s) {', '.join(groups)}{_roles(privileged['groups'], groups, ' (bound to ', ')')}: its holder administers the cluster."})
    if system:
        risks.append({"level": "critical", "message": f"It is a client certificate for the API server as {', '.join(system)}, a Kubernetes system identity."})
    return risks
