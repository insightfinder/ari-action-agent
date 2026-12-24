"""The one Kubernetes client this agent uses: the official `kubernetes`
Python client (kubernetes-client/python), with the pod's own
ServiceAccount.

Chosen for production stability: it is maintained under the Kubernetes
organisation and released in step with Kubernetes itself. It is
synchronous, so every call runs in a worker thread (`asyncio.to_thread`)
and never blocks the Temporal worker's event loop.

There is no kubeconfig fallback and no credential in any request. The
agent only ever runs inside the cluster it manages, with
`automountServiceAccountToken: true` on its worker; its authority is
exactly the RBAC bound to that ServiceAccount. The token is read by the
client from the projected volume and is never logged, returned or copied
anywhere.

Everything else in this package talks to the cluster only through
`Kube` below and only ever sees plain camelCase dicts (the API's own JSON
shape) — which is also what the tests' fake implements. One generic
request path serves every kind, subresource and verb.

Two families of methods, and which one a caller uses decides what it may
do with the answer:

- The sanitized verbs (`get_clean`, `list_clean`, `watch`, `create`, `update`,
`patch_clean`, `delete_clean`, `delete_collection`, `pod_logs`, `exec`, `attach`,
`proxy`, `raw_get`) serve any kind API discovery knows. Every
  answer leaves through ONE function, `clean()`: managedFields and the
  kubectl last-applied annotation are dropped, a Secret's values and a
  TokenRequest's token are masked, everything else is scrubbed, and text
  (logs, exec/attach/proxy output) is scrubbed and fenced as untrusted.
  There is no argument that turns this off. Whatever is shown to a person
  or a model, stored in an artifact or written to a log comes from here.
  `list_metadata` and `count` serve any kind too, read lists of metadata
  only (no spec, status or data), and return identities and counts only.
- Answers that can be large or never end (a watch, a proxied request, a
  non-resource path) are read as they arrive and cut at their byte, event
  and time caps; nothing waits for the whole body first.
- The raw verbs (`get`, `list`, `patch`, `delete`, `pod_log`) predate that and
  stay for code that reduces the answer itself before anything leaves the
  process: `read.py` keeps only whitelisted view fields (`views.py`) and
  needs managedFields to tell who wrote a field, and a typed action copies
  a probe from the live object into its patch. They accept catalog kinds
  only: a Secret or a kind found through discovery is refused, so nothing
  without a whitelisted view can come back unsanitized.

`secret_value` is the single read that returns a Secret's value: it
resolves a `$secretRef` while an approved operation executes, in memory,
and its caller passes the value back as `scrub` so that no answer or error
can carry it out again.
"""

import asyncio
import base64
import codecs
import collections
import contextlib
import contextvars
import hashlib
import hmac
import json
import os
import re
import ssl
import threading
import time
import urllib.parse

import certifi
import structlog
import urllib3
import websocket
from kubernetes import client as k8s
from kubernetes import config as k8s_config
from kubernetes.client import rest
from kubernetes.client.exceptions import ApiException
from kubernetes.stream import ws_client

from ..stepkit import untrusted_block
from . import catalog, discovery, sealing
from .catalog import Kind
from .redact import REDACTED, bounded, is_secret_value, names_secret_column, redact_obj, redact_text, shown_in_secret_column

FIELD_MANAGER = "ari-k8s-agent"
logger = structlog.get_logger()
_TIMEOUT_SECONDS = float(os.getenv("K8S_API_TIMEOUT_SECONDS", "15"))
_PAGE_SIZE = 500
# A page of metadata only is a few hundred bytes an object: larger pages, fewer round trips.
_METADATA_PAGE_SIZE = 5000
# Server-side printing: the API server answers a list as a Table (its own columns for the kind, a custom
# resource's additionalPrinterColumns included). A server that cannot (an aggregated API) answers a plain list.
_TABLE_ACCEPT = "application/json;as=Table;g=meta.k8s.io;v=v1,application/json"

PATCH_MERGE = "application/merge-patch+json"
PATCH_STRATEGIC = "application/strategic-merge-patch+json"
PATCH_JSON = "application/json-patch+json"
PATCH_APPLY = "application/apply-patch+yaml"

# Bounds of the calls that stream or return free text. A caller may ask for less, never for more.
MAX_WATCH_SECONDS = 60
MAX_WATCH_EVENTS = 10_000
# What one watch reads at most, all events together: the API server can send any number of large objects.
MAX_WATCH_BYTES = 16_000_000
# How long reading a watch may go on after its `timeoutSeconds`, by which the server ends the stream.
_WATCH_GRACE_SECONDS = 5
# How long reading one answer of a proxy or a non-resource path may take, however the backend sends it.
_BODY_SECONDS = 60.0
# What an error answer is read of, and one read from the socket.
_MAX_ERROR_BYTES = 64_000
_CHUNK_BYTES = 65_536
# A list of metadata only (no spec, no data), and a server that cannot send one sends the plain list.
_METADATA_LIST_ACCEPT = "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1,application/json"
# The API server's /metrics is several MB; a kubelet's a few hundred KB. Read at most this much of either.
_MAX_METRICS_BYTES = 32_000_000
MAX_STREAM_SECONDS = 120
# What a request may send as text (a port-forward's payload).
MAX_TEXT_BYTES = 64_000
# What a read keeps in memory: a log (its newest part) or a non-resource path.
MAX_READ_BYTES = 8_000_000
# What one approved exec, attach, proxy, port-forward or get of a path returns.
MAX_OUTPUT_BYTES = 4_000_000

_LAST_APPLIED = "kubectl.kubernetes.io/last-applied-configuration"
# Other appliers' copies of the manifest they applied (kapp, Rancher, banzaicloud's objectmatcher), compressed or not.
_APPLIED_COPIES = frozenset({"kapp.k14s.io/original", "objectset.rio.cattle.io/applied", "banzaicloud.com/last-applied"})
WITHHELD_COPY = f"{REDACTED} (a copy of the applied manifest is not shown)"
_AGGREGATED_ACCEPT = (
    "application/json;g=apidiscovery.k8s.io;v=v2;as=APIGroupDiscoveryList,"
    "application/json;g=apidiscovery.k8s.io;v=v2beta1;as=APIGroupDiscoveryList,application/json"
)
# Non-resource paths `raw_get` serves. Resource paths (/api/v1/..., /apis/<group>/...) are not among them:
# a raw GET of one would answer with objects whose kind this client was never told, Secrets included.
_RAW_ROOTS = ("version", "healthz", "livez", "readyz", "metrics", "openapi", "api", "apis", ".well-known", "openid")
_RAW_SEGMENT = re.compile(r"[A-Za-z0-9._~:@+=,-]{1,253}")
_PROXY_KINDS = {"Pod": "pods", "Service": "services", "Node": "nodes"}
_PROXY_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE")
_DELETE_OPTIONS = ("gracePeriodSeconds", "propagationPolicy", "preconditions", "orphanDependents", "ignoreStoreReadErrorWithClusterBreakingPotential")

# Flux source kind -> kinds to try, newest API version first.
FLUX_SOURCES = {
    "GitRepository": ["GitRepository"],
    "OCIRepository": ["OCIRepository", "OCIRepositoryV1beta2"],
    "Bucket": ["Bucket", "BucketV1beta2"],
}
# Where a HelmRelease's chart can come from (`chart.spec.sourceRef` or
# `chartRef`). A `HelmChart` chartRef is reported by name only.
CHART_SOURCES = {**FLUX_SOURCES, "HelmRepository": ["HelmRepository", "HelmRepositoryV1beta2"]}
HELMRELEASE_KINDS = ["HelmRelease", "HelmReleaseV2beta2"]


class Listing(list):
    """A list's items. `incomplete` is True when the server had more than the cap allowed (`max_items`): a
    caller that counts or summarises them says so instead of presenting the first page as everything."""

    incomplete: bool = False
    # The list's resourceVersion (its first page's): a watch from it reports what changed after the list was read.
    resource_version: str | None = None


class LogText(str):
    """A container's log. `cut` is True when it was larger than was kept: the oldest part is missing."""

    cut: bool = False


_IDENTITY_FIELDS = ("name", "namespace", "uid", "resourceVersion", "creationTimestamp", "deletionTimestamp", "ownerReferences")


def identity_metadata(obj) -> dict:
    """An object's identity: its name, namespace, uid, resourceVersion, creation and deletion times and owners."""
    meta = (obj.get("metadata") if isinstance(obj, dict) else None) or {}
    return {key: meta[key] for key in _IDENTITY_FIELDS if meta.get(key) is not None}


def _kind(kind: str | Kind) -> Kind:
    return kind if isinstance(kind, Kind) else catalog.get(kind)


def _raw_kind(kind: str | Kind) -> Kind:
    """The kind of a raw verb: a catalog kind, whose answer the caller reduces to a whitelisted view. A Secret
    has no such view and a discovered kind has none either, so both go through the sanitized verbs only."""
    k = _kind(kind)
    if k.discovered or k.name == "Secret" or k.plural == "secrets":
        raise ValueError(f"{k.name} is read and written through the sanitized verbs only")
    return k


# ---------------------------------------------------------------- the one way out


MASK_PREFIX = "[MASKED"
# What stands for a value the *request* supplied (a proposal's Secret body, a dry run's answer to it): the
# length bucket only. A fingerprint there would be an oracle: whoever may ask for a proposal could put guesses
# in it and compare their fingerprints with the one a read shows for the real value.
SET_PREFIX = "[SET len"
MASK = re.compile(r"\[(?:MASKED len(?:<16|<64|>=64) hmac=[0-9a-f]{8}|SET len(?:<16|<64|>=64))\]")
_no_fingerprints: contextvars.ContextVar = contextvars.ContextVar("k8s_agent_no_fingerprints", default=False)


@contextlib.contextmanager
def without_fingerprints():
    """Inside this block `mask` writes `[SET len<16]` instead of a keyed fingerprint. Everything a proposal
    shows of what the request itself supplied is produced in it (the display of its bodies, the answers of its
    dry runs), so nothing a requester controls is ever fingerprinted under the key that fingerprints the
    cluster's own values."""
    token = _no_fingerprints.set(True)
    try:
        yield
    finally:
        _no_fingerprints.reset(token)


def mask(value) -> str:
    """What stands in for a secret value: `[MASKED len<16 hmac=1a2b3c4d]`. Enough to see that a value is set
    and whether two reads, or a before and an after, hold the same one; never the value. The fingerprint is the
    first 8 hex digits of an HMAC-SHA256 under a key no reader holds (`sealing.fingerprint_key`), so a guess
    of a short password cannot be checked against it, and the length is only a bucket (under 16 bytes, under
    64, or more)."""
    data = value if isinstance(value, bytes) else str(value).encode("utf-8")
    size = "<16" if len(data) < 16 else ("<64" if len(data) < 64 else ">=64")
    if _no_fingerprints.get():
        return f"{SET_PREFIX}{size}]"
    return f"[MASKED len{size} hmac={hmac.new(sealing.fingerprint_key(), data, hashlib.sha256).hexdigest()[:8]}]"


def mask_values(values, encoded: bool):
    """A Secret's `data` (`encoded`: base64, masked as the bytes it decodes to) or `stringData`, every value masked."""
    if not isinstance(values, dict):
        return values
    out = {}
    for key, value in values.items():
        if value is None:  # a merge patch removing the key
            out[key] = None
            continue
        raw = value
        if encoded and isinstance(value, str):
            try:
                raw = base64.b64decode(value, validate=True)
            except ValueError:
                raw = value
        out[key] = mask(raw if isinstance(raw, (bytes, str)) else json.dumps(raw, sort_keys=True))
    return out


def _scrub_pairs(obj):
    """What `redact_obj` cannot see because the name and the value are siblings, not a key and its value:
    `{"name": "DB_PASSWORD", "value": ...}` (a container's env, a Helm parameter; `key` in place of `name` too) and
    `["--token", ...]` (args, a command)."""
    if isinstance(obj, dict):
        out = {key: _scrub_pairs(value) for key, value in obj.items()}
        for value in ("value", "stringValue"):
            if any(is_secret_value(out.get(name), out.get(value)) for name in ("name", "key")):
                out[value] = REDACTED
        return out
    if isinstance(obj, list):
        out = [_scrub_pairs(item) for item in obj]
        for i in range(1, len(out)):
            flag = out[i - 1]
            if isinstance(out[i], str) and isinstance(flag, str) and flag.startswith("-") and is_secret_value(flag.lstrip("-"), out[i]):
                out[i] = REDACTED
        return out
    return obj


def _replace_literals(obj, literals: tuple):
    if isinstance(obj, str):
        for literal in literals:
            obj = obj.replace(literal, REDACTED)
        return obj
    if isinstance(obj, dict):
        return {(_replace_literals(k, literals) if isinstance(k, str) else k): _replace_literals(v, literals) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_replace_literals(v, literals) for v in obj]
    return obj


def clean_value(value):
    """A value that is not an API object (a patch body, a command line, a query) scrubbed the way `clean` scrubs
    the inside of an object."""
    return _scrub(value)


def scrub_literals(values) -> tuple:
    """The forms a secret value can come back in: as it is, base64-encoded (a Secret's `data`), and escaped the
    way an API error or a log line quotes it (JSON, and Go's `%q`: quotes, backslashes, newlines, non-ASCII).
    Longest first, so a value that contains another is replaced whole."""
    forms = set()
    for value in values or ():
        forms |= scrub_forms(value)
    return tuple(sorted(forms, key=len, reverse=True))


def scrub_forms(value) -> set:
    """The forms of one value `scrub_literals` replaces."""
    if not isinstance(value, str) or not value:
        return set()
    forms = {value, base64.b64encode(value.encode("utf-8")).decode("ascii")}
    for escaped in (json.dumps(value)[1:-1], json.dumps(value, ensure_ascii=False)[1:-1]):
        forms.add(escaped)
        # The same once more inside a JSON string (an error body quoting a quoted value).
        forms.add(json.dumps(escaped, ensure_ascii=False)[1:-1])
    # In a URL (a redirect's Location, a request line in a log), with the hex digits in either case.
    for quoted in (urllib.parse.quote(value, safe=""), urllib.parse.quote(value), urllib.parse.quote_plus(value)):
        forms |= {quoted, re.sub(r"%[0-9A-F]{2}", lambda m: m.group().lower(), quoted)}
    return {f for f in forms if f}


