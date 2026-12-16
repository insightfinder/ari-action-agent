"""Which Kubernetes features this cluster supports, found by asking the cluster, with a static table as the fallback.

Versions are a poor guide. A beta feature can be switched off, an alpha one on, a managed control plane
(EKS and others) sets gates the upstream defaults do not, and the kubelets of a cluster lag its API server (a node
group is upgraded after the control plane). So a feature is judged per component, from what that component says
about itself, and the version only fills in where it cannot be read. Sources, in the order they are used:

1. API discovery (`/api/v1`, tools/discovery.py): which resources and subresources the API server serves
   (`pods/resize`). Read by the caller; this module takes its answer.
2. `GET /version`: the API server's version (the emulated version when it runs in emulation mode).
3. The `kubernetes_feature_enabled{name,stage}` metric of the API server (`GET /metrics`) and of each kubelet
   (`GET /api/v1/nodes/<node>/proxy/metrics`): the gate's effective state after flags, defaults and the platform's
   overrides, which is the answer. Kubelet-side features (in-place resize, sidecars, swap, user namespaces) are
   judged on the node that runs the pod. Both reads are GET-only and reduced to the gate list inside the client
   (`Kube.feature_gates`); the body is never kept.
4. OpenAPI v3 (`/openapi/v3/api/v1`), only when the API server's metric cannot be read: whether the schema has the
   feature's field at all (a server that predates the feature does not). It shows the version knows the field, not
   that the gate is on.
5. The server-side dry run of the change itself, which the proposal always performs, is the last word on the API
   server; nothing can dry-run the kubelet, which is why its metric matters.
6. The static table `configs/k8s/feature_gates.json` (built by scripts/generate_feature_gates.py from the
   Kubernetes website's feature-gate data): the gate's stage and default for the component's version. It decides
   only when 3 could not be read, and then says so (`source: "static"`, with a note why). A gate a metric does not
   list is looked up there too (a removed GA gate is unconditionally on). A version newer than the table uses its
   last column and is labelled extrapolated.

A feature's state is `{"enabled": true | false | null, "stage": "alpha" | "beta" | "ga" | "deprecated" | "removed" |
"absent" | null, "source": "apiserver" | "kubelet:<node>" | "static", "version": "1.36", "note": ...}`; `null` is
unknown (no metric, and the gate is not in the table).

Reads are cached for a few minutes per client (`K8S_FEATURES_TTL_SECONDS`; a failed read for 2 minutes): a gate only
changes when its component restarts, and an API server's metrics are several MB. Nothing here refuses anything; the
callers (`resize_pod`, the `features` read, the model's context for generic operations) decide what a state means.
"""

import asyncio
import json
import os
import re
import time
import weakref
from dataclasses import dataclass
from functools import lru_cache

from common.config_paths import config_file

from .client import api_status, safe_error

TTL_SECONDS = float(os.getenv("K8S_FEATURES_TTL_SECONDS", "300"))
_ERROR_TTL_SECONDS = 120.0
# Kubelet metrics are read for the nodes a request is about, or for a sample of these many nodes (one per distinct
# kubelet version first): a kubelet's metrics are a few hundred KB and a cluster can have hundreds of nodes.
MAX_NODES_READ = int(os.getenv("K8S_FEATURES_MAX_NODES", "6"))
_MAX_NODE_NAMES = 10
_VERSION = re.compile(r"v?(\d+)\.(\d+)")
_GATE = re.compile(r"[A-Za-z0-9]{1,100}")


@dataclass(frozen=True)
class Feature:
    """A feature the agent knows something about: its gate, the components that must have it on, what it is, and
    optionally a field of the API (`group_version`, `kind`, dotted path) that only a server that knows the feature
    has in its schema."""

    gate: str
    components: tuple
    what: str
    field: tuple | None = None


