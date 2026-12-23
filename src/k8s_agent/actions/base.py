"""The action registry: one module per kind of change this agent can propose and, once approved, apply.

`propose_change` and `apply_approved_change` are generic over these specs; `tools/write.py` executes the
`Operation`s a spec builds, so what was dry-run is exactly what is applied. Adding a kind of change is one
module here plus its registration in `actions/__init__.py` — the approval gate, the drift re-check, the
idempotent retry and the verification stay where they are.

Everything a typed spec decides is code: the model only says which change was asked for and quotes the words
each value came from (see `propose_change._extract`). `kube_operations.py` is the one entry that is not a typed
action: there the model writes the Kubernetes operations out and code checks, dry-runs, seals and executes
them; it shares the registry (so a confirmed proposal's `action` is looked up in one place) and none of the
planning hooks below.
"""

import re
from dataclasses import dataclass

from ..tools import governance


@dataclass(frozen=True)
class Operation:
    """One API call a change makes. `resource` is the label results and summaries use ("Deployment.Scale")."""

    verb: str  # "patch" | "delete" | "create" (a Job; an eviction, through its subresource)
    kind: str
    name: str | None
    namespace: str | None
    resource: str
    body: dict | None = None
    patch_type: str | None = None  # "merge" | "strategic" | "json" (patch only)
    subresource: str | None = None
    # delete only: e.g. {"uid": ...}, so the API server deletes that very object or answers 409.
    preconditions: dict | None = None