# A string with an unbroken run this long is an encoded blob (a certificate bundle, a ConfigMap's binary data, an
# embedded archive), not text a person reads. It is masked whole: nothing in it could be scrubbed reliably, and
# the scrubbing patterns take time quadratic in the length of such a run.
_MAX_UNBROKEN_CHARS = 1024
_UNBROKEN = re.compile(r"\S{%d,}" % (_MAX_UNBROKEN_CHARS + 1))


def _mask_blobs(obj):
    if isinstance(obj, str):
        return mask(obj) if len(obj) > _MAX_UNBROKEN_CHARS and _UNBROKEN.search(obj) else obj
    if isinstance(obj, dict):
        return {key: _mask_blobs(value) for key, value in obj.items()}
    if isinstance(obj, list):
        return [_mask_blobs(value) for value in obj]
    return obj


def _scrub(obj):
    """Everything `clean` does to a value that is not a Secret's own data: blobs masked, the shared patterns,
    the sibling name/value pairs; a mask marker put in on the way is kept as it is."""
    blobless = _mask_blobs(obj)
    return _keep_masks(blobless, _scrub_pairs(redact_obj(blobless)))


def _keep_masks(original, scrubbed):
    if isinstance(original, str):
        return original if MASK.fullmatch(original) else scrubbed
    if isinstance(original, dict) and isinstance(scrubbed, dict):
        return {key: _keep_masks(original.get(key), value) for key, value in scrubbed.items()}
    if isinstance(original, list) and isinstance(scrubbed, list) and len(original) == len(scrubbed):
        return [_keep_masks(o, s) for o, s in zip(original, scrubbed)]
    return scrubbed


_ENCODED = re.compile(r"[A-Za-z0-9+/=_\s-]{32,}")


def _compressed(text: str) -> bool:
    """Whether `text` is base64 of something compressed (gzip, zlib, zstd, zip)."""
    if not _ENCODED.fullmatch(text):
        return False
    try:
        data = base64.b64decode(text.strip()[:8].replace("-", "+").replace("_", "/"), validate=True)
    except ValueError:
        return False
    return data.startswith((b"\x1f\x8b", b"x\x9c", b"x\x01", b"x\xda", b"\x28\xb5\x2f\xfd", b"PK\x03\x04"))


_SECRET_MANIFEST = re.compile(r"\bkind\\*[\"']?\s*:\s*\\*[\"']?Secret\b|\b(?:stringData|data)\\*[\"']?\s*:\s*\{")


def _shown_annotations(annotations: dict, secret: bool) -> dict:
    """An object's annotations without the copies of its manifest that appliers keep in them: what a manifest holds
    (a Secret's data, a container's env) is shown sanitized from the object itself, and a compressed or encoded copy
    could not be scrubbed. In a Secret's, anything that looks like a manifest of one counts as a copy, whoever wrote it."""
    def copy(key, value) -> bool:
        return key in _APPLIED_COPIES or (isinstance(value, str) and (_compressed(value) or (secret and bool(_SECRET_MANIFEST.search(value)))))

    return {k: WITHHELD_COPY if copy(k, v) else v for k, v in annotations.items() if k != _LAST_APPLIED}


def _without_own_values(annotations: dict, secret: dict) -> dict:
    """A Secret's annotations (or labels) with that Secret's own values (as text, base64 or escaped) replaced. In a dry run's answer
    (`without_fingerprints`) every one is `[SET ...]` instead: one that the request set would otherwise tell, by
    being replaced or not, whether it equals a value of the Secret."""
    values = []
    for key, encoded in (("data", True), ("stringData", False)):
        for value in (secret.get(key) or {}).values() if isinstance(secret.get(key), dict) else ():
            if not isinstance(value, str) or not value:
                continue
            values += [value, value.rstrip("=")] if encoded else [value, value.strip()]
            if encoded:
                with contextlib.suppress(ValueError):  # not base64, or binary: only its encoded form can be recognised
                    text = base64.b64decode(value, validate=True).decode("utf-8")
                    values += [text, text.strip()]
    if not values:
        return annotations
    if _no_fingerprints.get():
        return {k: mask(v) for k, v in annotations.items()}
    longest = max((len(str(v)) for v in annotations.values()), default=0)
    return _replace_literals(annotations, scrub_literals(v for v in values if _MIN_SCRUBBED_CHARS <= len(v) <= longest))


def _clean_object(name: str | None, obj: dict) -> dict:
    out = dict(obj)
    kind = out.get("kind") if isinstance(out.get("kind"), str) else None
    # Keyed on what was asked for as well as on what came back: the items of a SecretList and the objects of
    # watch events carry no `kind` of their own. A Status (the answer to a delete) has no data to mask.
    secret = (name == "Secret" or kind == "Secret") and kind != "Status"
    meta = out.get("metadata")
    if isinstance(meta, dict):
        meta = {k: v for k, v in meta.items() if k != "managedFields"}
        if isinstance(meta.get("annotations"), dict):
            meta["annotations"] = _shown_annotations(meta["annotations"], secret)
        if secret:
            meta.update({k: _without_own_values(meta[k], out) for k in ("annotations", "labels") if isinstance(meta.get(k), dict)})
        out["metadata"] = meta
    held = {}
    if secret:
        for key, encoded in (("data", True), ("stringData", False)):
            if key in out:
                held[key] = mask_values(out.pop(key), encoded)
    if name == "TokenRequest" or kind == "TokenRequest":
        status = out.get("status")
        if isinstance(status, dict) and isinstance(status.get("token"), str):
            del out["status"]
            held["status"] = {**redact_obj({k: v for k, v in status.items() if k != "token"}), "token": mask(status["token"])}
    out = _scrub(out)
    out.update(held)
    return out


def clean(kind, obj, scrub: tuple = ()):
    """Every answer of a sanitized verb passes through here, and nothing else decides what may leave. `kind` is
    what was asked for (a Kind, a kind name, or None for a non-resource path); `scrub` are literal values
    (resolved `$secretRef`s) replaced wherever they appear, since no pattern recognises an arbitrary one.

    A richer sanitizer plugs in here: this is the only place that has to change."""
    name = kind.name if isinstance(kind, Kind) else kind
    if isinstance(obj, Listing):
        out = Listing(clean(kind, item, scrub) for item in obj)
        out.incomplete, out.resource_version = obj.incomplete, obj.resource_version
        return out
    if isinstance(obj, list):
        return [clean(kind, item, scrub) for item in obj]
    if isinstance(obj, str):
        out = _scrub(obj)
    elif not isinstance(obj, dict):
        return obj
    elif isinstance(obj.get("items"), list) and "metadata" in obj and str(obj.get("kind") or "List").endswith("List"):
        item_kind = name or str(obj.get("kind") or "")[: -len("List")] or None
        out = {**_scrub({k: v for k, v in obj.items() if k != "items"}), "items": [clean(item_kind, item) for item in obj["items"]]}
    else:
        out = _clean_object(name, obj)
    return _replace_literals(out, scrub) if scrub else out


# A Table as this agent keeps it: at most these columns, whatever a custom resource declares.
MAX_TABLE_COLUMNS = 40
_TABLE_COLUMN_FIELDS = ("name", "type", "priority")
_ROW_METADATA = (("name", "name"), ("namespace", "namespace"), ("creationTimestamp", "created_at"))


def clean_table(kind, raw: dict, scrub: tuple = ()) -> dict:
    """`Kube.list_table`'s answer after the one choke point. A Table is not an API object, so what `clean` would
    see in it is a list of cells and nothing it could judge by name; this reduces it first:

    - a row keeps its object's name, namespace and creation time and nothing else: the embedded metadata holds
      `managedFields` and the last-applied annotation (a Secret's last-applied configuration is its data in
      clear), which `clean` removes only from the top level of an object;
    - a column's description (text the cluster wrote, long, never needed) is dropped, its name and the cells'
      count are bounded;
    - every cell of a column whose header names a secret (`Password`, `Token`) is masked: cells are positional,
      so no pattern of `clean` can tell what a cell is the value of. Not a flag, a count or, under a plain `Secret`,
      the name of the Secret (`shown_in_secret_column`).

    Then `clean` scrubs every cell and header like any other text."""
    if raw.get("columns") is None:
        return {"columns": None, "rows": [], "items": clean(kind, raw.get("items") or Listing(), scrub), "incomplete": raw.get("incomplete", False)}
    definitions = [d for d in raw["columns"][:MAX_TABLE_COLUMNS] if isinstance(d, dict)]
    # "API Key" is a header, not a key of an object: it is judged as the name it would be written as (`API_Key`).
    headers = [str(d.get("name") or "") for d in definitions]
    secret = [names_secret_column(h) for h in headers]
    rows = []
    for row in raw.get("rows") or []:
        if not isinstance(row, dict):
            continue
        cells = row.get("cells") if isinstance(row.get("cells"), list) else []
        cells = [REDACTED if secret[i] and not shown_in_secret_column(headers[i], cell) else cell for i, cell in enumerate(cells[: len(definitions)])]
        meta = ((row.get("object") or {}).get("metadata") if isinstance(row.get("object"), dict) else None) or {}
        rows.append({**{out: meta.get(src) if isinstance(meta.get(src), str) else None for src, out in _ROW_METADATA}, "cells": cells})
    columns = [{key: d.get(key) for key in _TABLE_COLUMN_FIELDS} for d in definitions]
    cleaned = clean(kind, {"columns": columns, "rows": rows}, scrub)
    return {"columns": cleaned["columns"], "rows": cleaned["rows"], "items": Listing(), "incomplete": raw.get("incomplete", False)}


def clean_text(text: str | None, scrub: tuple = (), limit: int | None = MAX_TEXT_BYTES, log: bool = True) -> str:
    """Free text from inside the cluster (a log, exec/attach or proxy output, a metrics page): bounded,
    scrubbed, and fenced so no model that reads it can take it for the agent's own words. `log` picks the
    fence: a container's own output (a log, exec, attach), or any other text from inside the cluster (a proxied
    answer, a metrics page).

    The text can arrive cut by a size limit (a log's limitBytes, exec's or a proxy's byte cap) or start where a log
    tail starts: a value of `scrub` cut there is only partly in it, so a trailing fragment of one and a leading
    fragment of one that spans lines are replaced as well (`cut_fragments`). The patterns run before the text is
    bounded, so the bound never splits a credential they would recognise."""
    out = scrub_text(text, scrub)
    return untrusted_block((out if limit is None else bounded(out, limit)) or "", message=not log)


def scrub_text(text: str | None, scrub: tuple = ()) -> str:
    """The scrubbing of `clean_text` alone: not bounded, not fenced."""
    out = text or ""
    if scrub:
        out = cut_fragments(_replace_literals(out, scrub), scrub)
    return redact_text(_UNBROKEN.sub(lambda m: f"[OMITTED {len(m.group(0))} unbroken characters]", out))


def cut_fragments(text: str, literals: tuple) -> str:
    """`text` with a trailing fragment of a literal (its first `_MIN_SCRUBBED_CHARS` characters or more, up to the end
    of the text) replaced, and a leading fragment of a literal that spans lines (its last lines, from the start of the
    text: a log tail starts at a line)."""
    if not text:
        return text
    end, start = len(text), 0
    for literal in literals:
        if len(literal) <= _MIN_SCRUBBED_CHARS:
            continue
        head = literal[:_MIN_SCRUBBED_CHARS]
        at = text.find(head, max(0, len(text) - len(literal) + 1))
        while at != -1 and at < end:
            if literal.startswith(text[at:]):
                end = at
                break
            at = text.find(head, at + 1)
        if "\n" in literal:
            tail = literal[-_MIN_SCRUBBED_CHARS:]
            at = text.find(tail)
            while at != -1 and at + _MIN_SCRUBBED_CHARS < len(literal):
                if literal.endswith(text[: at + _MIN_SCRUBBED_CHARS]):
                    start = max(start, at + _MIN_SCRUBBED_CHARS)
                at = text.find(tail, at + 1)
    if start >= end:
        return REDACTED
    return (REDACTED if start else "") + text[start:end] + (REDACTED if end < len(text) else "")


def _cap(value, limit: int, default: int) -> int:
    try:
        number = int(value) if value is not None and not isinstance(value, bool) else default
    except (TypeError, ValueError):
        number = default
    return max(1, min(number, limit))


def sub_path(path: str | None) -> str:
    """A path below a proxy or a non-resource root, from the model: every segment checked, nothing that could
    climb out ("..") or smuggle a query ("?", "%", "#") into the request. One leading "/" is dropped, a trailing one is
    kept (a server can answer /items and /items/ differently); an empty segment in between ("//") is refused."""
    segments = _path_segments(path)
    return "/".join(segments) + ("/" if segments and str(path).endswith("/") else "")


def _path_segments(path: str | None) -> list:
    """The checked segments of `sub_path`, without the empty ones a leading and a trailing "/" leave."""
    segments = str(path or "").split("/")
    if segments and segments[0] == "":
        segments = segments[1:]
    if segments and segments[-1] == "":
        segments = segments[:-1]
    for seg in segments:
        if not _RAW_SEGMENT.fullmatch(seg) or ".." in seg or seg == ".":
            raise ValueError(f"invalid path {path!r}")
    return segments


# Subresources that open a connection into a container or to a backend instead of reading or writing an API
# object. The API server lists get/create/update/patch for them, but none of those is a read or has a dry run
# (a proxied POST with ?dryRun=All is simply forwarded), so they are reachable only through `exec`, `attach` and
# `proxy` below, which only an approved operation calls.
CONNECT_SUBRESOURCES = frozenset({"exec", "attach", "portforward", "proxy"})