RESIZE_GATE = "InPlacePodVerticalScaling"
_POD = ("api/v1", "Pod")
# What the model and a person asking "what does this cluster support" are told about. Any other gate can be
# asked for by name.
RELEVANT = (
    Feature(RESIZE_GATE, ("apiserver", "kubelet"), "change a running pod's CPU/memory in place (pods/resize)", (*_POD, "spec.containers.resizePolicy")),
    Feature("InPlacePodVerticalScalingInitContainers", ("apiserver", "kubelet"), "in-place resize of init and sidecar containers"),
    Feature("InPlacePodLevelResourcesVerticalScaling", ("apiserver", "kubelet"), "in-place resize of a pod's pod-level resources"),
    Feature("InPlacePodVerticalScalingExclusiveCPUs", ("kubelet",), "in-place resize of pods that hold exclusive CPUs (static CPU manager policy)"),
    Feature("PodLevelResources", ("apiserver", "kubelet"), "pod-level requests and limits (spec.resources)", (*_POD, "spec.resources")),
    Feature("SidecarContainers", ("apiserver", "kubelet"), "native sidecars: init containers with restartPolicy Always", (*_POD, "spec.initContainers.restartPolicy")),
    Feature("UserNamespacesSupport", ("apiserver", "kubelet"), "pods that run in a user namespace (hostUsers: false)", (*_POD, "spec.hostUsers")),
    Feature("NodeSwap", ("kubelet",), "swap on nodes (kubelet memorySwap)"),
    Feature("ImageVolume", ("apiserver", "kubelet"), "image volumes (an OCI image mounted as a volume)"),
    Feature("DynamicResourceAllocation", ("apiserver", "kubelet"), "dynamic resource allocation (ResourceClaims, devices)"),
    Feature("MutatingAdmissionPolicy", ("apiserver",), "MutatingAdmissionPolicy and MutatingAdmissionPolicyBinding (in-API-server mutation)"),
    Feature("HPAScaleToZero", ("apiserver",), "HorizontalPodAutoscaler minReplicas of 0"),
)


# ---------------------------------------------------------------- versions and the static table


# A Kubernetes version as components report it: v1.36.5, 1.36, v1.36.5-eks-91f89a9, v1.37.0-alpha.1+abcdef.
_VERSION_TEXT = re.compile(r"v?\d{1,3}\.\d{1,3}(?:\.\d{1,5})?(?:[-+][0-9A-Za-z][0-9A-Za-z.+-]{0,62})?")


def version_text(text) -> str | None:
    """`text` when it is a Kubernetes version and nothing else, or None. A node's `kubeletVersion` is written by
    the node itself (its kubelet, or whoever can patch the Node's status): it goes into evidence lines a model
    reads and into the keys of the capability map, so anything that is not a bounded version string is treated
    as unknown instead of being repeated."""
    return text if isinstance(text, str) and _VERSION_TEXT.fullmatch(text) else None


def minor_of(text) -> tuple[int, int] | None:
    """`(1, 36)` from `v1.36.5-eks-91f89a9` (or `1.36`); None when `text` is not a version."""
    match = _VERSION.match(version_text(text) or "")
    return (int(match.group(1)), int(match.group(2))) if match else None


def label(minor: tuple[int, int] | None) -> str | None:
    return f"{minor[0]}.{minor[1]}" if minor else None


def server_minor(doc: dict) -> tuple[tuple[int, int] | None, bool]:
    """The version the API server behaves as, and whether that is an emulated one: `/version` carries
    `emulationMajor`/`emulationMinor` when it runs in emulation mode (feature defaults follow it), otherwise
    `gitVersion` (the `minor` field can read "36+" on managed clusters)."""
    emulated = minor_of(f"{doc.get('emulationMajor')}.{doc.get('emulationMinor')}") if doc.get("emulationMinor") else None
    binary = minor_of(doc.get("gitVersion"))
    return (emulated or binary), bool(emulated and emulated != binary)


@lru_cache(maxsize=1)
def table() -> dict:
    """The static feature-gate table, or {} when it cannot be read (the agent then has no fallback and says so)."""
    try:
        return json.loads(config_file("feature_gates.json", "k8s").read_text(encoding="utf-8"))
    except (OSError, ValueError, FileNotFoundError):
        return {}


