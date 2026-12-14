"""`scale`: set the replica count of a Deployment or a StatefulSet.

- A Deployment is scaled through its `scale` subresource (0 is a `critical` risk, a negative count is refused).
- A StatefulSet's `spec.replicas` is merge-patched on the StatefulSet itself, bound to its uid. It adds and removes pods by ordinal: scaling up creates `<name>-<n>` and, from its
  `volumeClaimTemplates`, one PVC per template for each new pod (or mounts the one left from an earlier
  scale-down, with its old data); scaling down removes the highest ordinals first. Its scale-down is a `high`
  risk (a clustered application may need the members removed from its own configuration first), and `critical`
  under `persistentVolumeClaimRetentionPolicy.whenScaled: Delete`, which deletes the removed pods' PVCs and their
  data.
- Refused when an autoscaler (HPA or KEDA) scales the workload, or when another object controls a StatefulSet (an
  operator's custom resource): either would put its own count back within seconds, so the change would be
  silently undone. The same holds for any other kind (`scaling_autoscaler`, `refusal.autoscaler` alike).
- Verified from the workload's own counts: a Deployment's rollout (`wait_rollout`), a StatefulSet's
  `spec.replicas`, `status.replicas` and ready pods all at the target (`rollout.replicas_reached`).

Proposals that carry only `deployment` (every Deployment scale) read as a Deployment scale.
"""

import re

from ..stepkit import options, refusal
from ..tools import governance, policy
from . import planned
from .base import DeploymentAction, Operation, artifact_int, extracted_int as _int, with_uid

_KINDS = ("Deployment", "StatefulSet")
# PVC and pod names listed in one risk or note, before "and N more".
_LISTED = 6


def _listed(names: list[str]) -> str:
    shown = ", ".join(names[:_LISTED])
    return shown + (f" and {len(names) - _LISTED} more" if len(names) > _LISTED else "")


def _kind(action: dict) -> str:
    return action.get("workload_kind") or "Deployment"


def _name(action: dict) -> str | None:
    return action.get("workload") or action.get("deployment")


# The request-level gate: "scale <something> to N" or --replicas=N.
_SCALE_WORDS = (
    re.compile(r"(?i)(?P<verb>\bscale\b)(?=[^.\n]{0,80}(?:\bto\s+\d+\b|--replicas[= ]\d+|\b\d+\s+replicas?\b))"),
    re.compile(r"(?P<verb>扩容|缩容|扩到|缩到|副本数)"),
)
# What a request calls the kinds the typed plan above covers.
_TYPED_NAMES = {"deployment", "deployments", "deploy", "statefulset", "statefulsets", "sts"}


