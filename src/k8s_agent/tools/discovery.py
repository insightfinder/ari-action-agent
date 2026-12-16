"""What the API server serves, read from API discovery and kept for a few minutes.

The catalog (`catalog.py`) is a fixed table of the kinds this agent has a whitelisted view for. Everything
else the Kubernetes API offers (the rest of the built-in API, every CustomResourceDefinition, aggregated APIs
such as metrics.k8s.io) is found here: each resource with its group, versions (the preferred one first), kind,
plural, singular, short names, scope, verbs and subresources. `resolve` turns what a request or the model
calls a kind ("deploy", "clusterrolebindings", "Certificate", "certificates.cert-manager.io", with or without
an apiVersion) into a `catalog.Kind` the client can address, and it is also what an operation is checked
against before anything is sent: the resource exists, serves the verb, has the subresource.

Nothing here restricts what may be done (the caller decides that); it only refuses what the API
server itself does not serve, with a message that says so.
"""

import asyncio
import os
import time
import weakref

from . import catalog
from .catalog import Kind

TTL_SECONDS = float(os.getenv("K8S_DISCOVERY_TTL_SECONDS", "300"))
# A miss re-reads discovery (a CustomResourceDefinition may have been created since), but not more often.
_REFRESH_ON_MISS_AFTER_SECONDS = 10.0


class UnknownKind(ValueError):
    """The API server serves nothing under this name (or more than one thing, and no apiVersion says which)."""


def _resource(group, version, preferred, plural, kind, singular, short_names, namespaced, verbs, subresources) -> dict:
    return {
        "group": group or "",
        "version": version,
        "preferred": bool(preferred),
        "plural": plural,
        "kind": kind,
        "singular": singular or (kind or "").lower(),
        "short_names": list(short_names or []),
        "namespaced": bool(namespaced),
        "verbs": list(verbs or []),
        "subresources": {name: list(v or []) for name, v in (subresources or {}).items()},
    }


def parse_aggregated(doc: dict) -> list[dict]:
    """Resources of an `APIGroupDiscoveryList` (/api or /apis with the aggregated-discovery Accept header). A
    group's versions come in priority order: the first is the preferred one."""
    out = []
    for group in doc.get("items") or []:
        name = (group.get("metadata") or {}).get("name") or ""
        for position, version in enumerate(group.get("versions") or []):
            for res in version.get("resources") or []:
                kind = (res.get("responseKind") or {}).get("kind")
                if not res.get("resource") or not kind or not version.get("version"):
                    continue
                subs = {s.get("subresource"): s.get("verbs") for s in res.get("subresources") or [] if s.get("subresource")}
                out.append(
                    _resource(name, version["version"], position == 0, res["resource"], kind, res.get("singularResource"),
                              res.get("shortNames"), res.get("scope") == "Namespaced", res.get("verbs"), subs)
                )
    return out


def parse_legacy(group: str, version: str, preferred: bool, doc: dict) -> list[dict]:
    """Resources of an `APIResourceList` (/api/v1, /apis/<group>/<version>), where a subresource is its own
    entry named `<plural>/<subresource>`."""
    entries = [r for r in doc.get("resources") or [] if r.get("name") and r.get("kind")]
    subs: dict[str, dict] = {}
    for r in entries:
        if "/" in r["name"]:
            plural, _, sub = r["name"].partition("/")
            subs.setdefault(plural, {})[sub] = r.get("verbs")
    return [
        _resource(group, version, preferred, r["name"], r["kind"], r.get("singularName"), r.get("shortNames"),
                  r.get("namespaced"), r.get("verbs"), subs.get(r["name"]))
        for r in entries
        if "/" not in r["name"]
    ]


def _group_rank(group: str) -> int:
    """Which group a bare name means when several serve it, as people mean it: the core group, then the other
    built-in groups (apps, batch, ...; *.k8s.io), then everything else (`Event` is the core one, not
    events.k8s.io's)."""
    if not group:
        return 0
    if "." not in group:
        return 1
    return 2 if group.endswith(".k8s.io") else 3