def object_subresource(subresource: str | None) -> str | None:
    """`subresource` when it is one of an API object (status, scale, eviction, token, ...); ValueError for a connect
    subresource."""
    if subresource and str(subresource).split("/", 1)[0].lower() in CONNECT_SUBRESOURCES:
        raise ValueError(f"the {subresource} subresource is a connection, not an object: it is used through the {'proxy' if subresource == 'proxy' else 'exec or attach'} operation only")
    return subresource


# kubelet paths, through a Node's proxy, that serve what one pod produced: its log, a command run in it, a stream into it.
_KUBELET_POD_PATHS = ("containerLogs", "run", "exec", "attach", "portForward")


def kubelet_pod(path: str | None) -> tuple | None:
    """`(namespace, pod)` when `path`, read through a Node's proxy, serves what that pod produced:
    `containerLogs|run|exec|attach|portForward/<namespace>/<pod>/...`, and its log files
    `logs/pods/<namespace>_<pod>_<uid>/...` and `logs/containers/<pod>_<namespace>_<container>-<id>.log`; else None."""
    segments = _path_segments(path)
    if len(segments) >= 3 and segments[0] in _KUBELET_POD_PATHS:
        return segments[1], segments[2]
    if len(segments) >= 3 and segments[0] == "logs" and segments[1] in ("pods", "containers"):
        parts = segments[2].split("_")
        if len(parts) >= 3:
            return (parts[0], parts[1]) if segments[1] == "pods" else (parts[1], parts[0])
    return None


# What the kubelet's `pods` is read up to: it is cleaned as Pods only when read whole, and then bounded like any answer.
MAX_KUBELET_PODS_BYTES = 32_000_000
KUBELET_PODS_WITHHELD = (
    "[withheld: the kubelet's pod list could not be read whole and parsed as Pods, so it could not be cleaned as them]"
)


def kubelet_lists_pods(path: str | None) -> bool:
    """Whether `path`, read through a Node's proxy, is the kubelet's `pods`: every pod on the node in full, specs and
    statuses (termination messages included)."""
    return _path_segments(path)[:1] == ["pods"]


def raw_path(path: str | None) -> str:
    """`path` as a non-resource path `raw_get` may read, or ValueError."""
    segments = _path_segments(path)
    if not segments or segments[0] not in _RAW_ROOTS:
        raise ValueError(f"{path!r} is not a non-resource path this agent reads ({', '.join('/' + r for r in _RAW_ROOTS)})")
    # Below /api and /apis only the discovery documents are non-resource: /api, /api/v1, /apis,
    # /apis/<group>, /apis/<group>/<version>. One segment more is a resource, read by kind instead.
    if (segments[0] == "api" and len(segments) > 2) or (segments[0] == "apis" and len(segments) > 3):
        raise ValueError(f"{path!r} is a resource path: read it by kind (get or list), not as a raw path")
    return sub_path(path)


# What a component reports about its own feature gates: `kubernetes_feature_enabled{name="X",stage="BETA"} 1` (the
# stage label of a GA gate is empty). Read by feature detection (tools/features.py); the metrics body never leaves
# this module, only the gates parsed out of it.
_FEATURE_STAGES = {"": "ga", "ALPHA": "alpha", "BETA": "beta", "DEPRECATED": "deprecated"}
_FEATURE_LABEL = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)="([^"]*)"')
_FEATURE_GATE_NAME = re.compile(r"[A-Za-z0-9]{1,100}")
_MAX_FEATURE_GATES = 2000
_FEATURE_METRICS_TIMEOUT_SECONDS = float(os.getenv("K8S_FEATURE_METRICS_TIMEOUT_SECONDS", "30"))
# A kubelet's page is small; a node whose proxy does not answer should not hold a request for the API server's allowance.
_KUBELET_METRICS_TIMEOUT_SECONDS = float(os.getenv("K8S_KUBELET_METRICS_TIMEOUT_SECONDS", "10"))
# `<prefix>/<group>/<version>` of an OpenAPI v3 document (`api/v1` is the core group).
_OPENAPI_GROUP_VERSION = re.compile(r"api/v1|apis/[a-z0-9][a-z0-9.-]{0,252}/v[0-9]+(?:(?:alpha|beta)[0-9]+)?")
_OPENAPI_HASH = re.compile(r"[?&]hash=([A-Za-z0-9]{1,128})")


def parse_feature_metrics(text: str) -> dict:
    """`{gate: {"enabled": bool, "stage": "alpha" | "beta" | "ga" | "deprecated"}}` from a Prometheus text exposition,
    reading only the `kubernetes_feature_enabled` lines (an API server's /metrics is several MB; a kubelet's a few
    hundred KB). Anything that does not parse is skipped, not guessed."""
    gates: dict = {}
    for line in text.splitlines():
        if not line.startswith("kubernetes_feature_enabled{"):
            continue
        labels, _, value = line[len("kubernetes_feature_enabled{"):].partition("}")
        labels = dict(_FEATURE_LABEL.findall(labels))
        name, stage = labels.get("name", ""), _FEATURE_STAGES.get(labels.get("stage", "?"))
        try:
            enabled = float(value.split()[0]) if value.split() else None
        except ValueError:
            enabled = None
        if stage is None or enabled not in (0.0, 1.0) or not _FEATURE_GATE_NAME.fullmatch(name):
            continue
        gates[name] = {"enabled": enabled == 1.0, "stage": stage}
        if len(gates) >= _MAX_FEATURE_GATES:
            break
    return gates


def _log_path(path: str) -> str:
    """A request path as logged: up to the proxy subresource, not the proxied path after it (what the model asked
    the target for, which can carry anything)."""
    head, sep, _ = str(path).partition("/proxy/")
    return head + ("/proxy/..." if sep else "")


def _log_call(method, path, query, body, status, started) -> None:
    """One Kubernetes API request at debug level (LOG_LEVEL=debug): what was called, not what was sent or
    returned, so no object, value or Secret reaches the log."""
    dry_run = ("dryRun", "All") in (query or []) or (isinstance(body, dict) and bool(body.get("dryRun")))
    logger.debug("kube_api", method=method, path=_log_path(path), dry_run=dry_run, status=status,
                 ms=round((time.monotonic() - started) * 1000))


def _chunks(response, deadline: float | None, state: dict):
    """The body of `response` as it arrives, until its end (`state["eof"]` set) or `deadline` (time.monotonic()). A
    response whose body is already in memory (`data`) comes whole."""
    raw = getattr(response, "response", response)
    read1 = getattr(raw, "read1", None)
    if read1 is None:
        data = response.read()
        state["eof"] = True
        if data:
            yield data
        return
    while deadline is None or time.monotonic() < deadline:
        chunk = read1(_CHUNK_BYTES)
        if not chunk:
            state["eof"] = True
            return
        yield chunk


def _release(response, eof: bool) -> None:
    """Gives the connection back; one whose body was not read to its end is closed first."""
    raw = getattr(response, "response", None)
    if raw is None:
        return
    if not eof and callable(getattr(raw, "close", None)):
        raw.close()
    if callable(getattr(raw, "release_conn", None)):
        raw.release_conn()


def _read_body(response, max_bytes: int | None, deadline: float | None) -> tuple:
    """`(bytes, cut)` of `response`'s body: to its end, or the first `max_bytes` when more came or `deadline` passed."""
    chunks, size, state, cut = [], 0, {"eof": False}, False
    try:
        for chunk in _chunks(response, deadline, state):
            chunks.append(chunk)
            size += len(chunk)
            if max_bytes is not None and size > max_bytes:
                cut = True
                break
        cut = cut or not state["eof"]
    finally:
        _release(response, state["eof"] and not cut)
    data = b"".join(chunks)
    return (data[:max_bytes] if max_bytes is not None else data), cut


def _read_newest(response, max_bytes: int, deadline: float | None) -> tuple:
    """`(bytes, cut)` of `response`'s body: all of it, or its last `max_bytes` from the start of a line (nothing when
    they hold no line end: a Secret's value cut in the middle of a line could not be recognised). A body still coming at
    `deadline` is cut as well."""
    chunks, size, state, cut = collections.deque(), 0, {"eof": False}, False
    try:
        for chunk in _chunks(response, deadline, state):
            chunks.append(chunk)
            size += len(chunk)
            while size - len(chunks[0]) >= max_bytes:
                size -= len(chunks.popleft())
                cut = True
    finally:
        _release(response, state["eof"])
    data = b"".join(chunks)
    if cut or len(data) > max_bytes:
        cut, data = True, data[-max_bytes:].partition(b"\n")[2]
    return data, cut or not state["eof"]


def _read_first_lines(response, lines: int, max_bytes: int, deadline: float | None) -> tuple:
    """`(bytes, cut)` of `response`'s body: its first `lines` lines, or as many whole ones as `max_bytes` hold or came before
    `deadline` (cut)."""
    chunks, size, ends, state = [], 0, 0, {"eof": False}
    try:
        for chunk in _chunks(response, deadline, state):
            chunks.append(chunk)
            size += len(chunk)
            ends += chunk.count(b"\n")
            if ends >= lines or size > max_bytes:
                break
    finally:
        _release(response, state["eof"])
    data = b"".join(chunks)
    first = b"\n".join(data.split(b"\n")[:lines])
    if len(first) <= max_bytes and (ends >= lines or state["eof"]):
        return first, False
    return first[:max_bytes].rpartition(b"\n")[0], True


def _watch_event(line: bytes, events: list) -> None:
    if not line.strip():
        return
    try:
        event = json.loads(line)
    except ValueError:
        return
    if isinstance(event, dict):
        events.append({"type": event.get("type"), "object": event.get("object")})


# One attempt per request. Without this, urllib3 follows a redirect with the agent's token (a proxied pod could send the
# request to any path of the API server) and sends a request again whose answer was lost (a delete that was carried out).
# Only a connection that was never made is tried again: nothing was sent.
_ONE_ATTEMPT = urllib3.Retry(total=None, connect=3, read=False, redirect=0, status=0, other=0, raise_on_redirect=False,
                             respect_retry_after_header=False)
# A read of the API server itself changes nothing, so it is asked again after a dropped connection or a busy server's
# answer. Not one through a proxy: what the backend does on a GET is not known.
_READ_AGAIN = urllib3.Retry(total=None, connect=3, read=1, redirect=0, status=2, other=0, allowed_methods={"GET"}, status_forcelist={429, 503},
                            backoff_factor=0.5, raise_on_redirect=False, raise_on_status=False, respect_retry_after_header=False)
_PROXIED = re.compile(r"/proxy(?:[/?]|$)")


class _Rest(rest.RESTClientObject):
    """The generated client's transport, which writes every body as JSON, with a text body sent as it is and a read asked
    again when it got no answer."""

    def __init__(self, configuration):
        super().__init__(configuration)
        send = self.pool_manager.request

        def request(method, url, **options):
            if method == "GET" and not _PROXIED.search(url):
                options["retries"] = _READ_AGAIN
            return send(method, url, **options)

        self.pool_manager.request = request

    def request(self, method, url, headers=None, body=None, post_params=None, _request_timeout=None):
        if not isinstance(body, str):
            return super().request(method, url, headers=headers, body=body, post_params=post_params, _request_timeout=_request_timeout)
        return rest.RESTResponse(self.pool_manager.request(
            method, url, body=body.encode("utf-8"), headers=headers, preload_content=False,
            timeout=urllib3.Timeout(total=_request_timeout) if _request_timeout else None))


_FORM = re.compile(r"[^\s=&]+=[^\s&]*(?:&[^\s=&]+=[^\s&]*)*")


def _text_type(body: str) -> str:
    """The content type of a proxied request's text body: what the text is."""
    try:
        json.loads(body)
        return "application/json"
    except ValueError:
        return "application/x-www-form-urlencoded" if _FORM.fullmatch(body) else "text/plain; charset=utf-8"


def _query_pairs(query) -> list:
    """A request's query as it was shown: true and false as JSON writes them."""
    pairs = query.items() if isinstance(query, dict) else query or []
    return [(str(k), json.dumps(v) if isinstance(v, bool) else str(v)) for k, v in pairs]


# The channels of an exec or attach stream, and of a port-forward to one port: the first byte of every frame.
_STDIN, _STDOUT, _STDERR, _STATUS, _CLOSE = 0, 1, 2, 3, 255
_FORWARD_DATA, _FORWARD_ERROR = 0, 1


def _websocket_tls(config) -> dict:
    """The TLS options of a websocket, as the client's other requests have them."""
    options: dict = {"cert_reqs": ssl.CERT_REQUIRED if config.verify_ssl else ssl.CERT_NONE}
    if config.verify_ssl:
        options["ca_certs"] = config.ssl_ca_cert or certifi.where()
        if config.assert_hostname is not None:
            options["check_hostname"] = config.assert_hostname
    for option, value in (("certfile", config.cert_file), ("keyfile", config.key_file), ("server_hostname", config.tls_server_name)):
        if value:
            options[option] = value
    return options


def _next_frame(sock: websocket.WebSocket, seconds: float) -> tuple | None:
    """The next frame as `(channel, data)`, `(None, b"")` when it holds no data or none came within `seconds`, None once the
    connection is closed. One frame a call, so that the caller's limits hold however fast they come."""
    sock.settimeout(max(seconds, 0.001))
    try:
        opcode, frame = sock.recv_data_frame(True)
    except websocket.WebSocketTimeoutException:
        return None, b""  # what arrived of a frame is kept for the next call
    except (websocket.WebSocketConnectionClosedException, OSError):
        return None
    if opcode == websocket.ABNF.OPCODE_CLOSE:
        return None
    if opcode not in (websocket.ABNF.OPCODE_BINARY, websocket.ABNF.OPCODE_TEXT) or not frame.data:
        return None, b""
    return frame.data[0], bytes(frame.data[1:])


def _hang_up(sock: websocket.WebSocket) -> None:
    """Closes the connection. `close` alone leaves the socket open when the server has closed the stream first."""
    try:
        sock.close(timeout=0)
    finally:
        sock.shutdown()