def static_entry(gate: str, minor: tuple[int, int] | None) -> dict | None:
    """`{"stage", "enabled", "extrapolated"}` the table gives a gate at a version, or None when it cannot say (no
    version, older than the table, a gate it does not list). A gate that does not exist yet at that version is
    `absent` and off; a removed one keeps the default of the stage before its removal."""
    gates, minors = table().get("gates") or {}, table().get("minors") or []
    if not gates or not minors or minor is None or gate not in gates:
        return None
    first, last = minor_of(minors[0]), minor_of(minors[-1])
    if minor < first:
        return None
    extrapolated = minor > last
    cell = gates[gate].get(minors[-1] if extrapolated else label(minor))
    if cell is None:
        return {"stage": "absent", "enabled": False, "extrapolated": extrapolated}
    return {"stage": cell[0], "enabled": bool(cell[1]), "extrapolated": extrapolated}


def history(gate: str) -> str | None:
    """A gate's stages across the table's minors, as "alpha 1.30-1.32, beta 1.33-1.34, ga 1.35-1.37"."""
    row = (table().get("gates") or {}).get(gate)
    if not row:
        return None
    runs: list[list] = []
    for minor in table().get("minors") or []:
        cell = row.get(minor)
        if cell is None:
            continue
        name = cell[0] if cell[0] in ("removed", "ga") else f"{cell[0]} ({'on' if cell[1] else 'off'} by default)"
        if runs and runs[-1][0] == name:
            runs[-1][2] = minor
        else:
            runs.append([name, minor, minor])
    return ", ".join(f"{n} {a}" if a == b else f"{n} {a}-{b}" for n, a, b in runs)


# ---------------------------------------------------------------- reading the cluster (cached)

_cache: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_locks: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
# Entries per client: the API server's gates, a few OpenAPI field probes, and the kubelets read lately.
_MAX_CACHED = 256


def _read_error(exc: Exception) -> str:
    """Why a gate read failed, as the HTTP status only (`HTTP 403 Forbidden`) or the exception's class: an error body
    from a kubelet (through the node proxy) is the node's own text, and this goes into proposals, artifacts and
    model prompts."""
    status = api_status(exc)
    return f"HTTP {status} {getattr(exc, 'reason', '') or ''}".strip() if status is not None else type(exc).__name__


async def _cached(kube, key: str, loader, refresh: bool = False):
    """`loader()` once per `key` and client for TTL_SECONDS. A failure is cached too, as `{"error": text}`, so a
    cluster that refuses the read is not asked on every request."""
    lock = _locks.setdefault(kube, {}).setdefault(key, asyncio.Lock())
    async with lock:
        store = _cache.setdefault(kube, {})
        hit = store.get(key)
        if hit and not refresh and time.monotonic() < hit[0]:
            return hit[1]
        try:
            value, ttl = await loader(), TTL_SECONDS
        except Exception as exc:  # noqa: BLE001 — an unreadable source is a state, not a failure
            value, ttl = {"error": _read_error(exc)}, _ERROR_TTL_SECONDS
        store[key] = (time.monotonic() + ttl, value)
        _evict(kube, keep=key)
        return value


def _evict(kube, keep: str) -> None:
    """Keeps a client's cache to `_MAX_CACHED` entries (nodes come and go): expired ones go first, then those that
    expire soonest; a key's lock goes with its entry unless a read holds it."""
    store, locks = _cache.get(kube) or {}, _locks.get(kube) or {}
    if len(store) <= _MAX_CACHED:
        return
    now = time.monotonic()
    for key in sorted((k for k in store if k != keep), key=lambda k: store[k][0]):
        if len(store) <= _MAX_CACHED and store[key][0] > now:
            break
        del store[key]
        if key in locks and not locks[key].locked():
            del locks[key]


async def _gate_reading(kube, node: str | None) -> dict:
    gates = await kube.feature_gates(node)
    if not gates:
        raise ValueError("the metrics answer lists no kubernetes_feature_enabled gate")
    return {"gates": gates}


async def api_server_gates(kube, refresh: bool = False) -> dict:
    """`{"gates": {...}}` the API server reports, or `{"error": ...}`."""
    return await _cached(kube, "apiserver", lambda: _gate_reading(kube, None), refresh)


