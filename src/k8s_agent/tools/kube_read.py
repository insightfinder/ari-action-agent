"""Sanitized reads of anything the API server serves, for the capabilities that show cluster content.

Everything here goes through the client's sanitized verbs (`client.clean`): a Secret's values come back
masked, credentials in the rest are scrubbed, logs and other free text are fenced as untrusted. None of it
needs an approval, because none of it can change the cluster or run anything in it: exec, attach, proxy,
portforward and cp are not reads and are not served here (they are proposed, approved and applied like any change).

Besides get, list, logs, watch, raw and api-resources, the reads kubectl offers on top of the API:

- `describe`: the object, the events about it (`involvedObject`), its owner chain, and for a pod its containers'
  states, as `kubectl describe` puts them together.
- `explain`: a kind's or a field's schema from the API server's OpenAPI v3 document (`kubectl explain`).
- `wait` (and `rollout-status`): a bounded wait (at most MAX_WAIT_SECONDS) for a condition, a JSONPath value,
  creation, deletion or a finished rollout, through short bounded watches.
- `diff`: what a create, update, patch or apply would change, from a server-side dry run. Only where that dry
  run is known to be one (`discovery.dry_run_supported`, `operations.not_dry_runnable`); anything else is refused
  and has to be proposed. Nothing here can send a write that is not a dry run: `_diff` passes `dry_run=True` as a
  constant and `operations.execute` refuses a dry run of what would act.
- `top`: pod and node CPU and memory from metrics.k8s.io, sorted; a clear gap when no metrics API is served.
- `rollout-history`: a Deployment's ReplicaSets or a StatefulSet's/DaemonSet's ControllerRevisions, by revision.
- `can-i`, `can-i-list` and `whoami`: SelfSubjectAccessReview, SelfSubjectRulesReview and SelfSubjectReview. POSTs
  on the wire that store nothing, about the agent's own identity only. Asking for another user (`kubectl auth can-i
  --as`) is refused here: impersonation is acting as someone else, and a SubjectAccessReview (which names the
  user) or a TokenReview (which carries a credential) shows what another identity may do or whether a credential
  works. Those are generic operations, proposed and approved, and never dry-run before approval
  (`operations.not_dry_runnable`: their dry run answers for real).
- `raw`: a GET of the non-resource paths that are safe to show unapproved (version, health, metrics, OpenAPI, API
  discovery, the service-account issuer's public discovery). Control-plane logs, /debug, /flagz and every other
  non-resource path are a `get` operation, proposed and approved. Resource paths are refused, so every object comes
  through get and list, where it is sanitized as one.
"""

import asyncio
import heapq
import json
import re
import time

from ..stepkit import cluster_message
from . import carry, discovery, operations, read, views
from .client import (
    PodText,
    api_status,
    clean,
    clean_text,
    get_client,
    raw_path,
    safe_error,
    without_fingerprints,
)
from .quantities import cpu_millis, format_cpu, format_memory, memory_bytes

READ_VERBS = (
    "get", "list", "logs", "watch", "raw", "api-resources", "describe", "explain", "wait", "diff", "top", "rollout-history",
    "can-i", "can-i-list", "whoami",
)
_VERB_ALIASES = {
    "auth-can-i": "can-i", "rules": "can-i-list", "auth-can-i-list": "can-i-list", "auth-whoami": "whoami",
    "history": "rollout-history", "rollout-status": "rollout-status",
}
# One request's reads together, as JSON characters: what the worker holds in memory (512Mi in the chart) several times over
# while it sanitizes them. Everything that was asked for is returned below it.
MAX_RESULT_CHARS = 8_000_000
MAX_WAIT_SECONDS = 300
# One watch of a wait: the API server holds it open this long unless the object changes sooner.
_WAIT_ROUND_SECONDS = 5
MAX_OWNER_DEPTH = 5
# Fields that would make a self review about someone else. Refused, never dropped: an answer for the agent given to
# a question about another user would be wrong.
_IMPERSONATION = ("as", "asGroup", "asGroups", "asUid", "user", "groups", "uid", "impersonate", "extra")
_RESOURCE_VERB = re.compile(r"[a-z*]{1,40}")
_FIELD_PART = re.compile(r"[A-Za-z0-9_$-]{1,100}")
_WORKLOADS = ("Deployment", "StatefulSet", "DaemonSet")