def _send_stdin(sock: websocket.WebSocket, stdin: str, seconds: float, end: bool) -> None:
    """Writes `stdin` to an exec or attach. `end` (an exec) also ends the input: a command that reads its stdin to the end (cat,
    sh) otherwise never finishes and is reported as timed out. That needs the v5 protocol, so it is sent only when the
    server agreed to it. Never for an attach: that stdin belongs to the container's own process, which would read end of
    input and could stop reading for good (found on test: a shell loop reading lines ended, and later attaches got no echo)."""
    sock.settimeout(seconds)
    protocol = next((v for k, v in (sock.getheaders() or {}).items() if k.lower() == "sec-websocket-protocol"), None)
    try:
        sock.send(bytes([_STDIN]) + stdin.encode("utf-8"), websocket.ABNF.OPCODE_BINARY)
        if end and protocol == ws_client.V5_CHANNEL_PROTOCOL:
            sock.send(bytes([_CLOSE, _STDIN]), websocket.ABNF.OPCODE_BINARY)
    except (websocket.WebSocketConnectionClosedException, ConnectionError):
        pass  # the server has ended the stream: what it sent before that says why


def _stream_status(data: bytes) -> tuple:
    """`(exit code, error)` from the Status an exec or attach ends with: 0 or the command's own exit code, or, when there is none
    (the command could not be started, the container is not running), what the Status says. `(None, None)` without a Status."""
    try:
        status = json.loads(data)
    except ValueError:
        return None, None
    if not isinstance(status, dict) or status.get("status") not in ("Success", "Failure"):
        return None, None
    if status["status"] == "Success":
        return 0, None
    for cause in (status.get("details") or {}).get("causes") or []:
        if isinstance(cause, dict) and cause.get("reason") == "ExitCode" and str(cause.get("message") or "").lstrip("-").isdigit():
            return int(cause["message"]), None
    return None, str(status.get("message") or status.get("reason") or "a failure without a reason")


def _decoded(data, whole: bool) -> str:
    """Output as text. Of output that was cut (not `whole`), the first bytes of a character cut in two are left out."""
    return codecs.getincrementaldecoder("utf-8")("replace").decode(bytes(data), final=whole)


