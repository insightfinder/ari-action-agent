"""Reads of Flux objects for the Flux actions (actions/flux.py) and their resolution (capabilities/find_workload.py).

Flux kinds are custom resources: each is resolved through API discovery at the version the cluster serves
(`discovery.resolve`), not at a version pinned here, and read through the client's sanitized verbs, so everything
returned has passed `client.clean`. A view carries only what the actions decide on: suspension, the reconcile
request annotations and the status fields that say whether a request was handled and how it ended; never a
HelmRelease's values or a source's URL. A condition message is the controller's free text and can quote a URL with
credentials: it is cleaned like every answer and fenced (`stepkit.cluster_message`) where it is shown.

Registered in configs/k8s/tools.yaml as `list_flux_objects`, `get_flux_object` and `wait_flux`.
"""

import asyncio
import time

from ..stepkit import cluster_message
from . import discovery, read, rollout
from .client import api_status, safe_error

FLUX_KINDS = {
    "HelmRelease": ("helm.toolkit.fluxcd.io", "helmreleases"),
    "Kustomization": ("kustomize.toolkit.fluxcd.io", "kustomizations"),
    "GitRepository": ("source.toolkit.fluxcd.io", "gitrepositories"),
    "HelmRepository": ("source.toolkit.fluxcd.io", "helmrepositories"),
    "HelmChart": ("source.toolkit.fluxcd.io", "helmcharts"),
    "OCIRepository": ("source.toolkit.fluxcd.io", "ocirepositories"),
    "Bucket": ("source.toolkit.fluxcd.io", "buckets"),
}

REQUESTED_AT = "reconcile.fluxcd.io/requestedAt"
FORCE_AT = "reconcile.fluxcd.io/forceAt"
RESET_AT = "reconcile.fluxcd.io/resetAt"

_MAX_MESSAGE = 4096
# An inventory larger than this is counted, not kept entry by entry.
_MAX_INVENTORY_ENTRIES = 5000
# The most Flux objects of one kind listed; more is an error, never a list taken for all of them.
MAX_LISTED = 5000


def _client():
    # Through read, so one client serves every read of a step (and a test's fake cluster replaces it in one place).
    return read.get_client()


async def flux_kind(kube, kind: str, api_version: str | None = None):
    """The discovered Kind of a Flux kind: the version the cluster prefers, or `api_version` when given."""
    if kind not in FLUX_KINDS:
        raise ValueError(f"not a Flux kind: {kind!r}")
    group, plural = FLUX_KINDS[kind]
    return await discovery.resolve(kube, f"{plural}.{group}", api_version)


def _condition(raw: dict, kind: str) -> dict | None:
    for c in (raw.get("status") or {}).get("conditions") or []:
        if isinstance(c, dict) and c.get("type") == kind:
            message = c.get("message")
            return {
                "status": c.get("status"),
                "reason": c.get("reason"),
                "message": message[:_MAX_MESSAGE] if isinstance(message, str) else None,
                "observed_generation": c.get("observedGeneration"),
            }
    return None


def _inventory(raw: dict) -> dict | None:
    """status.inventory of a Kustomization or HelmRelease: how many objects it manages, and which (namespace, name,
    kind), as far as `_MAX_INVENTORY_ENTRIES`. None when the status carries no inventory."""
    inventory = (raw.get("status") or {}).get("inventory")
    if not isinstance(inventory, dict):
        return None
    entries = [e for e in inventory.get("entries") or [] if isinstance(e, dict) and isinstance(e.get("id"), str)]
    parsed = []
    for entry in entries[:_MAX_INVENTORY_ENTRIES]:
        # An entry id is "<namespace>_<name>_<group>_<kind>" (namespace empty for a cluster-scoped object).
        parts = entry["id"].split("_")
        if len(parts) == 4:
            parsed.append({"namespace": parts[0] or None, "name": parts[1], "group": parts[2], "kind": parts[3]})
    return {"count": len(entries), "entries": parsed}


