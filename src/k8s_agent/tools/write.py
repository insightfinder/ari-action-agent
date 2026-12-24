"""The only module that changes the cluster.

Registered as four tools in configs/k8s/tools.yaml:

- `dry_run_patch` — always server-side `dryRun=All`; there is no argument
  that turns it off. `propose_change` can reach only this one, so a
  proposal can validate a change against RBAC, admission and quota
  without being able to make it.
- `patch_workload` — the real write. Only `apply_approved_change` lists
  it, so no other capability can obtain it from the tool registry at all.

- `dry_run_operations` / `execute_operations` — the same pair for a generic
  proposal's list of operations (`operations.py`): the first can
  only check and dry-run, the second is listed only on
  `apply_approved_change`.

Both typed tools run the same `Operation`s, built by the action's spec
(`k8s_agent/actions`), so what was dry-run is exactly what is applied.
Writes are never retried: a timed-out write may have been applied, and the
caller re-reads state instead of guessing. (The tool names predate verbs
other than patch; they are kept because the capability registry and its
tests pin which capability holds which.)
"""

import asyncio
import time

from common.capabilities_base import StepRefused

from .. import actions
from ..actions.base import Operation
from . import discovery, operations
from ..stepkit import untrusted_block
from .client import (
    PATCH_JSON,
    PATCH_MERGE,
    PATCH_STRATEGIC,
    api_status,
    get_client,
    kubelet_lists_pods,
    kubelet_pod,
    safe_error,
    scrub_literals,
    without_fingerprints,
)

ACTIONS = actions.ACTIONS
_PATCH_TYPES = {"merge": PATCH_MERGE, "strategic": PATCH_STRATEGIC, "json": PATCH_JSON}


async def _execute(kube, op: Operation, dry_run: bool) -> dict:
    if op.verb == "patch":
        return await kube.patch(op.kind, op.name, op.namespace, op.body, _PATCH_TYPES[op.patch_type], dry_run, op.subresource)
    if op.verb == "delete":
        return await kube.delete(op.kind, op.name, op.namespace, dry_run, preconditions=op.preconditions)
    if op.verb == "create":
        # A subresource create (an eviction) names its parent in the path; a plain create posts to the collection.
        return await kube.create(op.kind, op.namespace, op.body, dry_run, op.subresource, op.name if op.subresource else None)
    raise ValueError(f"unknown verb {op.verb!r}")


async def _run(action: dict, dry_run: bool) -> dict:
    spec = actions.get(action.get("action"))
    kube = get_client()
    execute = getattr(spec, "execute", None)
    if execute is not None:
        # A self-executing action (drain): its spec runs its own operations through _execute, re-listing pods
        # and retrying evictions a budget holds back.
        try:
            summary = await execute(action, kube, dry_run, _execute)
        except StepRefused:
            raise
        except Exception as exc:  # noqa: BLE001 — surfaced as a clean, redacted error
            raise RuntimeError(f"{'dry-run' if dry_run else 'run'} of {action.get('action')} failed: {safe_error(exc)}") from None
        return {**summary, "dry_run": dry_run}
    try:
        operations = await spec.build_operations(kube, action)
    except StepRefused:
        raise
    except Exception as exc:  # noqa: BLE001 — surfaced as a clean, redacted error
        raise RuntimeError(f"building the change failed: {safe_error(exc)}") from None
    summaries = []
    for op in operations:
        try:
            raw = await _execute(kube, op, dry_run)
        except Exception as exc:  # noqa: BLE001 — surfaced as a clean, redacted error
            what = "dry-run" if dry_run else op.verb
            raise RuntimeError(f"{what} of {op.resource} {op.namespace}/{op.name} failed: {safe_error(exc)}") from None
        summary = spec.summarize(op, raw or {}, action)
        summary["dry_run"] = dry_run
        summaries.append(summary)
    # A single-operation change keeps the flat summary every caller and artifact has always seen.
    return summaries[0] if len(summaries) == 1 else {"operations": summaries, "dry_run": dry_run}


async def dry_run_patch(action: dict) -> dict:
    return await _run(action, dry_run=True)


async def patch_workload(action: dict) -> dict:
    return await _run(action, dry_run=False)


# ---------------------------------------------------------------- generic operations


_DEPENDS = "it depends on an earlier operation of this proposal, so the API server can only check it when it runs"