async def kubelet_gates(kube, node: str, refresh: bool = False) -> dict:
    """`{"gates": {...}}` the kubelet of `node` reports, or `{"error": ...}`."""
    return await _cached(kube, f"kubelet:{node}", lambda: _gate_reading(kube, node), refresh)


async def _once(call):
    return await call()


async def server_version(kube, retry=_once) -> dict:
    """`{"version": "v1.36.5-eks-...", "minor": (1, 36), "emulated": False}` from `/version` (not cached: one cheap
    request; `retry` wraps it), or `{"error": ...}`."""
    try:
        doc = await retry(lambda: kube.server_version())
    except Exception as exc:  # noqa: BLE001
        return {"error": safe_error(exc), "version": None, "minor": None, "emulated": False}
    minor, emulated = server_minor(doc or {})
    return {"version": (doc or {}).get("gitVersion"), "minor": minor, "emulated": emulated}


def schema_has_field(doc: dict, kind: str, path: str) -> bool | None:
    """Whether a kind's OpenAPI v3 schema has the dotted field `path` (arrays are walked through their items); None
    when the document has no schema for the kind (it says nothing about the field)."""
    schemas = (doc.get("components") or {}).get("schemas") or {}

    def deref(schema: dict) -> dict:
        for _ in range(12):
            ref = schema.get("$ref") or next((s["$ref"] for s in schema.get("allOf") or [] if isinstance(s, dict) and s.get("$ref")), None)
            if not ref:
                return schema
            schema = schemas.get(str(ref).rsplit("/", 1)[-1]) or {}
        return schema

    current = next((s for s in schemas.values() if any(g.get("kind") == kind for g in s.get("x-kubernetes-group-version-kind") or [])), None)
    if current is None:
        return None
    for segment in path.split("."):
        current = deref(current)
        if current.get("type") == "array" or "items" in current:
            current = deref(current.get("items") or {})
        properties = current.get("properties") or {}
        if segment not in properties:
            return False
        current = properties[segment]
    return True


async def field_presence(kube, probes: list[tuple]) -> dict:
    """`{(group_version, kind, path): True | False | None}` from OpenAPI v3, one document download per group version
    (None: the document could not be read). Cached."""
    out: dict = {}
    missing = []
    for probe in probes:
        hit = (_cache.get(kube) or {}).get("field:" + "|".join(probe))
        if hit and time.monotonic() < hit[0]:
            out[probe] = hit[1]
        else:
            missing.append(probe)
    for group_version in sorted({p[0] for p in missing}):
        wanted = [p for p in missing if p[0] == group_version]
        try:
            doc = await kube.openapi_document(group_version)
            answers = {p: schema_has_field(doc, p[1], p[2]) for p in wanted}
            ttl = TTL_SECONDS
        except Exception:  # noqa: BLE001 — unreadable is unknown
            answers, ttl = {p: None for p in wanted}, _ERROR_TTL_SECONDS
        for probe, answer in answers.items():
            _cache.setdefault(kube, {})["field:" + "|".join(probe)] = (time.monotonic() + ttl, answer)
            _evict(kube, keep="field:" + "|".join(probe))
            out[probe] = answer
    return out


# ---------------------------------------------------------------- one gate on one component


def resolve(gate: str, reading: dict, minor: tuple[int, int] | None, source: str) -> dict:
    """The state of `gate` on one component: from its own metric when that was read and lists the gate, otherwise
    from the static table for the component's version (`source: "static"`, with a `note` saying why)."""
    metric = (reading.get("gates") or {}).get(gate)
    if metric:
        return {"enabled": metric["enabled"], "stage": metric["stage"], "source": source, "version": label(minor)}
    why = (
        f"its metrics could not be read ({reading['error']})" if reading.get("error")
        else "its metrics do not list this gate"
    )
    static = static_entry(gate, minor)
    if static is None:
        reason = "no version known" if minor is None else "the static table does not know this gate at this version"
        return {"enabled": None, "stage": None, "source": "static", "version": label(minor), "note": f"unknown: {why}; {reason}"}
    detail = f"{static['stage']}, {'on' if static['enabled'] else 'off'} by default in {label(minor)}" + (" (extrapolated from the newest column of the table)" if static["extrapolated"] else "")
    return {"enabled": static["enabled"], "stage": static["stage"], "source": "static", "version": label(minor), "note": f"{why}; the static table says {detail}"}


