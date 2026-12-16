"""Flux actions: `flux_reconcile`, `flux_suspend` and `flux_resume`, on a HelmRelease, a Kustomization or a Flux source
(GitRepository, HelmRepository, HelmChart, OCIRepository, Bucket), at whatever API version the cluster serves.
Each writes what the flux CLI writes (cmd/flux/reconcile.go, suspend.go, resume.go in fluxcd/flux2) through a
merge patch bound to the object's uid.

- Reconcile sets `reconcile.fluxcd.io/requestedAt` to a token fixed when the proposal is made (an RFC 3339
  timestamp, as the CLI writes); for a HelmRelease, `--force` also sets `reconcile.fluxcd.io/forceAt` and `--reset`
  `reconcile.fluxcd.io/resetAt` to the same token (the controller acts on them only when they equal requestedAt).
  The flags are read from the request's words by code (`policy.flux_reconcile_flags`). `--with-source` (a
  HelmRelease, a Kustomization or a HelmChart) first reconciles its source chain the way the CLI follows it: a
  HelmRelease's HelmChart (and that chart's own source) or its chartRef OCIRepository, a Kustomization's
  sourceRef, a HelmChart's sourceRef. Each link is requested and waited for (up to `SOURCE_WAIT_SECONDS`) before
  the next; a link that fails or is not handled in time stops the chain there, as in the CLI, and the result is
  `partially_applied`. A suspended object, or a HelmRepository of type oci (no controller reconciles it), is
  refused as ineffective.
- Suspend sets `spec.suspend: true`. Resume sets `spec.suspend: false` and also requests a reconcile with a token.
  The CLI's resume of these kinds sets only spec.suspend (their controllers reconcile on the change of spec);
  the token lets the verification tell that the controller acted on this resume.
- Verified from the object's status (`tools/flux.wait_flux`): a request is over when `status.lastHandledReconcileAt`
  equals the token and the status is for the current generation; the Ready condition then says succeeded or
  failed (its message, fenced). A suspend is verified by holding.
- Risks: suspending a Kustomization or HelmRelease that manages many objects (its status.inventory) or the agent
  itself is `high`; resuming one is `medium` with what is pending, when the status shows it (a newer source
  revision than the one applied, a spec changed since the last reconcile); a Kustomization with prune that
  applies a pending revision is `high` (objects removed from the source are deleted); a forced Helm upgrade is
  `high`. Reconciling or resuming a source is rated by what uses it (`_users`): its new revision is applied there at
  once, so it is `medium`, and `high` when one of them prunes.
- A retried step proves its own write by the token (no one else can have written it), so reconcile and resume
  leave no field owner to read. Suspend has no token: as for a pod delete, a failure before its write is sent is
  not retried (`retry_before_write`), and a retry after a lost worker counts a suspended object as its own.
"""

import asyncio
import time
from datetime import datetime, timezone

from ..stepkit import cluster_message, refusal
from ..tools import discovery, operations, policy, rollout
from ..tools import flux as fluxtools
from ..tools.client import safe_error
from .base import ActionSpec, artifact_int

# How long a source of the chain may take to be handled before the chain stops.
SOURCE_WAIT_SECONDS = 120
# A Kustomization or HelmRelease managing at least this many objects makes its suspension a high risk.
MANY_OBJECTS = 20
_SOURCE_OF = {
    "HelmRelease": ("HelmChart", "OCIRepository"),
    "Kustomization": ("GitRepository", "OCIRepository", "Bucket"),
    "HelmChart": ("HelmRepository", "GitRepository", "Bucket"),
}


def _ref(view: dict) -> str:
    return f"{view['kind']} {view['namespace']}/{view['name']}"


def _target_ref(view: dict) -> dict:
    return {"apiVersion": view["api_version"], "kind": view["kind"], "namespace": view["namespace"], "name": view["name"]}


def _uid(uid: str | None) -> dict:
    """The uid binding of a patch: the API server applies it only to the object with that uid. None before the uid
    is known (the dry run at proposal time)."""
    return {"uid": uid} if uid else {}


def new_token() -> str:
    """A reconcile request token: the time it is made, to the microsecond, as the flux CLI writes one."""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