class Scale(DeploymentAction, planned.PlannedAction):
    name = "scale"
    workload_kinds = _KINDS
    target_kinds = _KINDS
    prompt_line = "set the replica count of the Deployment or StatefulSet."
    # Any other kind with a scale subresource (a ReplicaSet, a custom resource) is planned as exact operations
    # (`planned.py`), reached by the request-level router.
    request_family = "scale"
    # Planned as operations, it writes only the replica count: a spec change since the proposal does not touch it.
    generation_free = True
    touched_words = "replica count"
    extract_fields = planned.OBJECT_FIELDS + '"replicas": <int or null>, "replicas_quote": "<verbatim words or null>", '

    def request_accepts(self, prompt: str) -> bool:
        return policy._asks(_SCALE_WORDS, prompt, reported=True)

    def planned_for(self, kind: str) -> bool:
        return kind not in _KINDS

    async def propose_request(self, ctx, target, change):
        params = change.get("params") or {}
        if str(params.get("kind") or "").strip().lower() in _TYPED_NAMES or not params.get("kind"):
            # A Deployment or StatefulSet find_workload did not resolve, or no kind: the generic path.
            return None
        return await planned.propose(ctx, self, target, params)

    async def plan_request(self, ctx, target, params):
        prompt = ctx.prompt
        obj, where = await planned.named_object(ctx, target, params)
        if where["kind"] in _KINDS:
            raise planned.Refuse(f"Ask to scale the {where['kind']} {where['name']} by name in its namespace.")
        what = planned.ref(where["kind"], where["namespace"], where["name"])
        try:
            scale = await planned.read(ctx, where["kind"], where["namespace"], where["name"], where.get("apiVersion"), "scale")
        except planned.Refuse:
            raise planned.Refuse(f"A {where['kind']} has no scale subresource, so it has no replica count to set.") from None
        if scale is None:
            raise planned.Refuse(f"{what} does not exist.")
        owner = planned.controller_of(obj)
        if owner:
            # A Deployment sets its ReplicaSets' counts (an operator its resources') back at once.
            raise planned.Refuse(f"{owner.get('kind')} {owner.get('name')} controls {what} and sets its replica count back: scale the {owner.get('kind')} instead.")
        autoscaler = await scaling_autoscaler(ctx, where)
        if autoscaler:
            return {"result": _autoscaled(where["kind"], where, autoscaler)}
        replicas = _int(params.get("replicas"))
        if replicas is None or not policy.quote_in_prompt(params.get("replicas_quote"), prompt, replicas):
            raise planned.Refuse(f"The request does not state the replica count for {what}.")
        if replicas < 0:
            raise planned.Refuse("A replica count cannot be negative.")
        current = (scale.get("spec") or {}).get("replicas")
        if current == replicas:
            raise planned.Refuse(f"{what} already has {replicas} replicas: there is nothing to change.")
        threshold = policy.high_replica_threshold(options(ctx))
        risks = []
        if replicas == 0:
            risks.append({"level": "critical", "message": f"Scaling to 0 stops every pod of {what}."})
        elif replicas > threshold:
            risks.append({"level": "critical", "message": f"The target replica count exceeds {threshold}. Check the number carefully before approving."})
        elif current is not None and replicas < current:
            risks.append({"level": "medium", "message": f"Scaling down removes {current - replicas} pod(s) of {what}."})
        return {
            "operations": [planned.operation(where, "patch", {"spec": {"replicas": replicas}}, "merge", subresource="scale")],
            "action_name": f"scale {what} to {replicas}",
            "before": {"replicas": current},
            "after": {"replicas": replicas},
            "risks": risks,
            "risk_tier": "low",
            "target": {"kind": where["kind"], "namespace": where["namespace"], "name": where["name"]},
            "check": {"kind": where["kind"], "apiVersion": where.get("apiVersion"), "namespace": where["namespace"], "name": where["name"], "replicas": replicas},
            "objects": [obj],
        }

    async def approval_drift(self, ctx, sealed: dict, observed: list[dict]) -> list[str]:
        wanted = sealed.get("check") or {}
        if not wanted.get("kind") or not wanted.get("name"):
            return []
        where = {k: wanted.get(k) for k in ("kind", "apiVersion", "namespace", "name")}
        autoscaler = await scaling_autoscaler(ctx, where)
        if not autoscaler:
            return []
        return [f"{autoscaler.get('kind')} {autoscaler.get('name')} now scales {planned.ref(where['kind'], where['namespace'], where['name'])}, "
                "and would overwrite a direct replica change within seconds"]

    async def check(self, ctx, sealed: dict, verification: dict, deadline: float) -> dict | None:
        wanted = sealed.get("check") or {}

        async def probe():
            scale = await planned.read(ctx, wanted["kind"], wanted.get("namespace"), wanted["name"], wanted.get("apiVersion"), "scale") or {}
            now = (scale.get("status") or {}).get("replicas")
            return now == wanted["replicas"], now

        reached, now = await planned.wait_for(deadline, probe)
        if reached:
            return {"status": "succeeded", "replicas": now}
        return {"status": "in_progress", "replicas": now, "detail": f"status.replicas was {now}, not yet {wanted['replicas']}, when the check ended."}

    async def load_state(self, ctx, target):
        if target["kind"] != "StatefulSet":
            return await super().load_state(ctx, target)
        view = await ctx.tool("get_statefulset")(target["namespace"], target["name"])
        autoscaler = await ctx.tool("find_workload_autoscaler")(target["namespace"], target["name"], "StatefulSet")
        state = {"workload": view, "autoscaler": autoscaler}
        if view.get("volume_claim_templates"):
            # Whether a new pod's PVC is already there (left by an earlier scale-down) decides what the proposal says.
            try:
                state["pvcs"] = {p["name"]: p for p in await ctx.tool("list_pvcs")(target["namespace"])}
            except Exception as exc:  # noqa: BLE001 — said in the proposal, not a reason to refuse
                state["pvcs"], state["pvcs_unreadable"] = None, f"{type(exc).__name__}: {exc}"
        return state

    def target(self, action):
        return {"kind": _kind(action), "namespace": action.get("namespace"), "name": _name(action)}

    # ------------------------------------------------------------ plan

    def plan(self, ctx, state, change, env):
        if (state.get("workload") or {}).get("kind") != "StatefulSet":
            return _plan_scale(ctx, state["deployment"], state.get("autoscaler"), change, env["threshold"])
        return _plan_statefulset(ctx, state, change, env)

    # ------------------------------------------------------------ write

    def operations(self, action):
        body = {"spec": {"replicas": int(action["replicas"])}}
        if _kind(action) == "StatefulSet":
            return [
                Operation(
                    verb="patch",
                    kind="StatefulSet",
                    resource="StatefulSet",
                    name=_name(action),
                    namespace=action.get("namespace"),
                    body=with_uid(body, action.get("uid")),
                    patch_type="merge",
                )
            ]
        return [
            Operation(
                verb="patch",
                kind="Deployment",
                subresource="scale",
                resource="Deployment.Scale",
                name=action["deployment"],
                namespace=action.get("namespace"),
                # The scale subresource checks metadata.uid against the Deployment's own (409 for another object).
                body=with_uid(body, action.get("uid")),
                patch_type="merge",
            )
        ]

    def summarize(self, op, raw, action):
        return {**super().summarize(op, raw, action), "replicas": (raw.get("spec") or {}).get("replicas")}

    def patch_action(self, proposal):
        if _kind(proposal) == "StatefulSet":
            return {
                **{k: proposal.get(k) for k in ("action", "namespace", "deployment", "workload")},
                "workload_kind": "StatefulSet",
                "replicas": artifact_int(proposal["replicas"]),
                "uid": (proposal.get("snapshot") or {}).get("uid"),
            }
        return {
            **{k: proposal.get(k) for k in ("action", "namespace", "deployment")},
            "replicas": artifact_int(proposal["replicas"]),
            "uid": (proposal.get("snapshot") or {}).get("deployment_uid"),
        }

    # ------------------------------------------------------------ approval-time checks

    def snapshot(self, state):
        w = state.get("workload") or {}
        if w.get("kind") != "StatefulSet":
            return super().snapshot(state)
        return {
            "uid": w.get("uid"),
            "replicas": w.get("replicas"),
            "controller": w.get("controller"),
            "pvc_retention": w.get("pvc_retention"),
            "autoscaler": governance.autoscaler_fingerprint(state.get("autoscaler")),
        }

    def drift(self, proposal, state):
        if (state.get("workload") or {}).get("kind") == "StatefulSet":
            return _statefulset_drift(proposal, state)
        changes = super().drift(proposal, state)
        # Only the fields the approved change depends on. The Deployment's `generation` is deliberately not
        # compared: image automation upgrades Helm releases several times an hour (observed on test,
        # 2026-10-13), each bumping it, so an approval hours later would almost always be refused for a
        # change that has nothing to do with it.
        then = artifact_int(proposal["snapshot"].get("deployment_replicas"))
        if then != state["deployment"].get("replicas"):
            changes.append(f"replicas changed from {then} to {state['deployment'].get('replicas')}")
        # A scale-up's capacity estimate was made from each pod's requests then; changed requests (someone's
        # CPU/memory change while the approval waited) make it say nothing about the new pods.
        proposed = proposal["snapshot"].get("container_resources")
        if then is not None and artifact_int(proposal.get("replicas") or 0) > then and proposed is not None:
            now = {c["name"]: c["resources"] for c in state["deployment"]["template"]["containers"]}
            if now != proposed:
                changes.append("its containers' CPU/memory changed since the proposal, so its estimate of where the new pods fit no longer holds")
        return changes

    def at_target(self, action, state):
        return state["workload"].get("replicas") == action["replicas"]

    def written_fields(self, action, proposal):
        # A Deployment is written through the scale subresource; the API server records it on the Deployment's own
        # field, as it records a StatefulSet's merge patch.
        return {"kind": _kind(action), "namespace": action.get("namespace"), "name": _name(action), "paths": [["f:spec", "f:replicas"]]}

    def verify_target(self, action):
        return {"kind": "replicas", "replicas": action["replicas"]}

    async def verify(self, ctx, action, proposal, before, applied_at, max_wait):
        if _kind(action) != "StatefulSet":
            return await super().verify(ctx, action, proposal, before, applied_at, max_wait)
        return await ctx.tool("wait_workload_rollout")(
            "StatefulSet", action["namespace"], _name(action), applied_at, max_wait, target=self.verify_target(action)
        )

    def base_tier(self, facts):
        if facts.get("kind") == "StatefulSet":
            return "high" if facts.get("scale_down") else "medium"
        return "medium" if facts.get("scale_down") else "low"

    def changed_object(self, action, state):
        w = state.get("workload") or state["deployment"]
        return {"labels": w.get("labels") or {}, "annotations": w.get("annotations") or {}}


