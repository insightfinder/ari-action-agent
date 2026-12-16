"""`rollout_restart`: a rolling restart of every pod of a Deployment, StatefulSet or DaemonSet, the way
`kubectl rollout restart` does it. The pod template gets a `kubectl.kubernetes.io/restartedAt` annotation and the
workload's own controller replaces its pods under its own update strategy. No setting changes.

- Proposed only when the request itself asks for a restart (`policy.asks_restart`): an on-call prompt that
  quotes "restarted 5 times" while asking about memory is not one.
- The annotation's value is fixed when the proposal is made and is part of what is approved, so a retried
  apply finds it in place and verifies instead of restarting a second time.
- Refused only where the controller would not act on it: a paused Deployment, an `OnDelete` update strategy
  (the template changes, no pod is replaced), or a workload with no pods. What a restart costs is a risk: a
  Deployment under Recreate (`high`), a StatefulSet (`high`: a clustered or quorum application loses one member
  at a time; `critical` with one pod), a DaemonSet (`high`: each node runs without its node-level agent while
  that pod is replaced).
- Refused at approval when a rollout has happened since the proposal (the workload's revision moved): its pods
  are already new.
- There is nothing to keep in Git: the hint says so.
"""

from datetime import datetime, timezone

from ..stepkit import refusal
from ..tools import governance, policy
from ..tools.rollout import desired_pods, pod_ready
from ..tools.views import RESTARTED_AT
from .base import ActionSpec, Operation, with_uid


def workload_pods(view: dict) -> int:
    return desired_pods(view)


def replaced_pods(view: dict) -> int:
    """How many pods a template change replaces: all of them, less the lowest ordinals a StatefulSet's update
    partition holds on the template they have."""
    pods = workload_pods(view)
    if view.get("kind") != "StatefulSet":
        return pods
    return max(0, pods - ((view.get("strategy") or {}).get("partition") or 0))


def which_pods(view: dict) -> str:
    """The pods a template change replaces, for a proposal's text: "every pod of this StatefulSet (3)"."""
    kind, pods, replaced = view.get("kind") or "Deployment", workload_pods(view), replaced_pods(view)
    if replaced == pods:
        return f"every pod of this {kind} ({pods})"
    return f"{replaced} of the {pods} pods of this {kind} (its update partition holds back the others)"


async def not_ready_pods(ctx, view: dict) -> list[str]:
    """The pods that keep an OrderedReady StatefulSet from rolling out a template change: while one of its pods is
    not ready, its controller replaces none."""
    status = view.get("status") or {}
    if view.get("kind") != "StatefulSet" or view.get("pod_management_policy") == "Parallel":
        return []
    if (status.get("ready") or 0) >= (status.get("replicas") or 0):
        return []
    pods = await ctx.tool("list_pods")(view["namespace"], view.get("label_selector") or view.get("selector") or None, True)
    return sorted(p["name"] for p in pods if not p.get("deleting") and not pod_ready(p) and governance.owned_by(p, "StatefulSet", view["name"]))


def revision_of(view: dict) -> str | None:
    """What says a rollout happened: a Deployment's revision annotation, a StatefulSet's update revision; a
    DaemonSet's view carries none (its generation moves with every spec change, so it is not compared)."""
    if view.get("kind") == "StatefulSet":
        return (view.get("status") or {}).get("update_revision")
    return view.get("revision")


def rollout_blocked(w: dict, what: str) -> str | None:
    """Why the workload's controller would not roll out a template change (`what`, e.g. "a restart"), or None."""
    ref = f"{w.get('kind') or 'Deployment'} {w['namespace']}/{w['name']}"
    if (w.get("kind") or "Deployment") == "Deployment" and w.get("paused"):
        return f"{ref} is paused (spec.paused), so its controller would not roll out {what}."
    if (w.get("strategy") or {}).get("type") == "OnDelete":
        return (
            f"{ref} uses the OnDelete update strategy: {what} would change its template but replace no pod until each "
            "pod is deleted, so it is not proposed. Ask for a specific pod to be deleted instead."
        )
    if workload_pods(w) and not replaced_pods(w):
        return (
            f"{ref} has {workload_pods(w)} pod(s) and an update partition of {w['strategy']['partition']}: {what} would change its template "
            "but replace no pod, so it is not proposed. Ask for the partition (spec.updateStrategy.rollingUpdate.partition) to be lowered first."
        )
    return None