class Kube:
    """Async, dict-in/dict-out access to the Kubernetes API. See the module docstring for the two families of
    verbs; `kind` is a catalog kind name or a `catalog.Kind` (`discovery.resolve` builds one for any kind
    the API server serves)."""

    def __init__(self, api_client: k8s.ApiClient):
        self._api = api_client
        self._core = k8s.CoreV1Api(api_client)
        if isinstance(api_client.rest_client, rest.RESTClientObject):
            api_client.configuration.retries = _ONE_ATTEMPT
            api_client.rest_client = _Rest(api_client.configuration)

    # ------------------------------------------------------------ one request path

    def _send(self, method: str, path: str, query: list | None = None, body=None, content_type: str | None = None,
              accept: str = "application/json", timeout: float | None = None) -> str:
        data, _ = self._send_capped(method, path, query, body, content_type, accept, timeout)
        return data.decode("utf-8", errors="replace")

    def _send_capped(self, method: str, path: str, query: list | None = None, body=None, content_type: str | None = None,
                     accept: str = "application/json", timeout: float | None = None, max_bytes: int | None = None,
                     seconds: float | None = None) -> tuple:
        """`(body bytes, cut)`: the answer read until its end, or until more than `max_bytes` arrived or `seconds` passed
        (then `cut` is True, the body holds at most `max_bytes` bytes and the connection is closed)."""
        started, status = time.monotonic(), None
        deadline = started + seconds if seconds else None
        try:
            response = self._open(method, path, query, body, content_type, accept, timeout)
            status = response.status
            if not 200 <= status <= 299:
                data, _ = _read_body(response, _MAX_ERROR_BYTES, deadline)
                raise ApiException.from_response(http_resp=response, body=data.decode("utf-8", errors="replace"), data=None)
            return _read_body(response, max_bytes, deadline)
        except ApiException as exc:
            status = exc.status
            raise
        finally:
            _log_call(method, path, query, body, status, started)

    def _open(self, method, path, query, body, content_type, accept, timeout):
        """The response to one request, its body not read yet."""
        headers = {"Accept": accept}
        if body is not None:
            headers["Content-Type"] = content_type or "application/json"
        method, url, headers, body, _ = self._api.param_serialize(
            method=method,
            resource_path=path,
            query_params=query or [],
            header_params=headers,
            body=body,
            auth_settings=["BearerToken"],
        )
        return self._api.call_api(method, url, header_params=headers, body=body, _request_timeout=timeout or _TIMEOUT_SECONDS)

    def _request(self, method: str, path: str, query: list | None = None, body=None, content_type: str | None = None,
                 accept: str = "application/json") -> dict:
        text = self._send(method, path, query, body, content_type, accept)
        return json.loads(text) if text else {}

    @staticmethod
    def _write_query(dry_run: bool, field_manager: str | None = None, force: bool | None = None) -> list:
        query = [("fieldManager", catalog.segment(field_manager, "field manager") if field_manager else FIELD_MANAGER)]
        if dry_run:
            query.append(("dryRun", "All"))
        if force is not None:
            query.append(("force", "true" if force else "false"))
        return query

    @staticmethod
    def _selector_query(label_selector, field_selector) -> list:
        query = []
        if label_selector:
            query.append(("labelSelector", str(label_selector)))
        if field_selector:
            query.append(("fieldSelector", str(field_selector)))
        return query

    @staticmethod
    def _delete_body(dry_run: bool, options: dict | None) -> dict:
        # Every option goes in the DeleteOptions body, dryRun included. With a body present the API server
        # reads DeleteOptions from it and ignores the query string, so `?dryRun=All` beside a body deletes
        # for real (found live on test, 2026-11-24); kubectl's --dry-run=server sends it in the body too.
        body: dict = {"kind": "DeleteOptions", "apiVersion": "v1", "propagationPolicy": "Background"}
        for key, value in (options or {}).items():
            if key in _DELETE_OPTIONS and value is not None:
                body[key] = int(value) if key == "gracePeriodSeconds" else (dict(value) if key == "preconditions" else value)
        if dry_run:
            body["dryRun"] = ["All"]
        return body

    # ------------------------------------------------------------ sync verbs

    def _get_sync(self, kind, name, namespace, subresource=None) -> dict:
        return self._request("GET", kind.path(namespace, name, subresource))

    def _list_sync(self, kind, namespace, label_selector, field_selector, max_items, accept: str = "application/json",
                   max_chars: int | None = None, reduce=None) -> Listing:
        """Every page, up to `max_items` objects. `reduce` is applied to each page before the next is read, and with
        `max_chars` the reading also ends once the objects kept are that many JSON characters."""
        items, chars = Listing(), 0
        token = None
        page_size = _METADATA_PAGE_SIZE if accept == _METADATA_LIST_ACCEPT else _PAGE_SIZE
        while True:
            query = [("limit", min(page_size, max(1, max_items))), *self._selector_query(label_selector, field_selector)]
            if token:
                query.append(("continue", token))
            page = self._request("GET", kind.path(namespace if kind.namespaced else None), query, accept=accept)
            found = page.get("items") or []
            found = reduce(found) if reduce else found
            items.extend(found)
            if max_chars is not None:
                chars += sum(len(json.dumps(item, default=str)) for item in found)
            if not token:
                items.resource_version = (page.get("metadata") or {}).get("resourceVersion") or None
            token = (page.get("metadata") or {}).get("continue")
            if not token or len(items) >= max_items or (max_chars is not None and chars >= max_chars):
                out = Listing(items[:max_items])
                out.incomplete, out.resource_version = bool(token) or len(items) > max_items, items.resource_version
                return out

    def _list_page_sync(self, kind, namespace, label_selector, token, field_selector=None) -> tuple:
        query = [("limit", _PAGE_SIZE), *self._selector_query(label_selector, field_selector)]
        if token:
            query.append(("continue", token))
        page = self._request("GET", kind.path(namespace if kind.namespaced else None), query)
        return page.get("items") or [], (page.get("metadata") or {}).get("continue") or None

    def _list_table_sync(self, kind, namespace, label_selector, field_selector, max_items) -> dict:
        """`{"columns", "rows", "items", "incomplete"}`: the Table's column definitions and rows, or (a server that
        does not print one) `columns` None and the plain items. `includeObject=Metadata` is what the server sends
        by default: each row carries its object's metadata, annotations and managedFields included, which
        `clean_table` reduces before anything leaves."""
        columns, rows, items = None, [], Listing()
        accept, token = _TABLE_ACCEPT, None
        while True:
            query = [("limit", min(_PAGE_SIZE, max(1, max_items))), *self._selector_query(label_selector, field_selector)]
            if accept == _TABLE_ACCEPT:
                query.append(("includeObject", "Metadata"))
            if token:
                query.append(("continue", token))
            try:
                page = self._request("GET", kind.path(namespace if kind.namespaced else None), query, accept=accept)
            except ApiException as exc:
                if exc.status != 406 or accept != _TABLE_ACCEPT:
                    raise
                accept = "application/json"  # a server that insists on one representation: a plain list
                continue
            if page.get("kind") == "Table":
                columns = columns if columns is not None else (page.get("columnDefinitions") or [])
                for row in page.get("rows") or []:
                    # Dropped page by page (`clean_table` drops it anyway): it is most of what a long list weighs.
                    ((row.get("object") or {}).get("metadata") or {}).pop("managedFields", None)
                    rows.append(row)
            else:
                items.extend(page.get("items") or [])
            token = (page.get("metadata") or {}).get("continue")
            count = len(rows) if columns is not None else len(items)
            if not token or count >= max_items:
                return {
                    "columns": columns,
                    "rows": rows[:max_items],
                    "items": Listing(items[:max_items]),
                    "incomplete": bool(token) or count > max_items,
                }

    def _count_sync(self, kind, namespace, label_selector, field_selector, max_items) -> tuple:
        path = kind.path(namespace if kind.namespaced else None)
        selectors = self._selector_query(label_selector, field_selector)
        page = self._request("GET", path, [("limit", 1), *selectors], accept=_METADATA_LIST_ACCEPT)
        meta = page.get("metadata") or {}
        count, token = len(page.get("items") or []), meta.get("continue")
        remaining = meta.get("remainingItemCount")
        if not token:
            return count, True
        if isinstance(remaining, int) and not isinstance(remaining, bool) and remaining >= 0:
            return count + remaining, True
        # The server leaves the rest uncounted (a selector): page through metadata only.
        while token and count < max_items:
            query = [("limit", min(_PAGE_SIZE, max_items - count)), ("continue", token), *selectors]
            page = self._request("GET", path, query, accept=_METADATA_LIST_ACCEPT)
            count += len(page.get("items") or [])
            token = (page.get("metadata") or {}).get("continue")
        return min(count, max_items), not token

    def _list_version(self, path: str, selectors: list) -> str | None:
        """The current resourceVersion of a collection, from a one-item list of metadata only."""
        page = self._request("GET", path, [("limit", 1), *selectors], accept=_METADATA_LIST_ACCEPT)
        return (page.get("metadata") or {}).get("resourceVersion") or None

    def _watch_sync(self, kind, namespace, name, label_selector, field_selector, resource_version, timeout_seconds, max_events) -> dict:
        """At most `max_events` events of at most `MAX_WATCH_BYTES` together, read as they arrive, for at most
        `timeout_seconds` (the server ends the stream then; the reading stops by itself a little later). Without a
        resourceVersion the API server first sends every existing object as ADDED: a watch of one named object keeps
        that (its current state), a watch of a collection starts at the collection's current resourceVersion and
        reports changes only."""
        if name:
            field_selector = ",".join(filter(None, [field_selector, f"metadata.name={catalog.segment(name)}"]))
        path = kind.path(namespace if kind.namespaced else None)
        selectors = self._selector_query(label_selector, field_selector)
        if not resource_version and not name:
            try:
                resource_version = self._list_version(path, selectors)
            except ApiException as exc:
                # A kind watched but not listed: the watch replays it, within the same caps.
                if exc.status not in (403, 405):
                    raise
        query = [("watch", "true"), ("timeoutSeconds", timeout_seconds), *selectors]
        if resource_version:
            query.append(("resourceVersion", str(resource_version)))
        started, status, eof = time.monotonic(), None, {"eof": False}
        events, size, truncated, buffer = [], 0, False, bytearray()
        response = None
        try:
            response = self._open("GET", path, query, None, None, "application/json", timeout_seconds + _TIMEOUT_SECONDS)
            status = response.status
            if not 200 <= status <= 299:
                data, _ = _read_body(response, _MAX_ERROR_BYTES, started + _TIMEOUT_SECONDS)
                raise ApiException.from_response(http_resp=response, body=data.decode("utf-8", errors="replace"), data=None)
            for chunk in _chunks(response, started + timeout_seconds + _WATCH_GRACE_SECONDS, eof):
                size += len(chunk)
                buffer.extend(chunk)
                while (newline := buffer.find(b"\n")) != -1:
                    _watch_event(bytes(buffer[:newline]), events)
                    del buffer[: newline + 1]
                if len(events) >= max_events or size > MAX_WATCH_BYTES:
                    # The cap is reached: the watch ends here, early, as a bounded watch of "the next N events".
                    truncated = True
                    break
            if eof["eof"]:
                _watch_event(bytes(buffer), events)
        except ApiException as exc:
            status = exc.status
            raise
        finally:
            if response is not None:
                _release(response, eof["eof"])
            _log_call("GET", path, query, None, status, started)
        return {"events": events[:max_events], "truncated": truncated or len(events) > max_events, "timeout_seconds": timeout_seconds}

    def _create_sync(self, kind, namespace, body, dry_run, subresource, name, field_manager) -> dict:
        path = kind.path(namespace, name, subresource) if subresource else kind.path(namespace)
        return self._request("POST", path, self._write_query(dry_run, field_manager), body)

    def _update_sync(self, kind, name, namespace, body, dry_run, subresource, field_manager) -> dict:
        return self._request("PUT", kind.path(namespace, name, subresource), self._write_query(dry_run, field_manager), body)

    def _patch_sync(self, kind, name, namespace, body, content_type, dry_run, subresource, field_manager=None, force=None) -> dict:
        query = self._write_query(dry_run, field_manager, force if content_type == PATCH_APPLY else None)
        return self._request("PATCH", kind.path(namespace, name, subresource), query, body, content_type)

    def _delete_sync(self, kind, name, namespace, dry_run, options) -> dict:
        return self._request("DELETE", kind.path(namespace, name), [], self._delete_body(dry_run, options))

    def _delete_collection_sync(self, kind, namespace, label_selector, field_selector, dry_run, options) -> dict:
        # The selectors are list options and travel in the query string (the API server reads them from there
        # whatever the body holds, as client-go sends them); the delete options, dryRun included, in the body.
        path = kind.path(namespace if kind.namespaced else None)
        return self._request("DELETE", path, self._selector_query(label_selector, field_selector), self._delete_body(dry_run, options))

    # Fixed paths only: neither takes a value that could become part of a request path.
    def _server_version_sync(self) -> dict:
        return self._request("GET", "/version")

    def _core_resources_sync(self) -> list[str]:
        """Resource names the API server serves under /api/v1, subresources included ("pods/resize")."""
        return [r.get("name") for r in self._request("GET", "/api/v1").get("resources") or [] if r.get("name")]

    def _api_resources_sync(self) -> list[dict]:
        """Everything the API server serves, as `discovery.py` records it. Aggregated discovery is two requests;
        a server without it is walked group by group, and a group that does not answer (an aggregated API whose
        backend is down) is left out instead of failing the rest."""
        try:
            docs = [self._request("GET", root, accept=_AGGREGATED_ACCEPT) for root in ("/api", "/apis")]
        except ApiException as exc:
            if exc.status != 406:
                raise
            docs = [{}, {}]
        if all(doc.get("kind") == "APIGroupDiscoveryList" for doc in docs):
            return [r for doc in docs for r in discovery.parse_aggregated(doc)]
        resources = []
        core = self._request("GET", "/api")
        for version in core.get("versions") or []:
            resources += discovery.parse_legacy("", version, True, self._request("GET", f"/api/{catalog.segment(version, 'API version')}"))
        for group in self._request("GET", "/apis").get("groups") or []:
            preferred = (group.get("preferredVersion") or {}).get("version")
            versions = [v.get("version") for v in group.get("versions") or [] if v.get("version")]
            for version in sorted(versions, key=lambda v: v != preferred):
                try:
                    path = f"/apis/{catalog.segment(group.get('name'), 'API group')}/{catalog.segment(version, 'API version')}"
                    resources += discovery.parse_legacy(group["name"], version, version == preferred, self._request("GET", path))
                except (ApiException, ValueError):
                    continue
        return resources

    def _feature_gates_sync(self, node) -> dict:
        """The gates the API server (node None) or one node's kubelet (through the API server's node proxy) reports.
        Two fixed GET paths; the node name is validated as a path segment."""
        path = "/metrics" if node is None else f"/api/v1/nodes/{catalog.segment(node, 'node')}/proxy/metrics"
        timeout = _FEATURE_METRICS_TIMEOUT_SECONDS if node is None else _KUBELET_METRICS_TIMEOUT_SECONDS
        data, _ = self._send_capped("GET", path, accept="text/plain, */*", timeout=timeout, max_bytes=_MAX_METRICS_BYTES, seconds=timeout * 2)
        return parse_feature_metrics(data.decode("utf-8", errors="replace"))

    def _openapi_sync(self, group_version) -> dict:
        """The OpenAPI v3 document of one group version. The path is built here from a validated group version; only
        the document's content hash is taken from the index."""
        if not isinstance(group_version, str) or not _OPENAPI_GROUP_VERSION.fullmatch(group_version):
            raise ValueError(f"invalid group version {group_version!r} for an OpenAPI document")
        entry = ((self._request("GET", "/openapi/v3").get("paths") or {}).get(group_version)) or {}
        if not entry:
            raise ValueError(f"the API server publishes no OpenAPI document for {group_version}")
        found = _OPENAPI_HASH.search(str(entry.get("serverRelativeURL") or ""))
        text = self._send("GET", f"/openapi/v3/{group_version}", [("hash", found.group(1))] if found else None, timeout=_FEATURE_METRICS_TIMEOUT_SECONDS)
        return json.loads(text)

    def _log_sync(self, namespace, pod, container, previous, tail_lines, max_bytes, since_seconds, timestamps=False, head_lines=None) -> LogText:
        """The log as it is read, its newest `max_bytes` kept, or its first `head_lines` lines. The kubelet's own
        `limitBytes` is not used: it keeps the oldest part, and can end in the middle of a line."""
        path = f"/api/v1/namespaces/{catalog.segment(namespace, 'namespace')}/pods/{catalog.segment(pod)}/log"
        query = [("container", container)] if container else []
        if tail_lines is not None:
            query.append(("tailLines", int(tail_lines)))
        if previous:
            query.append(("previous", "true"))
        if since_seconds:
            query.append(("sinceSeconds", int(since_seconds)))
        if timestamps:
            query.append(("timestamps", "true"))
        started, status = time.monotonic(), None
        deadline = started + _BODY_SECONDS
        try:
            response = self._open("GET", path, query, None, None, "text/plain, */*", None)
            status = response.status
            if not 200 <= status <= 299:
                data, _ = _read_body(response, _MAX_ERROR_BYTES, deadline)
                raise ApiException.from_response(http_resp=response, body=data.decode("utf-8", errors="replace"), data=None)
            data, cut = _read_first_lines(response, head_lines, max_bytes, deadline) if head_lines else _read_newest(response, max_bytes, deadline)
        except ApiException as exc:
            status = exc.status
            raise
        finally:
            _log_call("GET", path, query, None, status, started)
        text = LogText(data.decode("utf-8", errors="replace"))
        text.cut = cut
        return text

    def _websocket(self, path: str, query: list) -> websocket.WebSocket:
        """A websocket to a pod's exec, attach or portforward subresource, open. One attempt: a redirect is not followed,
        and each step of connecting waits at most `_TIMEOUT_SECONDS`. A handshake the server answered in any other way is
        an `ApiException` with that HTTP status (nothing ran), one it did not answer any other error."""
        config = self._api.configuration
        _, url, headers, _, _ = self._api.param_serialize(method="GET", resource_path=path, query_params=query, header_params={}, auth_settings=["BearerToken"])
        url = ws_client.get_websocket_url(url)
        options = {"header": [f"sec-websocket-protocol: {ws_client.V5_CHANNEL_PROTOCOL},{ws_client.V4_CHANNEL_PROTOCOL}"],
                   "timeout": _TIMEOUT_SECONDS, "redirect_limit": 0}
        options["header"] += [f"{key}: {value}" for key, value in headers.items() if key.lower() == "authorization"]
        if config.proxy or config.proxy_headers:
            options = ws_client.websocket_proxycare(options, config, url, headers)
        sock = websocket.WebSocket(sslopt=_websocket_tls(config), skip_utf8_validation=True)
        try:
            sock.connect(url, **options)
        except websocket.WebSocketBadStatusException as exc:
            body = exc.resp_body.decode("utf-8", errors="replace")[:_MAX_ERROR_BYTES] if exc.resp_body else None
            raise ApiException(status=exc.status_code, reason=exc.status_message or "", body=body) from None
        except websocket.WebSocketException:
            answered = getattr(sock.handshake_response, "status", None)
            if answered is None or not 300 <= answered <= 399:
                raise
            raise ApiException(status=answered, reason="the server answered with a redirect, which is not followed") from None
        return sock

    def _stream_sync(self, mode, namespace, pod, container, command, stdin, timeout_seconds, max_bytes) -> dict:
        path = f"/api/v1/namespaces/{catalog.segment(namespace, 'namespace')}/pods/{catalog.segment(pod)}/{mode}"
        query = [("stdin", "true" if stdin else "false"), ("stdout", "true"), ("stderr", "true"), ("tty", "false")]
        if container:
            query.append(("container", container))
        if mode == "exec":
            query += [("command", str(part)) for part in command]
        started = time.monotonic()
        sock = self._websocket(path, query)
        # Kept as bytes until the end: a character can be split between two frames.
        out = {_STDOUT: bytearray(), _STDERR: bytearray(), _STATUS: bytearray()}
        size, truncated, timed_out = 0, False, False
        exit_code, error = None, None
        deadline = time.monotonic() + timeout_seconds
        try:
            if stdin:
                _send_stdin(sock, stdin, timeout_seconds, end=mode == "exec")
            while not truncated:
                left = deadline - time.monotonic()
                if left <= 0:
                    # The status says the command has ended, whether or not the connection was closed after it.
                    timed_out = not out[_STATUS]
                    break
                frame = _next_frame(sock, left)
                if frame is None:
                    break
                channel, data = frame
                if channel == _STATUS:
                    out[_STATUS] += data[: _MAX_ERROR_BYTES - len(out[_STATUS])]
                elif channel in out:
                    room = max_bytes - size
                    out[channel] += data[:room]
                    size += len(data[:room])
                    truncated = len(data) > room
            exit_code, error = _stream_status(bytes(out[_STATUS]))
        finally:
            _hang_up(sock)
            # Never the command or the stdin itself: either can carry a credential (the approver saw both).
            logger.debug("kube_stream", mode=mode, namespace=namespace, pod=pod, container=container, stdin_bytes=len(stdin or ""),
                         exit_code=exit_code, timed_out=timed_out, truncated=truncated, ms=round((time.monotonic() - started) * 1000))
        whole = not (truncated or timed_out)
        return {"stdout": _decoded(out[_STDOUT], whole), "stderr": _decoded(out[_STDERR], whole), "exit_code": exit_code,
                "truncated": truncated, "timed_out": timed_out, **({"error": error} if error else {})}

    def _proxy_sync(self, kind, name, namespace, path, method, query, body, max_bytes, port, scheme) -> dict:
        if kind.group or kind.plural not in _PROXY_KINDS.values():
            raise ValueError(f"proxy is served for pods, services and nodes, not {kind.name}")
        method = str(method or "GET").upper()
        if method not in _PROXY_METHODS:
            raise ValueError(f"invalid proxy method {method!r}")
        target = ":".join(str(part) for part in (scheme, name, port) if part not in (None, ""))
        # Always with the "/" after "proxy": without it the API server answers a GET with a redirect to it.
        url = f"{kind.path(namespace, target)}/proxy/{sub_path(path)}"
        try:
            data, cut = self._send_capped(method, url, _query_pairs(query), body, _text_type(body) if isinstance(body, str) else None,
                                          accept="*/*", max_bytes=max_bytes, seconds=_BODY_SECONDS)
        except ApiException as exc:
            if not 300 <= (exc.status or 0) <= 399:
                raise
            # A redirect is the target's answer (a form that was accepted, a login page): shown, never followed.
            return {"body": exc.body or "", "truncated": False, "http_status": exc.status, "location": (exc.headers or {}).get("Location")}
        return {"body": data.decode("utf-8", errors="replace"), "truncated": cut}

    def _raw_get_sync(self, path, query, max_bytes):
        data, truncated = self._send_capped("GET", "/" + raw_path(path), _query_pairs(query), accept="application/json, */*", max_bytes=max_bytes, seconds=_BODY_SECONDS)
        text = data.decode("utf-8", errors="replace")
        if not truncated:
            try:
                return {"json": json.loads(text), "truncated": False}
            except ValueError:
                pass
        return {"text": text, "truncated": truncated}

    def _secret_value_sync(self, namespace, name, key) -> str:
        path = f"/api/v1/namespaces/{catalog.segment(namespace, 'namespace')}/secrets/{catalog.segment(name)}"
        data = self._request("GET", path).get("data") or {}
        if key not in data:
            raise KeyError(f"Secret {namespace}/{name} has no key {key!r}")
        try:
            return base64.b64decode(data[key]).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            raise ValueError(f"key {key!r} of Secret {namespace}/{name} is not UTF-8 text and cannot be referenced") from None

    def _namespace_secret_values_sync(self, namespace) -> list:
        """Values of the Secrets of a namespace that a command would plausibly print (no Helm release archives,
        nothing long), a bounded number of pages. Best effort: whatever fails, what was gathered is kept."""
        return self._namespace_secrets_sync(namespace)[0]

    def _namespace_secrets_sync(self, namespace) -> tuple:
        """`(values, complete)`: `_namespace_secret_values_sync`'s values, and whether every Secret of the namespace
        was read (no page failed, none was left unread)."""
        values: list[str] = []
        token = None
        path = f"/api/v1/namespaces/{catalog.segment(namespace, 'namespace')}/secrets"
        for _ in range(_NAMESPACE_SECRET_PAGES):
            query = [("limit", MAX_NAMESPACE_SECRETS), ("fieldSelector", "type!=helm.sh/release.v1")]
            if token:
                query.append(("continue", token))
            try:
                page = self._scrub_read(path, query)
            except Exception:  # noqa: BLE001 — a timeout or a 403 here must not cost what is already known
                return values, False
            for item in page.get("items") or []:
                values += namespace_secret_texts(item)
            token = (page.get("metadata") or {}).get("continue")
            if not token:
                return values, True
        return values, False

    def _scrub_read(self, path, query=None) -> dict:
        """A read for a scrub list, asked once more after a passing failure: without it the text is withheld."""
        try:
            return self._request("GET", path, query)
        except (ApiException, urllib3.exceptions.HTTPError, OSError) as exc:
            if isinstance(exc, ApiException) and exc.status not in (429, 500, 502, 503, 504):
                raise
            return self._request("GET", path, query)

    def _pod_secret_values_sync(self, namespace, pod, namespace_secrets=None, spec=None, secrets=None) -> tuple:
        secrets = {} if secrets is None else secrets
        ns = catalog.segment(namespace, "namespace")
        values: list[str] = []
        complete = True
        try:
            if not isinstance(spec, dict):
                spec = self._scrub_read(f"/api/v1/namespaces/{ns}/pods/{catalog.segment(pod)}").get("spec") or {}
        except Exception as exc:  # noqa: BLE001 — each stage on its own: a transport error is not an ApiException
            # No such pod: nothing will run in it, but what it wrote while it lived (an event's message) is still
            # read, and it could hold any Secret of its namespace. Anything else: what it references is not known.
            spec, complete = {}, api_status(exc) == 404
        refs = pod_secret_refs(spec)
        complete = complete and len(refs) <= MAX_POD_SECRETS
        for name, keys in list(refs.items())[:MAX_POD_SECRETS]:
            if (ns, name) not in secrets:
                try:
                    secrets[(ns, name)] = self._scrub_read(f"/api/v1/namespaces/{ns}/secrets/{catalog.segment(name)}").get("data") or {}
                except Exception as exc:  # noqa: BLE001
                    # A Secret that does not exist is not in the pod either (an optional reference); one that could
                    # not be read is in the pod and cannot be scrubbed.
                    if api_status(exc) != 404:
                        complete = False
                        continue
                    secrets[(ns, name)] = {}
            values += secret_texts(secrets[(ns, name)], keys)
        referenced = list(dict.fromkeys(values))
        # And the other Secrets of the pod's namespace: what runs in a pod can also print a Secret it fetched
        # itself, and a pod only ever sees Secrets of its own namespace this way. The text could hold any of them, so
        # every one must be in the list, which is capped.
        others, all_read = namespace_secrets if namespace_secrets is not None else self._namespace_secrets_sync(namespace)
        merged = list(dict.fromkeys(referenced + list(others)))
        return merged[:MAX_SCRUBBED_VALUES], complete and all_read and len(merged) <= MAX_SCRUBBED_VALUES

    # ------------------------------------------------------------ raw verbs (catalog kinds, reduced by the caller)

    async def get(self, kind, name: str, namespace: str | None = None) -> dict:
        return await asyncio.to_thread(self._get_sync, _raw_kind(kind), name, namespace)

    async def list(self, kind, namespace=None, label_selector=None, field_selector=None, max_items=5000) -> Listing:
        return await asyncio.to_thread(self._list_sync, _raw_kind(kind), namespace, label_selector, field_selector, max_items)

    async def list_page(self, kind, namespace=None, label_selector=None, token: str | None = None, field_selector=None) -> tuple:
        """`(items, token of the next page or None)`: one page of a list, for a caller that reduces each page before
        it reads the next, so that a long list is never held whole."""
        return await asyncio.to_thread(self._list_page_sync, _raw_kind(kind), namespace, label_selector, token, field_selector)

    async def list_page_clean(self, kind, namespace=None, label_selector=None, token: str | None = None, field_selector=None) -> tuple:
        """`list_page` of any kind, sanitized."""
        k = _kind(kind)

        def page() -> tuple:
            items, following = self._list_page_sync(k, namespace, label_selector, token, field_selector)
            return clean(k, items), following

        return await asyncio.to_thread(page)

    async def patch(self, kind, name: str, namespace: str | None, body: dict, content_type: str, dry_run: bool, subresource: str | None = None) -> dict:
        return await asyncio.to_thread(self._patch_sync, _raw_kind(kind), name, namespace, body, content_type, dry_run, subresource)

    async def delete(
        self, kind, name: str, namespace: str | None, dry_run: bool, grace_period_seconds: int | None = None, preconditions: dict | None = None
    ) -> dict:
        options = {"gracePeriodSeconds": grace_period_seconds, "preconditions": preconditions}
        return await asyncio.to_thread(self._delete_sync, _raw_kind(kind), name, namespace, dry_run, options)

    async def pod_log(self, namespace, pod, container=None, previous=True, tail_lines=None, max_bytes=MAX_READ_BYTES, since_seconds=None) -> str:
        return await asyncio.to_thread(self._log_sync, namespace, pod, container, previous, tail_lines, max_bytes, since_seconds)

    async def server_version(self) -> dict:
        return await asyncio.to_thread(self._server_version_sync)

    # The annotation is a string: inside this class `list` is the method above, so a bare `list[str]` fails
    # at import on Python 3.12, which evaluates annotations eagerly (the worker image's version).
    async def core_resources(self) -> "list[str]":
        return await asyncio.to_thread(self._core_resources_sync)

    async def api_resources(self) -> "list[dict]":
        return await asyncio.to_thread(self._api_resources_sync)

    async def feature_gates(self, node: str | None = None) -> dict:
        """Feature gates (`{gate: {"enabled", "stage"}}`) the API server, or the kubelet of node `node`, reports about
        itself. Internal to feature detection: GET only, the metrics body is reduced to the gate list here, and nothing
        in it is returned to a model or stored."""
        return await asyncio.to_thread(self._feature_gates_sync, node)

    async def openapi_document(self, group_version: str) -> dict:
        """The OpenAPI v3 document of `group_version` (`api/v1`, `apis/apps/v1`). Internal to feature detection, which
        keeps only whether a field exists; the document is never returned to a model."""
        return await asyncio.to_thread(self._openapi_sync, group_version)

    # ------------------------------------------------------------ sanitized verbs (any kind)

    async def get_clean(self, kind, name: str, namespace: str | None = None, subresource: str | None = None, scrub: tuple = ()) -> dict:
        k = _kind(kind)
        raw = await asyncio.to_thread(self._get_sync, k, name, namespace, object_subresource(subresource))
        return clean(None if subresource else k, raw, scrub)

    async def list_clean(self, kind, namespace=None, label_selector=None, field_selector=None, max_items=500, scrub: tuple = (),
                         max_chars: int | None = None) -> Listing:
        """The matching objects, sanitized. With `max_chars`, each page is sanitized before the next is read, so that a
        long list is never held as it was sent, and the reading ends (`incomplete`) at that many JSON characters."""
        k = _kind(kind)
        if max_chars is not None:
            return await asyncio.to_thread(self._list_sync, k, namespace, label_selector, field_selector, max_items, max_chars=max_chars,
                                           reduce=lambda page: clean(k, page, scrub))
        return clean(k, await asyncio.to_thread(self._list_sync, k, namespace, label_selector, field_selector, max_items), scrub)

    async def list_metadata(self, kind, namespace=None, label_selector=None, field_selector=None, max_items=5000) -> Listing:
        """Every matching object as its identity only, `{"metadata": {name, namespace, uid, ...}}` (`identity_metadata`),
        read as a list of metadata (no spec, status or data is sent) of which only the identity is kept (no annotation,
        no label). For code that needs names, not content (resolving what a request names)."""
        k = _kind(kind)
        listed = await asyncio.to_thread(self._list_sync, k, namespace, label_selector, field_selector, max_items, _METADATA_LIST_ACCEPT)
        out = Listing({"metadata": identity_metadata(item)} for item in listed)
        out.incomplete, out.resource_version = listed.incomplete, listed.resource_version
        return out

    async def list_table(self, kind, namespace=None, label_selector=None, field_selector=None, max_items=5000, scrub: tuple = ()) -> dict:
        """A list of any kind as the API server prints it (`kubectl get`'s columns), sanitized:
        `{"columns": [{"name", "type", "priority"}], "rows": [{"name", "namespace", "created_at", "cells"}], "items": [], "incomplete"}`,
        or, when the server prints no Table, `columns` None and `items` the cleaned objects (`list_clean`'s answer)."""
        k = _kind(kind)
        raw = await asyncio.to_thread(self._list_table_sync, k, namespace, label_selector, field_selector, max_items)
        return clean_table(k, raw, scrub)

    async def count(self, kind, namespace=None, label_selector=None, field_selector=None, max_items=5000) -> tuple:
        """`(count, exact)`: how many objects of a kind match, from the API server's own count of a one-item list of
        metadata (`remainingItemCount`), or, where it gives none (a selector), by paging through metadata only up to
        `max_items` (`exact` False when more match). No object's content is read."""
        k = _kind(kind)
        return await asyncio.to_thread(self._count_sync, k, namespace, label_selector, field_selector, max_items)

    async def watch(self, kind, namespace=None, name=None, label_selector=None, field_selector=None, resource_version=None,
                    timeout_seconds=10, max_events=None) -> dict:
        k = _kind(kind)
        seconds, events = _cap(timeout_seconds, MAX_WATCH_SECONDS, 10), _cap(max_events, MAX_WATCH_EVENTS, MAX_WATCH_EVENTS)
        raw = await asyncio.to_thread(self._watch_sync, k, namespace, name, label_selector, field_selector, resource_version, seconds, events)
        return {**raw, "events": [{"type": e["type"], "object": clean(None if e["type"] == "ERROR" else k, e["object"])} for e in raw["events"]]}

    async def create(self, kind, namespace: str | None, body: dict, dry_run: bool, subresource: str | None = None,
                     name: str | None = None, field_manager: str | None = None, scrub: tuple = ()) -> dict:
        k = _kind(kind)
        raw = await asyncio.to_thread(self._create_sync, k, namespace, body, dry_run, object_subresource(subresource), name, field_manager)
        return clean(_answer_kind(k, subresource), raw, scrub)

    async def update(self, kind, name: str, namespace: str | None, body: dict, dry_run: bool, subresource: str | None = None,
                     field_manager: str | None = None, scrub: tuple = ()) -> dict:
        k = _kind(kind)
        raw = await asyncio.to_thread(self._update_sync, k, name, namespace, body, dry_run, object_subresource(subresource), field_manager)
        return clean(_answer_kind(k, subresource), raw, scrub)

    async def patch_clean(self, kind, name: str, namespace: str | None, body, content_type: str, dry_run: bool,
                          subresource: str | None = None, field_manager: str | None = None, force: bool | None = None, scrub: tuple = ()) -> dict:
        k = _kind(kind)
        raw = await asyncio.to_thread(self._patch_sync, k, name, namespace, body, content_type, dry_run, object_subresource(subresource), field_manager, force)
        return clean(_answer_kind(k, subresource), raw, scrub)

    async def delete_clean(self, kind, name: str, namespace: str | None, dry_run: bool, options: dict | None = None, scrub: tuple = ()) -> dict:
        k = _kind(kind)
        return clean(k, await asyncio.to_thread(self._delete_sync, k, name, namespace, dry_run, options), scrub)

    async def delete_collection(self, kind, namespace: str | None, dry_run: bool, label_selector=None, field_selector=None,
                                options: dict | None = None, scrub: tuple = ()) -> dict:
        k = _kind(kind)
        raw = await asyncio.to_thread(self._delete_collection_sync, k, namespace, label_selector, field_selector, dry_run, options)
        return clean(k, raw, scrub)

    async def pod_logs(self, namespace, pod, container=None, previous=False, tail_lines=None, max_bytes=MAX_READ_BYTES,
                   since_seconds=None, timestamps=False, scrub: tuple = (), head_lines=None) -> LogText:
        """A container's whole log, or its last `tail_lines` lines, scrubbed; of one larger than `max_bytes`, the newest
        part (`LogText.cut`). With `head_lines`, its first lines, read from its start. `scrub` are the pod's Secret values (`scrub_literals` of
        `pod_secret_values`): a container can print what it mounts, and no pattern recognises an arbitrary value.
        The caller reads them first and does not ask for the log when they cannot all be read."""
        lines = _cap(tail_lines, 10**9, 10**9) if tail_lines is not None else None
        size = _cap(max_bytes, MAX_READ_BYTES, MAX_READ_BYTES)
        text = await asyncio.to_thread(self._log_sync, namespace, pod, container, bool(previous), lines, size, since_seconds, bool(timestamps),
                                       _cap(head_lines, 10**9, 10**9) if head_lines is not None else None)
        # In a thread: scrubbing a long log takes seconds, and the worker's heartbeats run on this event loop.
        out = LogText(await asyncio.to_thread(clean_text, text, scrub, None))
        out.cut = getattr(text, "cut", False)
        return out

    async def _streamed(self, mode, namespace, pod, container, command, stdin, timeout_seconds, max_output_bytes, scrub) -> dict:
        seconds, size = _cap(timeout_seconds, MAX_STREAM_SECONDS, 30), _cap(max_output_bytes, MAX_OUTPUT_BYTES, MAX_OUTPUT_BYTES)
        raw = await asyncio.to_thread(self._stream_sync, mode, namespace, pod, container, command, stdin, seconds, size)
        stdout, stderr = [await asyncio.to_thread(clean_text, raw[channel], scrub, size) for channel in ("stdout", "stderr")]
        if raw.get("error"):
            raw["error"] = forward_error(raw["error"], scrub)
        return {**raw, "stdout": stdout, "stderr": stderr, "timeout_seconds": seconds}

    async def exec(self, namespace, pod, command, container=None, stdin=None, timeout_seconds=30, max_output_bytes=MAX_OUTPUT_BYTES, scrub: tuple = ()) -> dict:
        """Run `command` (an argv list, no shell) in a container: at most `timeout_seconds` and
        `max_output_bytes` of output, then the stream is closed whether or not the command has ended."""
        if not isinstance(command, (list, tuple)) or not command:
            raise ValueError("exec needs a command as a non-empty list of arguments")
        return await self._streamed("exec", namespace, pod, container, command, stdin, timeout_seconds, max_output_bytes, scrub)

    async def attach(self, namespace, pod, container=None, stdin=None, timeout_seconds=30, max_output_bytes=MAX_OUTPUT_BYTES, scrub: tuple = ()) -> dict:
        return await self._streamed("attach", namespace, pod, container, None, stdin, timeout_seconds, max_output_bytes, scrub)

    async def proxy(self, kind, name: str, namespace: str | None = None, path: str | None = None, method: str = "GET", query=None,
                    body=None, port=None, scheme: str | None = None, max_bytes=MAX_OUTPUT_BYTES, scrub: tuple = ()) -> dict:
        """One request through the API server's proxy to a pod, a service or a node (what a port-forward is used
        for): one bounded answer, no connection kept open."""
        k, size = _kind(kind), _cap(max_bytes, MAX_OUTPUT_BYTES, MAX_OUTPUT_BYTES)
        if k.plural == "nodes" and not k.group and kubelet_lists_pods(path):
            # The kubelet's pods are API objects: read whole (up to MAX_KUBELET_PODS_BYTES), cleaned as a list of them (env
            # name/value pairs, managedFields, last-applied), then scrubbed and bounded as text. What cannot be read whole
            # and parsed is withheld, never shown cleaned as text only.
            raw = await asyncio.to_thread(self._proxy_sync, k, name, namespace, path, method, query, body, MAX_KUBELET_PODS_BYTES, port, scheme)
            try:
                if raw["truncated"]:
                    raise ValueError("cut")
                text = json.dumps(clean(None, json.loads(raw["body"])))
            except ValueError:
                return {"body": KUBELET_PODS_WITHHELD, "truncated": bool(raw["truncated"])}
            return {"body": await asyncio.to_thread(clean_text, text, scrub, size, False), "truncated": len(text.encode("utf-8")) > size}
        raw = await asyncio.to_thread(self._proxy_sync, k, name, namespace, path, method, query, body, size, port, scheme)
        out = {"body": await asyncio.to_thread(clean_text, raw["body"], scrub, size, False), "truncated": raw["truncated"]}
        if raw.get("http_status"):
            out.update(http_status=raw["http_status"], location=_shown_location(raw["location"], scrub) if raw.get("location") else None)
        return out

    async def raw_get(self, path: str, query=None, max_bytes=MAX_READ_BYTES) -> dict:
        """A non-resource GET (/version, /healthz, /metrics, /openapi/v3, discovery documents)."""
        size = _cap(max_bytes, MAX_READ_BYTES, MAX_READ_BYTES)
        raw = await asyncio.to_thread(self._raw_get_sync, path, query, size)
        if "json" in raw:
            return {"json": clean(None, raw["json"]), "truncated": False}
        return {"text": await asyncio.to_thread(clean_text, raw["text"], (), size, False), "truncated": raw["truncated"]}

    async def pod_secret_values(self, namespace: str, pod: str, namespace_secrets: tuple | None = None, spec: dict | None = None,
                                secrets: dict | None = None) -> "tuple[list[str], bool]":
        """`(values, complete)`: the values of every Secret a pod references (env, envFrom, secret and projected
        volumes) and of the other Secrets of its namespace (short values), as text; `complete` is False when the pod or
        one of those Secrets could not be read, or they are more than one scrub list holds, so that its output could
        show a value nothing here can scrub. Only for the scrub list of an approved exec, attach or proxy into
        that pod: what runs there can print a mounted Secret, and no pattern recognises an arbitrary value.
        Never returned or logged by the caller. `namespace_secrets`: the namespace's `(values, all_read)` when the
        caller has read them already (`namespace_secrets`), so they are not read again for every pod; `spec`: the pod's
        spec when the caller holds it from the same read, so the pod is not read again."""
        return await asyncio.to_thread(self._pod_secret_values_sync, namespace, pod, namespace_secrets, spec, secrets)

    async def node_pod_secret_values(self, node: str) -> "tuple[list[str], bool]":
        """`(values, complete)` for every pod on `node` (`pod_secret_values` of each, a namespace's Secrets read once): the
        scrub list of an approved request to the kubelet's `pods`. `complete` is False when the pods could not be
        listed, the node runs more than `MAX_SCRUBBED_PODS`, or one pod's are not complete."""
        return await asyncio.to_thread(self._node_pod_secret_values_sync, node)

    def _node_pod_secret_values_sync(self, node) -> tuple:
        try:
            pods = self._list_sync(catalog.get("Pod"), None, None, f"spec.nodeName={catalog.segment(node, 'node')}", MAX_SCRUBBED_PODS)
        except Exception:  # noqa: BLE001 — pods not known, Secrets not known
            return [], False
        if pods.incomplete:
            return [], False
        namespaces: dict = {}
        secrets: dict = {}
        values: list = []
        for pod in pods:
            meta = pod.get("metadata") or {}
            namespace, name = meta.get("namespace"), meta.get("name")
            if namespace not in namespaces:
                namespaces[namespace] = self._namespace_secrets_sync(namespace)
            found, complete = self._pod_secret_values_sync(namespace, name, namespaces[namespace], pod.get("spec"), secrets)
            if not complete:
                return [], False
            values += found
        merged = list(dict.fromkeys(values))
        return merged[:MAX_SCRUBBED_VALUES], len(merged) <= MAX_SCRUBBED_VALUES

    async def namespace_secrets(self, namespace: str) -> "tuple[list[str], bool]":
        """`(values, all_read)`: the namespace part of `pod_secret_values`, and whether every Secret of the namespace
        was read."""
        return await asyncio.to_thread(self._namespace_secrets_sync, namespace)

    async def namespace_secret_values(self, namespace: str) -> "list[str]":
        """The namespace part of `pod_secret_values` alone, for a proxied request to a Service: which pods answer
        it is not known, but they are in this namespace. Best effort."""
        return list(dict.fromkeys(await asyncio.to_thread(self._namespace_secret_values_sync, namespace)))[:MAX_SCRUBBED_VALUES]

    async def secret_value(self, namespace: str, name: str, key: str) -> str:
        """One key of a Secret, as text. Only for resolving a `$secretRef` while an approved operation executes;
        the caller passes the value to that operation's `scrub` and never returns or logs it."""
        return await asyncio.to_thread(self._secret_value_sync, namespace, name, key)

    async def csr_request(self, name: str) -> str:
        """The PEM request of a CertificateSigningRequest, which `get_clean` masks as a blob when it is long (an RSA
        key's). It is not secret (a public key and the subject asked for); the caller parses the subject from it and
        returns nothing else of it."""
        kind = catalog.custom("certificates.k8s.io", "v1", "certificatesigningrequests", "CertificateSigningRequest", False)
        raw = await asyncio.to_thread(self._get_sync, kind, name, None)
        return base64.b64decode(((raw.get("spec") or {}).get("request")) or "").decode("utf-8")

    # ------------------------------------------------------------ reads that are POSTs, any non-resource GET, port-forward

    async def self_review(self, review: str, spec: dict | None = None) -> dict:
        """One of the reviews the API server answers about the caller itself: `access` (SelfSubjectAccessReview,
        "can I"), `rules` (SelfSubjectRulesReview, "what can I do here"), `whoami` (SelfSubjectReview). A POST on
        the wire that stores nothing and changes nothing, so it is a read. The path is fixed here and the body is
        built here around `spec`; nothing in it can name another user (no Impersonate headers, no user or groups
        field: those belong to a SubjectAccessReview, which is a proposed operation). Sanitized like every answer,
        and a SelfSubjectReview's credential id (a token's JTI, a certificate's fingerprint) is masked."""
        if review not in SELF_REVIEWS:
            raise ValueError(f"unknown self review {review!r} (one of {', '.join(SELF_REVIEWS)})")
        api_version, kind, path = SELF_REVIEWS[review]
        body = {"apiVersion": api_version, "kind": kind, "spec": dict(spec or {})}
        raw = await asyncio.to_thread(self._request, "POST", path, [], body)
        return clean(kind, mask_credential_ids(raw))

    async def raw_get_any(self, path: str, query=None, max_bytes=MAX_OUTPUT_BYTES, scrub: tuple = ()) -> dict:
        """A GET of any non-resource path the API server serves (`nonresource_path`): /logs/..., /debug/..., /flagz.
        Only an approved get operation calls this: such answers are not objects and can hold anything, so no read
        fetches them unapproved. Resource paths stay refused, so every object still comes through get and list, where a
        Secret's values are masked. JSON is cleaned like any answer, text is scrubbed (and of `scrub`), bounded and
        fenced; a binary answer (a heap profile, a gzip) is not returned at all, only its size: nothing in it could be
        scrubbed reliably."""
        size = _cap(max_bytes, MAX_OUTPUT_BYTES, MAX_OUTPUT_BYTES)
        data, cut = await asyncio.to_thread(self._send_capped, "GET", "/" + nonresource_path(path), _query_pairs(query), None, None, "application/json, text/plain, */*",
                                            None, size, _BODY_SECONDS)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            # A multi-byte character cut by the size limit is still text; anything else is not.
            text = data[: exc.start].decode("utf-8") if cut and exc.start >= len(data) - 4 else None
        if text is None or "\x00" in text:
            return {"binary": True, "bytes": len(data), "truncated": cut}
        if not cut:
            try:
                return {"json": clean(None, json.loads(text), scrub), "truncated": False}
            except ValueError:
                pass
        return {"text": await asyncio.to_thread(clean_text, text, scrub, size, False), "truncated": cut}

    def _port_forward_sync(self, namespace, pod, port, payload, timeout_seconds, max_bytes) -> dict:
        path = f"/api/v1/namespaces/{catalog.segment(namespace, 'namespace')}/pods/{catalog.segment(pod)}/portforward"
        started = time.monotonic()
        sock = self._websocket(path, [("ports", str(port))])
        received, sent, ended, error = bytearray(), 0, "time", bytearray()
        opened: set = set()
        deadline = time.monotonic() + timeout_seconds
        quiet_since = None
        try:
            if payload:
                data = payload.encode("utf-8")
                sock.settimeout(timeout_seconds)
                sock.send(bytes([_FORWARD_DATA]) + data, websocket.ABNF.OPCODE_BINARY)
                sent = len(data)
            while (left := deadline - time.monotonic()) > 0:
                frame = _next_frame(sock, min(left, _PORTFORWARD_POLL_SECONDS))
                if frame is None:
                    ended = "closed"
                    break
                channel, data = frame
                if channel is not None and channel not in opened:
                    opened.add(channel)  # the first frame of each channel holds the port, not data
                elif channel == _FORWARD_ERROR and data:
                    error += data[:_MAX_ERROR_BYTES]
                    ended = "closed"
                    break
                elif channel == _FORWARD_DATA and data:
                    received += data
                    quiet_since = time.monotonic()
                    if len(received) > max_bytes:
                        ended = "limit"
                        break
                elif received and time.monotonic() - quiet_since >= _PORTFORWARD_IDLE_SECONDS:
                    # A server that keeps the connection open (HTTP keep-alive) has answered once it goes quiet.
                    ended = "idle"
                    break
        finally:
            _hang_up(sock)
            logger.debug("kube_portforward", namespace=namespace, pod=pod, port=port, bytes_sent=sent, bytes_received=len(received),
                         ended=ended, ms=round((time.monotonic() - started) * 1000))
        return {"data": bytes(received), "bytes_sent": sent, "ended": ended, "error": error.decode("utf-8", errors="replace") or None}

    async def port_forward(self, namespace: str, pod: str, port: int, payload: str | None = None, timeout_seconds=10,
                           max_bytes=MAX_OUTPUT_BYTES, scrub: tuple = ()) -> dict:
        """A raw TCP exchange with one port of a pod through the API server (`kubectl port-forward`, for one
        exchange): connect, send `payload` (text, optional), read what comes back until the pod closes the
        connection, `max_bytes` arrive, it stays quiet for a moment after answering, or `timeout_seconds` pass;
        then close. What comes back is the pod's own output: scrubbed (with `scrub`, the pod's Secret values),
        bounded and fenced as untrusted like exec output. A binary answer is not returned at all: nothing in it
        could be scrubbed reliably. Only an approved operation calls this."""
        if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
            raise ValueError("a port-forward needs a port between 1 and 65535")
        if payload is not None and (not isinstance(payload, str) or len(payload) > MAX_TEXT_BYTES):
            raise ValueError(f"a port-forward payload is text of at most {MAX_TEXT_BYTES} characters")
        seconds, size = _cap(timeout_seconds, MAX_STREAM_SECONDS, 10), _cap(max_bytes, MAX_OUTPUT_BYTES, MAX_OUTPUT_BYTES)
        raw = await asyncio.to_thread(self._port_forward_sync, namespace, pod, port, payload, seconds, size)
        data = raw["data"]
        out = {"bytes_sent": raw["bytes_sent"], "bytes_received": len(data), "truncated": len(data) > size, "ended": raw["ended"], "timeout_seconds": seconds}
        text = None
        if b"\x00" not in data[:size]:
            try:
                text = data[:size].decode("utf-8")
            except UnicodeDecodeError as exc:
                # A multi-byte character cut by the size limit is still text.
                text = data[: exc.start].decode("utf-8") if exc.start >= size - 4 else None
        out["binary"] = text is None
        out["output"] = await asyncio.to_thread(clean_text, text, scrub, size) if text is not None else None
        if raw.get("error"):
            # The kubelet's words about the forward (nothing listening on the port), not the pod's.
            out["error"] = forward_error(raw["error"], scrub)
        return out