def _related(earlier: dict, op: dict) -> bool:
    """Whether `op` can only be judged after `earlier` ran: the same object, the namespace it lives in, the
    definition of its kind, or a collection it belongs to."""
    if operations.same_target(earlier, op):
        return True
    if earlier["kind"] == "Namespace" and earlier.get("name") and earlier["name"] == op.get("namespace"):
        return True
    if earlier["kind"] == "CustomResourceDefinition" and op.get("unchecked"):
        return True
    return earlier["verb"] == "deletecollection" and (earlier["kind"], earlier.get("namespace")) == (op["kind"], op.get("namespace"))


async def dry_run_operations(requested: list) -> dict:
    """Check a list of generic operations and dry-run each one the API can dry-run. Never writes: there is no
    argument that turns the dry run off. Returns the exact operations (to be sealed, never shown), what people
    may see of them, each target's state now, and the facts a caller's guardrail decides on."""
    kube = get_client()
    if not isinstance(requested, list) or not requested:
        raise operations.OperationRejected(0, "there is no operation to propose")
    if len(requested) > operations.MAX_OPERATIONS:
        raise operations.OperationRejected(operations.MAX_OPERATIONS, f"one proposal holds at most {operations.MAX_OPERATIONS} operations")
    me = operations.self_identity()
    exact, shown, runs, states, targets, risks = [], [], [], [], [], []
    short: dict = {}  # each dry run's diff with its longest parts left out, for a proposal too large to hold it whole
    tier, reversible, touches, secrets = "medium", True, False, False
    for i, raw in enumerate(requested):
        op = await operations.normalize(kube, raw, i, exact)
        what = operations.label(op)
        depends = bool(op.get("unchecked")) or any(_related(e, op) for e in exact)
        try:
            state, before = await operations.observe(kube, op)
        except Exception as exc:  # noqa: BLE001 — a 4xx is the API's answer about this operation
            status = api_status(exc)
            if status is None or not 400 <= status < 500:
                raise RuntimeError(f"reading the target of {what} failed: {safe_error(exc)}") from None
            if not depends:
                raise operations.DryRunRejected(i, what, status, f"its target could not be read: {safe_error(exc)}") from None
            state, before = {"exists": False}, None
        # A change a controller reverts at once (a KEDA-generated HPA) is refused; one it overwrites later is a risk.
        owned = operations.controller_facts(op, before)
        if owned["refusal"]:
            raise operations.OperationRejected(i, owned["refusal"])
        immutable = operations.immutable_refusal(op, before)
        if immutable:
            raise operations.OperationRejected(i, immutable)
        if state.get("incomplete"):
            raise operations.OperationRejected(
                i, f"its selector matches more than {operations.MAX_COLLECTION} objects, more than one approval can be checked "
                "against; narrow the selector or delete in several steps"
            )
        run: dict = {"index": i, "summary": what}
        # A dry run is only sent where it is known to be one: not for a kind an earlier operation defines (nothing
        # serves it yet), and not to an aggregated API that does not declare dryRun (it would carry it out).
        trusted, why_not = (True, None)
        if operations.not_dry_runnable(op):
            trusted, why_not = False, operations.not_dry_runnable(op)
        elif op["verb"] not in operations.NOT_DRY_RUN_VERBS:
            trusted, why_not = (False, _DEPENDS) if op.get("unchecked") else await discovery.dry_run_supported(kube, operations.kind_of(op), op["verb"], op.get("subresource"))
        try:
            if not trusted:
                raise operations.NotDryRunnable(why_not)
            # Without fingerprints: the answer echoes what the request supplied (see operations.display).
            with without_fingerprints():
                answer = await operations.execute(kube, operations.placeholder_refs(op), dry_run=True)
        except operations.NotDryRunnable:
            run["status"] = "skipped" if op.get("unchecked") else "not_dry_runnable"
            if why_not:
                run["reason"] = why_not
            if op["verb"] == "create" and not op.get("subresource") and state.get("exists") is True and not depends:
                # What its dry run would have answered, read from the target's state alone.
                raise operations.DryRunRejected(i, what, 409, f'{op["kind"]} "{op.get("name")}" already exists (AlreadyExists)') from None
            if op["verb"] in operations.CONNECT_VERBS and state.get("exists") is False and not depends:
                raise operations.DryRunRejected(i, what, 404, f"{op['kind']} {op.get('name')} does not exist") from None
        except Exception as exc:  # noqa: BLE001
            status = api_status(exc)
            if status is None or not 400 <= status < 500:
                raise RuntimeError(f"dry-run of {what} failed: {safe_error(exc)}") from None
            if not (depends and status in (404, 409)):
                raise operations.DryRunRejected(i, what, status, safe_error(exc)) from None
            run.update(status="skipped", reason=_DEPENDS)
        else:
            run.update(status="ok", result=operations.summarize(op, answer))
            if op["verb"] in ("create", "update", "patch") and not op.get("subresource") and isinstance(answer, dict):
                run["diff"] = operations.settle_diff(operations.diff(before, answer, limit=None, chars=None), op)
                short[i] = operations.settle_diff(operations.diff(before, answer), op)
        if op["verb"] == "deletecollection":
            run.update(matched=state["matched"], count=state["count"], incomplete=state["incomplete"])
        facts = operations.risk(op)
        copied = operations.ref_facts(op, me)
        if copied["exposes"]:
            facts = {**facts, "risk_tier": operations.raise_tier(facts["risk_tier"], "high"), "reversible": False}
        template = operations.template_facts(op, before)
        if template["reasons"]:
            facts = {**facts, "risk_tier": operations.raise_tier(facts["risk_tier"], "high")}
        facts = {**facts, "reasons": [*facts["reasons"], *copied["reasons"], *template["reasons"]]}
        if owned["reasons"]:
            facts = {**facts, "risk_tier": operations.raise_tier(facts["risk_tier"], "high"), "reasons": [*facts["reasons"], *owned["reasons"]]}
        if owned["notes"]:
            facts = {**facts, "reasons": [*facts["reasons"], *owned["notes"]]}
        secrets = secrets or template["touches_secrets"]
        own = operations.touches_self(op, me) or operations.collection_touches_self(op, state, me) or copied["touches_self"]
        if own:
            facts = {**facts, "risk_tier": "critical", "reasons": [*facts["reasons"], "it changes the agent itself or reads its credentials"]}
        tier, reversible, touches = operations.raise_tier(tier, facts["risk_tier"]), reversible and facts["reversible"], touches or own
        if facts["reasons"]:
            risks.append({"level": facts["risk_tier"], "message": f"{what}: {'; '.join(facts['reasons'])}."})
        shown.append({"index": i, "summary": what, "category": operations.category(op), **operations.display(op),
                      "risk_tier": facts["risk_tier"], "reversible": facts["reversible"],
                      "touches_agent_itself": own, "touches_secrets": template["touches_secrets"], "dry_run": run["status"]})
        exact.append(op)
        runs.append(run)
        states.append({"index": i, **state})
        target = operations.target_of(op)
        if target not in targets:
            targets.append(target)
    # Everything shown is shown whole. The proposal is an A2A artifact, a Temporal payload and part of the response
    # step's prompt, so it has a size; past it the proposal is refused, never cut.
    # Counted with the operations: what rides beside them in the proposal and grows with them (each dry run's diff,
    # each target's state with the objects a selector matches, the risks).
    def measured() -> tuple:
        each = [operations.shown_size(entry) + operations.shown_size(run) + operations.shown_size(state) for entry, run, state in zip(shown, runs, states)]
        return each, sum(each) + operations.shown_size(risks) + operations.shown_size(targets)

    sizes, total = measured()
    if total > operations.MAX_SHOWN_CHARS and short:
        # The diffs repeat what the operations show whole: they are shortened (and say so) before a proposal is refused.
        for i, diff in short.items():
            runs[i]["diff"] = diff
        sizes, total = measured()
    if total > operations.MAX_SHOWN_CHARS:
        raise operations.OperationRejected(sizes.index(max(sizes)), operations.too_large_to_show(total, max(sizes)))
    notes = []
    if not me["namespace"]:
        notes.append("The agent's own namespace is not known here, so touches_agent_itself could not be decided and is false.")
    return {
        "operations": exact,
        "operations_display": shown,
        "categories": operations.categories(exact),
        "dry_run": runs,
        "targets": targets,
        "snapshot": {"targets": states},
        "risk_tier": tier,
        "reversible": reversible,
        "touches_agent_itself": touches,
        "touches_secrets": secrets,
        "risks": risks,
        "notes": notes,
    }