def _source_ref(kind: str, raw: dict) -> dict | None:
    """The source this object reconciles from, as the flux CLI's --with-source follows it. A HelmRelease with
    `spec.chart` reads its HelmChart `<namespace>-<name>`, which lives in the chart's sourceRef namespace when set."""
    spec = raw.get("spec") or {}
    meta = raw.get("metadata") or {}
    namespace = meta.get("namespace")
    if kind == "HelmRelease":
        if isinstance(spec.get("chartRef"), dict):
            ref = spec["chartRef"]
            return {"kind": ref.get("kind"), "name": ref.get("name"), "namespace": ref.get("namespace") or namespace}
        chart = (spec.get("chart") or {}).get("spec") if isinstance(spec.get("chart"), dict) else None
        if isinstance(chart, dict):
            source = chart.get("sourceRef") or {}
            return {"kind": "HelmChart", "name": f"{namespace}-{meta.get('name')}", "namespace": source.get("namespace") or namespace}
        return None
    ref = spec.get("sourceRef") if kind in ("Kustomization", "HelmChart") else None
    if not isinstance(ref, dict) or not ref.get("name"):
        return None
    # A HelmChart's source is always in its own namespace.
    return {"kind": ref.get("kind"), "name": ref.get("name"), "namespace": (ref.get("namespace") if kind == "Kustomization" else None) or namespace}


def _revisions(kind: str, raw: dict) -> dict:
    """What has been applied and what was last attempted or fetched, in the status fields each kind has."""
    status = raw.get("status") or {}
    if kind == "Kustomization":
        return {"applied": status.get("lastAppliedRevision"), "attempted": status.get("lastAttemptedRevision")}
    if kind == "HelmRelease":
        history = [h for h in status.get("history") or [] if isinstance(h, dict)]
        # The digest of the chart's artifact, recorded for a release that comes from an OCIRepository.
        digest = history[0].get("ociDigest") if history else None
        return {"applied": history[0].get("chartVersion") if history else None, "attempted": status.get("lastAttemptedRevision"),
                **({"applied_digest": digest} if digest else {})}
    return {"artifact": (status.get("artifact") or {}).get("revision")}


def flux_view(kind: str, api_version: str, raw: dict) -> dict:
    """The view of one Flux object (`raw` already cleaned)."""
    meta = raw.get("metadata") or {}
    spec = raw.get("spec") or {}
    status = raw.get("status") or {}
    annotations = meta.get("annotations") or {}
    stalled = _condition(raw, "Stalled")
    reconciling = _condition(raw, "Reconciling")
    return {
        "kind": kind,
        "api_version": api_version,
        "namespace": meta.get("namespace"),
        "name": meta.get("name"),
        "uid": meta.get("uid"),
        "generation": meta.get("generation"),
        "labels": meta.get("labels") or {},
        "annotations": annotations,
        "suspend": bool(spec.get("suspend")),
        "requested_at": annotations.get(REQUESTED_AT),
        "force_at": annotations.get(FORCE_AT),
        "reset_at": annotations.get(RESET_AT),
        "last_handled": status.get("lastHandledReconcileAt"),
        "observed_generation": status.get("observedGeneration"),
        "ready": _condition(raw, "Ready"),
        "reconciling": bool(reconciling and reconciling.get("status") == "True"),
        "stalled": stalled if stalled and stalled.get("status") == "True" else None,
        "revisions": _revisions(kind, raw),
        "source_ref": _source_ref(kind, raw),
        "inventory": _inventory(raw) if kind in ("Kustomization", "HelmRelease") else None,
        "prune": bool(spec.get("prune")) if kind == "Kustomization" else None,
        "interval": spec.get("interval"),
        "target_namespace": spec.get("targetNamespace") if kind in ("Kustomization", "HelmRelease") else None,
        # The flux CLI does not reconcile a HelmRepository of type oci: no controller acts on it.
        "static": kind == "HelmRepository" and spec.get("type") == "oci",
    }