class Index:
    def __init__(self, resources: list[dict]):
        self.resources = [r for r in resources if r.get("plural") and r.get("kind") and r.get("version")]
        self._names: dict[str, list[dict]] = {}
        for r in self.resources:
            names = {r["kind"], r["plural"], r["singular"], *r["short_names"]}
            keys = {n.lower() for n in names if n}
            if r["group"]:
                keys |= {f"{n.lower()}.{r['group'].lower()}" for n in names if n}
            for key in keys:
                self._names.setdefault(key, []).append(r)

    def _candidates(self, name: str, api_version: str | None) -> list[dict]:
        found = self._names.get(str(name or "").strip().lower(), [])
        if not api_version:
            return found
        group, _, version = str(api_version).strip().rpartition("/")
        return [r for r in found if r["group"] == group and r["version"] == version]

    def find(self, name: str, api_version: str | None = None) -> dict:
        """The one resource `name` means, or `UnknownKind` saying what is served instead."""
        found = self._candidates(name, api_version)
        if not found:
            others = sorted({_api_version(r) for r in self._candidates(name, None)})
            if others:
                raise UnknownKind(f"{name} is not served as {api_version}; the API server serves it as {', '.join(others)}")
            raise UnknownKind(f"the API server serves no resource called {name!r}" + (f" in {api_version}" if api_version else ""))
        if api_version:
            return found[0]
        preferred = [r for r in found if r["preferred"]] or found
        best = min(_group_rank(r["group"]) for r in preferred)
        top = [r for r in preferred if _group_rank(r["group"]) == best]
        groups = sorted({r["group"] for r in top})
        if len(groups) > 1:
            raise UnknownKind(
                f"{name} is served by several API groups ({', '.join(sorted({_api_version(r) for r in top}))}); "
                "say which with an apiVersion"
            )
        return top[0]

    def kind(self, name: str, api_version: str | None = None) -> Kind:
        r = self.find(name, api_version)
        return catalog.custom(r["group"], r["version"], r["plural"], r["kind"], r["namespaced"], tuple(r["verbs"]), r["subresources"])

    def table(self) -> list[dict]:
        """One row per resource, as `kubectl api-resources` lists them: in its group's preferred version, or in the first
        version that serves it when the preferred one does not (Gateway API's ReferenceGrant)."""
        shown: dict = {}
        for r in self.resources:
            at = (r["group"], r["plural"])
            if at not in shown or (r["preferred"] and not shown[at]["preferred"]):
                shown[at] = r
        rows = [
            {"kind": r["kind"], "apiVersion": _api_version(r), "name": r["plural"], "shortNames": r["short_names"],
             "namespaced": r["namespaced"], "verbs": r["verbs"], "subresources": sorted(r["subresources"])}
            for r in shown.values()
        ]
        return sorted(rows, key=lambda row: (row["apiVersion"], row["name"]))


def _api_version(r: dict) -> str:
    return f"{r['group']}/{r['version']}" if r["group"] else r["version"]


# Per client, so a test's fake cluster never answers for another's; one entry in a worker.
_cache: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_locks: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


async def index(kube, refresh: bool = False) -> Index:
    lock = _locks.setdefault(kube, asyncio.Lock())
    async with lock:
        cached = _cache.get(kube)
        if cached and not refresh and time.monotonic() - cached[0] < TTL_SECONDS:
            return cached[1]
        built = Index(await kube.api_resources())
        _cache[kube] = (time.monotonic(), built)
        return built


async def resolve(kube, name: str, api_version: str | None = None) -> Kind:
    """`name` (a kind, plural, singular or short name, optionally `<name>.<group>`) as a Kind. A name the cached
    discovery does not know is looked up once more against a fresh read before it is called unknown."""
    current = await index(kube)
    try:
        return current.kind(name, api_version)
    except UnknownKind:
        cached = _cache.get(kube)
        if cached and time.monotonic() - cached[0] < _REFRESH_ON_MISS_AFTER_SECONDS:
            raise
    return (await index(kube, refresh=True)).kind(name, api_version)


def forget(kube=None) -> None:
    """Drop the cached discovery (after an operation that creates or deletes a CustomResourceDefinition)."""
    if kube is None:
        _cache.clear()
    else:
        _cache.pop(kube, None)


# ---------------------------------------------------------------- does a dry run of this resource hold?