def _describe(entry: dict) -> str:
    state = {True: "on", False: "off", None: "unknown"}[entry.get("enabled")]
    stage = f", {entry['stage']}" if entry.get("stage") else ""
    where = {"apiserver": "API server metric", "static": "static table"}.get(entry.get("source"), "kubelet metric" if str(entry.get("source")).startswith("kubelet") else str(entry.get("source")))
    return f"{state}{stage}, {where}"


def collapse(entries: dict) -> list[dict]:
    """`{node: state}` as one group per identical state, each with its node names (bounded): a cluster whose
    kubelets agree is one line."""
    groups: dict = {}
    for node, entry in entries.items():
        key = json.dumps({k: v for k, v in entry.items() if k != "source"}, sort_keys=True)
        group = groups.setdefault(key, {**entry, "source": "static" if entry.get("source") == "static" else "kubelet", "nodes": [], "node_count": 0})
        group["node_count"] += 1
        if len(group["nodes"]) < _MAX_NODE_NAMES:
            group["nodes"].append(node)
    return list(groups.values())


def sample_nodes(nodes: list[dict], limit: int | None = None) -> list[dict]:
    """At most `limit` nodes to read kubelet metrics from: one per distinct kubelet version first (ready ones
    before the rest), then more of the same, in name order."""
    limit = limit or MAX_NODES_READ
    ordered = sorted((n for n in nodes if n.get("name")), key=lambda n: (not n.get("ready", True), n["name"]))
    picked, seen = [], set()
    for node in ordered:
        if version_text(node.get("kubelet_version")) not in seen:
            seen.add(version_text(node.get("kubelet_version")))
            picked.append(node)
    picked = picked[:limit]
    for node in ordered:
        if len(picked) >= limit:
            break
        if node not in picked:
            picked.append(node)
    return picked


# ---------------------------------------------------------------- in-place resize


def resize_rules(api_minor: tuple[int, int] | None, kubelet_minor: tuple[int, int] | None) -> dict:
    """What in-place resize does at these versions, from the Kubernetes documentation of each release (the
    "Limitations" of https://kubernetes.io/docs/tasks/configure-pod-container/resize-container-resources/ at
    release-1.33, release-1.34 and release-1.35, the v1.33 beta blog, the v1.35 GA blog, KEP-1287):

    - Memory limit decrease. 1.33: the API rejects it unless the container's memory resizePolicy is
      RestartContainer (requests can be lowered). 1.34 (the release notes list it among the 1.34 improvements; the
      GA blog counts it among the changes since 1.33) and later: allowed; under NotRequired the kubelet only
      makes a best-effort attempt to avoid an OOM kill, and a resize whose new limit is below current usage stays
      "in progress". The API server validates, so its version decides whether it is rejected; the kubelet's decides
      whether it applies the decrease at all.
    - Progress reporting. 1.33 moved the status from `status.resize` to the pod conditions PodResizePending and
      PodResizeInProgress; the agent reads the conditions only.
    """
    known = [m for m in (api_minor, kubelet_minor) if m]
    return {
        "memory_limit_decrease_rejected_without_restart": bool(api_minor and api_minor < (1, 34)),
        "kubelet_may_not_apply_memory_decrease": bool(kubelet_minor and kubelet_minor < (1, 34)),
        "progress_in_conditions": bool(known) and min(known) >= (1, 33),
    }