async def list_flux_objects(namespace: str | None = None) -> list[dict]:
    """{kind, namespace, name} of every Flux object of the kinds above that the cluster serves and the agent may
    list. A kind not served (Flux not installed, or not that controller) or not readable is left out. More than
    `MAX_LISTED` of one kind raises: a name missing from part of the list must not read as "no such object"."""
    kube = _client()

    async def one(kind: str) -> list[dict]:
        try:
            k = await flux_kind(kube, kind)
        except discovery.UnknownKind:
            return []
        try:
            items = await kube.list_metadata(k, namespace, max_items=MAX_LISTED)
        except Exception as exc:  # noqa: BLE001
            if api_status(exc) in (403, 404):
                return []
            raise RuntimeError(f"could not list {kind}: {safe_error(exc)}") from None
        if getattr(items, "incomplete", False):
            raise RuntimeError(f"there are more than {MAX_LISTED} {kind} objects; not all of them could be listed")
        return [{"kind": kind, "namespace": (i.get("metadata") or {}).get("namespace"), "name": (i.get("metadata") or {}).get("name")} for i in items]

    # Names only, every kind at once (discovery is read once and cached).
    out = []
    for listed in await asyncio.gather(*(one(kind) for kind in FLUX_KINDS)):
        out.extend(listed)
    return out


async def get_flux_object(kind: str, namespace: str, name: str, api_version: str | None = None) -> dict | None:
    """One Flux object as its view, or None when it (or its kind) does not exist."""
    kube = _client()
    try:
        k = await flux_kind(kube, kind, api_version)
    except discovery.UnknownKind:
        return None
    try:
        raw = await kube.get_clean(k, name, namespace)
    except Exception as exc:  # noqa: BLE001
        if api_status(exc) == 404:
            return None
        raise RuntimeError(f"could not read {kind} {namespace}/{name}: {safe_error(exc)}") from None
    return flux_view(kind, k.api_version, raw)


def reconcile_outcome(view: dict, token: str) -> dict | None:
    """How the reconcile request `token` ended, read as the flux CLI reads it, or None while it is not over: the
    controller has handled it (`lastHandledReconcileAt` is the token, or a later request that replaced it on the
    object), its status is for the object's current generation, nothing says it is still reconciling, and the
    Ready condition says how it ended."""
    handled = view.get("last_handled")
    later = bool(handled) and view.get("requested_at") not in (None, token) and handled == view.get("requested_at")
    if handled != token and not later:
        return None
    ready = view.get("ready") or {}
    observed = ready.get("observed_generation") or view.get("observed_generation")
    if observed is not None and view.get("generation") is not None and int(observed) < int(view["generation"]):
        return None
    if view.get("stalled"):
        return {"status": "reconcile_failed", "message": view["stalled"].get("message") or ready.get("message"), "reason": view["stalled"].get("reason")}
    if view.get("reconciling") or ready.get("status") == "Unknown":
        return None
    if not ready:
        return {"status": "no_ready_condition", "message": None, "reason": None}
    if ready.get("status") == "True":
        return {"status": "succeeded", "message": ready.get("message"), "reason": ready.get("reason")}
    return {"status": "reconcile_failed", "message": ready.get("message"), "reason": ready.get("reason")}


def _base(view: dict, elapsed: int) -> dict:
    ready = view.get("ready") or {}
    return {
        "kind": view["kind"],
        "suspend": view.get("suspend"),
        "requested_at": view.get("requested_at"),
        "last_handled_reconcile_at": view.get("last_handled"),
        "ready": {"status": ready.get("status"), "reason": ready.get("reason"), "message": cluster_message(ready.get("message"))} if ready else None,
        "revisions": view.get("revisions"),
        "waited_seconds": elapsed,
    }


