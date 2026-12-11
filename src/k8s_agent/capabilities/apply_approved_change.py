"""The only capability that changes the cluster — and only a change a
person approved.

Two independent gates, the same shape as the oncall kind's `publish_pr`:

1. `ctx.confirmed` is set only by `plan_task`'s confirmation bypass, after
   the A2A executor matched a structured `confirm_pending_action` id
   against this task's own `pending_action` artifact. The planner's JSON
   cannot set it, so no plan can schedule this step into running.
2. The params must be a complete proposal this kind made (known action,
   id, snapshot). A confirmation of anything else fails here.

Before writing, the target is re-read and compared with the snapshot taken
at proposal time: the approval window is hours long, and approving "scale
from 3 to 5" means nothing once someone else has already changed it. Each
action compares the fields its change depends on (`drift` in its spec:
the object's uid, replicas, a container's resources, the autoscaler's
identity and bounds, a rollout since a proposed restart, a pod's
readiness, a PVC's size and StorageClass, ...); any difference refuses
the change and asks for a fresh proposal. A proposal older than
`options.proposal_max_age_hours` (default 24) is refused the same way:
its risks and capacity estimate were read from a cluster that has moved on.

The write happens at most once. A retried attempt (the worker restarted,
or a read failed, after the patch landed) finds the cluster already at the
approved values and skips straight to verification instead of refusing or
writing again. A write call that errored is judged by re-reading the target
(`_after_write_error`): not in place, a delete is refused rather than retried;
in place, its field owner decides as below. On the first attempt nothing of this step's own can
have been written, so a target already holding the approved result (a pod
already gone, replicas already at the number, a PVC already that size) was
put there by someone else: refused, never reported as this agent's change.
A later attempt asks the cluster who set it: the fields a patch changes (`written_fields`) record their field
manager, and only fields this agent's manager owns count as its own write;
set by any other manager they are refused the same way, and with no owner on
record they are refused as undecidable. A delete leaves no such record, so a
retried delete still counts an already-gone pod as its own; for it a failure
before the DELETE is sent is not retried (`retry_before_write`), so only a
lost worker reaches that retry. Refusals raise
`StepRefused`, which is never retried: a
retry would find the same state, or one a refusal seconds earlier ruled
out, and act on it. Once the patch is in, nothing below it may turn the
run into "nothing was executed": a verification that cannot finish is
reported as `verification_unavailable` with the change applied. The
outcome is otherwise verified from cluster state (tools/rollout.py), never
assumed from the API's acknowledgement.

A proposal of sealed operations (a generic `kube_operations` one, or a
typed action planned as operations, `actions/planned.py`; which one is
decided by the action and its target's kind, never by the fields that came
back) passes the same two gates and the same age limit, then runs in
`kube_operations.apply`:
it may have no namespace (a cluster-scoped target) and several targets, and
what is executed is only what its sealed operations hold. Its re-check, its
"never retry once a write was sent" rule and its `partially_applied` result
are described there.
"""

import re

from datetime import datetime, timedelta, timezone

from common.capabilities_base import StepContext, StepRefused

from .. import actions
from ..actions import kube_operations
from ..actions.base import CLUSTER_SCOPED, artifact_int as _int, target_of
from ..stepkit import approval_of, finish, options, scrubbed_errors
from ..tools import governance, persistence, sealing
from ..tools.client import FIELD_MANAGER, MASK
from ..tools.redact import REDACTED

_VERIFY_MARGIN_SECONDS = 60
_DEFAULT_STEP_SECONDS = 900
DEFAULT_PROPOSAL_MAX_AGE_HOURS = 24.0
# How tools/client.safe_error writes an API error that says the object was not there, or not the one named.
_NOT_THERE = re.compile(r"\bHTTP (404|409)\b")