def fit(result: dict, limit: int = MAX_RESULT_CHARS) -> dict:
    """`result` cut to `limit`: a list loses items from its end (and says how many it had), a log or another text its
    oldest part, anything else becomes a preview."""
    size = len(json.dumps(result, default=str))
    if size <= limit:
        return result
    for key in ("items", "events", "resources", "rows", "revisions", "fields", "objects"):
        if isinstance(result.get(key), list):
            room = limit - len(json.dumps({**result, key: []}, default=str)) - 60
            kept = []
            for item in result[key]:
                room -= len(json.dumps(item, default=str)) + 2
                if room < 0:
                    break
                kept.append(item)
            return {**result, key: kept, "truncated": True, "returned": len(kept), "of": len(result[key])}
    for key in ("log", "text"):
        if isinstance(result.get(key), str):
            over = size - limit + 200
            shorten = _shorten_end if result.get("part") == "first" else carry.shorten
            return {**result, key: shorten(result[key], max(1, len(result[key]) - over)), "truncated": True}
    return {"truncated": True, "size": size, "preview": json.dumps(result, default=str)[: limit // 2]}


def _shorten_end(text: str, chars: int) -> str:
    """The first `chars` characters of a text, whole lines, inside its fence when it has one, with a line that says what is left out."""
    lines = text.split("\n")
    fenced = len(lines) > 2 and lines[0].startswith("<<<") and lines[-1].startswith("<<<END")
    body = "\n".join(lines[1:-1] if fenced else lines)
    kept = body[:chars].rpartition("\n")[0]
    out = [*([kept] if kept else []), f"[{len(body) - len(kept)} later characters left out: larger than one result can carry]"]
    return "\n".join([lines[0], *out, lines[-1]] if fenced else out)


def fit_together(results: list) -> tuple:
    """`(results, cut)`: the answers of one request, the largest of them cut (`fit`) until one result can carry them all."""
    results, cut = list(results), False
    for _ in range(20):
        packed = carry.packed(results)
        if packed <= carry.MAX_PACKED_BYTES:
            break
        cut, sizes = True, [len(json.dumps(r, default=str)) for r in results]
        share = min(0.9, 0.95 * carry.MAX_PACKED_BYTES / packed)
        results = [fit(r, max(1_000, int(size * share))) if size * 2 >= max(sizes) else r for r, size in zip(results, sizes)]
    return results, cut


def _limit(value, default: int, maximum: int) -> int:
    try:
        number = int(value) if value is not None and not isinstance(value, bool) else default
    except (TypeError, ValueError):
        number = default
    return max(1, min(number, maximum))


async def kube_read(request: dict, limit: int = MAX_RESULT_CHARS) -> dict:
    """One read: `{"verb": <one of READ_VERBS>, ...}` (see the module docstring), of at most `limit` JSON characters. An
    answer the request itself rules out (an unknown kind, a missing name, a 403 or 404 from the API server) comes back
    as `{"error": ...}`; only a failure to reach the API server raises."""
    kube = get_client()
    if not isinstance(request, dict):
        return {"error": "a read is an object"}
    verb = str(request.get("verb") or "").strip().lower().replace("_", "-").replace(" ", "-")
    verb = _VERB_ALIASES.get(verb, verb)
    if verb == "rollout-status":
        verb, request = "wait", {**request, "for": request.get("for") or "rollout"}
    try:
        if verb not in READ_VERBS:
            raise ValueError(
                f"unknown read {request.get('verb')!r} (one of {', '.join(READ_VERBS)}; exec, attach and proxy are proposed as "
                "changes, and so are portforward and cp)"
            )
        if verb in _HANDLERS:
            return fit(await _HANDLERS[verb](kube, request), limit)
        if verb == "api-resources":
            return fit(_first({"resources": (await discovery.index(kube)).table()}, "resources", request), limit)
        if verb == "raw":
            return fit(await _raw(kube, request.get("path"), request.get("query"), limit, request.get("limit")), limit)
        kind = await discovery.resolve(kube, request.get("kind") or ("Pod" if verb == "logs" else ""), request.get("apiVersion"))
        namespace = request.get("namespace") if kind.namespaced else None
        name = request.get("name")
        if verb == "logs":
            if kind.name != "Pod" or kind.group:
                raise ValueError("logs are read from a Pod")
            if not namespace or not name:
                raise ValueError("logs need the pod's namespace and name")
            # A container can print the Secrets it mounts: its log is scrubbed of their values, as an approved exec's
            # output is, and not read at all when they cannot all be read.
            literals, complete = await PodText(kube).values(namespace, name)
            if not complete:
                return {"log": None, "withheld": (
                    "the Secrets this pod can read could not all be read, or hold more values than one answer is scrubbed of, so its "
                    "log could not be scrubbed of their values and was not read")}
            first = _limit(request["headLines"], 1, 10**9) if request.get("headLines") is not None else None
            text = await kube.pod_logs(namespace, name, request.get("container"), bool(request.get("previous")), request.get("tailLines"),
                                   max_bytes=limit, since_seconds=request.get("sinceSeconds"), timestamps=bool(request.get("timestamps")),
                                   scrub=literals, head_lines=first)
            out = {"log": text}
            if first is not None:
                out.update(log=_first_lines(text, first), part="first")
            if getattr(text, "cut", False):
                out.update(truncated=True, note=f"the log is larger than one read returns: this is its {'first' if first else 'newest'} part")
            return fit(out, limit)
        needed = "watch" if verb == "watch" else verb
        if needed not in kind.verbs:
            raise ValueError(f"the API server does not serve {needed} for {kind.name} (it serves: {', '.join(kind.verbs) or 'nothing'})")
        if verb == "get":
            if not name or (kind.namespaced and not namespace):
                raise ValueError(f"get needs the name{' and namespace' if kind.namespaced else ''} of the {kind.name}")
            subresource = request.get("subresource") or None
            # Only the subresources that are a view of the object. `log` is the logs read; exec, attach,
            # portforward and proxy open a connection and are never reads.
            if subresource and (subresource not in ("status", "scale") or subresource not in kind.subresource_verbs):
                raise ValueError(f"{kind.name} has no readable subresource {subresource!r} (status and scale are read this way)")
            return fit({"object": await PodText(kube).objects(kind, await kube.get_clean(kind, name, namespace, subresource))}, limit)
        selectors = (request.get("labelSelector"), request.get("fieldSelector"))
        if verb == "watch":
            watched = await kube.watch(kind, namespace, name, *selectors, request.get("resourceVersion"), request.get("timeoutSeconds"), request.get("maxEvents"))
            return fit(await PodText(kube).objects(kind, watched), limit)
        if request.get("limit") is not None:
            order = request.get("sortBy") if request.get("sortBy") in ("newest", "oldest") else None
            if order or (kind.name == "Event" and kind.group in ("", "events.k8s.io")):
                return fit(await _first_by_time(kube, kind, namespace, selectors, request, limit, order or "newest"), limit)
        items = await PodText(kube).objects(kind, await read.relisted(lambda: kube.list_clean(
            kind, namespace, *selectors, max_items=_limit(request.get("limit"), read.MAX_LISTED, read.MAX_LISTED), max_chars=limit)))
        return fit({"items": list(items), "count": len(items), "incomplete": bool(getattr(items, "incomplete", False))}, limit)
    except (ValueError, KeyError, TypeError) as exc:
        return {"error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        status = api_status(exc)
        if status is not None and 400 <= status < 500:
            return {"error": safe_error(exc)}
        raise RuntimeError(f"read failed: {safe_error(exc)}") from None


def _first(result: dict, key: str, request: dict) -> dict:
    """`result` with the first `limit` items of its list `key`, and how many there are (`of`), when the request has a limit."""
    rows = result[key]
    count = _limit(request.get("limit"), max(1, len(rows)), max(1, len(rows)))
    return result if count >= len(rows) else {**result, key: rows[:count], "returned": count, "of": len(rows)}


async def _first_by_time(kube, kind, namespace, selectors: tuple, request: dict, limit: int, order: str) -> dict:
    """The `limit` newest (or oldest) objects, those first: the API lists objects by name, so its first ones are not the
    latest. Every page is read and only the ones to return are kept, no more of them than `limit` characters hold."""
    count = _limit(request.get("limit"), read.MAX_LISTED, read.MAX_LISTED)
    when = views.event_time if kind.name == "Event" else (lambda item: (item.get("metadata") or {}).get("creationTimestamp"))
    pick = heapq.nlargest if order == "newest" else heapq.nsmallest
    kept: list = []  # (time, characters, object), in order
    seen = 0
    cut: str | None = None  # the time of the first one left out for its size: none that comes after it may take its place

    def start():
        nonlocal kept, seen, cut
        kept, seen, cut = [], 0, None

        async def take(items) -> None:
            nonlocal kept, seen, cut
            seen += len(items)
            sized = [(str(when(item) or ""), len(json.dumps(item, default=str)), item) for item in items]
            if cut is not None:
                sized = [entry for entry in sized if (entry[0] > cut if order == "newest" else entry[0] < cut)]
            room, kept = limit, pick(count, [*kept, *sized], key=lambda entry: entry[0])
            for at, (_, size, _) in enumerate(kept):
                room -= size
                if room < 0 and at:
                    cut = kept[at][0]
                    kept = kept[:at]
                    break

        return take

    label_selector, field_selector = selectors
    incomplete = await read.paged(lambda token: kube.list_page_clean(kind, namespace, label_selector, token, field_selector), start)
    shown = await PodText(kube).objects(kind, [item for _, _, item in kept])
    out = {"items": shown, "count": len(shown), "of": seen, "incomplete": incomplete}
    if incomplete:
        out["note"] = f"there are more than the {seen} {kind.name} objects one listing reads: some that are not read may be {order.replace('est', 'er')} than these"
    if len(shown) < min(count, seen):
        out.update(truncated=True, returned=len(shown))
    return out


def _first_lines(text: str, count) -> str:
    """The first `count` lines of a text, inside its fence when it has one."""
    lines = str(text).rstrip("\n").split("\n")
    fenced = len(lines) >= 2 and lines[0].startswith("<<<") and lines[-1].startswith("<<<END")
    body = lines[1:-1] if fenced else lines
    kept = body[: _limit(count, max(1, len(body)), max(1, len(body)))]
    return "\n".join([lines[0], *kept, lines[-1]] if fenced else kept)


async def _raw(kube, path, query, limit: int, most=None) -> dict:
    """A non-resource GET of a path that is safe to show unapproved: version, health (/healthz, /livez, /readyz),
    metrics, OpenAPI documents, API discovery (/api, /apis) and the service-account issuer's public discovery
    (/.well-known/openid-configuration, /openid/v1/jwks). Anything else (control-plane logs, /debug, /flagz,
    /statusz, ...) can hold sensitive data and is a get operation, proposed and approved."""
    if query is not None and (not isinstance(query, dict) or not all(isinstance(v, (str, int, float)) and not isinstance(v, bool) for v in query.values())):
        raise ValueError("query is an object of plain values")
    try:
        raw_path(path)
    except ValueError as exc:
        if "is a resource path" in str(exc):
            raise
        raise ValueError(
            f"{path!r} is not read without approval: control-plane logs, debug and configuration endpoints can hold sensitive "
            "data. Propose it as a change instead (a get operation of that path), which a person approves"
        ) from None
    out = await kube.raw_get(path, query, limit)
    return {**out, "text": _first_lines(out["text"], most)} if most is not None and isinstance(out.get("text"), str) else out


async def _one(kube, request: dict, verb: str):
    """The kind, namespace and name of a read of one object, checked."""
    kind = await discovery.resolve(kube, request.get("kind") or "", request.get("apiVersion"))
    namespace = request.get("namespace") if kind.namespaced else None
    name = request.get("name")
    if not isinstance(name, str) or not name or (kind.namespaced and not namespace):
        raise ValueError(f"{verb} needs the name{' and namespace' if kind.namespaced else ''} of the {kind.name}")
    if "get" not in kind.verbs:
        raise ValueError(f"the API server does not serve get for {kind.name} (it serves: {', '.join(kind.verbs) or 'nothing'})")
    return kind, namespace, name


def _answerable(exc: Exception) -> str | None:
    """The text of a failure that is the API's answer about one part of a read (a 4xx, an unknown kind), or None."""
    status = api_status(exc)
    if status is not None and 400 <= status < 500:
        return safe_error(exc)
    if status is None and isinstance(exc, ValueError):
        return str(exc)
    return None


# ---------------------------------------------------------------- describe


async def _describe(kube, request: dict) -> dict:
    kind, namespace, name = await _one(kube, request, "describe")
    text = PodText(kube)
    obj = await text.objects(kind, await kube.get_clean(kind, name, namespace))
    out = {"object": obj, "owners": await _owners(kube, obj, namespace)}
    out.update(await _events_of(kube, kind, obj, text, request.get("maxEvents")))
    if kind.name == "Pod" and not kind.group:
        out["containers"] = _container_states(obj)
    return out


async def _owners(kube, obj: dict, namespace: str | None) -> list:
    """The chain of controlling owners (a Pod's ReplicaSet, then its Deployment, ...), each read to see that it is
    still the owner the reference names (same uid)."""
    chain: list[dict] = []
    current, seen = obj, set()
    for _ in range(MAX_OWNER_DEPTH):
        refs = [r for r in ((current.get("metadata") or {}).get("ownerReferences") or []) if isinstance(r, dict)]
        if not refs:
            break
        ref = next((r for r in refs if r.get("controller")), refs[0])
        entry = {k: ref.get(k) for k in ("apiVersion", "kind", "name", "uid", "controller") if ref.get(k) is not None}
        if len(refs) > 1:
            entry["other_owners"] = [f"{r.get('kind')}/{r.get('name')}" for r in refs if r is not ref]
        chain.append(entry)
        if ref.get("uid") and ref["uid"] in seen:
            break
        seen.add(ref.get("uid"))
        try:
            owner_kind = await discovery.resolve(kube, str(ref.get("kind") or ""), ref.get("apiVersion"))
            current = await kube.get_clean(owner_kind, str(ref.get("name") or ""), namespace if owner_kind.namespaced else None)
        except Exception as exc:  # noqa: BLE001
            if api_status(exc) == 404:
                entry["exists"] = False
                break
            why = _answerable(exc)
            if why is None:
                raise
            entry["error"] = why
            break
        live = (current.get("metadata") or {}).get("uid")
        if ref.get("uid") and live != ref["uid"]:
            entry.update(exists=False, note="an object of that name exists with another uid: the owner was replaced")
            break
        entry["exists"] = True
    return chain


async def _events_of(kube, kind, obj: dict, text: PodText, most=None) -> dict:
    """The core events about the object, oldest first (the last `most` of them, when given). A cluster-scoped
    object's events are looked for in every namespace (a Node's land in default).

    The kubelet's own events about its Node (disk pressure, a restart) carry no uid, or the node's name as one, so a
    Node's are selected by name alone; the node controller's carry the real one."""
    meta = obj.get("metadata") or {}
    uid, name = meta.get("uid"), meta.get("name")
    node = kind.name == "Node" and not kind.group
    selector = ",".join(filter(None, [f"involvedObject.uid={uid}" if uid and not node else None, f"involvedObject.name={name}", f"involvedObject.kind={kind.name}"]))
    try:
        event_kind = await discovery.resolve(kube, "Event", "v1")
        items = await read.relisted(lambda: kube.list_clean(event_kind, meta.get("namespace") if kind.namespaced else None, None, selector, max_items=read.MAX_LISTED))
        items = await text.objects(event_kind, items)
    except Exception as exc:  # noqa: BLE001
        why = _answerable(exc)
        if why is None:
            raise
        return {"events": [], "events_error": why}

    def about(event: dict) -> bool:
        involved = event.get("involvedObject") if isinstance(event.get("involvedObject"), dict) else {}
        if uid and involved.get("uid") and not (node and involved["uid"] == name):
            return involved["uid"] == uid
        return involved.get("name") == name and involved.get("kind") == kind.name

    mine = sorted((e for e in items if isinstance(e, dict) and about(e)), key=lambda e: str(views.event_time(e) or ""))
    rows = []
    for event in mine[-_limit(most, max(1, len(mine)), max(1, len(mine))):]:
        source = event.get("source") if isinstance(event.get("source"), dict) else {}
        rows.append({
            "type": event.get("type"), "reason": event.get("reason"), "message": cluster_message(event.get("message")),
            "count": views.event_count(event),
            "first": event.get("firstTimestamp") or event.get("eventTime"), "last": views.event_time(event),
            "from": event.get("reportingController") or source.get("component"),
            "field": (event.get("involvedObject") or {}).get("fieldPath"),
        })
    return {"events": rows, "events_total": len(mine)}


def _container_states(pod: dict) -> list:
    status = pod.get("status") or {}
    rows = []
    for group, key in (("init", "initContainerStatuses"), ("app", "containerStatuses"), ("ephemeral", "ephemeralContainerStatuses")):
        for st in status.get(key) or []:
            if isinstance(st, dict):
                rows.append({
                    "name": st.get("name"), "type": group, "image": st.get("image"), "ready": st.get("ready"), "started": st.get("started"),
                    "restartCount": st.get("restartCount"), "state": st.get("state"), "lastState": st.get("lastState") or None,
                })
    return rows


# ---------------------------------------------------------------- explain


def _deref(node, schemas: dict) -> dict:
    """`node` with its `$ref` (also one wrapped in allOf, as OpenAPI v3 writes a field of a named type) followed,
    keeping the field's own description."""
    description = node.get("description") if isinstance(node, dict) else None
    for _ in range(20):
        if not isinstance(node, dict):
            return {}
        ref = node.get("$ref") or next((s.get("$ref") for s in node.get("allOf") or [] if isinstance(s, dict) and s.get("$ref")), None)
        if not ref:
            break
        node = schemas.get(str(ref).rsplit("/", 1)[-1]) or {}
    if description and isinstance(node, dict):
        node = {**node, "description": description}
    return node if isinstance(node, dict) else {}


def _shape(node, schemas: dict) -> tuple[dict, str]:
    """The schema whose fields a path continues into, and a kubectl-like type label: an array's items (`[]Object`),
    a map's values (`map[string]string`)."""
    node = _deref(node, schemas)
    kind = node.get("type")
    if kind == "array":
        inner, label = _shape(node.get("items") or {}, schemas)
        return inner, f"[]{label}"
    if not node.get("properties") and isinstance(node.get("additionalProperties"), dict):
        inner, label = _shape(node["additionalProperties"], schemas)
        return inner, f"map[string]{label}"
    if node.get("x-kubernetes-int-or-string"):
        return node, "IntOrString"
    if node.get("properties") or kind == "object":
        return node, "Object"
    return node, str(kind or "Object")


async def _explain(kube, request: dict) -> dict:
    kind = await discovery.resolve(kube, request.get("kind") or "", request.get("apiVersion"))
    group_version = f"apis/{kind.group}/{kind.version}" if kind.group else f"api/{kind.version}"
    doc = await kube.openapi_document(group_version)
    schemas = (doc.get("components") or {}).get("schemas") or {}
    root = next(
        (s for s in schemas.values() if isinstance(s, dict) and any(
            isinstance(g, dict) and g.get("group", "") == kind.group and g.get("version") == kind.version and g.get("kind") == kind.name
            for g in s.get("x-kubernetes-group-version-kind") or [])),
        None,
    )
    if root is None:
        raise ValueError(f"the API server's OpenAPI description of {group_version} has no schema for {kind.name}")
    parts = [p for p in re.sub(r"\[[^\]]*\]", "", str(request.get("field") or "")).split(".") if p]
    if parts and parts[0].lower() in {kind.name.lower(), kind.plural.lower()}:
        parts = parts[1:]
    node, label, walked = _deref(root, schemas), "Object", []
    for part in parts:
        if not _FIELD_PART.fullmatch(part):
            raise ValueError(f"invalid field name {part!r}")
        fields = node.get("properties") or {}
        if part not in fields:
            where = ".".join([kind.name, *walked])
            raise ValueError(f"{where} has no field {part!r} (its fields: {', '.join(sorted(fields)[:80]) or 'none'})")
        node, label = _shape(fields[part], schemas)
        node = {**node, "description": _deref(fields[part], schemas).get("description") or node.get("description")}
        walked.append(part)
    required = set(node.get("required") or [])
    fields, descriptions = [], []
    for field, schema in (node.get("properties") or {}).items():
        _, field_label = _shape(schema, schemas)
        fields.append({"field": field, "type": field_label, "required": field in required})
        text = _deref(schema, schemas).get("description")
        if text:
            descriptions.append(f"{field}: {' '.join(str(text).split())}")
    out = {
        "kind": kind.name, "apiVersion": kind.api_version, "field": ".".join(walked) or None, "type": label,
        # Text the cluster serves (a custom resource's author wrote it): fenced like any other text from inside it.
        "description": clean_text(str(node["description"]), limit=None, log=False) if node.get("description") else None,
        "fields": fields,
        "field_descriptions": clean_text("\n".join(descriptions), limit=None, log=False) if descriptions else None,
    }
    if isinstance(node.get("enum"), list):
        out["enum"] = node["enum"]
    return clean(None, out)


# ---------------------------------------------------------------- wait


def _parse_for(value) -> tuple:
    """kubectl wait's `--for`: `condition=Ready`, `condition=Ready=False`, `delete`, `create`,
    `jsonpath={.status.phase}=Running` (or no value: the field is set), and `rollout` (what `kubectl rollout
    status` waits for)."""
    text = str(value or "").strip()
    low = text.lower()
    if low in ("delete", "create", "rollout"):
        return (low,)
    if low.startswith("condition="):
        rest = text[len("condition="):]
        ctype, _, status = rest.partition("=")
        if not ctype:
            raise ValueError("condition= needs a condition type, as condition=Ready")
        return ("condition", ctype, status or "True")
    if low.startswith("jsonpath="):
        rest = text[len("jsonpath="):].strip()
        if rest[:1] in ("'", '"'):
            rest = rest.strip("'\"")
        if not rest.startswith("{") or "}" not in rest:
            raise ValueError("jsonpath= takes {.path} and optionally =value, as jsonpath={.status.phase}=Running")
        path, _, tail = rest[1:].partition("}")
        tail = tail[1:] if tail[:1] in ("'", '"') else tail  # the closing quote of '{.path}'=value
        if tail and not tail.startswith("="):
            raise ValueError("jsonpath= takes {.path} and optionally =value")
        return ("jsonpath", _json_path(path), tail[1:] if tail else None)
    raise ValueError("for is one of condition=<type>[=<status>], jsonpath={.path}[=<value>], delete, create, rollout")


_STEP = re.compile(r"""\.([A-Za-z0-9_$/-]+)|\[(\d+)\]|\[\?\(@\.([A-Za-z0-9_]+)\s*==\s*["']([^"']*)["']\)\]""")


def _json_path(path: str) -> list:
    """The steps of a JSONPath subset: `.field`, `[n]` and `[?(@.key=="value")]`."""
    path = path.strip()
    steps, at = [], 0
    while at < len(path):
        match = _STEP.match(path, at)
        if not match:
            raise ValueError(f"unsupported JSONPath {path!r} (.field, [n] and [?(@.key==\"value\")] are)")
        name, index, key, value = match.groups()
        steps.append(("field", name) if name is not None else (("index", int(index)) if index is not None else ("filter", key, value)))
        at = match.end()
    if not steps:
        raise ValueError("an empty JSONPath")
    return steps


def _follow(obj, steps: list):
    value = obj
    for step in steps:
        if step[0] == "field":
            value = value.get(step[1]) if isinstance(value, dict) else None
        elif step[0] == "index":
            value = value[step[1]] if isinstance(value, list) and step[1] < len(value) else None
        else:
            value = next((v for v in value if isinstance(v, dict) and str(v.get(step[1])) == step[2]), None) if isinstance(value, list) else None
        if value is None:
            return None
    return value


def _as_text(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return json.dumps(value, sort_keys=True) if isinstance(value, (dict, list)) else str(value)


def _rolled_out(kind_name: str, obj: dict) -> tuple[bool, str | None, dict]:
    """(done, why it cannot finish, counts) as `kubectl rollout status` judges a workload. Until the controller has seen
    the object as it is now (`observedGeneration`), its status is about the version before, a failed rollout included."""
    meta, spec, status = obj.get("metadata") or {}, obj.get("spec") or {}, obj.get("status") or {}
    seen = (status.get("observedGeneration") or 0) >= (meta.get("generation") or 0)
    strategy = ((spec.get("updateStrategy") or {}).get("type")) or "RollingUpdate"
    if kind_name == "Deployment":
        for condition in (status.get("conditions") or []) if seen else []:
            if isinstance(condition, dict) and condition.get("type") == "Progressing" and condition.get("reason") == "ProgressDeadlineExceeded":
                return False, "the rollout exceeded its progress deadline", {}
        want = spec.get("replicas", 1)
        counts = {"desired": want, "updated": status.get("updatedReplicas") or 0, "total": status.get("replicas") or 0, "available": status.get("availableReplicas") or 0}
        return seen and counts["updated"] >= want and counts["total"] <= counts["updated"] and counts["available"] >= counts["updated"], None, counts
    if strategy == "OnDelete":
        return False, f"a {kind_name} with the OnDelete strategy has no rollout to wait for (its pods change only when deleted)", {}
    if kind_name == "StatefulSet":
        want = spec.get("replicas", 1)
        partition = ((spec.get("updateStrategy") or {}).get("rollingUpdate") or {}).get("partition") or 0
        counts = {"desired": want, "updated": status.get("updatedReplicas") or 0, "ready": status.get("readyReplicas") or 0}
        if partition:
            return seen and counts["updated"] >= want - partition and counts["ready"] >= want, None, counts
        same = status.get("updateRevision") == status.get("currentRevision")
        return seen and same and counts["ready"] >= want and counts["updated"] >= want, None, counts
    desired = status.get("desiredNumberScheduled") or 0
    counts = {"desired": desired, "updated": status.get("updatedNumberScheduled") or 0, "available": status.get("numberAvailable") or 0}
    return seen and counts["updated"] >= desired and counts["available"] >= desired, None, counts


def _judge(condition: tuple, kind_name: str, obj: dict) -> tuple:
    """(satisfied, why it never will be, what was seen) for one existing object."""
    test = condition[0]
    if test == "create":
        return True, None, "exists"
    if test == "delete":
        return False, None, "exists"
    if test == "condition":
        status, generation = obj.get("status") or {}, (obj.get("metadata") or {}).get("generation")
        for c in status.get("conditions") or []:
            if isinstance(c, dict) and str(c.get("type", "")).lower() == condition[1].lower():
                observed = c.get("observedGeneration") or status.get("observedGeneration")
                if isinstance(observed, int) and isinstance(generation, int) and observed < generation:
                    # Set for the object as it was before its last change, as kubectl wait judges it too.
                    return False, None, f"{c.get('status')} (of generation {observed}; the object is at {generation})"
                return str(c.get("status", "")).lower() == condition[2].lower(), None, c.get("status")
        return False, None, None
    if test == "jsonpath":
        value = _follow(obj, condition[1])
        if condition[2] is None:
            return value not in (None, "", [], {}), None, value
        return value is not None and _as_text(value) == condition[2], None, value
    return _rolled_out(kind_name, obj)


async def _current(kube, kind, namespace, name, selector, text: PodText) -> tuple:
    """`({uid: object}, resourceVersion)` of what the wait is about, as it is now, with what a pod produced scrubbed by
    `text` (one per wait). The resourceVersion is where a watch of a selector's objects starts for what changes next;
    None for one named object, which is watched without a version."""
    if name:
        try:
            obj = await text.objects(kind, await kube.get_clean(kind, name, namespace))
        except Exception as exc:  # noqa: BLE001
            if api_status(exc) == 404:
                return {}, None
            raise
        return {(obj.get("metadata") or {}).get("uid") or name: obj}, None
    listed = await kube.list_clean(kind, namespace, selector, None, max_items=read.MAX_LISTED)
    version = getattr(listed, "resource_version", None)
    items = await text.objects(kind, listed)
    return {(o.get("metadata") or {}).get("uid") or (o.get("metadata") or {}).get("name"): o for o in items}, version


async def _pause(seconds: float) -> None:
    await asyncio.sleep(seconds)


async def _wait(kube, request: dict) -> dict:
    kind = await discovery.resolve(kube, request.get("kind") or "", request.get("apiVersion"))
    condition = _parse_for(request.get("for"))
    namespace = request.get("namespace") if kind.namespaced else None
    name, selector = request.get("name") or None, request.get("labelSelector") or None
    if kind.namespaced and not namespace:
        raise ValueError(f"{kind.name} is namespaced: wait needs the namespace")
    if not name and not selector:
        raise ValueError("wait needs the object's name or a labelSelector")
    if condition[0] == "create" and not name:
        raise ValueError("wait for create needs the object's name")
    if condition[0] == "rollout" and (kind.group != "apps" or kind.name not in _WORKLOADS):
        raise ValueError(f"a rollout is waited for on a Deployment, StatefulSet or DaemonSet, not a {kind.name}")
    for needed in ("get" if name else "list", "watch"):
        if needed not in kind.verbs:
            raise ValueError(f"the API server does not serve {needed} for {kind.name}, so it cannot be waited for")
    seconds = _limit(request.get("timeoutSeconds"), 30, MAX_WAIT_SECONDS)
    started = time.monotonic()
    deadline = started + seconds
    text = PodText(kube)
    first, version = await _current(kube, kind, namespace, name, selector, text)
    first_uid = next(iter(first)) if name and first else None

    def verdict(objects: dict) -> dict:
        if condition[0] == "delete":
            gone = not objects or (first_uid is not None and first_uid not in objects)
            return {"satisfied": gone, "objects": [{"name": (o.get("metadata") or {}).get("name"), "satisfied": False} for o in objects.values()]}
        rows, never = [], None
        for obj in objects.values():
            ok, why, seen = _judge(condition, kind.name, obj)
            never = never or why
            rows.append({"name": (obj.get("metadata") or {}).get("name"), "namespace": (obj.get("metadata") or {}).get("namespace"), "satisfied": ok, "observed": seen})
        return {"satisfied": bool(rows) and all(r["satisfied"] for r in rows), "objects": rows, **({"failed": never} if never else {})}

    state = verdict(first)
    while not state["satisfied"] and not state.get("failed"):
        left = deadline - time.monotonic()
        if left <= 0:
            break
        round_seconds = max(1, min(_WAIT_ROUND_SECONDS, int(left)))
        began = time.monotonic()
        # A selector's round watches from the resourceVersion of the last list, so a round that reports nothing means
        # nothing changed; it ends at its first change, after which the objects are read again. A named object is
        # watched without a version (an object's own resourceVersion can be older than the server keeps): the round
        # starts with its current state, and its events are judged one by one (scrubbed like the reads), as with kubectl
        # wait, so every state it passed through counts.
        expired = None
        try:
            answer = await kube.watch(kind, namespace, name, selector, None, None if name else version, round_seconds, 200 if name else 1)
        except Exception as exc:  # noqa: BLE001
            if api_status(exc) != 410:
                raise
            answer = {"events": [{"type": "ERROR", "object": None}]}
        events = [e for e in answer.get("events") or [] if isinstance(e, dict)]
        if any(e.get("type") == "ERROR" for e in events):
            expired = version  # too old for the server: never watched from again
        if name:
            events = (await text.objects(kind, {"events": events}))["events"]
            for event in events:
                obj = event.get("object") if isinstance(event.get("object"), dict) else {}
                uid = (obj.get("metadata") or {}).get("uid") or name
                seen = {} if event.get("type") == "DELETED" else ({uid: obj} if event.get("type") in ("ADDED", "MODIFIED") else None)
                if seen is not None and verdict(seen)["satisfied"]:
                    state = verdict(seen)
                    break
            if state["satisfied"]:
                break
        if events or version is None:
            objects, version = await _current(kube, kind, namespace, name, selector, text)
            state = verdict(objects)
            if expired is not None and version == expired:
                version = None
        spent = time.monotonic() - began
        if not state["satisfied"] and spent < round_seconds:
            # A watch that came back early (the server ended it, a cluster that answers at once): no busy loop.
            await _pause(min(round_seconds - spent, max(0.0, deadline - time.monotonic()), 1.0))
    shown = {"condition": f"condition={condition[1]}={condition[2]}" if condition[0] == "condition" else None,
             "jsonpath": str(request.get("for") or "") if condition[0] == "jsonpath" else None}.get(condition[0]) or condition[0]
    out = {"kind": kind.name, "namespace": namespace, "name": name, "labelSelector": selector, "for": shown, "satisfied": state["satisfied"],
           "timed_out": not state["satisfied"] and not state.get("failed"), "waited_seconds": round(time.monotonic() - started, 1),
           "timeout_seconds": seconds, "objects": state["objects"]}
    if state.get("failed"):
        out["failed"] = state["failed"]
    return out


# ---------------------------------------------------------------- diff


async def _diff(kube, request: dict) -> dict:
    """What a create, update, patch or apply would change, as a dry run shows it, with the facts a proposal of it
    would carry. The operation goes through `operations.normalize` (every check a proposal has: masked values written
    back, JSON-patch copy/move/test, connect subresources, what runs hidden by scrubbing); its `$secretRef`s are
    dry-run as placeholders and never read; the answer is masked without fingerprints (`settle_diff` as in a
    proposal), so a diff cannot be used to test a guess of a Secret's value."""
    raw = request.get("operation")
    if not isinstance(raw, dict):
        raise ValueError('diff takes the change as "operation": {"verb": "create" | "update" | "patch" | "apply", "kind", ...}')
    try:
        op = await operations.normalize(kube, raw, 0, [])
    except operations.OperationRejected as exc:
        raise ValueError(str(exc).replace("operation 1: ", "", 1)) from None
    if op["verb"] not in ("create", "update", "patch"):
        raise ValueError(f"diff shows what a create, update, patch or apply would change; {op['verb']} is proposed as a change")
    why = operations.not_dry_runnable(op)
    if why is None:
        _, why = await discovery.dry_run_supported(kube, operations.kind_of(op), op["verb"], op.get("subresource"))
    if why:
        raise ValueError(f"no diff can be shown for {operations.label(op)} ({why}); propose it as a change instead")
    shown = operations.display(op)
    if operations.shown_size(shown) > MAX_RESULT_CHARS // 2:
        # Beside the operation, the answer holds its diff.
        raise ValueError(
            f"no diff can be shown for {operations.label(op)}: it is {operations.shown_size(shown)} characters as shown, more than a "
            f"read returns of one operation ({MAX_RESULT_CHARS // 2}); propose it as a change instead, where it is shown whole"
        )
    state, before = await operations.observe(kube, op)
    owned = operations.controller_facts(op, before)
    if owned["refusal"]:
        raise ValueError(owned["refusal"])
    immutable = operations.immutable_refusal(op, before)
    if immutable:
        raise ValueError(immutable)
    with without_fingerprints():
        answer = await operations.execute(kube, operations.placeholder_refs(op), dry_run=True)
    facts, me = operations.risk(op), operations.self_identity()
    template, copied = operations.template_facts(op), operations.ref_facts(op, me)
    raised = template["reasons"] or copied["exposes"] or owned["reasons"]
    out = {
        "operation": shown,
        "summary": operations.label(op),
        "category": operations.category(op),
        "exists": state.get("exists"),
        "dry_run": True,
        "result": operations.summarize(op, answer),
        "risk_tier": operations.raise_tier(facts["risk_tier"], "high") if raised else facts["risk_tier"],
        "risks": [*facts["reasons"], *template["reasons"], *copied["reasons"], *owned["reasons"], *owned["notes"]],
        "reversible": facts["reversible"] and not copied["exposes"],
        "touches_agent_itself": operations.touches_self(op, me) or copied["touches_self"],
        "touches_secrets": bool(template["touches_secrets"]) or (op["kind"] == "Secret" and not op.get("subresource")) or operations.has_refs(op.get("body")),
    }
    # What an RBAC write grants, rated as a proposal of it is (from the object the write leaves).
    granted = operations.rbac_write_risks(op, before)
    if granted is None:
        granted = [{"level": "high", "message": "what it grants once applied could not be read, so it is not rated beyond its kind."}]
    for item in granted:
        out["risks"].append(item["message"])
        out["risk_tier"] = operations.raise_tier(out["risk_tier"], item["level"])
    if not op.get("subresource") and isinstance(answer, dict):
        out["diff"] = operations.settle_diff(operations.diff(before, answer, limit=None, chars=None), op)
    return out


# ---------------------------------------------------------------- top


async def _top(kube, request: dict) -> dict:
    what = str(request.get("kind") or "pods").strip().lower()
    nodes = what in ("node", "nodes", "no", "nodemetrics")
    if not nodes and what not in ("pod", "pods", "po", "podmetrics"):
        raise ValueError("top reads pods or nodes")
    try:
        kind = await discovery.resolve(kube, "NodeMetrics" if nodes else "PodMetrics", request.get("apiVersion"))
    except discovery.UnknownKind:
        return {"error": (
            "the metrics API (metrics.k8s.io) is not served by this cluster: metrics-server (or another metrics adapter) is not "
            "installed, so CPU and memory usage cannot be read. Requests and limits are in the pods' specs."
        ), "metrics_api": False}
    namespace = None if nodes else (request.get("namespace") or None)
    try:
        items = await read.relisted(lambda: kube.list_clean(kind, namespace, request.get("labelSelector"), request.get("fieldSelector"), max_items=read.MAX_LISTED))
    except Exception as exc:  # noqa: BLE001
        status = api_status(exc)
        if status in (404, 503):
            return {"error": f"the metrics API is registered but did not answer (HTTP {status}): its server (metrics-server) is not running or not ready yet", "metrics_api": False}
        raise
    containers = bool(request.get("containers")) and not nodes
    rows = []
    for item in items:
        meta = item.get("metadata") or {}
        if nodes:
            usage = item.get("usage") or {}
            rows.append({"name": meta.get("name"), "cpu_m": cpu_millis(usage.get("cpu") or "0"), "memory_bytes": memory_bytes(usage.get("memory") or "0")})
            continue
        parts = [(c.get("name"), cpu_millis((c.get("usage") or {}).get("cpu") or "0"), memory_bytes((c.get("usage") or {}).get("memory") or "0"))
                 for c in item.get("containers") or [] if isinstance(c, dict)]
        if containers:
            rows += [{"namespace": meta.get("namespace"), "pod": meta.get("name"), "container": n, "cpu_m": c, "memory_bytes": m} for n, c, m in parts]
        else:
            rows.append({"namespace": meta.get("namespace"), "name": meta.get("name"), "cpu_m": sum(p[1] for p in parts), "memory_bytes": sum(p[2] for p in parts)})
    # The first rows of an unsorted list are not the top ones.
    sort = str(request.get("sortBy") or ("cpu" if request.get("limit") is not None else "")).lower()
    if sort and sort not in ("cpu", "memory"):
        raise ValueError("sortBy is cpu or memory")
    if nodes:
        await _node_shares(kube, rows)
    if sort:
        rows.sort(key=lambda r: r["cpu_m" if sort == "cpu" else "memory_bytes"], reverse=True)
    for row in rows:
        row["cpu"], row["memory"] = format_cpu(row["cpu_m"]), format_memory(row["memory_bytes"])
    limit = _limit(request.get("limit"), max(1, len(rows)), max(1, len(rows)))
    out = {"metrics": "nodes" if nodes else "pods", "rows": rows[:limit], "count": len(rows), "incomplete": bool(getattr(items, "incomplete", False)) or len(rows) > limit}
    if items and isinstance(items[0], dict):
        out["window"], out["timestamp"] = items[0].get("window"), items[0].get("timestamp")
    return out


async def _node_shares(kube, rows: list) -> None:
    """CPU% and MEMORY% of each node's allocatable, as kubectl top node shows them; best effort."""
    try:
        node_kind = await discovery.resolve(kube, "Node", "v1")
        allocatable = {(n.get("metadata") or {}).get("name"): (n.get("status") or {}).get("allocatable") or {}
                       for n in await kube.list_clean(node_kind, None, None, None, max_items=read.MAX_LISTED)}
    except Exception as exc:  # noqa: BLE001
        if _answerable(exc) is None:
            raise
        return
    for row in rows:
        alloc = allocatable.get(row["name"]) or {}
        cpu, mem = cpu_millis(alloc.get("cpu") or "0"), memory_bytes(alloc.get("memory") or "0")
        if cpu:
            row["cpu_percent"] = round(100 * row["cpu_m"] / cpu)
        if mem:
            row["memory_percent"] = round(100 * row["memory_bytes"] / mem)


# ---------------------------------------------------------------- rollout history


def _images(template: dict) -> list:
    spec = (template or {}).get("spec") or {}
    return [c.get("image") for group in ("initContainers", "containers") for c in spec.get(group) or [] if isinstance(c, dict) and c.get("image")]


async def _history(kube, request: dict) -> dict:
    kind, namespace, name = await _one(kube, request, "rollout-history")
    if kind.group != "apps" or kind.name not in _WORKLOADS:
        raise ValueError(f"rollout history is kept for a Deployment, StatefulSet or DaemonSet, not a {kind.name}")
    obj = await kube.get_clean(kind, name, namespace)
    meta, spec = obj.get("metadata") or {}, obj.get("spec") or {}
    labels = ((spec.get("selector") or {}).get("matchLabels")) or {}
    selector = ",".join(f"{k}={v}" for k, v in sorted(labels.items())) or None
    deployment = kind.name == "Deployment"
    child = await discovery.resolve(kube, "ReplicaSet" if deployment else "ControllerRevision", "apps/v1")
    items = await kube.list_clean(child, namespace, selector, None, max_items=read.MAX_LISTED)
    owned = [i for i in items if any(isinstance(r, dict) and r.get("uid") == meta.get("uid") for r in (i.get("metadata") or {}).get("ownerReferences") or [])]
    wanted = request.get("revision")
    rows, detail = [], None
    for item in owned:
        imeta = item.get("metadata") or {}
        notes = imeta.get("annotations") or {}
        if deployment:
            raw_revision = str(notes.get("deployment.kubernetes.io/revision") or "0")
            revision = int(raw_revision) if raw_revision.isdigit() else 0
            template = (item.get("spec") or {}).get("template") or {}
            row = {"revision": revision, "name": imeta.get("name"), "replicas": (item.get("spec") or {}).get("replicas"),
                   "ready": (item.get("status") or {}).get("readyReplicas") or 0}
        else:
            revision = int(item.get("revision") or 0)
            template = (((item.get("data") or {}).get("spec") or {}).get("template")) or {}
            row = {"revision": revision, "name": imeta.get("name")}
        row.update(change_cause=notes.get("kubernetes.io/change-cause"), created=imeta.get("creationTimestamp"), images=_images(template))
        rows.append(row)
        if wanted is not None and str(revision) == str(wanted):
            detail = {"revision": revision, "template": template}
    rows.sort(key=lambda r: r["revision"])
    status = obj.get("status") or {}
    if deployment:
        current = (meta.get("annotations") or {}).get("deployment.kubernetes.io/revision")
    elif kind.name == "StatefulSet":
        current = next((r["revision"] for r in rows if r["name"] == status.get("updateRevision")), None)
    else:
        current = rows[-1]["revision"] if rows else None
    for row in rows:
        row["current"] = current is not None and str(row["revision"]) == str(current)
    out = {"kind": kind.name, "namespace": namespace, "name": name, "current_revision": int(current) if str(current or "").isdigit() else current,
           "revisions": rows[-_limit(request.get("limit"), max(1, len(rows)), max(1, len(rows))):], "revisions_total": len(rows)}
    if wanted is not None:
        if detail is None:
            raise ValueError(f"{kind.name} {name} has no revision {wanted} (it has: {', '.join(str(r['revision']) for r in rows) or 'none'})")
        out["detail"] = detail
    return out


# ---------------------------------------------------------------- the agent's own access


# The fields each self review takes. Anything else is refused rather than ignored: a field that is not understood
# (an --as-group spelt some new way) would otherwise be dropped and the question answered for the agent itself.
_SELF_REVIEW_FIELDS = {
    "can-i": ("verb", "resourceVerb", "action", "kind", "apiVersion", "group", "namespace", "name", "subresource", "path"),
    "can-i-list": ("verb", "namespace"),
    "whoami": ("verb", "namespace"),
}


def _no_impersonation(request: dict, verb: str) -> None:
    named = [k for k in request if k not in _SELF_REVIEW_FIELDS[verb] and request.get(k) not in (None, "", [], {})]
    if any(k in _IMPERSONATION or k.lower().startswith(("as", "imperson", "user", "group")) for k in named):
        raise ValueError(
            f"{verb} answers for the agent's own identity only ({', '.join(sorted(named))} given). What another user, group or "
            "ServiceAccount may do is a SubjectAccessReview, and whether a token works is a TokenReview: generic create "
            "operations, proposed and approved like any change (impersonating someone to ask would be acting as them)"
        )
    if named:
        raise ValueError(f"unknown field(s) for {verb}: {', '.join(sorted(named))} (known: {', '.join(_SELF_REVIEW_FIELDS[verb])})")


async def _can_i(kube, request: dict) -> dict:
    _no_impersonation(request, "can-i")
    verb = str(request.get("resourceVerb") or request.get("action") or "").strip().lower()
    if not _RESOURCE_VERB.fullmatch(verb):
        raise ValueError('can-i needs the verb to ask about as "resourceVerb" (get, list, create, delete, use, impersonate, * ...)')
    if request.get("path"):
        path = "/" + str(request["path"]).strip().lstrip("/")
        if not re.fullmatch(r"/[A-Za-z0-9._~:@+=,/*-]{0,500}", path):
            raise ValueError(f"invalid non-resource path {request['path']!r}")
        spec = {"nonResourceAttributes": {"path": path, "verb": verb}}
    else:
        wanted = str(request.get("kind") or "").strip()
        if not wanted:
            raise ValueError("can-i needs a kind (or * for every resource), or a non-resource path")
        if wanted == "*":
            attrs, namespaced = {"verb": verb, "resource": "*", "group": str(request.get("group") or "*")}, True
        else:
            kind = await discovery.resolve(kube, wanted, request.get("apiVersion"))
            attrs, namespaced = {"verb": verb, "resource": kind.plural, "group": kind.group, "version": kind.version}, kind.namespaced
        if request.get("subresource"):
            attrs["subresource"] = str(request["subresource"])
        if request.get("name"):
            attrs["name"] = str(request["name"])
        if namespaced and request.get("namespace"):
            attrs["namespace"] = str(request["namespace"])
        spec = {"resourceAttributes": attrs}
    status = (await kube.self_review("access", spec)).get("status") or {}
    out = {"allowed": bool(status.get("allowed")), "denied": bool(status.get("denied")), "reason": status.get("reason") or None, "asked": spec}
    if status.get("evaluationError"):
        out["evaluationError"] = status["evaluationError"]
    return out


async def _can_i_list(kube, request: dict) -> dict:
    _no_impersonation(request, "can-i-list")
    namespace = str(request.get("namespace") or "default")
    status = (await kube.self_review("rules", {"namespace": namespace})).get("status") or {}
    out = {"namespace": namespace, "resourceRules": status.get("resourceRules") or [], "nonResourceRules": status.get("nonResourceRules") or [],
           "incomplete": bool(status.get("incomplete"))}
    if status.get("evaluationError"):
        out["evaluationError"] = status["evaluationError"]
    return out


async def _whoami(kube, request: dict) -> dict:
    _no_impersonation(request, "whoami")
    status = (await kube.self_review("whoami", {})).get("status") or {}
    return {"userInfo": status.get("userInfo") or {}}


_HANDLERS = {
    "describe": _describe, "explain": _explain, "wait": _wait, "diff": _diff, "top": _top, "rollout-history": _history,
    "can-i": _can_i, "can-i-list": _can_i_list, "whoami": _whoami,
}


async def observe_operations(approved: list) -> list:
    """Each approved operation's target as it is now: `{"index", ...state, "object"}` (see `operations.observe`).
    What the approval re-check compares with the proposal's snapshot, and what verification reads afterwards."""
    kube = get_client()
    out = []
    for i, op in enumerate(approved):
        try:
            state, obj = await operations.observe(kube, op)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"reading the target of {operations.label(op)} failed: {safe_error(exc)}") from None
        out.append({"index": i, **state, "object": obj})
    return out