def extracted_int(value) -> int | None:
    """A whole number from the model's JSON, or None (bools, fractions and text are not counts)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return int(number) if number == int(number) else None


def artifact_int(value):
    """A2A artifacts round-trip through protobuf Value, whose only number type is a double: 3 comes back
    as 3.0. Anything else is returned unchanged."""
    return int(value) if isinstance(value, float) and value == int(value) else value


def with_uid(body: dict, uid: str | None) -> dict:
    """A patch body that the API server applies only to the object with `uid` (`metadata.uid` is immutable, so a
    Deployment deleted and made again since the approval re-check rejects it). Unchanged without a uid: the dry
    run at proposal time, and proposals made before the uid was recorded."""
    return {"metadata": {"uid": uid}, **body} if uid else body


# The apiVersion of each kind a typed action lands on, for the guardrail metadata's `targets`.
API_VERSIONS = {
    "Deployment": "apps/v1",
    "StatefulSet": "apps/v1",
    "DaemonSet": "apps/v1",
    "Pod": "v1",
    "Node": "v1",
    "PersistentVolumeClaim": "v1",
    "CronJob": "batch/v1",
    "Job": "batch/v1",
    "HorizontalPodAutoscaler": "autoscaling/v2",
    "ScaledObject": "keda.sh/v1alpha1",
}
# Kinds without a namespace: a proposal about one has `target.namespace` null.
CLUSTER_SCOPED = ("Node",)


def target_of(action: dict) -> dict:
    """`{kind, namespace, name}` of the object a proposal is about. Proposals made before `target` existed
    (an approval can arrive hours later, across a deploy) carry only `namespace` and `deployment`."""
    target = action.get("target") or {}
    if target.get("kind") and target.get("name"):
        return {"kind": target["kind"], "namespace": target.get("namespace"), "name": target["name"]}
    return {"kind": "Deployment", "namespace": action.get("namespace"), "name": action.get("deployment")}


class ActionSpec:
    """The parts of a change that differ from one kind of change to the next."""

    name: str = ""
    # Kinds of the object the change lands on (the proposal's `target.kind`).
    target_kinds: tuple[str, ...] = ()
    # Kinds of workload `find_workload` resolves the request to for which this action is offered to the model.
    workload_kinds: tuple[str, ...] = ("Deployment",)
    # One line for the extraction prompt: what this action is, in the request's terms.
    prompt_line: str = ""
    # Whether planning needs the node list and every active pod (the node-capacity cap).
    needs_capacity: bool = False
    # Set when the RBAC this action needs is newer than some deployed charts: a 403 on the dry run then
    # becomes a refusal naming the missing rule instead of a failed step.
    rbac_rule: str | None = None
    # When the extracted action is not what the request itself asks for (`accepts` is False), plan this one
    # instead. Decided in code, never by the model.
    fallback: str | None = None

    # Whether the step may be retried after failing before its write was sent. A retry that finds the approved
    # result in place counts it as its own only by the fields' owner (`written_fields`); an action that leaves
    # no owner to read (a delete) ends the step on such a failure instead, so only a lost
    # worker, which may have sent the write, reaches a retry.
    retry_before_write: bool = True

    # Said when `accepts` is False and there is no fallback: the request does not itself ask for this change.
    not_asked: str = ""
    # Words that state more than this action sets (a startup probe's timeoutSeconds): a request they match is
    # written out the generic way instead, so no stated value is dropped.
    beyond: re.Pattern | None = None

    # Guardrail metadata, the same fields a generic proposal carries: the API verbs the change sends and
    # whether another change can put back what it did (a patch can; a delete, an eviction or a run that started
    # cannot). A plan overrides either per proposal through `facts["verbs"]` / `facts["reversible"]`.
    verbs: tuple[str, ...] = ("patch",)
    reversible: bool = True

    # A self-executing action (`drain`): `async execute(action, kube, dry_run, run_operation)` runs its own
    # operations through `tools/write`'s `run_operation(kube, op, dry_run)` and returns a summary, for a change that is
    # not a fixed list of operations (pods listed again when it runs, evictions a budget holds back retried). None:
    # `operations` / `build_operations` say what runs.
    execute = None
    # Fields of the extraction's JSON only this action reads (a JSON fragment ending in ", "), shown to the model only
    # when this action is offered.
    extract_fields: str = ""
    # Offered by the request-level router (`request_level.py`) when no workload or node was resolved: the family
    # name, or None. Such a spec is offered only when `accepts(prompt)` is True, and plans in `propose_request`.
    request_family: str | None = None

    def planned_for(self, kind: str) -> bool:
        """Whether a change to an object of `kind` is planned as exact operations (`planned.PlannedAction`): proposed
        sealed and applied through `kube_operations.apply`. False for every typed action planned here."""
        return False

    def request_accepts(self, prompt: str) -> bool:
        """The request-level router's gate; `accepts` unless an action that is also typed needs a narrower one."""
        return self.accepts(prompt)

    async def propose_request(self, ctx, target: dict, change: dict) -> dict | None:
        """A finish()-ed proposal, a refusal, or None (the request goes the generic way). `change` is
        `{"action", "params"}`; `target` is `find_workload`'s resolution (may be empty)."""
        return None

    def accepts(self, prompt: str) -> bool:
        """Whether the request's own words ask for this kind of change, decided in code. The model's choice of
        action alone is never enough for a change that does not take a quoted value (a restart, a delete): an
        on-call prompt quoting "restarted 5 times" is not a request to restart."""
        return True

    async def resolve_target(self, ctx, workload: dict, change: dict) -> tuple[dict | None, dict | None]:
        """`(target, None)` or `(None, refusal)`. `find_workload` resolves a workload (its view is `workload`);
        an action on something inside it (a pod) narrows it down here."""
        return {"kind": workload.get("kind") or "Deployment", "namespace": workload["namespace"], "name": workload["name"]}, None

    async def load_state(self, ctx, target: dict) -> dict:
        raise NotImplementedError

    async def load_apply_state(self, ctx, target: dict, proposal: dict) -> dict:
        """The state an approval is checked against. The same as `load_state` unless the action must also read what
        an earlier attempt of the step may have created under a name the proposal fixed (`create_job_from_cronjob`'s Job)."""
        return await self.load_state(ctx, target)

    def target(self, action: dict) -> dict:
        """`{kind, namespace, name}` of the object the change lands on (the proposal's `target`)."""
        return {"kind": "Deployment", "namespace": action.get("namespace"), "name": action.get("deployment")}

    async def verify(self, ctx, action: dict, proposal: dict, before: dict | None, applied_at: str | None, max_wait: float) -> dict:
        """The outcome, read from cluster state after the write. `before` is the state read just before this
        attempt's write, or None when the write had already landed (a retried attempt)."""
        target = target_of(proposal)
        return await ctx.tool("wait_rollout")(target["namespace"], target["name"], self.verify_target(action), applied_at, max_wait)

    def lifetime_notice(self, ownership: dict, chain: dict) -> str:
        """One plain sentence on how long the change lasts."""
        return governance.drift_notice(ownership, chain)

    def lifetime_risk(self, ownership: dict) -> str | None:
        """The level the lifetime notice is listed at among the proposal's risks (None: not listed). A change
        to a GitOps- or Helm-owned object that the next reconcile or upgrade can undo is a `medium` risk."""
        return "medium" if (ownership or {}).get("class") != "unowned" else None

    def plan(self, ctx, state: dict, change: dict, env: dict):
        """`((action, facts), None)` or `(None, refusal)`."""
        raise NotImplementedError

    def operations(self, action: dict) -> list[Operation]:
        raise NotImplementedError

    async def build_operations(self, kube, action: dict) -> list[Operation]:
        """The operations, built when they run (dry run and write alike). An action whose write copies something
        from the live object that must not travel in the proposal (a probe's check, which can hold a password)
        reads it here; every other action builds them from the approved values alone."""
        return self.operations(action)

    def summarize(self, op: Operation, raw: dict, action: dict) -> dict:
        meta = raw.get("metadata") or {}
        return {"resource": op.resource, "name": meta.get("name"), "generation": meta.get("generation")}

    def patch_action(self, proposal: dict) -> dict:
        """The action to execute, rebuilt from an approved (round-tripped) proposal."""
        raise NotImplementedError

    def drift(self, proposal: dict, state: dict) -> list[str]:
        raise NotImplementedError

    def at_target(self, action: dict, state: dict) -> bool:
        raise NotImplementedError

    def categories(self, action: dict, facts: dict) -> list[str]:
        """`<verb>:<Kind>[/<subresource>]` of every write this change makes (reads are not listed), the shape the
        generic operations carry too, so a caller's policy can key on them. Taken from `operations` where they are
        built from the approved values alone; an action whose operations are built at write time states them in
        `facts["categories"]`, or they are its verbs on its target's kind."""
        if facts.get("categories"):
            return sorted(set(facts["categories"]))
        try:
            ops = self.operations(action)
        except Exception:  # noqa: BLE001 — built at write time (build_operations, execute)
            ops = None
        if ops:
            found = [f"{op.verb}:{op.kind}" + (f"/{op.subresource}" if op.subresource else "") for op in ops]
        else:
            kind = self.target(action).get("kind")
            found = [f"{verb}:{kind}" for verb in (facts.get("verbs") or self.verbs)]
        return sorted(set(found))

    def display(self, action: dict, facts: dict) -> list[dict]:
        """What people are shown of the writes this change makes: each operation's verb, object and body, the body
        through the client's scrubbing (`client.clean_value`). An action whose operations are built from the live
        object when they run (a Job from a CronJob, a node's evictions) shows one entry per category of write, on
        its target where the kind is the target's; what it sets is in before/after."""
        from ..tools.client import clean_value

        try:
            ops = self.operations(action)
        except Exception:  # noqa: BLE001 — built at write time
            ops = None
        if ops:
            return [
                {"verb": op.verb, "kind": str(op.kind), "namespace": op.namespace, "name": op.name, "subresource": op.subresource,
                 "patch_type": op.patch_type, "body": clean_value(op.body)}
                for op in ops
            ]
        target = self.target(action)
        shown = []
        for category in self.categories(action, facts):
            verb, _, rest = category.partition(":")
            kind, _, subresource = rest.partition("/")
            own = kind == target.get("kind")
            shown.append({"verb": verb, "kind": kind, "subresource": subresource or None, "namespace": target.get("namespace"),
                          "name": target.get("name") if own else None, "note": "built from the live objects when it runs"})
        return shown

    def written_fields(self, action: dict, proposal: dict) -> dict | None:
        """`{kind, namespace, name, paths}`: the object and the fields (`tools/ownership` paths) this change sets
        to a value other than the one in the proposal's snapshot. Once this agent's write lands, each of them is
        owned by its field manager; set by anyone else, they are not. None when the change leaves no such record
        (a delete, a restart)."""
        return None

    def verify_target(self, action: dict) -> dict:
        raise NotImplementedError

    def base_tier(self, facts: dict) -> str:
        return "high"

    def changed_object(self, action: dict, state: dict) -> dict:
        """Labels and annotations of the object the change lands on, for the GitOps chain."""
        raise NotImplementedError

    def snapshot(self, state: dict) -> dict:
        raise NotImplementedError