async def _links(ctx, view: dict) -> list[dict]:
    """The source chain of a HelmRelease, Kustomization or HelmChart in the order the flux CLI reconciles it
    (deepest first): `{kind, namespace, name, view}`, `view` None when the source does not exist or is of a kind
    the CLI does not reconcile (`unsupported` set)."""
    links: list[dict] = []
    current = view
    while current and current.get("source_ref") and current["kind"] in _SOURCE_OF:
        ref = current["source_ref"]
        link = {"kind": ref.get("kind"), "namespace": ref.get("namespace"), "name": ref.get("name"), "view": None}
        if ref.get("kind") not in _SOURCE_OF[current["kind"]]:
            link["unsupported"] = True
            links.insert(0, link)
            break
        link["view"] = await ctx.tool("get_flux_object")(ref["kind"], ref["namespace"], ref["name"])
        links.insert(0, link)
        # Only a HelmChart has a source of its own to follow.
        current = link["view"] if ref["kind"] == "HelmChart" else None
    return links


def _same_revision(artifact: str, revisions: dict) -> bool:
    """Whether what was applied (`revisions`) is the source's `artifact` revision. An OCIRepository's is
    "<tag>@sha256:<digest>"; helm-controller records the chart's own version with the start of that digest after a "+"
    ("6.5.0+0123456789ab"), and the whole digest beside it."""
    applied = revisions.get("applied")
    if artifact == applied:
        return True
    digest = artifact.partition("@")[2]
    if not digest:
        return False
    if digest == revisions.get("applied_digest"):
        return True
    recorded = str(applied or "").partition("+")[2].rpartition(".")[2]
    return len(recorded) >= 12 and digest.partition(":")[2].startswith(recorded)


async def _users(ctx, view: dict) -> tuple[list[dict], bool]:
    """`(users, all read)`: the Kustomizations and HelmReleases that apply what this source brings (a HelmRelease also
    through its HelmChart), each as its view; a suspended one applies nothing and is left out."""
    read_all = True
    views: dict[str, list[dict]] = {}
    for kind in ("Kustomization", "HelmRelease", "HelmChart"):
        group, plural = fluxtools.FLUX_KINDS[kind]
        answer = await ctx.tool("list_objects")({"kind": f"{plural}.{group}"})
        # A kind the cluster does not serve has no objects; one that could not be read may have some.
        read_all = read_all and not answer.get("incomplete") and ("error" not in answer or "HTTP" not in str(answer["error"]))
        views[kind] = [fluxtools.flux_view(kind, "", obj) for obj in answer.get("items") or []]

    def uses(user: dict, source: dict) -> bool:
        ref = user.get("source_ref") or {}
        return (ref.get("kind"), ref.get("namespace"), ref.get("name")) == (source["kind"], source["namespace"], source["name"])

    sources = [view, *(chart for chart in views["HelmChart"] if uses(chart, view) and not chart["suspend"])]
    return [u for kind in ("Kustomization", "HelmRelease") for u in views[kind] if not u["suspend"] and any(uses(u, s) for s in sources)], read_all


def _source_risks(users: list[dict], read_all: bool) -> tuple[str, bool, list[dict]]:
    """`(tier, reversible, risks)` of making a source fetch now: its controllers apply a new revision to everything that
    uses it at once, as a reconcile of each with its source would."""
    if not read_all:
        return "medium", True, [{"level": "medium", "message": "What uses this source could not be read in full; a new revision it brings is applied at once by every Kustomization and HelmRelease that does, unseen at approval."}]
    if not users:
        return "low", True, []
    tier, reversible = "medium", True
    listed = ", ".join(_ref(u) for u in users[:10]) + (f" and {len(users) - 10} more" if len(users) > 10 else "")
    risks = [{"level": "medium", "message": f"A new revision it brings is applied at once by what uses it, unseen at approval: {listed}."}]
    pruning = [_ref(u) for u in users if u.get("prune")]
    if pruning:
        tier, reversible = "high", False
        risks.append({"level": "high", "message": f"spec.prune is on for {', '.join(pruning[:10])}: objects that revision removes are deleted from the cluster."})
    for user in users:
        own, why = _self_entries(user)
        if own:
            tier = "high"
            risks.append({"level": "high", "message": f"{_ref(user)} manages the agent itself ({why}): a new revision lands on the agent, which can restart or remove the agent mid-step."})
    return tier, reversible, risks


def _pending(view: dict, links: list[dict]) -> tuple[list[str], bool]:
    """What a reconcile would apply that is not applied yet, as far as the status shows it, and whether any of it
    is a new revision."""
    out: list[str] = []
    newer = False
    revisions = view.get("revisions") or {}
    source = next((link["view"] for link in reversed(links) if link.get("view")), None)
    artifact = ((source or {}).get("revisions") or {}).get("artifact")
    applied = revisions.get("applied")
    if view["kind"] in ("Kustomization", "HelmRelease") and artifact and not _same_revision(artifact, revisions):
        newer = True
        what = "revision" if view["kind"] == "Kustomization" else "chart version"
        out.append(f"{_ref(source)} has {what} {artifact}; {_ref(view)} last applied {applied or 'nothing yet'}")
    generation, observed = artifact_int(view.get("generation")), artifact_int(view.get("observed_generation"))
    if generation is not None and observed is not None and observed < generation:
        out.append(f"its spec changed since its last reconcile (generation {generation}, last reconciled {observed})")
    return out, newer