_URL_TEXT = re.compile(r"[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+")


def _shown_location(location: str, scrub: tuple = ()) -> str:
    """Where a redirect points, scrubbed. The backend writes it, so it is shown only when it is written as a URL, which has no
    spaces or line breaks: anything else could be text meant for the model that reads the result."""
    return forward_error(location, scrub) if _URL_TEXT.fullmatch(location) else "(not shown: not a valid URL)"


def forward_error(error, scrub: tuple = ()) -> str:
    """The kubelet's error about a port-forward (nothing listening on the port), an exec or an attach, scrubbed of `scrub` (the pod's Secret
    values) and of anything shaped like a credential, and bounded."""
    return bounded(redact_text(_replace_literals(str(error), scrub) if scrub else str(error)), 800)


# The reviews `Kube.self_review` sends: about the caller only, never stored. review -> (apiVersion, kind, path).
SELF_REVIEWS = {
    "access": ("authorization.k8s.io/v1", "SelfSubjectAccessReview", "/apis/authorization.k8s.io/v1/selfsubjectaccessreviews"),
    "rules": ("authorization.k8s.io/v1", "SelfSubjectRulesReview", "/apis/authorization.k8s.io/v1/selfsubjectrulesreviews"),
    "whoami": ("authentication.k8s.io/v1", "SelfSubjectReview", "/apis/authentication.k8s.io/v1/selfsubjectreviews"),
}
# How long a port-forward read waits at a time, and how long a connection that has answered may stay quiet.
_PORTFORWARD_POLL_SECONDS = 0.5
_PORTFORWARD_IDLE_SECONDS = 2.0