def rollout_effects(w: dict, not_ready: list[str] | None = None) -> tuple[list[dict], list[str]]:
    """`(risks, notes)` of rolling the pods of the workload under its own update strategy. `not_ready`: what
    `not_ready_pods` found."""
    kind = w.get("kind") or "Deployment"
    s = w.get("strategy") or {}
    risks: list[dict] = []
    notes: list[str] = []
    if kind == "Deployment":
        if s.get("type") == "Recreate":
            risks.append(
                {
                    "level": "high",
                    "message": "Strategy Recreate: every pod is stopped before the new ones start, so the "
                    "Deployment serves nothing until the new pods are ready.",
                }
            )
        else:
            notes.append(
                f"Rolling update: up to {s.get('max_surge')} extra and {s.get('max_unavailable')} unavailable pods "
                "at a time, as the Deployment's own strategy sets."
            )
    elif kind == "StatefulSet":
        notes.append(
            "A StatefulSet replaces its pods one at a time, highest ordinal first, each after the previous one is "
            "ready; each keeps its name and its PersistentVolumeClaims."
        )
        if s.get("partition"):
            notes.append(
                f"Update partition {s['partition']}: only the {replaced_pods(w)} pod(s) with the highest ordinals are replaced; the "
                f"{workload_pods(w) - replaced_pods(w)} below keep the template they have."
            )
        if not_ready:
            risks.append(
                {
                    "level": "high",
                    "message": f"Pod(s) {', '.join(not_ready)} are not ready, and under pod management OrderedReady the controller "
                    "replaces no pod while one is not: unless they recover on their own, the rollout does not start, also not "
                    "when this change is what would mend them. After it is applied, delete them; the controller makes them again from the new template.",
                }
            )
        if workload_pods(w) == 1:
            risks.append(
                {
                    "level": "critical",
                    "message": "The StatefulSet has one pod: it is stopped before its replacement starts, so the "
                    "StatefulSet serves nothing until the new pod is ready.",
                }
            )
        else:
            risks.append(
                {
                    "level": "high",
                    "message": "A StatefulSet usually runs a stateful or clustered application (a database, a broker, "
                    "a quorum service): each member is down while it is replaced, and one that is slow to rejoin "
                    "can leave the cluster short of a quorum. That cannot be checked from here.",
                }
            )
    else:
        risks.append(
            {
                "level": "high",
                "message": "A DaemonSet runs a node-level agent (networking, storage, logging, monitoring): each node "
                f"runs without it while its pod is replaced (maxUnavailable {s.get('max_unavailable')}).",
            }
        )
    return risks, notes