def autoscaler_drift(proposed: dict | None, autoscaler: dict | None, workload_kind: str) -> list[str]:
    """What changed about the autoscaler governing a workload since the proposal's fingerprint of it."""
    current = governance.autoscaler_fingerprint(autoscaler)
    if (current is None) != (proposed is None):
        return [f"an autoscaler now governs this {workload_kind}" if current else "the autoscaler governing it is gone"]
    if not current or not proposed:
        return []
    changes = [
        f"autoscaler {key} changed from {artifact_int(proposed.get(key))} to {current.get(key)}"
        for key in ("kind", "name", "min", "max", "generation")
        if artifact_int(current.get(key)) != artifact_int(proposed.get(key))
    ]
    # An HPA has no generation, so only the uid tells one made again under the same name. A proposal that recorded
    # none is not compared.
    if not changes and proposed.get("uid") and current.get("uid") != proposed["uid"]:
        changes.append(f"{current.get('kind')} {current.get('name')} was deleted and created again (new uid)")
    return changes


class DeploymentAction(ActionSpec):
    """A change to a Deployment or its autoscaler. The state is the Deployment's view and its autoscaler."""

    target_kinds = ("Deployment",)

    async def load_state(self, ctx, target: dict) -> dict:
        dep = await ctx.tool("get_deployment")(target["namespace"], target["name"])
        autoscaler = await ctx.tool("find_autoscaler")(target["namespace"], target["name"])
        return {"deployment": dep, "workload": dep, "autoscaler": autoscaler}

    def snapshot(self, state: dict) -> dict:
        dep = state["deployment"]
        return {
            "deployment_uid": dep.get("uid"),
            "deployment_generation": dep["generation"],
            "deployment_replicas": dep["replicas"],
            "container_resources": {c["name"]: c["resources"] for c in dep["template"]["containers"]},
            "autoscaler": governance.autoscaler_fingerprint(state.get("autoscaler")),
        }

    def changed_object(self, action: dict, state: dict) -> dict:
        dep = state["deployment"]
        return {"labels": dep["labels"], "annotations": dep["annotations"]}

    def drift(self, proposal: dict, state: dict) -> list[str]:
        """Compared for every Deployment action: the Deployment's uid, and the autoscaler governing it (its
        appearance, disappearance or change invalidates any approval)."""
        snapshot = proposal["snapshot"]
        changes = []
        # Deleted and made again (by hand, or by a GitOps tool after a rename) is another Deployment. Proposals
        # made before the uid was recorded carry none.
        uid = (state.get("deployment") or {}).get("uid")
        if snapshot.get("deployment_uid") and uid != snapshot["deployment_uid"]:
            changes.append("the Deployment was deleted and created again (new uid)")
        return changes + autoscaler_drift(snapshot.get("autoscaler"), state.get("autoscaler"), "Deployment")