# How long a create waits for the object of its name that an earlier operation deleted to be gone (a pod ends its
# containers first): this and the delete's own grace period, and never longer than the second.
_GONE_SECONDS, _GONE_MAX_SECONDS = 60, 120
_GONE_POLL_SECONDS = 1.0


async def _not_gone(kube, approved: list, states: dict, i: int) -> str | None:
    """Before a create of an object an earlier operation of this list deleted: waits until that object is gone, and says
    so when it is not in time (the API would refuse the create)."""
    op, uid, grace = approved[i], None, 0
    if op["verb"] != "create" or op.get("subresource") or not op.get("name"):
        return None
    for j, earlier in enumerate(approved[:i]):
        state = states.get(j) or {}
        if earlier["verb"] == "deletecollection" and operations.same_target({**earlier, "name": op["name"]}, op):
            gone = next((m.get("uid") for m in state.get("matched") or [] if m.get("name") == op["name"]), None)
        elif earlier["verb"] == "delete" and operations.same_target(earlier, op):
            gone = state.get("uid")
        else:
            continue
        if gone:
            uid, grace = gone, (earlier.get("options") or {}).get("gracePeriodSeconds") or 0
    if not uid:
        return None
    seconds = min(_GONE_SECONDS + grace, _GONE_MAX_SECONDS)
    deadline = time.monotonic() + seconds
    while True:
        try:
            now = await kube.get_clean(operations.kind_of(op), op["name"], op.get("namespace"))
        except Exception:  # noqa: BLE001 — gone, or not readable: the API answers the create
            return None
        if (now.get("metadata") or {}).get("uid") != uid:
            return None
        if time.monotonic() >= deadline:
            return (f"the {op['kind']} {op['name']} deleted before it was still there after {seconds} seconds (it is terminating, or a "
                    "finalizer keeps it), so it could not be created again; nothing was sent for this operation")
        await asyncio.sleep(_GONE_POLL_SECONDS)