_ZERO_RISK = {
    "level": "critical",
    "message": "Scaling to 0 replicas stops every pod of this Deployment: it serves nothing until it is scaled up again.",
}


def _autoscaled(kind: str, w: dict, autoscaler: dict) -> dict:
    how = (
        "To change how far it scales, ask explicitly for the autoscaler's min and/or max, e.g. \"set the KEDA max "
        f"replicas of {w['name']} to 10\"."
        if kind == "Deployment"
        # set_autoscaler_bounds is offered for Deployments; another autoscaler is changed with a generic operation.
        else "To change how far it scales, ask for the autoscaler's min and/or max to be changed."
    )
    return refusal(
        f"{w['namespace']}/{w['name']} is managed by {autoscaler.get('kind')} "
        f"{autoscaler.get('name') or ''}".strip()
        + f" (min {autoscaler.get('min')}, max {autoscaler.get('max')}). A direct replica change would be "
        "overwritten by the autoscaler within seconds, so it is not proposed. " + how,
        autoscaler={"kind": autoscaler.get("kind"), "name": autoscaler.get("name"), "min": autoscaler.get("min"), "max": autoscaler.get("max")},
    )


def _group(api_version: str | None) -> str:
    return api_version.rpartition("/")[0] if api_version and "/" in api_version else ""