def template_literals(pod_spec: dict | None) -> list[str]:
    """The literal values a pod spec carries that this agent never shows (env values, command and args): what an
    API error about an operation built from it must not echo."""
    values: list[str] = []
    for group in ("containers", "initContainers"):
        for container in (pod_spec or {}).get(group) or []:
            if not isinstance(container, dict):
                continue
            values += [e["value"] for e in container.get("env") or [] if isinstance(e, dict) and isinstance(e.get("value"), str)]
            values += [a for a in (container.get("command") or []) + (container.get("args") or []) if isinstance(a, str)]
    # A value too short to be a secret ("1", "-v") is not scrubbed: it would blank out words of the error itself.
    return [v for v in values if len(v) >= 4]


async def run_scrubbed(spec, action: dict, kube, dry_run: bool, run_operation, ops: list[Operation], literals: list[str]) -> dict:
    """Run `ops` through `tools/write`'s `run_operation` for an action whose operations copy values from the live
    object (a template's env values: a rollback, a manual run). An API error is passed on with those values scrubbed
    out of it: the API server echoes the request in some errors (a validation error quotes the value it rejects)."""
    from ..tools.client import safe_error, scrub_literals

    scrub = scrub_literals(literals)
    summaries = []
    for op in ops:
        try:
            raw = await run_operation(kube, op, dry_run)
        except Exception as exc:  # noqa: BLE001 — surfaced as a clean, scrubbed error
            what = "dry-run" if dry_run else op.verb
            where = f"{op.namespace}/{op.name}" if op.namespace else str(op.name)
            raise RuntimeError(f"{what} of {op.resource} {where} failed: {safe_error(exc, scrub)}") from None
        summaries.append(spec.summarize(op, raw or {}, action))
    return summaries[0] if len(summaries) == 1 else {"operations": summaries}