async def execute_operations(approved: list, snapshot: dict) -> dict:
    """Run approved operations in order and stop at the first that does not succeed. Nothing is retried here
    and nothing is raised once the list is entered: every operation comes back as `done`, `failed` (the API
    refused it: that one changed nothing), `unknown` (its answer was lost, or a command's end was: it may have been applied) or
    `not_run`, so the caller always learns what changed. Each operation is bound to the uid its target had when
    it was proposed, where the API can check that."""
    kube = get_client()
    states = {int(s.get("index", -1)): s for s in (snapshot or {}).get("targets") or []}
    results, stopped = [], False
    # Every secret value this run has held, for every answer and error that follows: a value resolved for one
    # operation can come back in a later one's output (a command that prints the object just written).
    known: list[str] = []
    for i, op in enumerate(approved):
        entry: dict = {"index": i, "verb": op["verb"], "summary": operations.label(op), "target": operations.target_of(op)}
        results.append(entry)
        if stopped:
            entry["outcome"] = "not_run"
            continue
        connects = op["verb"] in operations.CONNECT_VERBS
        try:
            resolved, values = await operations.resolve_refs(kube, op)
            known += values
        except Exception as exc:  # noqa: BLE001 — nothing of this operation was sent
            entry.update(outcome="failed", sent=False, error=f"a $secretRef could not be resolved: {safe_error(exc, scrub_literals(known))}")
            stopped = True
            continue
        # The pod whose own output this answers with: the target of an exec, attach, port-forward or proxy to a Pod, or
        # the pod a kubelet path through a Node's proxy names (its log, a command run in it). The kubelet's `pods` answers
        # with every pod on the node.
        kubelet = op["verb"] == "proxy" and op["kind"] == "Node"
        pod_target = (op.get("namespace"), op.get("name")) if op["kind"] == "Pod" else (kubelet_pod(op.get("path")) if kubelet else None)
        node_pods = kubelet and kubelet_lists_pods(op.get("path"))
        if connects and (pod_target or node_pods):
            # What runs in the pod can print the Secrets it mounts or has in its environment. When those cannot
            # be read, its output cannot be scrubbed of them, so nothing is sent.
            try:
                values, complete = await (kube.node_pod_secret_values(op.get("name")) if node_pods else kube.pod_secret_values(*pod_target))
                known += values
            except Exception:  # noqa: BLE001
                complete = False
            if not complete:
                entry.update(
                    outcome="failed", sent=False,
                    error=("the Secrets of the pods on this node could not all be read (or the node runs more pods, or they hold more "
                           "values, than one answer is scrubbed of), so the kubelet's answer could not be scrubbed of their values; nothing was sent to the node")
                    if node_pods else "the Secrets this pod references and those of its namespace could not all be read (or hold more values "
                    "than one answer is scrubbed of), so what it prints could not be scrubbed of their values; nothing was sent to the pod",
                )
                stopped = True
                continue
        elif connects and op.get("namespace"):
            # A Service: the pods behind it are in its namespace. (A Node's other paths serve no pod's output; the patterns
            # still apply.)
            try:
                known += await kube.namespace_secret_values(op["namespace"])
            except Exception:  # noqa: BLE001 — best effort
                pass
        scrub = scrub_literals(known)
        state = states.get(i) or {}
        # An object an earlier operation of this list deleted or created is no longer the one the snapshot saw.
        remade = any(operations.same_target(e, op) and e["verb"] in ("create", "delete") for e in approved[:i])
        approved_uid = state.get("uid") if state.get("exists") and not remade else None
        try:
            bound = await operations.bind(kube, resolved, approved_uid)
        except Exception as exc:  # noqa: BLE001 — nothing of this operation was sent
            entry.update(outcome="failed", sent=False, error=str(exc) if isinstance(exc, operations.Replaced) else f"its target could not be read: {safe_error(exc, scrub)}")
            stopped = True
            continue
        waited = await _not_gone(kube, approved, states, i)
        if waited:
            entry.update(outcome="failed", sent=False, error=waited)
            stopped = True
            continue
        # A deletecollection whose every match was recorded by name and uid deletes exactly those, one by one.
        matched = state.get("matched") or []
        per_object = (op["verb"] == "deletecollection" and not state.get("incomplete") and state.get("count") == len(matched)
                      and len(matched) <= operations.MAX_MATCHED and all(m.get("uid") and m.get("name") for m in matched))
        try:
            if per_object:
                answer = await operations.delete_matched(kube, bound, matched, scrub=scrub)
            else:
                answer = await operations.execute(kube, bound, dry_run=False, scrub=scrub)
        except Exception as exc:  # noqa: BLE001 — reported, never raised: earlier operations may have changed things
            status = api_status(exc)
            # A redirect is not followed: the API server did not carry the request out either.
            refused = status is not None and 300 <= status < 500 and status != 408
            if op["verb"] == "proxy" and status:
                # Any HTTP answer to a proxied request may be the backend's own: the request reached it, whatever
                # it answered, and the answer is the backend's text, not the API server's.
                entry.update(outcome="failed", sent=True, error=untrusted_block(safe_error(exc, scrub), message=True))
            else:
                # A refusal of a write that sets a hidden value is reported in one text for every 409 and 422.
                uniform = refused and status in (409, 422) and operations.sets_hidden_values(op)
                entry.update(outcome="failed" if refused else "unknown", sent=not refused,
                             error=operations.HIDDEN_VALUE_REFUSED if uniform else safe_error(exc, scrub))
                if refused and approved_uid and status in (409, 422):
                    # The uid binding's own refusal reads "the server rejected our request" or "field is
                    # immutable": say what it means when the object is in fact another one now.
                    try:
                        now, _ = await operations.observe(kube, op)
                    except Exception:  # noqa: BLE001 — the API's own words stay
                        now = {}
                    if now.get("exists") is False or (now.get("uid") and now["uid"] != approved_uid):
                        entry["error"] = (
                            f"{op['kind']} {op.get('name')} is not the object that was approved any more (it was deleted"
                            + (" and created again" if now.get("exists") else "") + f"); nothing was changed. API answer: {entry['error']}"
                        )
            stopped = True
        else:
            entry.update(sent=True, result=operations.summarize(op, answer))
            # An attach has no end of its own: it is watched for its time and closed, which is not a failure.
            ran_badly = (op["verb"] == "exec" and bool(answer.get("timed_out"))) or (op["verb"] in ("exec", "attach") and answer.get("exit_code") not in (0, None))
            # A port-forward the kubelet could not connect (nothing listening on the port) reports it on its error channel.
            forward_failed = op["verb"] == "portforward" and bool(answer.get("error"))
            command = op["verb"] in ("exec", "attach")
            # The API server ended the stream with an error in place of an exit code (the command could not be started).
            broken = answer.get("error") if command else None
            # The stream ended before it said how the command did.
            lost = command and not broken and answer.get("exit_code") is None and not (answer.get("timed_out") or answer.get("truncated"))
            entry["outcome"] = "failed" if ran_badly or forward_failed or broken else ("unknown" if lost else "done")
            if broken:
                entry["error"] = f"the {op['verb']} ended without an exit code: {broken}"
                stopped = True
            elif lost:
                entry["error"] = f"the connection of the {op['verb']} ended before the API server said how it ended, so whether the command ran to its end is not known"
                stopped = True
            elif forward_failed:
                entry["error"] = f"the port-forward failed: {answer['error']}"
                stopped = True
            elif ran_badly:
                entry["error"] = "the command timed out" if answer.get("timed_out") else f"the command exited with code {answer.get('exit_code')}"
                stopped = True
        if op["kind"] == "CustomResourceDefinition":
            discovery.forget(kube)
    return {"operations": results}