def mask_credential_ids(review: dict) -> dict:
    """A review whose user info's `extra` values under a key that names a credential (`authentication.kubernetes.io/
    credential-id`: a token's JTI, a client certificate's SHA-256) are masked. Not a secret by itself, but it ties
    an answer to one credential, and the patterns of `clean` do not recognise it."""
    out = json.loads(json.dumps(review)) if isinstance(review, dict) else review
    status = out.get("status") if isinstance(out, dict) else None
    for holder in ((status or {}).get("userInfo"), (status or {}).get("user")) if isinstance(status, dict) else ():
        extra = holder.get("extra") if isinstance(holder, dict) else None
        if isinstance(extra, dict):
            for key, values in extra.items():
                if "credential" in str(key).lower():
                    extra[key] = [mask(v) for v in values] if isinstance(values, list) else mask(values)
    return out


def nonresource_path(path: str | None) -> str:
    """`path` as a non-resource path `raw_get_any` may read, or ValueError. Any root the API server serves; below /api
    and /apis only the discovery documents (/api, /api/v1, /apis, /apis/<group>, /apis/<group>/<version>): one
    segment more is a resource (/api/v1/namespaces/shop/secrets), read by kind so that it is sanitized as one."""
    segments = _path_segments(path)
    if not segments:
        raise ValueError("a raw read needs a path (for example /version)")
    if (segments[0] == "api" and len(segments) > 2) or (segments[0] == "apis" and len(segments) > 3):
        raise ValueError(f"{path!r} is a resource path: read it by kind (get or list), not as a raw path")
    return sub_path(path)