def _require_confirmed(ctx: StepContext) -> dict:
    if not ctx.confirmed:
        raise StepRefused(
            "apply_approved_change: refusing to change the cluster without an approved proposal. This step runs "
            "only from a confirmed propose_change pending_action (plan_task's confirmation bypass); it is never "
            "something a plan should schedule directly."
        )
    params = ctx.params
    if _sealed(params):
        # Cluster-scoped targets have no namespace, and there may be several: what identifies this proposal is
        # its id and its sealed operations, which `kube_operations.apply` opens and checks.
        kube_operations.require_sealed(params)
        return params
    target = target_of(params)
    missing = [k for k in ("id", "action", "snapshot") if not params.get(k)]
    # A node has no namespace.
    missing += [f"target {k}" for k in ("kind", "namespace", "name") if not target.get(k) and not (k == "namespace" and target.get("kind") in CLUSTER_SCOPED)]
    if not actions.known(params.get("action")) or missing:
        raise StepRefused(
            f"apply_approved_change: the confirmed proposal is not one this agent made (action="
            f"{params.get('action')!r}, missing fields: {missing or 'none'}). Ask again and a fresh one is proposed."
        )
    return params


def _proposed_at(proposal: dict) -> datetime | None:
    if not proposal.get("created_at"):
        return None
    try:
        return datetime.fromisoformat(str(proposal.get("created_at")).replace("Z", "+00:00"))
    except ValueError:
        return None


def _max_age_hours(ctx: StepContext) -> float | None:
    """`options.proposal_max_age_hours`; 0 or less turns the limit off."""
    raw = options(ctx).get("proposal_max_age_hours")
    try:
        hours = DEFAULT_PROPOSAL_MAX_AGE_HOURS if raw is None or isinstance(raw, bool) else float(raw)
    except (TypeError, ValueError):
        hours = DEFAULT_PROPOSAL_MAX_AGE_HOURS
    return hours if hours > 0 else None


def _too_old(ctx: StepContext, proposal: dict) -> str | None:
    hours = _max_age_hours(ctx)
    if hours is None:
        return None
    made = _proposed_at(proposal)
    if made is None:
        # Every proposal records when it was made; one whose time is missing or unreadable cannot be shown to be
        # recent, so the age limit is not silently skipped.
        return (
            "apply_approved_change: this proposal does not say when it was made, so whether it is still recent "
            "cannot be told. Nothing was changed. Ask again so a fresh proposal reflects the current state."
        )
    if made.tzinfo is None:
        made = made.replace(tzinfo=timezone.utc)
    age = datetime.now(timezone.utc) - made
    if age <= timedelta(hours=hours):
        return None
    return (
        f"apply_approved_change: this proposal was made {_duration(age.total_seconds())} ago, more than the "
        f"{_duration(hours * 3600)} an approval stays valid; its risks and estimates describe the cluster as it "
        "was then. Nothing was changed. Ask again so a fresh proposal reflects the current state."
    )


def _duration(seconds: float) -> str:
    """A length of time as people say it: "40 seconds", "12 minutes", "24 hours", "25.5 hours", "3 days"."""
    for limit, size, unit in ((90, 1, "second"), (90 * 60, 60, "minute"), (48 * 3600, 3600, "hour"), (None, 86400, "day")):
        if limit is None or seconds < limit:
            amount = round(seconds / size, 0 if size < 3600 else 1)
            text = f"{amount:g}"
            return f"{text} {unit}" + ("" if text == "1" else "s")
    raise AssertionError("unreachable")


async def _before_write(ctx: StepContext, spec, proposal: dict, target: dict):
    """Everything before the write: the action, the re-read state and its drift, and whether an earlier attempt
    already wrote it (`already`, `writer`). Refusals raise `StepRefused`; anything else is a failure before the
    change was sent."""
    namespace = target["namespace"]
    action = spec.patch_action(proposal)

    state = await spec.load_apply_state(ctx, target, proposal)
    drift = spec.drift(proposal, state)
    # The approved result already in place. From the second attempt on, the earlier attempt may have written it
    # (the worker was lost after the write): verify instead of refusing or writing again. On the first attempt
    # nothing of this step's own has run, so someone else put it there and this agent did nothing: refused.
    at_target = bool(drift) and spec.at_target(action, state)
    # Who set the approved values, from the fields' managers: "agent", "other", "unknown", or None when the
    # action leaves no record (then the attempt number alone decides).
    writer, unread = await _writer(ctx, spec, action, proposal) if at_target and ctx.attempt != 1 else (None, None)
    already = at_target and ctx.attempt != 1 and writer in (None, "agent")
    if drift and not already:
        if writer in ("unknown", "unreadable"):
            why = (
                "the cluster records no field manager for it"
                if writer == "unknown"
                else f"who set it could not be read ({unread})"
            )
            raise StepRefused(
                f"apply_approved_change: {target['kind']} {(namespace + '/') if namespace else ''}{target['name']} already holds what was approved ("
                + "; ".join(drift)
                + f"), but {why}, so this agent cannot tell its own earlier attempt from someone else's change and "
                "does not report it as applied. Check the object before asking again."
            )
        done_elsewhere = "; it already holds what was approved, done by someone else, not this agent" if at_target else ""
        raise StepRefused(
            "apply_approved_change: the cluster changed after this proposal was made ("
            + "; ".join(drift)
            + done_elsewhere
            + "). Nothing was changed. Ask again so a fresh proposal reflects the current state."
        )

    # Too old to write, but not too old to verify what an earlier attempt of this step already wrote.
    stale = None if already else _too_old(ctx, proposal)
    if stale:
        raise StepRefused(stale)
    return action, state, state.get("deployment") or {}, drift, already, writer