async def wait_flux(
    kind: str,
    namespace: str,
    name: str,
    uid: str | None,
    token: str | None,
    suspend: bool | None,
    max_wait_seconds: float,
    api_version: str | None = None,
    poll_seconds: float | None = None,
) -> dict:
    """Poll a Flux object after this agent's write until the result is known.

    `suspend` (True / False) is the value `spec.suspend` must keep; `token` the reconcile request this agent made
    (`reconcile.fluxcd.io/requestedAt`). With only `suspend`, holding for `rollout.STABILITY_SECONDS` is the evidence
    (no controller acknowledges a suspend). With a token, the request must be handled, and the Ready condition then
    says `succeeded` or `reconcile_failed` (with its message). Otherwise: `reverted` (spec.suspend put back),
    `suspended` (suspended by someone else, so the controller does not act on the request), `object_missing`
    (deleted, or made again), `no_ready_condition` (handled, but there is no Ready condition to read),
    `in_progress` (handled, still reconciling when the wait ended) and `not_handled` (no controller handled the
    request within the wait: it may be down or busy)."""
    poll_seconds = rollout.POLL_SECONDS if poll_seconds is None else poll_seconds
    started = time.monotonic()
    ref = f"{kind} {namespace}/{name}"
    while True:
        view = await get_flux_object(kind, namespace, name, api_version)
        elapsed = round(time.monotonic() - started)
        if view is None or (uid and view.get("uid") != uid):
            return {
                "done": True,
                "status": "object_missing",
                "waited_seconds": elapsed,
                "detail": f"{ref} " + ("no longer exists" if view is None else "was deleted and created again (new uid)") + " while it was watched.",
            }
        base = _base(view, elapsed)
        if suspend is not None and view.get("suspend") != suspend:
            return {
                **base,
                "done": True,
                "status": "reverted",
                "detail": (
                    f"spec.suspend was set to {str(suspend).lower()}, then changed back. Something that manages {ref}, "
                    "most likely the Kustomization that applies it, or a person, restored its own value."
                ),
            }
        if token is None:
            if elapsed >= min(rollout.STABILITY_SECONDS, max_wait_seconds):
                return {**base, "done": True, "status": "succeeded", "stable_for_seconds": elapsed}
            await asyncio.sleep(min(poll_seconds, max(1.0, rollout.STABILITY_SECONDS - elapsed)))
            continue
        if suspend is None and view.get("suspend"):
            return {
                **base,
                "done": True,
                "status": "suspended",
                "detail": f"{ref} was suspended while it was watched: its controller does not act on a reconcile request until it is resumed.",
            }
        outcome = reconcile_outcome(view, token)
        if outcome is not None:
            result = {**base, "done": True, "status": outcome["status"]}
            if view.get("last_handled") != token:
                result["note"] = "A later reconcile request replaced this one on the object before it was handled; the result is that request's."
            if outcome["status"] == "reconcile_failed":
                result["detail"] = f"{ref} was reconciled and is not Ready ({outcome.get('reason')}): " + (cluster_message(outcome.get("message")) or "no message")
            elif outcome["status"] == "no_ready_condition":
                result["detail"] = f"The controller handled the request, but {ref} has no Ready condition, so how it ended cannot be read."
            return result
        if elapsed >= max_wait_seconds:
            handled = view.get("last_handled") == token
            return {
                **base,
                "done": True,
                "status": "in_progress" if handled else "not_handled",
                "detail": (
                    f"The controller took the request, and {ref} was still reconciling when the wait ended after {elapsed}s; it goes on without the agent."
                    if handled
                    else f"No controller handled the reconcile request within {elapsed}s (status.lastHandledReconcileAt is "
                    f"{view.get('last_handled')!r}). The request stays on the object: its controller acts on it when it next runs."
                ),
            }
        await asyncio.sleep(min(poll_seconds, max(1.0, max_wait_seconds - elapsed)))