# What one scrub list is gathered from, at most: the Secrets one pod references, the Secrets of its namespace (pages of
# MAX_NAMESPACE_SECRETS), and the values of all of them. Scrubbing takes about two milliseconds a value for 8 MB of text.
MAX_POD_SECRETS = 200
MAX_NAMESPACE_SECRETS = 200
_NAMESPACE_SECRET_PAGES = 25
MAX_SCRUBBED_VALUES = 10_000
# Of a Secret the pod does not reference, only values a command would plausibly print: not a Helm release
# archive, not a certificate bundle.
_MAX_UNREFERENCED_VALUE_CHARS = 4096


def namespace_secret_texts(secret: dict) -> list:
    if str(secret.get("type") or "").startswith("helm.sh/"):
        return []
    return [text for text in secret_texts(secret.get("data") or {}) if len(text) <= _MAX_UNREFERENCED_VALUE_CHARS]

# Shorter values are not scrubbed literally: "1", "on" or "db" would blank out half of any output.
_MIN_SCRUBBED_CHARS = 4


def pod_secret_refs(spec: dict) -> dict:
    """Secret name -> the keys a pod spec uses of it (None: all of them)."""
    refs: dict = {}

    def use(name, key=None):
        if not isinstance(name, str) or not name:
            return
        if key is None or refs.get(name, ...) is None:
            refs[name] = None
        else:
            refs.setdefault(name, set()).add(key)

    for group in ("containers", "initContainers", "ephemeralContainers"):
        for container in spec.get(group) or []:
            if not isinstance(container, dict):
                continue
            for env in container.get("env") or []:
                ref = ((env or {}).get("valueFrom") or {}).get("secretKeyRef") or {}
                use(ref.get("name"), ref.get("key"))
            for source in container.get("envFrom") or []:
                use(((source or {}).get("secretRef") or {}).get("name"))
    for volume in spec.get("volumes") or []:
        if not isinstance(volume, dict):
            continue
        use((volume.get("secret") or {}).get("secretName"))
        for source in (volume.get("projected") or {}).get("sources") or []:
            use(((source or {}).get("secret") or {}).get("name"))
    return refs


def secret_texts(data: dict, keys=None) -> list:
    """A Secret's `data` values as the text a process sees them as (whole, and stripped of surrounding
    whitespace); binary values and very short ones are left out."""
    out = []
    for key, value in (data or {}).items():
        if keys is not None and key not in keys:
            continue
        try:
            text = base64.b64decode(value).decode("utf-8")
        except (ValueError, UnicodeDecodeError, TypeError):
            continue
        for form in {text, text.strip()}:
            if len(form) >= _MIN_SCRUBBED_CHARS:
                out.append(form)
    return out


# What stands for text a pod produced when the Secrets it can read could not all be read, or hold more than one scrub list
# does: the text could hold one of their values, and nothing here could tell.
POD_TEXT_WITHHELD = (
    "[withheld: the Secrets this pod can read could not all be read, or hold more values than one answer is scrubbed of, "
    "so this text could not be scrubbed of their values]"
)
# For how many pods one answer reads Secrets (some requests per pod). Text of further pods is withheld, not shown unscrubbed.
MAX_SCRUBBED_PODS = 2_000
# How many objects of one answer are scrubbed at once: each pod costs a request or two.
_SCRUBBED_AT_ONCE = 10
# Components whose events about a pod are their own words (why it was not scheduled, that a node is being added),
# never text the pod produced.
_OWN_WORDS_SOURCES = frozenset({"default-scheduler", "cluster-autoscaler"})
_STATUS_GROUPS = ("initContainerStatuses", "containerStatuses", "ephemeralContainerStatuses")


_pod_text_scope: contextvars.ContextVar = contextvars.ContextVar("k8s_agent_pod_text_scope", default=None)


@contextlib.contextmanager
def pod_text_scope():
    """Inside this block (one capability step) every `PodText` shares the pods' and namespaces' Secrets it read."""
    token = _pod_text_scope.set({})
    try:
        yield
    finally:
        _pod_text_scope.reset(token)


class PodText:
    """Scrubs what a pod itself produced out of an unapproved read: a container's log, its termination and waiting
    messages (the termination log, or the end of its log), and the messages of events about it (a failed probe's
    output, a hook's). Each is cleared of the values of the Secrets the pod references and of its namespace's,
    literally, as an approved exec's output is (`Kube.pod_secret_values`); when those cannot all be read the text
    is withheld. One instance serves one answer: a pod's Secrets are read once, a namespace's once for all its pods,
    and for at most `MAX_SCRUBBED_PODS` pods. Inside `pod_text_scope` (one capability step) every instance shares
    what the others read, so the step's reads of the same pods do not read their Secrets again."""

    def __init__(self, kube):
        self._kube = kube
        scope = _pod_text_scope.get()
        shared = scope.setdefault(id(kube), {"known": {}, "namespaces": {}, "secrets": {}, "forms": {}}) if scope is not None else None
        self._known: dict = shared["known"] if shared else {}
        self._namespaces: dict = shared["namespaces"] if shared else {}
        # Each Secret is read once, however many pods mount it.
        self._secrets: dict = shared["secrets"] if shared else {}
        self._forms: dict = shared["forms"] if shared else {}
        # One reader per pod and per namespace, the others wait for what it finds.
        self._locks: dict = {}
        self._slots = asyncio.Semaphore(_SCRUBBED_AT_ONCE)
        # The pods this instance (one answer) asked about: at most MAX_SCRUBBED_PODS, whatever the others read.
        self._asked: set = set()

    async def _namespace(self, namespace) -> tuple:
        async with self._locks.setdefault(namespace, asyncio.Lock()):
            if namespace not in self._namespaces:
                try:
                    values, all_read = await self._kube.namespace_secrets(namespace)
                except Exception:  # noqa: BLE001 — unread is not all read
                    values, all_read = [], False
                self._namespaces[namespace] = (list(values), bool(all_read))
        return self._namespaces[namespace]

    def _literals(self, values) -> tuple:
        forms: set = set()
        for value in values:
            if value not in self._forms:
                self._forms[value] = scrub_forms(value)
            forms |= self._forms[value]
        return tuple(sorted(forms, key=len, reverse=True))

    async def values(self, namespace, pod, spec: dict | None = None) -> tuple:
        """`(literals, complete)` for one pod; `((), False)` when they could not be read or the answer already
        covers `MAX_SCRUBBED_PODS` pods. `spec`: the pod's spec as the same read returned it, so it is not read again."""
        key = (namespace, pod)
        if key not in self._asked:
            if len(self._asked) >= MAX_SCRUBBED_PODS:
                return (), False
            self._asked.add(key)
        async with self._locks.setdefault(key, asyncio.Lock()):
            if key not in self._known:
                try:
                    found, complete = await self._kube.pod_secret_values(
                        namespace, pod, namespace_secrets=await self._namespace(namespace), spec=spec, secrets=self._secrets)
                except Exception:  # noqa: BLE001 — unread is unscrubbed
                    found, complete = [], False
                self._known[key] = (self._literals(found), bool(complete))
        return self._known[key]

    async def each(self, scrub, items) -> list:
        """`scrub(item)` for every item, in their order, several at once."""
        async def one(item):
            async with self._slots:
                return await scrub(item)

        return list(await asyncio.gather(*(one(item) for item in items)))

    async def scrub(self, namespace, pod, text, spec: dict | None = None):
        if not isinstance(text, str) or not text.strip():
            return text
        if not namespace or not pod:
            return POD_TEXT_WITHHELD
        literals, complete = await self.values(namespace, pod, spec)
        return _replace_literals(text, literals) if complete else POD_TEXT_WITHHELD

    async def pod(self, obj):
        """A Pod (as the API writes it, raw or cleaned) with its containers' termination and waiting messages scrubbed."""
        status = obj.get("status") if isinstance(obj, dict) else None
        if not isinstance(status, dict):
            return obj
        meta = obj.get("metadata") or {}
        spec = obj.get("spec") if isinstance(obj.get("spec"), dict) else None
        changed = {}
        for group in _STATUS_GROUPS:
            if not isinstance(status.get(group), list):
                continue
            rows = []
            for row in status[group]:
                if isinstance(row, dict):
                    row = dict(row)
                    for key in ("state", "lastState"):
                        state = row.get(key)
                        if not isinstance(state, dict):
                            continue
                        state = dict(state)
                        for phase in ("terminated", "waiting"):
                            if isinstance(state.get(phase), dict) and state[phase].get("message"):
                                state[phase] = {**state[phase], "message": await self.scrub(meta.get("namespace"), meta.get("name"), state[phase]["message"], spec)}
                        row[key] = state
                rows.append(row)
            changed[group] = rows
        return {**obj, "status": {**status, **changed}} if changed else obj

    async def event(self, obj):
        """An Event (core or events.k8s.io) about a Pod with its message scrubbed."""
        if not isinstance(obj, dict):
            return obj
        about = obj.get("involvedObject") if isinstance(obj.get("involvedObject"), dict) else obj.get("regarding")
        if not isinstance(about, dict) or about.get("kind") != "Pod":
            return obj
        source = obj.get("source") if isinstance(obj.get("source"), dict) else {}
        if (source.get("component") or obj.get("reportingController") or obj.get("reportingComponent")) in _OWN_WORDS_SOURCES:
            return obj
        namespace = about.get("namespace") or (obj.get("metadata") or {}).get("namespace")
        out = dict(obj)
        for key in ("message", "note"):
            if out.get(key):
                out[key] = await self.scrub(namespace, about.get("name"), out[key])
        return out

    async def objects(self, kind, value):
        """`value` (an object, a list of them, or a watch's `{"events": [{"object"}]}`) of `kind`, scrubbed where the
        kind is a Pod or an Event; anything else is returned as it is."""
        name = kind.name if isinstance(kind, Kind) else kind
        group = kind.group if isinstance(kind, Kind) else ""
        one = self.pod if (name == "Pod" and not group) else (self.event if (name == "Event" and group in ("", "events.k8s.io")) else None)
        if one is None:
            return value
        if isinstance(value, Listing):
            out = Listing(await self.each(one, value))
            out.incomplete = value.incomplete
            return out
        if isinstance(value, list):
            return await self.each(one, value)
        if isinstance(value, dict) and isinstance(value.get("events"), list) and "kind" not in value:
            return {**value, "events": [{**e, "object": await one(e.get("object"))} if isinstance(e, dict) else e for e in value["events"]]}
        return await one(value)


def _answer_kind(kind: Kind, subresource: str | None):
    """What a write's answer is cleaned as: the kind itself, a TokenRequest for the `token` subresource, and for
    any other subresource whatever the answer says it is (a Scale, an Eviction's Status)."""
    if not subresource:
        return kind
    return "TokenRequest" if subresource == "token" else (kind if subresource in ("status", "resize", "finalize", "approval", "ephemeralcontainers") else None)


_lock = threading.Lock()
_kube: Kube | None = None


def get_client() -> Kube:
    global _kube
    with _lock:
        if _kube is None:
            try:
                k8s_config.load_incluster_config()
            except k8s_config.ConfigException:
                raise RuntimeError(
                    "No in-cluster ServiceAccount credentials found. This agent only runs inside the Kubernetes "
                    "cluster it manages, with automountServiceAccountToken enabled on its worker; there is no "
                    "kubeconfig fallback."
                ) from None
            _kube = Kube(k8s.ApiClient())
        return _kube


def api_status(exc: Exception) -> int | None:
    return exc.status if isinstance(exc, ApiException) else None


def safe_error(exc: Exception, scrub: tuple = ()) -> str:
    """An API/transport error as text that is safe to return: the server's
    message can echo object content, so it is scrubbed and bounded."""
    if isinstance(exc, ApiException):
        message = exc.reason or ""
        try:
            message = json.loads(exc.body or "{}").get("message") or message
        except (TypeError, ValueError, AttributeError):
            pass
        text = f"HTTP {exc.status} {exc.reason or ''}: {message}".strip()
    else:
        text = f"{type(exc).__name__}: {exc}"
    if scrub:
        text = _replace_literals(text, scrub)
    return bounded(redact_text(text), 800)