def _marked(value, path: str = "") -> str | None:
    """Where `value` holds a redaction or mask marker instead of the value that was there, or None."""
    if isinstance(value, str):
        return (path or "a value") if REDACTED in value or MASK.search(value) else None
    if isinstance(value, dict):
        return next((found for key, item in value.items() if (found := _marked(item, f"{path}.{key}" if path else str(key)))), None)
    if isinstance(value, (list, tuple)):
        return next((found for i, item in enumerate(value) if (found := _marked(item, f"{path}[{i}]"))), None)
    return None


def _exact(proposal: dict, spec) -> dict:
    """The confirmed typed proposal with the values it executes and is checked against as they were planned. The
    confirmed copy was shown to people and travelled through redaction, which can alter a value (an image whose
    name reads as a key and its value), so on a worker with a sealing key only the plan sealed under the
    proposal's id is used, and a proposal without its own seal is refused. Without a key the copy is all there
    is: it is used only when nothing in what it executes or compares was replaced by a marker."""
    again = "Nothing was changed. Ask again and a fresh proposal is made."
    if not sealing.available():
        if proposal.get("sealed_action"):
            raise StepRefused(
                f"apply_approved_change: this proposal's plan is sealed and this worker has no sealing key ({sealing.KEY_ENV}) "
                f"to open it. {again}"
            )
        marked = _marked({"action": spec.patch_action(proposal), "snapshot": proposal.get("snapshot")})
        if marked:
            raise StepRefused(
                f"apply_approved_change: the confirmed proposal holds a redacted value where the change needs the real one "
                f"({marked}), and this worker has no sealing key ({sealing.KEY_ENV}) that would have carried it intact. {again}"
            )
        return proposal
    try:
        plan = sealing.unseal(proposal.get("sealed_action"), proposal.get("id"), proposal.get("action_digest"))
    except (sealing.SealBroken, sealing.SealingUnavailable) as exc:
        raise StepRefused(f"apply_approved_change: {exc}. {again}") from None
    planned = plan.get("action") if isinstance(plan.get("action"), dict) else {}
    shown = {k: target_of(proposal).get(k) for k in ("kind", "namespace", "name")}
    sealed_target = {k: (plan.get("target") or {}).get(k) for k in ("kind", "namespace", "name")}
    if plan.get("id") != proposal.get("id") or planned.get("action") != proposal.get("action") or shown != sealed_target:
        raise StepRefused(
            "apply_approved_change: the action or target shown in the confirmed proposal is not the one its sealed plan "
            f"holds, so what was approved is not what would run. {again}"
        )
    if plan.get("created_at") != proposal.get("created_at"):
        raise StepRefused(f"apply_approved_change: the confirmed proposal's created_at is not the one it was sealed with. {again}")
    return {**proposal, **planned, "snapshot": plan.get("snapshot"), "target": plan.get("target"), "created_at": plan.get("created_at")}


# Actions whose result, found in place by a retried attempt, shows nothing of who made it: a deleted pod records
# nobody, and a Deployment rolled back to a revision looks the same whoever rolled it back (the fields a rollback
# leaves unchanged keep their earlier owners, so the field managers do not decide it either). Such a retry does
# not claim the change; the text says what could not be told.
_UNPROVABLE_RETRY = {
    "delete_pod": "a deleted pod records nobody, so whether this agent's earlier attempt or someone else deleted it cannot be told",
    "rollout_undo": "a rollback leaves no mark of who made it, so whether this agent's earlier attempt or someone else rolled it back cannot be told",
}