def _scales(ref: dict, where: dict, default_kind: str | None = None) -> bool:
    """Whether a `scaleTargetRef` names the object `where` names (its API group too, when the ref gives a version)."""
    if (ref.get("kind") or default_kind) != where["kind"] or ref.get("name") != where["name"]:
        return False
    return not ref.get("apiVersion") or not where.get("apiVersion") or _group(ref["apiVersion"]) == _group(where["apiVersion"])


async def scaling_autoscaler(ctx, where: dict) -> dict | None:
    """`{kind, name, min, max}` of the KEDA ScaledObject or HorizontalPodAutoscaler that scales the object `where`
    names, KEDA first (the HPA KEDA generates names the same object); None when none does. Kinds the cluster does
    not serve count as none."""
    if not where.get("namespace"):
        return None  # an autoscaler targets an object in its own namespace
    for so in await planned.listing(ctx, "ScaledObject", where["namespace"], quiet=True):
        spec = so.get("spec") or {}
        # KEDA's defaults: a target of kind Deployment, minReplicaCount 0, maxReplicaCount 100.
        if _scales(spec.get("scaleTargetRef") or {}, where, "Deployment"):
            return {"kind": "ScaledObject", "name": planned.meta(so).get("name"), "min": spec.get("minReplicaCount", 0), "max": spec.get("maxReplicaCount", 100)}
    for hpa in await planned.listing(ctx, "HorizontalPodAutoscaler", where["namespace"], quiet=True):
        spec = hpa.get("spec") or {}
        if _scales(spec.get("scaleTargetRef") or {}, where):
            return {"kind": "HorizontalPodAutoscaler", "name": planned.meta(hpa).get("name"), "min": spec.get("minReplicas", 1), "max": spec.get("maxReplicas")}
    return None


def _requested(ctx, change, ref: str, current) -> tuple[int | None, dict | None]:
    replicas = _int(change.get("replicas"))
    if replicas is None or not policy.quote_in_prompt(change.get("replicas_quote"), ctx.prompt, replicas):
        return None, refusal("The request does not state a replica count explicitly enough to act on.")
    if replicas < 0:
        return None, refusal(f"A replica count cannot be negative (requested {replicas}).")
    if replicas == current:
        return None, refusal(f"{ref} already runs {replicas} replica(s); nothing to change.")
    return replicas, None