def _ready_note(view: dict) -> str | None:
    ready = view.get("ready") or {}
    if ready.get("status") == "False":
        return f"Its last reconcile did not end Ready ({ready.get('reason')}): " + (cluster_message(ready.get("message")) or "no message")
    return None


def _self_entries(view: dict) -> tuple[bool, str | None]:
    """Whether the object manages the agent itself, and why: an object of its inventory in the agent's namespace
    (one carrying one of the agent's names when they are configured), the agent's namespace itself, or, for a
    HelmRelease whose status has no inventory, a release installed into the agent's namespace."""
    identity = operations.self_identity()
    namespace, names = identity.get("namespace"), identity.get("names") or []
    if not namespace:
        return False, None
    inventory = view.get("inventory")
    if inventory is not None:
        for entry in inventory.get("entries") or []:
            if entry.get("kind") == "Namespace" and entry.get("name") == namespace:
                return True, f"its inventory holds the agent's namespace {namespace}"
            named = not names or any(entry["name"] == n or entry["name"].startswith(f"{n}-") for n in names)
            if entry.get("namespace") == namespace and named:
                return True, f"its inventory holds {entry['kind']} {namespace}/{entry['name']}, which is the agent's"
        return False, None
    if view["kind"] == "HelmRelease" and (view.get("target_namespace") or view["namespace"]) == namespace:
        return True, f"it installs its release into the agent's namespace {namespace} (its status has no inventory to tell which objects)"
    return False, None


def _applies_to_the_agent(view: dict, applies: bool) -> dict | None:
    """The risk of a reconcile or resume of an object that manages the agent itself: what it applies lands on the
    agent (a new revision redeploys it, prune removes what the source dropped); high when something is pending."""
    manages_self, why = _self_entries(view)
    if not manages_self:
        return None
    if applies:
        return {"level": "high", "message": f"It manages the agent itself ({why}): what it applies now, a new revision or a forced run included, lands on the agent, which can restart or remove the agent mid-step."}
    return {"level": "medium", "message": f"It manages the agent itself ({why}): it applies its source's content to the agent again."}