def _unknown_retry(ctx: StepContext, spec, proposal: dict, target: dict, drift: list[str]) -> dict:
    """The result of a retried attempt that finds the approved result in place and cannot show it was its own:
    nothing is sent again and nothing is claimed. `partially_applied`, with the one operation `unknown` and what was
    found (`now`), as a retried proposal of sealed operations reports it."""
    why = (
        f"An earlier attempt of this step may have sent the change before its worker was lost, and the cluster now holds "
        f"what was approved ({'; '.join(drift)}), but {_UNPROVABLE_RETRY[proposal['action']]}. Nothing was sent again. "
        "Check the object before asking again."
    )
    verification = {"status": "partially_applied", "detail": why}
    action_result = {
        "proposal_id": proposal["id"],
        "action": proposal["action"],
        "action_name": proposal.get("action_name"),
        # Something may have been sent: a consumer that reads `ran` as "nothing happened" when false must not see false.
        "ran": True,
        "namespace": target["namespace"],
        "deployment": proposal.get("deployment"),
        "target": target,
        "kubernetes_change": True,
        "operations": [{"index": 0, "verb": spec.verbs[0], "target": target, "outcome": "unknown", "now": drift}],
        "applied": {"done": 0, "failed": 0, "unknown": 1, "not_run": 0},
        "requested": proposal.get("requested"),
        "clamped": proposal.get("clamped") or [],
        "status": "partially_applied",
        "verification": verification,
        "executed_at": datetime.now(timezone.utc).isoformat(),
    }
    approval = approval_of(ctx, proposal["id"])
    if approval:
        action_result["approval"] = approval
    return finish({"action_result": action_result})


def _sealed(proposal: dict) -> bool:
    """Whether a confirmed proposal is one of sealed operations: a generic one, or a typed action planned as operations
    for its target's kind (`planned.PlannedAction`). Decided by the action, never by which fields came back with the
    confirmation: one stripped of its seal is refused, not applied another way."""
    if proposal.get("action") == kube_operations.NAME:
        return True
    spec = actions.REGISTRY.get(proposal.get("action"))
    return spec is not None and spec.planned_for(target_of(proposal).get("kind"))