async def resize_support(kube, node: str | None, kubelet_version: str | None, refresh: bool = False, retry=_once) -> dict:
    """Whether a pod on `node` can be resized in place, and the evidence: the API server serves `pods/resize`, and
    InPlacePodVerticalScaling is on both on the API server and on that node's kubelet (each from its metric, the
    static table when the metric cannot be read). `supported` is False with a `reason` when any of that fails or
    cannot be established; the rest is for the proposal. `refresh` reads the gates again instead of using the
    cache (the approval-time check); `retry` wraps the two cheap reads (`/version`, `/api/v1`) so that one transient 5xx
    is not "no longer available" at apply.

    Keys: supported, reason, server_version, kubelet_version, node, served, api_server, kubelet, evidence (lines
    for a person), rules (resize_rules), version_error.
    """
    kubelet_version = version_text(kubelet_version)  # None ("unknown") for anything that is not a version
    out: dict = {"supported": False, "reason": None, "server_version": None, "kubelet_version": kubelet_version, "node": node, "served": None, "evidence": []}
    version = await server_version(kube, retry)
    out["server_version"] = version.get("version")
    if version.get("error"):
        out["version_error"] = version["error"]
    api_minor, shown = version.get("minor"), version.get("version") or "of unknown version"
    try:
        names = await retry(lambda: kube.core_resources())
    except Exception as exc:  # noqa: BLE001
        out["reason"] = f"API discovery (/api/v1) could not be read: {safe_error(exc)}"
        out["evidence"].append(f"API server {shown}: API discovery (/api/v1) could not be read")
        return out
    out["served"] = "pods/resize" in names
    if not out["served"]:
        known = history(RESIZE_GATE)
        out["reason"] = (
            f"the API server ({shown}) does not serve pods/resize: in-place pod resize needs the "
            f"{RESIZE_GATE} feature" + (f" (stages by minor: {known})" if known else "")
        )
        out["evidence"].append(f"API server {shown}: does not serve pods/resize (API discovery)")
        return out
    out["evidence"].append(f"API server {shown}: serves pods/resize (API discovery)")

    api_reading = await api_server_gates(kube, refresh)
    api = resolve(RESIZE_GATE, api_reading, api_minor, "apiserver")
    if api["source"] == "static":
        # No metric: does the schema at least know the field? A server that predates the feature does not.
        known = (await field_presence(kube, [(*_POD, "spec.containers.resizePolicy")])).get((*_POD, "spec.containers.resizePolicy"))
        api["openapi_has_resizePolicy"] = known
        if known is False:
            api.update({"enabled": False, "note": f"{api.get('note')}; its OpenAPI schema has no container resizePolicy field"})
    out["api_server"] = api
    out["evidence"].append(f"API server: {RESIZE_GATE} {_describe(api)}" + (f" ({api['note']})" if api.get("note") else ""))
    if api["enabled"] is not True:
        out["reason"] = (
            f"the API server ({shown}) has {RESIZE_GATE} " + ("off" if api["enabled"] is False else "in an unknown state")
            + f" ({api.get('note') or _describe(api)}), so pods/resize does not resize pods"
        )
        return out

    if not node:
        out["reason"] = "the pod's node is unknown, so its kubelet cannot be checked"
        return out
    kubelet_minor = minor_of(kubelet_version)
    kubelet = resolve(RESIZE_GATE, await kubelet_gates(kube, node, refresh), kubelet_minor, f"kubelet:{node}")
    out["kubelet"] = kubelet
    out["evidence"].append(f"kubelet of node {node} ({kubelet_version or 'unknown version'}): {RESIZE_GATE} {_describe(kubelet)}" + (f" ({kubelet['note']})" if kubelet.get("note") else ""))
    if kubelet["enabled"] is not True:
        out["reason"] = (
            f"its node {node} runs kubelet {kubelet_version or 'of unknown version'}, where {RESIZE_GATE} is "
            + ("off" if kubelet["enabled"] is False else "in an unknown state")
            + f" ({kubelet.get('note') or _describe(kubelet)}): the kubelet would not carry out a resize"
        )
        return out
    out["rules"] = resize_rules(api_minor, kubelet_minor)
    out["supported"] = True
    return out


# ---------------------------------------------------------------- the cluster's feature map