class _FluxAction(ActionSpec):
    workload_kinds = tuple(fluxtools.FLUX_KINDS)
    target_kinds = tuple(fluxtools.FLUX_KINDS)

    async def load_state(self, ctx, target):
        view = await ctx.tool("get_flux_object")(target["kind"], target["namespace"], target["name"])
        return {"flux": view, "workload": view, "chain": await _links(ctx, view) if view else []}

    async def _with_users(self, ctx, target) -> dict:
        """The state of a reconcile or a resume: for a source, also what applies the revision it fetches."""
        state = await _FluxAction.load_state(self, ctx, target)
        view = state["flux"]
        if view and view["kind"] not in ("Kustomization", "HelmRelease"):
            state["users"], state["users_read"] = await _users(ctx, view)
        return state

    def target(self, action):
        return {"kind": action.get("flux_kind"), "namespace": action.get("namespace"), "name": action.get("flux_name")}

    def changed_object(self, action, state):
        view = state["flux"] or {}
        return {"labels": view.get("labels") or {}, "annotations": view.get("annotations") or {}}

    def _facts(self, view: dict, before: dict, after: dict, risks: list, notes: list, targets: list, action_name: str, rendered: list) -> dict:
        return {
            "before": before,
            "after": after,
            "scale_down": False,
            "high_replicas": False,
            "new_pods": 0,
            "restart": False,
            "risks": risks,
            "notes": notes,
            "targets": targets,
            "categories": sorted({f"patch:{t['kind']}" for t in targets}),
            "changed_object": {"kind": view["kind"], "name": view["name"], "labels": view.get("labels") or {}, "annotations": view.get("annotations") or {}},
            "rendered_changes": rendered,
            "action_name": action_name,
        }

    def _action(self, view: dict, **fields) -> dict:
        return {
            "action": self.name,
            "namespace": view["namespace"],
            "deployment": None,
            "flux_kind": view["kind"],
            "flux_name": view["name"],
            "api_version": view["api_version"],
            **fields,
        }

    def patch_action(self, proposal):
        return {
            **{k: proposal.get(k) for k in ("action", "namespace", "deployment", "flux_kind", "flux_name", "api_version", "requested_at")},
            "force": bool(proposal.get("force")),
            "reset": bool(proposal.get("reset")),
            "suspend": proposal.get("suspend"),
            "chain": [dict(link) for link in proposal.get("chain") or []],
            "uid": (proposal.get("snapshot") or {}).get("uid"),
        }

    def operations(self, action):
        raise ValueError("a Flux action patches the kind the cluster serves, resolved when it runs (execute)")

    def _body(self, action) -> dict:
        raise NotImplementedError

    def _main(self, action) -> dict:
        return {"kind": action["flux_kind"], "namespace": action["namespace"], "name": action["flux_name"], "api_version": action["api_version"], "uid": action.get("uid")}

    async def execute(self, action, kube, dry_run, run_operation):
        """The patches, each on the kind discovery serves at the version recorded in the proposal: the source chain
        first (a reconcile with its source), each link waited for before the next when not a dry run, then the
        object itself."""
        summaries = []
        trusted: dict = {}
        for link in action.get("chain") or []:
            body = {"metadata": {**_uid(link.get("uid")), "annotations": {fluxtools.REQUESTED_AT: action["requested_at"]}}}
            summaries.append(await _patch(kube, link, body, dry_run, trusted))
            if dry_run:
                continue
            outcome = await _wait_link(kube, link, action["requested_at"])
            summaries[-1]["outcome"] = outcome["status"]
            if outcome["status"] != "succeeded":
                return {"operations": summaries, "stopped_at": f"{link['kind']} {link['namespace']}/{link['name']}"}
        summaries.append(await _patch(kube, self._main(action), self._body(action), dry_run, trusted))
        return summaries[0] if len(summaries) == 1 else {"operations": summaries}

    def snapshot(self, state):
        view = state["flux"]
        source = next((link["view"] for link in reversed(state.get("chain") or []) if link.get("view")), None)
        return {
            "uid": view.get("uid"),
            "suspend": bool(view.get("suspend")),
            "generation": view.get("generation"),
            "source_revision": ((source or {}).get("revisions") or {}).get("artifact"),
            "chain": [{"kind": link["kind"], "name": link["name"], "uid": (link.get("view") or {}).get("uid")} for link in state.get("chain") or []],
        }

    def _drift_common(self, proposal, state) -> list[str]:
        view, snapshot = state["flux"], proposal["snapshot"]
        if view is None:
            return [f"{proposal.get('flux_kind')} {proposal.get('flux_name')} no longer exists"]
        changes = []
        if snapshot.get("uid") and view.get("uid") != snapshot["uid"]:
            changes.append(f"{_ref(view)} was deleted and created again")
        if bool(view.get("suspend")) != bool(snapshot.get("suspend")):
            changes.append(f"it is {'suspended' if view.get('suspend') else 'not suspended'} now")
        return changes

    def _drift_applied(self, proposal, state) -> list[str]:
        """What a reconcile applies moved: the spec (generation) or the source revision the approver saw."""
        view, snapshot = state["flux"], proposal["snapshot"]
        changes = []
        then, now = artifact_int(snapshot.get("generation")), artifact_int(view.get("generation"))
        if then is not None and now != then:
            changes.append(f"its spec changed since the proposal (generation {then} -> {now})")
        source = next((link["view"] for link in reversed(state.get("chain") or []) if link.get("view")), None)
        revision = ((source or {}).get("revisions") or {}).get("artifact")
        # A source this proposal's own request reconciled (an earlier attempt's chain) moved on because of it.
        own = bool(proposal.get("requested_at")) and (source or {}).get("requested_at") == proposal.get("requested_at")
        if snapshot.get("source_revision") and revision != snapshot["source_revision"] and not own:
            changes.append(f"its source's revision changed since the proposal ({snapshot['source_revision']} -> {revision})")
        return changes

    def lifetime_notice(self, ownership, chain):
        if (ownership or {}).get("class") == "unowned":
            return "spec.suspend stays as set until someone changes it."
        return (
            "This object is applied by Flux: spec.suspend stays as set unless its manifest in Git sets spec.suspend, which "
            "the next reconcile of what applies it puts back. To keep the value, set spec.suspend in Git."
        )

    def lifetime_risk(self, ownership):
        return "info"