@scrubbed_errors
async def run(ctx: StepContext) -> dict:
    proposal = _require_confirmed(ctx)
    if proposal["action"] == kube_operations.NAME:
        return await kube_operations.apply(ctx, proposal, _too_old)
    spec = actions.get(proposal["action"])
    if _sealed(proposal):
        return await kube_operations.apply(ctx, proposal, _too_old, spec)
    proposal = _exact(proposal, spec)
    target = target_of(proposal)
    namespace = target["namespace"]
    # A target kind the action does not take is not applied.
    if target["kind"] not in spec.target_kinds:
        raise StepRefused(
            f"apply_approved_change: this agent does not change a {target['kind']} with {proposal['action']}. "
            "Nothing was changed."
        )
    try:
        action, state, dep, drift, already, writer = await _before_write(ctx, spec, proposal, target)
    except StepRefused:
        raise
    except Exception as exc:  # noqa: BLE001 — nothing was sent yet; whether to retry is the action's call
        if spec.retry_before_write:
            raise
        raise StepRefused(
            f"apply_approved_change: this step failed before its change was sent ({type(exc).__name__}: {exc}). "
            "Nothing was changed. It is not retried: a retry that found the change in place could not tell this "
            "agent's own work from someone else's. Ask again."
        ) from None

    if already and proposal["action"] in _UNPROVABLE_RETRY:
        return _unknown_retry(ctx, spec, proposal, target, drift)

    # Second precision on pod creation timestamps: back off a little so pods
    # created by this very patch are never mistaken for older ones.
    applied_at = (datetime.now(timezone.utc) - timedelta(seconds=2)).replace(microsecond=0)
    # The state this attempt's write starts from (None when an earlier attempt already wrote it): a verifier
    # that expects one container restart counts it from here.
    before_write = None if already else state
    if already:
        # An earlier attempt of this step put the approved values in place: its field manager owns them (or, for
        # a delete, which leaves no owner, the pod is gone).
        applied = {
            "already_at_target": True,
            "note": "the cluster already held the approved values; nothing was written again",
            # What differs from the proposal's snapshot: this step's own earlier write.
            "changed_since_proposal": drift,
        }
        if writer == "agent":
            applied["field_manager"] = FIELD_MANAGER
        # When it was written is unknown here, but not before the proposal: pods from before it (often the
        # very crash loop this change fixes) must not be judged as the change's own.
        applied_at = _proposed_at(proposal)
    else:
        try:
            applied = await ctx.tool("patch_workload")(action)
        except Exception as exc:  # noqa: BLE001 — the API may have applied it before the call failed
            applied = await _after_write_error(ctx, spec, action, proposal, target, exc)
            state = applied.pop("_state")
            dep = state.get("deployment") or dep
    # A write that takes time of its own (a drain retries evictions a budget holds back for minutes) leaves that
    # much less of the step for the verification.
    write_seconds = max(0.0, (datetime.now(timezone.utc) - applied_at).total_seconds()) if not already else 0.0

    try:
        budget = (ctx.step_deadline_seconds or _DEFAULT_STEP_SECONDS) - _VERIFY_MARGIN_SECONDS - write_seconds
        max_wait = max(30, min((dep.get("progress_deadline_seconds") or 600) + 60, budget))
        verification = await spec.verify(
            ctx, action, proposal, before_write, applied_at.isoformat() if applied_at else None, max_wait
        )
    except Exception as exc:  # noqa: BLE001 — the change is in; say so, whatever verification hit
        verification = {
            "status": "verification_unavailable",
            "detail": f"The change was applied, but its rollout could not be checked: {type(exc).__name__}: {exc}",
        }
    if action["action"] == "set_autoscaler_bounds" and verification.get("status") == "succeeded":
        verification = await _check_bounds_held(ctx, action, verification)

    try:
        changed = spec.changed_object(action, state)
        chain = await ctx.tool("get_flux_chain")(changed["labels"], changed["annotations"])
        proposed = proposal.get("persistence") or {}
        hint = persistence.build_hint(
            chain,
            proposed.get("changes") or [],
            outcome=verification.get("status"),
            nothing_to_persist=proposed.get("reason") if proposed.get("needed") is False else None,
        )
        drift_notice = spec.lifetime_notice(chain.get("ownership") or {}, chain)
    except Exception as exc:  # noqa: BLE001 — supporting information only
        hint = {"available": False, "note": f"The GitOps chain could not be read: {type(exc).__name__}: {exc}"}
        drift_notice = None

    action_result = {
        "proposal_id": proposal["id"],
        "action": proposal["action"],
        "action_name": proposal.get("action_name"),
        # Read by UIE (on-call Slack summary, incident record) as "this action ran". Every path that
        # reaches here has the change in place.
        "ran": True,
        "namespace": namespace,
        "deployment": proposal.get("deployment"),
        # The object changed, for any kind, and a marker a consumer can key on instead of a list of action names
        # (docs/K8S_AGENT_INTERFACE.md).
        "target": target,
        "kubernetes_change": True,
        "applied": applied,
        "requested": proposal.get("requested"),
        "clamped": proposal.get("clamped") or [],
        "status": verification.get("status"),
        "verification": verification,
        "drift_notice": drift_notice,
        "persistence": hint,
        "executed_at": datetime.now(timezone.utc).isoformat(),
    }
    approval = approval_of(ctx, proposal["id"])
    if approval:
        # Only with signed approvals on: who approved it, and the approval token's id.
        action_result["approval"] = approval
    return finish({"action_result": action_result})