async def capability_map(kube, nodes: list[dict] | None, gate: str | None = None, refresh: bool = False, max_nodes: int | None = None) -> dict:
    """What this cluster supports: for each relevant feature (or the one `gate` asked for, any gate), its state on the
    API server and on the kubelets, each from the component's own metric where readable. Kubelet metrics are read
    for a sample of `nodes` (see `sample_nodes`), and the answer says so. `summary` is the same in a few lines."""
    version = await server_version(kube)
    api_minor = version.get("minor")
    api_reading = await api_server_gates(kube, refresh)
    chosen = sample_nodes(nodes or [], max_nodes)
    readings = await asyncio.gather(*(kubelet_gates(kube, n["name"], refresh) for n in chosen))
    by_node = {n["name"]: (n, r) for n, r in zip(chosen, readings)}
    if gate is None:
        features = list(RELEVANT)
    elif not _GATE.fullmatch(str(gate)):
        raise ValueError(f"invalid feature gate name {gate!r}")
    else:
        # Any gate can be asked for; one the agent knows keeps its description and the components it needs.
        features = [next((f for f in RELEVANT if f.gate == gate), Feature(gate, ("apiserver", "kubelet"), "the gate you asked about"))]
    probes = [f.field for f in features if f.field and "apiserver" in f.components and api_reading.get("error") and not (api_reading.get("gates") or {}).get(f.gate)]
    fields = await field_presence(kube, probes) if probes else {}
    result: dict = {}
    for feature in features:
        entry: dict = {"what": feature.what}
        if "apiserver" in feature.components:
            state = resolve(feature.gate, api_reading, api_minor, "apiserver")
            if feature.field in fields:
                state["openapi_has_field"] = fields[feature.field]
            entry["apiserver"] = state
        if "kubelet" in feature.components and by_node:
            entry["kubelet"] = collapse({
                name: resolve(feature.gate, reading, minor_of(node.get("kubelet_version")), f"kubelet:{name}")
                for name, (node, reading) in by_node.items()
            })
        stages = history(feature.gate)
        if stages:
            entry["stages"] = stages
        result[feature.gate] = entry
    versions: dict = {}
    for node in nodes or []:
        reported = version_text(node.get("kubelet_version")) or "unknown"
        versions[reported] = versions.get(reported, 0) + 1
    unreadable = {name: r["error"] for name, (_n, r) in by_node.items() if r.get("error")}
    out = {
        "server_version": version.get("version"),
        "server_version_emulated": version.get("emulated") or None,
        "sources": {
            "apiserver_metrics": "read" if api_reading.get("gates") else f"unreadable: {api_reading.get('error')}",
            "kubelet_metrics": {
                "nodes_total": len(nodes or []),
                "nodes_read": [name for name in by_node if name not in unreadable],
                "nodes_unreadable": unreadable,
                "kubelet_versions": versions,
                "sampled": len(chosen) < len(nodes or []),
            },
            "static_table": (table().get("source") or {}).get("commit") or ("missing" if not table() else "loaded"),
        },
        "features": result,
    }
    if gate is None and api_reading.get("gates"):
        gates = api_reading["gates"]
        out["api_server_gates"] = {"enabled": sorted(g for g, s in gates.items() if s["enabled"]), "disabled": sorted(g for g, s in gates.items() if not s["enabled"])}
    out["summary"] = summary(out)
    return out


def summary(fmap: dict) -> str:
    """The feature map in a few lines, for a model's context and a proposal's notes."""
    sources = fmap.get("sources") or {}
    kubelets = sources.get("kubelet_metrics") or {}
    lines = [
        f"Kubernetes {fmap.get('server_version') or 'of unknown version'}"
        + (" (emulated version)" if fmap.get("server_version_emulated") else "")
        + f"; API server gates: {'read' if str(sources.get('apiserver_metrics')) == 'read' else 'not readable (static table used)'}; kubelet gates read on {len(kubelets.get('nodes_read') or [])} of "
        + f"{kubelets.get('nodes_total', 0)} nodes" + (" (a sample, one per kubelet version first)" if kubelets.get("sampled") else "") + "."
    ]
    for gate, entry in (fmap.get("features") or {}).items():
        parts = []
        if entry.get("apiserver"):
            parts.append("API server " + _describe(entry["apiserver"]))
        for group in entry.get("kubelet") or []:
            parts.append(f"kubelet on {group['node_count']} node(s): " + _describe(group))
        lines.append(f"- {gate} ({entry['what']}): " + ("; ".join(parts) or "no state read"))
    return "\n".join(lines)