async def _patch(kube, target: dict, body: dict, dry_run: bool, trusted: dict) -> dict:
    """One uid-bound merge patch of a Flux object. A dry run is sent only where the API server is known to honour it
    (a CustomResourceDefinition's group always is; checked through discovery, as for a generic operation)."""
    ref = f"{target['kind']} {target['namespace']}/{target['name']}"
    kind = await fluxtools.flux_kind(kube, target["kind"], target.get("api_version"))
    summary = {"resource": target["kind"], "name": target["name"]}
    if dry_run:
        if kind.api_version not in trusted:
            trusted[kind.api_version] = await discovery.dry_run_supported(kube, kind, "patch")
        ok, why = trusted[kind.api_version]
        if not ok:
            return {**summary, "dry_run_skipped": why}
    try:
        raw = await kube.patch_clean(kind, target["name"], target["namespace"], body, "application/merge-patch+json", dry_run)
    except Exception as exc:  # noqa: BLE001 — surfaced as a clean error
        raise RuntimeError(f"{'dry-run' if dry_run else 'patch'} of {ref} failed: {safe_error(exc)}") from None
    return {**summary, "generation": (raw.get("metadata") or {}).get("generation")}


async def _wait_link(kube, link: dict, token: str) -> dict:
    """Until the controller has handled the request on one source of the chain, as the CLI waits for it."""
    kind = await fluxtools.flux_kind(kube, link["kind"], link.get("api_version"))
    started = time.monotonic()
    while True:
        try:
            view = fluxtools.flux_view(link["kind"], kind.api_version, await kube.get_clean(kind, link["name"], link["namespace"]))
        except Exception as exc:  # noqa: BLE001
            return {"status": "unreadable", "detail": safe_error(exc)}
        outcome = fluxtools.reconcile_outcome(view, token)
        if outcome is not None:
            return outcome
        elapsed = time.monotonic() - started
        if elapsed >= SOURCE_WAIT_SECONDS:
            return {"status": "not_handled"}
        await asyncio.sleep(min(rollout.POLL_SECONDS, max(1.0, SOURCE_WAIT_SECONDS - elapsed)))