# Groups the kube-apiserver serves itself. Its handlers (CustomResourceDefinitions included) honour
# `dryRun=All`; an aggregated API (an APIService with its own backend) only does if its server implements it, and
# one that does not carries out a "dry run" for real.
BUILTIN_GROUPS = frozenset({
    "", "apps", "batch", "autoscaling", "policy", "extensions", "rbac.authorization.k8s.io", "networking.k8s.io", "storage.k8s.io",
    "apiextensions.k8s.io", "admissionregistration.k8s.io", "certificates.k8s.io", "coordination.k8s.io", "discovery.k8s.io",
    "events.k8s.io", "node.k8s.io", "scheduling.k8s.io", "flowcontrol.apiserver.k8s.io", "apiregistration.k8s.io",
    "authentication.k8s.io", "authorization.k8s.io", "resource.k8s.io", "storagemigration.k8s.io", "internal.apiserver.k8s.io",
})
_METHODS = {"create": "post", "update": "put", "patch": "patch", "delete": "delete", "deletecollection": "delete"}
_openapi: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


_APISERVICE = catalog.custom("apiregistration.k8s.io", "v1", "apiservices", "APIService", False)
_local: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


async def _served_locally(kube, group: str, version: str) -> bool:
    """Whether the kube-apiserver serves this group version itself: its APIService has no `spec.service`. That
    is every CustomResourceDefinition's group, whose handlers honour a dry run like the built-in ones (checked on
    kind, a custom resource's deletecollection included). An APIService that names a service is an aggregated
    API with a server of its own: that stays behind the OpenAPI check. Unreadable counts as not local."""
    cache = _local.setdefault(kube, {})
    cached = cache.get((group, version))
    if cached and time.monotonic() - cached[0] < TTL_SECONDS:
        return cached[1]
    try:
        spec = (await kube.get_clean(_APISERVICE, f"{version}.{group}")).get("spec") or {}
    except Exception:  # noqa: BLE001
        return False
    local = isinstance(spec, dict) and spec.get("group") == group and not spec.get("service")
    cache[(group, version)] = (time.monotonic(), local)
    return local


def dry_run_paths(doc: dict) -> set:
    """`(path, method)` of every operation of an OpenAPI v3 document that declares the `dryRun` query parameter."""
    found = set()
    for path, item in (doc.get("paths") or {}).items():
        if not isinstance(item, dict):
            continue
        shared = item.get("parameters") or []
        for method, operation in item.items():
            if not isinstance(operation, dict):
                continue
            params = [*shared, *(operation.get("parameters") or [])]
            if any(isinstance(p, dict) and p.get("name") == "dryRun" and p.get("in", "query") == "query" for p in params):
                found.add((path, method.lower()))
    return found


async def dry_run_supported(kube, kind: Kind, verb: str, subresource: str | None = None) -> tuple[bool, str | None]:
    """Whether a server-side dry run of `verb` on this resource can be relied on, and if not, why. A built-in group
    is trusted. For any other group the resource's OpenAPI v3 description must declare `dryRun` on that very
    operation; when it does not, or cannot be read, the operation is not dry-run at all (and the approver is told),
    because sending it would risk carrying it out."""
    if kind.group in BUILTIN_GROUPS:
        return True, None
    group_version = f"apis/{kind.group}/{kind.version}"
    if await _served_locally(kube, kind.group, kind.version):
        return True, None
    cache = _openapi.setdefault(kube, {})
    cached = cache.get(group_version)
    if not cached or time.monotonic() - cached[0] >= TTL_SECONDS:
        try:
            cached = (time.monotonic(), dry_run_paths(await kube.openapi_document(group_version)))
        except Exception:  # noqa: BLE001 — unreadable is "not known to support it"
            return False, f"the OpenAPI description of {kind.group}/{kind.version} could not be read, so whether its server honours a dry run is not known"
        cache[group_version] = cached
    path = f"/{group_version}" + ("/namespaces/{namespace}" if kind.namespaced else "") + f"/{kind.plural}"
    if verb not in ("create", "deletecollection") or subresource:
        path += "/{name}"
    if subresource:
        path += f"/{subresource}"
    if (path, _METHODS.get(verb, verb)) in cached[1]:
        return True, None
    return False, f"{kind.group}/{kind.version} is not served by the Kubernetes API server itself and does not declare dryRun for this operation, so a dry run could carry it out"