async def _after_write_error(ctx: StepContext, spec, action: dict, proposal: dict, target: dict, exc: Exception) -> dict:
    """What a write that raised did, from the target re-read after it: `applied` (with the re-read state under
    `_state`) when the approved values are in place and nothing says someone else set them; otherwise the step
    ends here.

    - Not in place: the write did not land. A spec that can be retried before its write re-raises (a retry finds
      the same state and writes, or reads who set it). One that leaves no owner to read (a delete) is refused:
      a retry finding the pod gone could not tell this agent's delete from someone else's.
    - In place after "not there" (404) or "not that object" (409, a uid precondition) on the first attempt, or
      with the fields owned by another manager: someone else got there between the re-check and the write.
    - In place with no owner on record for a field this write sets: undecidable, refused as the retry path
      refuses it.
    - In place, owned by this agent (or nothing records an owner, a delete, or the owners could not be read):
      the write's own error is kept beside the outcome (`applied_despite_error`)."""
    ref = f"{target['kind']} {target['namespace']}/{target['name']}" if target.get("namespace") else f"{target['kind']} {target['name']}"
    try:
        state = await spec.load_apply_state(ctx, target, proposal)
    except Exception as reread:  # noqa: BLE001
        if spec.retry_before_write:
            raise exc from None
        raise StepRefused(
            f"apply_approved_change: the {ref} write failed ({exc}) and what it did could not be read afterwards "
            f"({type(reread).__name__}: {reread}). It is not retried: a retry could not tell this agent's own work "
            "from someone else's. Check the object before asking again."
        ) from None
    if not spec.at_target(action, state):
        if spec.retry_before_write:
            raise exc
        raise StepRefused(
            f"apply_approved_change: the {ref} write failed ({exc}) and the object was still as it was right after. "
            "It is not retried: a retry could not tell this agent's own work from someone else's. Ask again."
        ) from None
    if ctx.attempt == 1 and _NOT_THERE.search(str(exc)):
        writer = "other"
    else:
        writer = (await _writer(ctx, spec, action, proposal))[0]
    if writer == "other":
        raise StepRefused(
            f"apply_approved_change: {ref} had already been changed by someone else when this agent's write "
            f"reached the API ({exc}). Nothing was changed by this agent."
        ) from None
    if writer == "unknown":
        raise StepRefused(
            f"apply_approved_change: the {ref} write failed ({exc}); the object now holds what was approved, but the "
            "cluster records no field manager for it, so this agent cannot tell its own write from someone else's "
            "and does not report it as applied. Check the object before asking again."
        ) from None
    return {"applied_despite_error": f"{type(exc).__name__}: {exc}", "_state": state}


async def _writer(ctx: StepContext, spec, action: dict, proposal: dict) -> tuple[str | None, str | None]:
    """Who set the fields this change writes, now holding the approved values, and the read error if any:
    "agent" when this agent's field manager is among the owners of every one of them, "other" when some field
    is owned only by other managers, "unknown" when one has no owner on record, "unreadable" when the object
    could not be read; None when the action leaves no such record (`written_fields`)."""
    fields = spec.written_fields(action, proposal)
    if not fields or not fields.get("paths"):
        return None, None
    try:
        found = await ctx.tool("get_field_owners")(fields["kind"], fields["namespace"], fields["name"], fields["paths"])
    except Exception as exc:  # noqa: BLE001 — reads already retry transient errors; this one is reported
        return "unreadable", f"{type(exc).__name__}: {exc}"
    owners = (found or {}).get("owners") or []
    if len(owners) != len(fields["paths"]) or any(not names for names in owners):
        return "unknown", None
    return ("agent" if all(FIELD_MANAGER in names for names in owners) else "other"), None


async def _check_bounds_held(ctx: StepContext, action: dict, verification: dict) -> dict:
    """The autoscaler still holds the approved bounds after the wait (a GitOps reconcile may have reverted it)."""
    try:
        autoscaler = await ctx.tool("find_autoscaler")(action["namespace"], action["deployment"])
    except Exception as exc:  # noqa: BLE001
        return {**verification, "note": f"The autoscaler could not be re-read: {type(exc).__name__}: {exc}"}
    fingerprint = governance.autoscaler_fingerprint(autoscaler) or {}
    reverted = {
        bound: _int(fingerprint.get(bound))
        for bound in ("min", "max")
        if action.get(bound) is not None and _int(fingerprint.get(bound)) != action[bound]
    }
    if not reverted:
        return verification
    return {
        **verification,
        "status": "reverted",
        "detail": (
            f"The autoscaler's bounds were changed back after the change was applied (now {reverted}); "
            "something that manages it, most likely a GitOps reconcile, restored its own values."
        ),
    }