class FluxReconcile(_FluxAction):
    name = "flux_reconcile"
    prompt_line = (
        "ask Flux to reconcile this object now, outside its interval (like flux reconcile; --with-source, --force and "
        "--reset are read from the request). Only when the request asks to reconcile or sync it."
    )
    not_asked = (
        "The request does not itself ask to reconcile the {kind}, so nothing was proposed. To have it proposed, ask "
        "for it directly, e.g. \"reconcile {kind} {name} in namespace {namespace}\"."
    )

    def accepts(self, prompt):
        return policy.asks_flux_reconcile(prompt)

    def base_tier(self, facts):
        return facts.get("tier") or "low"

    async def load_state(self, ctx, target):
        return await self._with_users(ctx, target)

    def plan(self, ctx, state, change, env):
        view, links = state["flux"], state.get("chain") or []
        ref = _ref(view)
        if view.get("static"):
            return None, refusal(f"{ref} is of type oci: no Flux controller reconciles it, so there is nothing to request.")
        if view.get("suspend"):
            return None, refusal(
                f"{ref} is suspended: its controller does not act on a reconcile request until it is resumed. Nothing was "
                "proposed; resuming it requests a reconcile."
            )
        flags = policy.flux_reconcile_flags(ctx.prompt)
        if (flags["force"] or flags["reset"]) and view["kind"] != "HelmRelease":
            which = " and ".join(f for f in ("--force", "--reset") if flags[f[2:]])
            return None, refusal(f"{which} applies to a HelmRelease only; {ref} is a {view['kind']}. Nothing was proposed.")
        if flags["with_source"] and view["kind"] not in _SOURCE_OF:
            return None, refusal(f"{ref} is a source itself: it has no source to reconcile first. Nothing was proposed.")
        chain: list[dict] = []
        notes: list[str] = []
        risks: list[dict] = []
        if flags["with_source"]:
            if not links:
                return None, refusal(f"{ref} names no source to reconcile first. Nothing was proposed.")
            for link in links:
                where = f"{link['kind']} {link['namespace']}/{link['name']}"
                if link.get("unsupported"):
                    return None, refusal(f"The source of {ref} is {where}, a kind the flux CLI does not reconcile as a source. Nothing was proposed.")
                if link["view"] is None:
                    return None, refusal(f"The source of {ref}, {where}, does not exist. Nothing was proposed.")
                if link["view"].get("static"):
                    notes.append(f"{where} is of type oci: no controller reconciles it, so it is skipped, as the flux CLI skips it.")
                    continue
                if link["view"].get("suspend"):
                    return None, refusal(f"The source {where} is suspended, so it cannot be reconciled first. Nothing was proposed.")
                chain.append({"kind": link["kind"], "namespace": link["namespace"], "name": link["name"],
                              "api_version": link["view"]["api_version"], "uid": link["view"].get("uid")})
            if chain:
                order = ", then ".join(f"{c['kind']} {c['namespace']}/{c['name']}" for c in chain)
                notes.append(
                    f"Reconciles {order} first, each waited for (up to {SOURCE_WAIT_SECONDS}s) before the next, then {ref}, as "
                    "the flux CLI does. A source that fails or is not handled in time stops it there."
                )
        token = new_token()
        pending, newer = _pending(view, links)
        tier = "low"
        reversible = True
        if pending:
            tier = "medium"
            risks.append({"level": "medium", "message": f"A reconcile applies what is pending now: {'; '.join(pending)}."})
            if newer and view.get("prune"):
                tier, reversible = "high", False
                risks.append({"level": "high", "message": "spec.prune is on: objects removed from the source since the last applied revision are deleted from the cluster."})
        if chain:
            if view["kind"] == "Kustomization" and view.get("prune") and not newer:
                tier, reversible = "high", False
                risks.append(
                    {
                        "level": "high",
                        "message": "Its source is fetched again first and whatever revision that brings is applied at once, unseen at "
                        "approval; spec.prune is on, so objects that revision removes are deleted from the cluster.",
                    }
                )
            else:
                tier = policy.raise_tier(tier, "medium")
                risks.append(
                    {
                        "level": "medium",
                        "message": "Its source is fetched again first and whatever revision that brings is applied at once, unseen at approval.",
                    }
                )
        if "users" in state:
            found, undone, more = _source_risks(state["users"], state["users_read"])
            tier, reversible = policy.raise_tier(tier, found), reversible and undone
            risks += more
        if flags["force"]:
            tier, reversible = "high", False
            risks.append(
                {
                    "level": "high",
                    "message": "--force: helm-controller runs a Helm upgrade (or install) even though nothing changed, so chart "
                    "hooks (migrations, jobs) run again and every object the chart renders is applied again.",
                }
            )
        if flags["reset"]:
            tier = policy.raise_tier(tier, "medium")
            risks.append(
                {
                    "level": "medium",
                    "message": "--reset: the release's install and upgrade failure counts are reset, so a release that ran out of "
                    "retries is tried again, its remediation (rollback or uninstall) included.",
                }
            )
        if view["kind"] == "Kustomization":
            notes.append("A reconcile applies its manifests again: a direct change to an object it manages, this agent's included, is put back to what the source says.")
        self_risk = _applies_to_the_agent(view, applies=bool(pending or chain or flags["force"]))
        if self_risk:
            tier = policy.raise_tier(tier, self_risk["level"])
            risks.append(self_risk)
        if note := _ready_note(view):
            notes.append(note)
        after = {"requested_at": token}
        if flags["force"]:
            after["force_at"] = token
        if flags["reset"]:
            after["reset_at"] = token
        targets = [{"apiVersion": c["api_version"], "kind": c["kind"], "namespace": c["namespace"], "name": c["name"]} for c in chain] + [_target_ref(view)]
        label = "".join(f" {flag}" for flag, on in (("--with-source", bool(chain)), ("--force", flags["force"]), ("--reset", flags["reset"])) if on)
        action = self._action(view, requested_at=token, force=flags["force"], reset=flags["reset"], chain=chain)
        facts = self._facts(
            view,
            before={"requested_at": view.get("requested_at"), "last_handled_reconcile_at": view.get("last_handled"),
                    "ready": (view.get("ready") or {}).get("status"), "revisions": view.get("revisions")},
            after=after,
            risks=risks,
            notes=notes,
            targets=targets,
            action_name=f"Reconcile {ref}{label}",
            rendered=[],
        )
        facts.update(tier=tier, reversible=reversible, nothing_to_persist="Nothing to persist: a reconcile request changes no setting.")
        return (action, facts), None

    def _body(self, action):
        annotations = {fluxtools.REQUESTED_AT: action["requested_at"]}
        if action.get("force"):
            annotations[fluxtools.FORCE_AT] = action["requested_at"]
        if action.get("reset"):
            annotations[fluxtools.RESET_AT] = action["requested_at"]
        return {"metadata": {**_uid(action.get("uid")), "annotations": annotations}}

    def drift(self, proposal, state):
        changes = self._drift_common(proposal, state)
        if state["flux"] is None:
            return changes
        changes += self._drift_applied(proposal, state)
        snapshot_chain = {(c["kind"], c["name"]): c.get("uid") for c in (proposal["snapshot"].get("chain") or [])}
        now_chain = {(link["kind"], link["name"]): (link.get("view") or {}).get("uid") for link in state.get("chain") or []}
        for link in proposal.get("chain") or []:
            key = (link["kind"], link["name"])
            if now_chain.get(key) != snapshot_chain.get(key):
                changes.append(f"its source {link['kind']} {link['namespace']}/{link['name']} " + ("is gone" if now_chain.get(key) is None else "was created again"))
        return changes

    def at_target(self, action, state):
        view = state["flux"] or {}
        token = action["requested_at"]
        return (
            view.get("requested_at") == token
            and (not action.get("force") or view.get("force_at") == token)
            and (not action.get("reset") or view.get("reset_at") == token)
        )

    async def verify(self, ctx, action, proposal, before, applied_at, max_wait):
        if action.get("chain"):
            view = await ctx.tool("get_flux_object")(action["flux_kind"], action["namespace"], action["flux_name"], action["api_version"])
            if view is not None and view.get("requested_at") != action["requested_at"]:
                return await _chain_stopped(ctx, action)
        return await ctx.tool("wait_flux")(
            action["flux_kind"], action["namespace"], action["flux_name"], action.get("uid"), action["requested_at"], None, max_wait, action["api_version"]
        )

    def lifetime_notice(self, ownership, chain):
        return "Nothing to keep in Git: a reconcile request changes no setting."

    def lifetime_risk(self, ownership):
        return None