def _plan_scale(ctx, dep, autoscaler, change, threshold):
    if autoscaler:
        return None, _autoscaled("Deployment", dep, autoscaler)
    replicas, refused = _requested(ctx, change, f"{dep['namespace']}/{dep['name']}", dep["replicas"])
    if refused:
        return None, refused
    action = {"action": "scale", "namespace": dep["namespace"], "deployment": dep["name"], "replicas": replicas}
    facts = {
        "before": {"replicas": dep["replicas"]},
        "after": {"replicas": replicas},
        "scale_down": replicas < dep["replicas"],
        "high_replicas": replicas > threshold,
        "risks": [_ZERO_RISK] if replicas == 0 else [],
        "new_pods": max(0, replicas - dep["replicas"]),
        "changed_object": {"kind": "Deployment", "name": dep["name"], "labels": dep["labels"], "annotations": dep["annotations"]},
        "rendered_changes": [{"object": f"Deployment {dep['namespace']}/{dep['name']}", "field": "spec.replicas", "from": dep["replicas"], "to": replicas}],
        "action_name": f"Scale {dep['namespace']}/{dep['name']} from {dep['replicas']} to {replicas} replicas",
    }
    return (action, facts), None


def _plan_statefulset(ctx, state, change, env):
    w = state["workload"]
    ref = f"{w['namespace']}/{w['name']}"
    if state.get("autoscaler"):
        return None, _autoscaled("StatefulSet", w, state["autoscaler"])
    if w.get("controller"):
        owner = w["controller"]
        return None, refusal(
            f"StatefulSet {ref} is managed by {owner.get('kind')} {owner.get('name')}, which sets its replica count: a "
            f"direct change would be put back by that controller, so it is not proposed. Change the replica count on "
            f"the {owner.get('kind')} instead.",
            controller=owner,
        )
    current = w["replicas"]
    replicas, refused = _requested(ctx, change, ref, current)
    if refused:
        return None, refused
    action = {
        "action": "scale",
        "namespace": w["namespace"],
        "deployment": None,
        "workload_kind": "StatefulSet",
        "workload": w["name"],
        "replicas": replicas,
    }
    risks, notes = _statefulset_effects(w, current, replicas, state)
    facts = {
        "kind": "StatefulSet",
        "before": {"replicas": current},
        "after": {"replicas": replicas},
        "scale_down": replicas < current,
        "high_replicas": replicas > env["threshold"],
        "new_pods": max(0, replicas - current),
        "risks": risks,
        "notes": notes,
        "changed_object": {"kind": "StatefulSet", "name": w["name"], "labels": w.get("labels") or {}, "annotations": w.get("annotations") or {}},
        "rendered_changes": [{"object": f"StatefulSet {ref}", "field": "spec.replicas", "from": current, "to": replicas}],
        "action_name": f"Scale StatefulSet {ref} from {current} to {replicas} replicas",
    }
    return (action, facts), None


def _statefulset_drift(proposal, state):
    w, snapshot = state["workload"], proposal["snapshot"]
    changes = []
    if snapshot.get("uid") and w.get("uid") != snapshot.get("uid"):
        changes.append(f"StatefulSet {w['name']} was deleted and created again")
    then = artifact_int(snapshot.get("replicas"))
    if then != w.get("replicas"):
        changes.append(f"replicas changed from {then} to {w.get('replicas')}")
    if w.get("controller") != snapshot.get("controller"):
        changes.append(f"its controlling object is now {w.get('controller')}")
    if w.get("pvc_retention") != snapshot.get("pvc_retention"):
        changes.append(f"its PVC retention policy is now {w.get('pvc_retention')}")
    current_fp = governance.autoscaler_fingerprint(state.get("autoscaler"))
    if (current_fp is None) != (snapshot.get("autoscaler") is None):
        changes.append("an autoscaler now governs this StatefulSet" if current_fp else "the autoscaler governing it is gone")
    return changes