class RolloutRestart(ActionSpec):
    name = "rollout_restart"
    workload_kinds = governance.WORKLOAD_KINDS
    target_kinds = governance.WORKLOAD_KINDS
    prompt_line = (
        "restart every pod of the workload with a rolling restart (like kubectl rollout restart). Changes no "
        "setting. Only when the request asks for a restart of the workload; a request to restart one named pod is "
        "delete_pod."
    )
    not_asked = (
        "The request does not itself ask for a restart, so none was proposed. To have one proposed, ask for it "
        "directly, e.g. \"restart the {kind} {name} in namespace {namespace}\"."
    )

    def accepts(self, prompt):
        return policy.asks_restart(prompt)

    async def load_state(self, ctx, target):
        view = await ctx.tool("get_workload")(target["kind"], target["namespace"], target["name"])
        return {"workload": view, "not_ready": await not_ready_pods(ctx, view), **({"deployment": view} if target["kind"] == "Deployment" else {})}

    def target(self, action):
        return {"kind": action.get("workload_kind") or "Deployment", "namespace": action.get("namespace"), "name": action.get("workload")}

    # ------------------------------------------------------------ plan

    def plan(self, ctx, state, change, env):
        w = state["workload"]
        kind = w.get("kind") or "Deployment"
        ref = f"{kind} {w['namespace']}/{w['name']}"
        blocked = rollout_blocked(w, "a restart")
        if blocked:
            return None, refusal(blocked)
        pods = workload_pods(w)
        if pods < 1:
            return None, refusal(f"{ref} has no pods to restart.")

        restarted_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        risks, notes = rollout_effects(w, state.get("not_ready"))
        replaced = replaced_pods(w)
        action = {
            "action": "rollout_restart",
            "namespace": w["namespace"],
            "deployment": w["name"] if kind == "Deployment" else None,
            "workload_kind": kind,
            "workload": w["name"],
            "restarted_at": restarted_at,
        }
        facts = {
            "before": {"restarted_at": (w.get("template") or {}).get("restarted_at")},
            "after": {"restarted_at": restarted_at},
            "scale_down": False,
            "high_replicas": False,
            "new_pods": 0,
            "rolls_pods": True,
            "roll_message": f"A restart replaces {which_pods(w)}.",
            "risks": risks,
            "notes": notes,
            "changed_object": {"kind": kind, "name": w["name"], "labels": w.get("labels") or {}, "annotations": w.get("annotations") or {}},
            "rendered_changes": [],
            "nothing_to_persist": "Nothing to persist: a restart changes no setting.",
            "action_name": f"Restart {ref} ({replaced if replaced == pods else f'{replaced} of {pods}'} pod{'s' if pods != 1 else ''}, rolling)",
        }
        return (action, facts), None

    # ------------------------------------------------------------ write

    def operations(self, action):
        kind = action.get("workload_kind") or "Deployment"
        return [
            Operation(
                verb="patch",
                kind=kind,
                resource=kind,
                name=action["workload"],
                namespace=action.get("namespace"),
                body=with_uid({"spec": {"template": {"metadata": {"annotations": {RESTARTED_AT: action["restarted_at"]}}}}}, action.get("uid")),
                patch_type="merge",
            )
        ]

    def summarize(self, op, raw, action):
        template_meta = (((raw.get("spec") or {}).get("template") or {}).get("metadata") or {})
        return {**super().summarize(op, raw, action), "restarted_at": (template_meta.get("annotations") or {}).get(RESTARTED_AT)}

    def patch_action(self, proposal):
        return {
            **{k: proposal.get(k) for k in ("action", "namespace", "deployment", "workload", "restarted_at")},
            "workload_kind": proposal.get("workload_kind") or "Deployment",
            "uid": (proposal.get("snapshot") or {}).get("uid"),
        }

    # ------------------------------------------------------------ approval-time checks

    def snapshot(self, state):
        w = state["workload"]
        return {
            "uid": w.get("uid"),
            "restarted_at": (w.get("template") or {}).get("restarted_at"),
            "strategy": (w.get("strategy") or {}).get("type"),
            "revision": revision_of(w),
        }

    def drift(self, proposal, state):
        w, snapshot = state["workload"], proposal["snapshot"]
        changes = []
        if snapshot.get("uid") and w.get("uid") != snapshot.get("uid"):
            changes.append(f"{w['kind']} {w['name']} was deleted and created again")
        now = (w.get("template") or {}).get("restarted_at")
        if now != snapshot.get("restarted_at"):
            changes.append(f"it was restarted since the proposal (restartedAt is now {now})")
        if w.get("paused"):
            changes.append("it is paused now")
        if (w.get("strategy") or {}).get("type") != snapshot.get("strategy"):
            changes.append(f"its update strategy is now {(w.get('strategy') or {}).get('type')}")
        # A rollout since the proposal (image automation, a Helm upgrade, someone's change) has already replaced
        # the pods the restart was asked for. Proposals made before the revision was recorded carry none.
        if snapshot.get("revision") and revision_of(w) != snapshot["revision"]:
            changes.append(
                f"a rollout since the proposal already replaced its pods (revision {snapshot['revision']} -> "
                f"{revision_of(w)}); ask again if a restart is still needed"
            )
        return changes

    def at_target(self, action, state):
        return (state["workload"].get("template") or {}).get("restarted_at") == action["restarted_at"]

    def verify_target(self, action):
        return {"kind": "restart", "restarted_at": action["restarted_at"]}

    async def verify(self, ctx, action, proposal, before, applied_at, max_wait):
        kind = action.get("workload_kind") or "Deployment"
        if kind == "Deployment":
            return await ctx.tool("wait_rollout")(action["namespace"], action["workload"], self.verify_target(action), applied_at, max_wait)
        return await ctx.tool("wait_workload_rollout")(kind, action["namespace"], action["workload"], applied_at, max_wait)

    def base_tier(self, facts):
        return "medium"

    def changed_object(self, action, state):
        w = state["workload"]
        return {"labels": w.get("labels") or {}, "annotations": w.get("annotations") or {}}

    def lifetime_notice(self, ownership, chain):
        return (
            "A restart changes no setting, so there is nothing to keep in Git. The pod template now carries the "
            f"{RESTARTED_AT} annotation, as after kubectl rollout restart."
        )

    def lifetime_risk(self, ownership):
        return "info"