async def _chain_stopped(ctx, action) -> dict:
    """The result when the source chain stopped before the object itself was asked to reconcile."""
    for link in action["chain"]:
        view = await ctx.tool("get_flux_object")(link["kind"], link["namespace"], link["name"], link.get("api_version"))
        where = f"{link['kind']} {link['namespace']}/{link['name']}"
        if view is None:
            why = f"{where} no longer exists"
        else:
            outcome = fluxtools.reconcile_outcome(view, action["requested_at"])
            if outcome is not None and outcome["status"] == "succeeded":
                continue
            if outcome is None:
                why = f"{where} was not handled by its controller within {SOURCE_WAIT_SECONDS}s"
            else:
                why = f"{where} ended {outcome['status']}" + (f": {cluster_message(outcome.get('message'))}" if outcome.get("message") else "")
        return {
            "done": True,
            "status": "partially_applied",
            "stopped_at": where,
            "detail": (
                f"The source chain stopped: {why}. {action['flux_kind']} {action['namespace']}/{action['flux_name']} was not asked "
                "to reconcile, as the flux CLI stops there. The sources before it were reconciled."
            ),
        }
    return {
        "done": True,
        "status": "partially_applied",
        "detail": f"{action['flux_kind']} {action['namespace']}/{action['flux_name']} does not carry this request; its sources were reconciled.",
    }


class _SetSuspend(_FluxAction):
    def _body(self, action):
        body: dict = {"metadata": _uid(action.get("uid")), "spec": {"suspend": bool(action["suspend"])}}
        if action.get("requested_at"):
            body["metadata"]["annotations"] = {fluxtools.REQUESTED_AT: action["requested_at"]}
        return body

    def drift(self, proposal, state):
        return self._drift_common(proposal, state)