def _statefulset_effects(w: dict, current: int, replicas: int, state: dict) -> tuple[list[dict], list[str]]:
    """`(risks, notes)` of scaling a StatefulSet from `current` to `replicas`: which pods and PVCs come and go."""
    risks: list[dict] = []
    notes: list[str] = []
    start = w.get("ordinals_start") or 0
    name = w["name"]
    templates = [t["name"] for t in w.get("volume_claim_templates") or [] if t.get("name")]
    status = w.get("status") or {}
    if replicas == 0:
        risks.append({"level": "critical", "message": "Scaling to 0 replicas stops every pod of this StatefulSet: it serves nothing until it is scaled up again."})
    if replicas < current:
        ordinals = list(range(start + current - 1, start + replicas - 1, -1))
        pods = [f"{name}-{i}" for i in ordinals]
        risks.append(
            {
                "level": "high",
                "message": f"Removes pod(s) {_listed(pods)}, highest ordinal first. A clustered application (a database, "
                "a message broker, a quorum service) may need these members drained or removed from its own "
                "configuration first; that cannot be checked from here.",
            }
        )
        if templates:
            claims = [f"{t}-{name}-{i}" for i in ordinals for t in templates]
            if (w.get("pvc_retention") or {}).get("when_scaled") == "Delete":
                risks.append(
                    {
                        "level": "critical",
                        "message": f"persistentVolumeClaimRetentionPolicy.whenScaled is Delete: the PersistentVolumeClaims of the "
                        f"removed pods ({_listed(claims)}) are deleted with them, and their data with them for good.",
                    }
                )
            else:
                notes.append(
                    f"Their PersistentVolumeClaims ({_listed(claims)}) are kept with their data (whenScaled: Retain): the "
                    "same pods mount them again if the StatefulSet is scaled back up, and they keep costing storage "
                    "until someone deletes them."
                )
    else:
        ordinals = list(range(start + current, start + replicas))
        pods = [f"{name}-{i}" for i in ordinals]
        notes.append(f"Adds pod(s) {_listed(pods)}. A clustered application may also need its own configuration changed before it uses new members.")
        if templates:
            claims = [f"{t}-{name}-{i}" for i in ordinals for t in templates]
            pvcs = state.get("pvcs")
            if pvcs is None:
                notes.append(
                    f"Whether PersistentVolumeClaims {_listed(claims)} already exist could not be read "
                    f"({state.get('pvcs_unreadable')}); an existing one is mounted with its old data."
                )
            else:
                existing = [c for c in claims if c in pvcs]
                new = [c for c in claims if c not in pvcs]
                if existing:
                    risks.append(
                        {
                            "level": "medium",
                            "message": f"PersistentVolumeClaim(s) {_listed(existing)} already exist (left by an earlier "
                            "scale-down): the new pods mount them with the data they hold, and a pod whose volume is "
                            "bound to one zone can only run in that zone.",
                        }
                    )
                if new:
                    sizes = ", ".join(
                        f"{t['name']} {t.get('storage') or '?'} (storage class {t.get('storage_class') or 'default'})"
                        for t in w.get("volume_claim_templates") or []
                    )
                    notes.append(
                        f"Creates PersistentVolumeClaim(s) {_listed(new)} from the volume claim templates ({sizes}). "
                        "They are kept after a later scale-down and cost storage until someone deletes them."
                    )
    if w.get("pod_management_policy") == "Parallel":
        notes.append("Pod management Parallel: the controller adds or removes the pods all at once.")
    else:
        not_ready = max(0, (status.get("replicas") or 0) - (status.get("ready") or 0))
        if not_ready:
            risks.append(
                {
                    "level": "medium",
                    "message": f"{not_ready} of {status.get('replicas')} pod(s) are not ready. Under pod management "
                    "OrderedReady the controller waits while any pod is not Running and Ready, so the scaling may not "
                    "proceed until they recover.",
                }
            )
        notes.append(
            "Pod management OrderedReady: the controller adds pods one at a time in ordinal order, each after the "
            "previous one is ready, and removes them highest ordinal first."
        )
    if status.get("current_revision") and status.get("current_revision") != status.get("update_revision"):
        notes.append(
            f"A template update of this StatefulSet is not finished (revision {status.get('current_revision')} to "
            f"{status.get('update_revision')}), so new pods may start from either template."
        )
    return risks, notes