class FluxSuspend(_SetSuspend):
    name = "flux_suspend"
    # No token to prove a retried write its own: like a pod delete, a failure before the write is sent ends the step.
    retry_before_write = False
    prompt_line = "suspend Flux's reconciliation of this object until it is resumed (like flux suspend). Only when the request asks for it."
    not_asked = (
        "The request does not itself ask to suspend the {kind}, so nothing was proposed. To have it proposed, ask for it "
        "directly, e.g. \"suspend {kind} {name} in namespace {namespace}\"."
    )

    def accepts(self, prompt):
        return policy.asks_flux_suspend(prompt)

    def base_tier(self, facts):
        return facts.get("tier") or "medium"

    def plan(self, ctx, state, change, env):
        view = state["flux"]
        ref = _ref(view)
        if view.get("suspend"):
            return None, refusal(f"{ref} is already suspended; nothing to change.")
        tier = "medium"
        notes: list[str] = []
        if view["kind"] in ("Kustomization", "HelmRelease"):
            stops = "changes in its source are not applied and drift of the objects it manages is not corrected"
        else:
            stops = "every Kustomization and HelmRelease that uses it gets no new revision"
        risks = [{"level": "medium", "message": f"Flux stops reconciling {ref} until it is resumed, and nothing resumes it automatically: {stops}."}]
        inventory = view.get("inventory")
        if view["kind"] in ("Kustomization", "HelmRelease"):
            if inventory is None:
                notes.append("How many objects it manages cannot be read: its status has no inventory.")
            elif inventory["count"] >= MANY_OBJECTS:
                tier = "high"
                risks.append({"level": "high", "message": f"It manages {inventory['count']} objects; none of them is updated or corrected while it is suspended."})
            else:
                notes.append(f"It manages {inventory['count']} object(s).")
        manages_self, why = _self_entries(view)
        if manages_self:
            tier = "high"
            risks.append({"level": "high", "message": f"It manages the agent itself ({why}): while it is suspended, a fix to the agent in Git is not applied."})
        if note := _ready_note(view):
            notes.append(note)
        action = self._action(view, suspend=True)
        facts = self._facts(
            view,
            before={"suspend": False},
            after={"suspend": True},
            risks=risks,
            notes=notes,
            targets=[_target_ref(view)],
            action_name=f"Suspend {ref}",
            rendered=[{"object": ref, "field": "spec.suspend", "from": False, "to": True}],
        )
        facts["tier"] = tier
        return (action, facts), None

    def at_target(self, action, state):
        return bool((state["flux"] or {}).get("suspend"))

    async def verify(self, ctx, action, proposal, before, applied_at, max_wait):
        return await ctx.tool("wait_flux")(
            action["flux_kind"], action["namespace"], action["flux_name"], action.get("uid"), None, True, max_wait, action["api_version"]
        )


class FluxResume(_SetSuspend):
    name = "flux_resume"
    prompt_line = "resume Flux's reconciliation of this suspended object, which reconciles it at once (like flux resume). Only when the request asks for it."
    not_asked = (
        "The request does not itself ask to resume the {kind}, so nothing was proposed. To have it proposed, ask for it "
        "directly, e.g. \"resume {kind} {name} in namespace {namespace}\"."
    )

    def accepts(self, prompt):
        return policy.asks_flux_resume(prompt)

    async def load_state(self, ctx, target):
        return await self._with_users(ctx, target)

    def base_tier(self, facts):
        return facts.get("tier") or "medium"

    def plan(self, ctx, state, change, env):
        view, links = state["flux"], state.get("chain") or []
        ref = _ref(view)
        if not view.get("suspend"):
            return None, refusal(f"{ref} is not suspended; nothing to resume.")
        token = new_token()
        pending, newer = _pending(view, links)
        tier, reversible = "medium", True
        if pending:
            message = f"Flux reconciles {ref} as soon as it is resumed and applies what changed while it was suspended: {'; '.join(pending)}."
        else:
            message = f"Flux reconciles {ref} as soon as it is resumed; what changed while it was suspended cannot be read from its status."
        risks = [{"level": "medium", "message": message}]
        if newer and view.get("prune"):
            tier, reversible = "high", False
            risks.append({"level": "high", "message": "spec.prune is on: objects removed from the source since the last applied revision are deleted from the cluster."})
        if "users" in state:
            found, undone, more = _source_risks(state["users"], state["users_read"])
            tier, reversible = policy.raise_tier(tier, found), reversible and undone
            risks += more
        self_risk = _applies_to_the_agent(view, applies=bool(pending))
        if self_risk:
            tier = policy.raise_tier(tier, self_risk["level"])
            risks.append(self_risk)
        notes = [f"Also sets {fluxtools.REQUESTED_AT}, so the result shows that the controller acted on this resume."]
        if note := _ready_note(view):
            notes.append(note)
        action = self._action(view, suspend=False, requested_at=token)
        facts = self._facts(
            view,
            before={"suspend": True, "revisions": view.get("revisions")},
            after={"suspend": False, "requested_at": token},
            risks=risks,
            notes=notes,
            targets=[_target_ref(view)],
            action_name=f"Resume {ref}",
            rendered=[{"object": ref, "field": "spec.suspend", "from": True, "to": False}],
        )
        facts.update(tier=tier, reversible=reversible)
        return (action, facts), None

    def drift(self, proposal, state):
        changes = self._drift_common(proposal, state)
        return changes if state["flux"] is None else changes + self._drift_applied(proposal, state)

    def at_target(self, action, state):
        view = state["flux"] or {}
        return not view.get("suspend") and view.get("requested_at") == action.get("requested_at")

    async def verify(self, ctx, action, proposal, before, applied_at, max_wait):
        return await ctx.tool("wait_flux")(
            action["flux_kind"], action["namespace"], action["flux_name"], action.get("uid"), action["requested_at"], False, max_wait, action["api_version"]
        )
