"""One generic Kubernetes operation: checked, described, dry-run and executed.

A typed action (`k8s_agent/actions`) knows one kind of change and plans it in code. Everything else the
Kubernetes API can do goes through here as a plain operation the model wrote out:

    {"verb": "create" | "update" | "patch" | "delete" | "deletecollection" | "exec" | "attach" | "proxy" | "portforward",
     "apiVersion", "kind", "namespace", "name", "subresource",
     "body" (create, update, patch; a list for a JSON patch), "patch_type": "merge" | "strategic" | "json" | "apply",
     "options": {...}, "container", "command", "stdin" (exec, attach), "path", "method", "query", "port", "scheme" (proxy),
     "port", "payload" (portforward)}

and `cp`, written as `{"verb": "cp", "namespace", "name" (the pod), "container", "direction": "from" | "to", "path",
"content" (to)}`, which `normalize` turns into the exec it is (`cat -- <path>`, or `sh -c 'printf %s "$2" > "$1"' sh
<path> <content>`), so the approver sees and approves the command that runs.

The model only writes it. Code decides everything that follows:

- `normalize` checks it against API discovery (the resource exists, serves the verb, has the subresource), fills
  what the API would infer (apiVersion, kind, namespace, name in the body), refuses unknown options instead of
  dropping them, and refuses a body that holds a mask marker: "[MASKED ...]" or "[REDACTED]" stands for a
  value a sanitized read did not show, and writing it back would replace the real value with the marker.
- `risk` rates it from a table by verb and kind, and `touches_self` says whether it lands on the agent itself.
  Neither refuses anything: what is allowed is the caller's decision, and these are the facts it decides on.
- `display` is the operation as people may see it: what runs (a command, stdin, a proxied request, a pod
  template's command, args and env) exactly as it is, which `normalize` guarantees by refusing any of it that
  scrubbing would change; a Secret's values as `[SET len<16]`, without a fingerprint.
- `execute` sends it through the client's sanitized verbs, as a server-side dry run or for real. exec, attach,
  proxy and portforward cannot be dry-run; `not_dry_runnable` names the other operations whose dry run would act.

A value inside a body may be `{"$secretRef": {"namespace", "name", "key"}}` instead of a literal: it is replaced
by that Secret key's value (`"encoding": "base64"` for its base64 form, set here where the field fixes it) only by `resolve_refs`, in memory, when
the approved operation executes. The resolved value is never stored or shown, and is scrubbed literally from
every answer and error of that operation.
"""

import base64
import hashlib
import hmac
import json
import os
import re

from . import catalog, discovery, sealing
from .client import (
    CONNECT_SUBRESOURCES,
    MASK_PREFIX,
    PATCH_APPLY,
    PATCH_JSON,
    PATCH_MERGE,
    PATCH_STRATEGIC,
    SET_PREFIX,
    api_status,
    clean,
    clean_value,
    mask,
    mask_credential_ids,
    mask_values,
    nonresource_path,
    pod_secret_refs,
    safe_error,
    sub_path,
    without_fingerprints,
)
from .redact import REDACTED, bounded

VERBS = ("create", "update", "patch", "delete", "deletecollection", "exec", "attach", "proxy", "portforward", "get")
# The verbs that open a connection into a container or to a backend instead of reading or writing an object: no dry
# run, no mark left on the target, output that is the workload's own.
CONNECT_VERBS = ("exec", "attach", "proxy", "portforward")
# The verbs never sent as a dry run: the connect verbs, and a get of a non-resource path (it reads, so a dry run has
# nothing to check, and the read itself is what needs the approval).
NOT_DRY_RUN_VERBS = (*CONNECT_VERBS, "get")
# What a get operation's target is called: a path the API server serves outside any resource (/logs, /debug, /flagz).
NONRESOURCE_KIND = "NonResourceURL"
_ALIASES = {
    "replace": "update", "put": "update", "post": "create", "remove": "delete", "copy": "cp",
    "deletecollection": "deletecollection",
}
PATCH_TYPES = {"merge": PATCH_MERGE, "strategic": PATCH_STRATEGIC, "json": PATCH_JSON, "apply": PATCH_APPLY}
# Other names a model writes for them: kubectl's long names and the request content types.
_PATCH_TYPE_ALIASES = {
    "merge-patch": "merge", "application/merge-patch+json": "merge",
    "strategic-merge": "strategic", "strategic-merge-patch": "strategic", "application/strategic-merge-patch+json": "strategic",
    "json-patch": "json", "application/json-patch+json": "json",
    "apply-patch": "apply", "server-side-apply": "apply", "application/apply-patch+yaml": "apply",
}
MAX_OPERATIONS = 20
# How many objects a deletecollection's dry run names; past that the proposal says how many more there are.
MAX_MATCHED = 500
# How many objects one deletecollection may match. Every one of them is read (paginated) when it is proposed and
# again when it is approved, and the two sets must be the same; a selector that matches more is refused, because
# an approval of a set nobody could compare is an approval of whatever matches later.
MAX_COLLECTION = 5000
# exec/attach stdin is shown to the approver whole; more than this cannot be read by a person.
MAX_STDIN_CHARS = 16_000
SECRET_REF = "$secretRef"

_OPTIONS = {
    "create": ("fieldManager",),
    "update": ("fieldManager",),
    "patch": ("fieldManager", "force"),
    "delete": ("gracePeriodSeconds", "propagationPolicy", "preconditions"),
    "deletecollection": ("gracePeriodSeconds", "propagationPolicy", "labelSelector", "fieldSelector"),
    "exec": ("timeoutSeconds", "maxOutputBytes"),
    "attach": ("timeoutSeconds", "maxOutputBytes"),
    "proxy": ("maxBytes",),
    "portforward": ("timeoutSeconds", "maxBytes"),
    "get": ("maxBytes",),
}
# What an operation may carry beside its options. A field outside this list and the options is refused, never dropped: a
# selector written in the wrong place would otherwise widen a delete to everything of its kind.
_FIELDS = ("verb", "apiVersion", "kind", "namespace", "name", "subresource", "body", "patch", "patch_type", "patchType", "options", "container",
           "command", "stdin", "path", "method", "query", "port", "scheme", "payload")
_OPTION_NAMES = frozenset(name for names in _OPTIONS.values() for name in names)
_PROPAGATION = ("Foreground", "Background", "Orphan")
_PROXY_KINDS = ("Pod", "Service", "Node")
# What a subresource POST sends when the request gives no body.
_DEFAULT_BODIES = {
    "eviction": lambda ns, name: {"apiVersion": "policy/v1", "kind": "Eviction", "metadata": {"name": name, "namespace": ns}},
    "token": lambda ns, name: {"apiVersion": "authentication.k8s.io/v1", "kind": "TokenRequest", "spec": {}},
}


class OperationRejected(ValueError):
    """An operation that cannot be proposed as written; `index` is its position in the list (0-based)."""

    def __init__(self, index: int, message: str):
        super().__init__(f"operation {index + 1}: {message}")
        self.index = index


class DryRunRejected(ValueError):
    """The API server (its validation, RBAC or admission control) said no to an operation's dry run."""

    def __init__(self, index: int, what: str, status: int | None, answer: str):
        super().__init__(f"operation {index + 1} ({what}): {answer}")
        self.index, self.status, self.answer = index, status, answer


# Subresources whose create acts although it is sent as a dry run. A TokenRequest with dryRun=All answers with
# a token the API server accepts (seen on kind, confirmed with a TokenReview): asking for a proposal would mint
# a credential. A binding is not known to honour it and cannot be undone. Neither is sent before approval.
NOT_DRY_RUN_SUBRESOURCES = {
    "token": "a token request issues a working token even as a dry run",
    "binding": "a binding is not known to honour a dry run",
}


class NotDryRunnable(RuntimeError):
    """exec, attach, proxy and portforward run in a container or against a backend: the API server has no dry run
    for them."""


# Groups whose `...reviews` resources answer a question instead of storing an object. Their create with dryRun=All
# returns the real verdict (seen on kind 1.37: a TokenReview dry run authenticated a ServiceAccount token and named
# its user, a SubjectAccessReview dry run answered allowed/denied). A proposal's dry run of one would answer it
# before anyone approved it: a TokenReview would test a credential, a SubjectAccessReview would show what another
# user may do.
_REVIEW_GROUPS = ("authentication.k8s.io", "authorization.k8s.io")


def is_review(op: dict) -> bool:
    r = op.get("resource") or {}
    return r.get("group") in _REVIEW_GROUPS and str(r.get("plural") or "").endswith("reviews") and not op.get("subresource")


def not_dry_runnable(op: dict) -> str | None:
    """Why the operation must not be sent as a dry run although the API server accepts one (its dry run acts), or
    None. The connect verbs are not among these: they have no dry run at all (`NotDryRunnable`)."""
    if op.get("subresource") in NOT_DRY_RUN_SUBRESOURCES:
        return NOT_DRY_RUN_SUBRESOURCES[op["subresource"]]
    if is_review(op):
        return "a review's dry run returns its real answer, so it is only sent once approved"
    r = op.get("resource") or {}
    if not r.get("group") and r.get("plural") == "bindings":
        # The core Binding kind is pods/binding by another path (create-only, like the reviews: seen on kind 1.37).
        return NOT_DRY_RUN_SUBRESOURCES["binding"]
    if sets_hidden_values(op):
        return HIDDEN_VALUE_NOTE
    return None


# A write that sets a value reads never show. The API server's answer to its dry run depends on the value already
# there (an apply conflicts only when the values differ, an immutable object accepts only the value it holds, a
# dry run's generation moves only when something changed), so the answer would tell whether a guess is right
# before anyone approved anything. Such a write is checked by the API server only when it runs.
HIDDEN_VALUE_NOTE = (
    "it sets a value that reads do not show (a Secret's data, or a value that is masked or redacted), and a dry run's "
    "answer could be used to test a guess of the value there now; the API server checks it only when it runs"
)
# What a 409 or 422 to such a write is reported as, whatever the API server said: its message names the conflict or
# the field, which tells whether the value sent is the one already there.
HIDDEN_VALUE_REFUSED = (
    "the API server refused this write (a conflict or a validation error). Its answer is not shown: for a write that "
    "sets a value reads do not show, it can tell whether that value is the one already there. Nothing was changed"
)
_DATA_FIELDS = ("data", "stringData", "binaryData")


# What stands for a `$secretRef` in a dry run (`placeholder_refs`). It is the same text whatever the Secret holds, so under
# a name that reads mask it sets no hidden value.
_PLACEHOLDER = re.compile(r"<value of Secret [^\s<>]+ key [^\s<>]+>")


def _placeholder(value) -> bool:
    return isinstance(value, str) and _PLACEHOLDER.fullmatch(value) is not None


def _pointer_parts(step: dict) -> list[str]:
    return [p.replace("~1", "/").replace("~0", "~") for p in str(step.get("path") or "").split("/")[1:]]


def _is_core(op: dict, kind: str) -> bool:
    return op["kind"] == kind and not (op.get("resource") or {}).get("group") and not op.get("subresource")


def sets_hidden_values(op: dict) -> bool:
    """Whether a create, update or patch sets a value that a read of the object would mask or redact: a Secret's
    `data` or `stringData`, or anything the sanitizer changes (a ConfigMap key named like a secret, an annotation
    or an env literal that holds a credential, an encoded blob)."""
    if op["verb"] not in ("create", "update", "patch") or "body" not in op:
        return False
    body, secret = op["body"], _is_core(op, "Secret")
    if isinstance(body, list):  # a JSON patch
        for step in body:
            if not isinstance(step, dict) or "value" not in step:
                continue
            parts = _pointer_parts(step)
            if secret and (not parts or parts == [""] or parts[0] in ("data", "stringData")):
                return True
            value = step["value"]
            if _placeholder(value):
                continue
            named = next((p for p in reversed(parts) if not p.isdigit() and p != "-"), None)
            if clean_value(value) != value or (named and clean_value({named: value}) != {named: value}):
                return True
            # One element of an env entry, a command or args: what names it is its neighbour in the object, not in
            # the patch, so whether a read shows it cannot be told from here.
            if isinstance(value, str) and (("env" in parts and parts[-1] == "value") or any(p in ("command", "args") for p in parts)):
                return True
        return False
    if not isinstance(body, dict):
        return False
    if secret and any(key in body for key in ("data", "stringData")):
        return True
    raw, shown = {}, {}
    _leaves(body, "", raw)
    _leaves(clean(None if op.get("subresource") else op["kind"], body), "", shown)
    return any(path in raw and raw[path] != value and not _placeholder(raw[path]) for path, value in shown.items())


def immutable_refusal(op: dict, current: dict | None) -> str | None:
    """Why a write to the data of an immutable Secret or ConfigMap is not proposed, or None. The API server accepts
    such a write exactly when it changes nothing, so proposing one would test a guess of the data; it is refused
    whatever it would set."""
    if not (_is_core(op, "Secret") or _is_core(op, "ConfigMap")) or op["verb"] not in ("update", "patch"):
        return None
    if not isinstance(current, dict) or current.get("immutable") is not True:
        return None
    body = op.get("body")
    if isinstance(body, list):
        touched = any(not _pointer_parts(s) or _pointer_parts(s) == [""] or _pointer_parts(s)[0] in _DATA_FIELDS for s in body if isinstance(s, dict))
    else:
        touched = op["verb"] == "update" or (isinstance(body, dict) and any(key in body for key in _DATA_FIELDS))
    if not touched:
        return None
    return (
        f"{op['kind']} {op.get('name')} is immutable: its data cannot be changed, whatever the value. Delete it and "
        "create it again instead (a patch of its labels or annotations alone is still possible)"
    )


# ---------------------------------------------------------------- checks


def _has_marker(text: str) -> bool:
    return MASK_PREFIX in text or SET_PREFIX in text or REDACTED in text


def _marker_path(value, path: str = "") -> str | None:
    """Where `value` holds a mask marker, or None. Also when the marker is base64-encoded, as a value copied from
    a masked read into a Secret's `data`, a ConfigMap's `binaryData` or a JSON patch of one would be."""
    if isinstance(value, str):
        if _has_marker(value):
            return path or "the value"
        if len(value) >= 12 and len(value) % 4 == 0:
            try:
                decoded = base64.b64decode(value, validate=True).decode("utf-8")
            except (ValueError, UnicodeDecodeError):
                return None
            if _has_marker(decoded):
                return f"{path or 'the value'} (base64)"
        return None
    if isinstance(value, dict):
        for key, item in value.items():
            found = _marker_path(key, f"{path}.{key}" if path else str(key)) or _marker_path(item, f"{path}.{key}" if path else str(key))
            if found:
                return found
    if isinstance(value, (list, tuple)):
        for i, item in enumerate(value):
            found = _marker_path(item, f"{path}[{i}]")
            if found:
                return found
    return None


def _check_refs(value, namespace: str | None, where: str = "body"):
    """`value` with every `$secretRef` checked and completed (its namespace defaults to the operation's)."""
    if isinstance(value, dict):
        if SECRET_REF in value:
            ref = value[SECRET_REF]
            if len(value) != 1 or not isinstance(ref, dict):
                raise ValueError(f"{where}: a {SECRET_REF} stands alone, as {{\"{SECRET_REF}\": {{\"namespace\", \"name\", \"key\"}}}}")
            unknown = sorted(set(ref) - {"namespace", "name", "key", "encoding"})
            ns = ref.get("namespace") or namespace
            if unknown or not ns or not isinstance(ref.get("name"), str) or not isinstance(ref.get("key"), str) or not ref["key"]:
                raise ValueError(f"{where}: a {SECRET_REF} needs a namespace, a name and a key" + (f" (unknown fields: {', '.join(unknown)})" if unknown else ""))
            if ref.get("encoding") not in (None, "base64"):
                raise ValueError(f"{where}: {SECRET_REF} encoding is \"base64\" or left out")
            catalog.segment(ns, "namespace"), catalog.segment(ref["name"])
            out = {"namespace": ns, "name": ref["name"], "key": ref["key"]}
            if ref.get("encoding"):
                out["encoding"] = "base64"
            return {SECRET_REF: out}
        return {key: _check_refs(item, namespace, f"{where}.{key}") for key, item in value.items()}
    if isinstance(value, list):
        return [_check_refs(item, namespace, f"{where}[{i}]") for i, item in enumerate(value)]
    return value


def _set_encodings(body, kind: str, verb: str):
    """`body` with each `$secretRef`'s encoding set by the field it stands in, where Kubernetes fixes it: base64 in a
    Secret's `data` and a ConfigMap's `binaryData`, the value itself in their text fields and in a TokenReview's token
    (base64 text there makes a valid token look invalid). Elsewhere what was written stands."""
    encoded = {("Secret", "data"), ("ConfigMap", "binaryData")}
    plain = {("Secret", "stringData"), ("ConfigMap", "data"), ("TokenReview", "spec")}

    def walk(value, field):
        if isinstance(value, dict):
            if SECRET_REF in value:
                ref = {k: v for k, v in value[SECRET_REF].items() if k != "encoding" or (kind, field) not in plain}
                return {SECRET_REF: {**ref, "encoding": "base64"} if (kind, field) in encoded else ref}
            return {key: walk(item, field) for key, item in value.items()}
        return [walk(item, field) for item in value] if isinstance(value, list) else value

    if verb == "proxy" or not has_refs(body):
        return body
    if isinstance(body, list):  # a JSON patch: each step names its field in `path`, or holds whole fields at the root
        steps = []
        for step in body:
            field = str(step.get("path") or "").strip("/").split("/", 1)[0] if isinstance(step, dict) else ""
            whole = isinstance(step, dict) and not field and isinstance(step.get("value"), dict)
            steps.append({**step, "value": {k: walk(v, k) for k, v in step["value"].items()}} if whole else walk(step, field))
        return steps
    return {key: walk(item, key) for key, item in body.items()} if isinstance(body, dict) and SECRET_REF not in body else body


def refs(op: dict) -> list[tuple[str, dict]]:
    """Every `$secretRef` of an operation's body, as `(path, ref)`."""
    found: list[tuple[str, dict]] = []

    def walk(value, path):
        if isinstance(value, dict):
            if SECRET_REF in value:
                found.append((path, value[SECRET_REF]))
                return
            for key, item in value.items():
                walk(item, f"{path}.{key}" if path else str(key))
        elif isinstance(value, list):
            for i, item in enumerate(value):
                walk(item, f"{path}[{i}]")

    walk(op.get("body"), "")
    return found


def ref_facts(op: dict, me: dict) -> dict:
    """What an operation's `$secretRef`s add to its rating. A value copied into another Secret's `data` or
    `stringData` stays a Secret value. Copied anywhere else (a ConfigMap, a container's env, an annotation) it
    becomes readable by whoever can read that object: at least `high`, not reversible. A reference to a Secret
    in the agent's own namespace reads the agent's own credentials: it touches the agent itself."""
    found = refs(op)
    in_secret = op["kind"] == "Secret" and not op.get("subresource")
    exposed = [f"{ref['namespace']}/{ref['name']} key {ref['key']} -> {path}" for path, ref in found
               if not (in_secret and path.split(".", 1)[0] in ("data", "stringData"))]
    own = sorted({f"{ref['namespace']}/{ref['name']}" for _, ref in found if me.get("namespace") and ref["namespace"] == me["namespace"]})
    reasons = []
    if exposed:
        reasons.append("it copies a Secret's value to where reading the object shows it (" + "; ".join(exposed[:5]) + ")")
    if own:
        reasons.append("it reads a Secret in the agent's own namespace (" + ", ".join(own[:5]) + ")")
    return {"exposes": bool(exposed), "touches_self": bool(own), "reasons": reasons}


def has_refs(value) -> bool:
    if isinstance(value, dict):
        return SECRET_REF in value or any(has_refs(v) for v in value.values())
    if isinstance(value, list):
        return any(has_refs(v) for v in value)
    return False


def _defined_earlier(name: str, api_version: str | None, earlier: list[dict]) -> catalog.Kind | None:
    """A kind discovery does not know yet because an earlier operation of the same proposal creates its
    CustomResourceDefinition: addressed as that definition says, checked by the API server when it runs."""
    wanted = str(name or "").lower()
    for op in earlier:
        body = op.get("body") if isinstance(op.get("body"), dict) else {}
        spec = body.get("spec") if isinstance(body.get("spec"), dict) else {}
        names = spec.get("names") if isinstance(spec.get("names"), dict) else {}
        if op.get("kind") != "CustomResourceDefinition" or op.get("verb") not in ("create", "patch", "update"):
            continue
        known = {str(names.get(k) or "").lower() for k in ("kind", "plural", "singular")} | {str(s).lower() for s in names.get("shortNames") or []}
        if wanted not in known - {""}:
            continue
        versions = [v.get("name") for v in spec.get("versions") or [] if isinstance(v, dict) and v.get("name") and v.get("served", True)]
        version = str(api_version).rpartition("/")[2] if api_version else (versions[0] if versions else None)
        if not version or not spec.get("group") or not names.get("plural") or not names.get("kind"):
            return None
        return catalog.custom(spec["group"], version, names["plural"], names["kind"], spec.get("scope") == "Namespaced")
    return None


def _int(value, what: str, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != int(value) or value < minimum:
        raise ValueError(f"{what} must be a whole number of at least {minimum}")
    return int(value)


def _options(verb: str, raw, patch_type: str | None) -> dict:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("options must be an object")
    unknown = sorted(set(raw) - set(_OPTIONS[verb]))
    if unknown:
        raise ValueError(f"unknown option(s) for {verb}: {', '.join(unknown)} (known: {', '.join(_OPTIONS[verb])})")
    out = {}
    for key, value in raw.items():
        if value is None:
            continue
        if key in ("gracePeriodSeconds",):
            value = _int(value, key)
        elif key in ("timeoutSeconds", "maxOutputBytes", "maxBytes"):
            value = _int(value, key, 1)
        elif key == "propagationPolicy":
            if value not in _PROPAGATION:
                raise ValueError(f"propagationPolicy is one of {', '.join(_PROPAGATION)}")
        elif key == "preconditions":
            if not isinstance(value, dict) or set(value) - {"uid", "resourceVersion"} or not all(isinstance(v, str) for v in value.values()):
                raise ValueError("preconditions holds uid and/or resourceVersion")
        elif key == "force":
            if not isinstance(value, bool) or patch_type != "apply":
                raise ValueError("force is true or false, and only for a server-side apply (patch_type \"apply\")")
        elif key == "fieldManager":
            catalog.segment(value, "field manager")
        elif not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key} must be a non-empty string")
        out[key] = value
    return out


def _placed(verb: str, raw: dict) -> dict:
    """`raw` with the options a model wrote beside `options` (a `labelSelector`, as a read takes it) or, for a delete, in
    its body (a DeleteOptions) moved into `options`, where `_options` checks them against the verb. A field an operation
    does not have is refused: dropping it would carry out less than was written, or more."""
    deletes = verb in ("delete", "deletecollection")
    body = raw.get("body") if deletes else None
    if body is not None and not isinstance(body, dict):
        raise ValueError(f"{verb} takes no body but its options (an object)")
    given = [*((k, v) for k, v in raw.items() if k not in _FIELDS), *((k, v) for k, v in (body or {}).items() if k not in ("kind", "apiVersion"))]
    given = [(k, v) for k, v in given if v is not None]
    unknown = sorted({str(k) for k, _ in given if k not in _OPTION_NAMES})
    if unknown:
        raise ValueError(f"unknown field(s) for {verb}: {', '.join(unknown)} (known: {', '.join(_FIELDS)}; options: {', '.join(_OPTIONS[verb])})")
    if not given:
        return raw
    options = raw.get("options") if raw.get("options") is not None else {}
    if not isinstance(options, dict):
        raise ValueError("options must be an object")
    options = dict(options)
    for key, value in given:
        if options.get(key) is not None and options[key] != value:
            raise ValueError(f"{key} is given twice, with different values")
        options[key] = value
    return {**{k: v for k, v in raw.items() if k in _FIELDS}, "options": options}


def kind_name(name: str) -> str:
    """A kind written as separate words, as discovery knows it: "config map", "role-binding" and "Persistent Volume
    Claim" are configmap, rolebinding and PersistentVolumeClaim. An API group after the first dot is left as it is."""
    words, dot, group = str(name or "").strip().partition(".")
    return re.sub(r"[\s-]+", "", words) + dot + group


async def resolve_kind(kube, name: str, api_version: str | None = None) -> catalog.Kind:
    """`discovery.resolve` for a kind as a request may write it: as it is, then with its words joined (`kind_name`)."""
    try:
        return await discovery.resolve(kube, name, api_version)
    except discovery.UnknownKind:
        joined = kind_name(name)
        if joined == str(name or "").strip():
            raise
        return await discovery.resolve(kube, joined, api_version)


async def normalize(kube, raw, index: int, earlier: list[dict]) -> dict:
    """`raw` (the model's operation) as the exact operation to dry-run, seal and execute, or `OperationRejected`."""

    def no(message: str):
        raise OperationRejected(index, message)

    if not isinstance(raw, dict):
        no("is not an object")
    verb = str(raw.get("verb") or "").strip().lower().replace("-", "").replace("_", "")
    patch_type = raw.get("patch_type") if raw.get("patch_type") is not None else raw.get("patchType")
    patch_type = str(patch_type).strip().lower() if patch_type else None
    patch_type = _PATCH_TYPE_ALIASES.get(patch_type, patch_type)
    if verb == "apply":
        verb, patch_type = "patch", "apply"
    verb = _ALIASES.get(verb, verb)
    copy = None
    if verb == "cp":
        try:
            raw, copy = _copy_as_exec(raw)
        except ValueError as exc:
            no(str(exc))
        verb = "exec"
    if verb not in VERBS:
        no(f"unknown verb {raw.get('verb')!r} (one of {', '.join(VERBS)})")
    try:
        raw = _placed(verb, raw)
    except ValueError as exc:
        no(str(exc))
    if verb == "get":
        try:
            return _nonresource_get(raw)
        except (ValueError, TypeError) as exc:
            no(str(exc))
    body = raw.get("body") if raw.get("body") is not None else (raw.get("patch") if verb == "patch" else None)
    body_meta = body.get("metadata") if isinstance(body, dict) and isinstance(body.get("metadata"), dict) else {}
    named = raw.get("kind") or (body.get("kind") if isinstance(body, dict) and verb in ("create", "update") else None)
    if not named and verb in ("exec", "attach", "portforward"):
        named = "Pod"
    if not isinstance(named, str) or not named.strip():
        no("names no kind")
    api_version = raw.get("apiVersion") or (body.get("apiVersion") if isinstance(body, dict) and verb in ("create", "update") and not raw.get("subresource") else None)
    checked = True
    try:
        kind = await resolve_kind(kube, named, api_version if isinstance(api_version, str) else None)
    except discovery.UnknownKind as exc:
        kind = _defined_earlier(named, api_version if isinstance(api_version, str) else None, earlier)
        checked = False
        if kind is None:
            no(str(exc))
    except ValueError as exc:
        no(str(exc))

    subresource = str(raw.get("subresource")).strip().lower() if raw.get("subresource") else None
    if verb in CONNECT_VERBS:
        if verb in ("exec", "attach") and (kind.name != "Pod" or kind.group):
            no(f"{verb} runs in a Pod, not a {kind.name}")
        if verb == "portforward" and (kind.name != "Pod" or kind.group):
            no(f"portforward connects to a port of a Pod, not of a {kind.name} (name one of the pods behind it)")
        if verb == "proxy" and (kind.name not in _PROXY_KINDS or kind.group):
            no(f"proxy reaches a Pod, a Service or a Node, not a {kind.name}")
        subresource = verb
    elif subresource in CONNECT_SUBRESOURCES:
        # Discovery lists create/update/patch for pods/proxy and the like, and a dry run of one is forwarded to
        # the backend as a real request. They exist here only as the exec, attach and proxy verbs.
        no(f"the {subresource} subresource is used through the {subresource if subresource in ('proxy', 'portforward') else 'exec or attach'} verb, not through {verb}")
    if verb in ("delete", "deletecollection") and subresource:
        no(f"{verb} does not take a subresource")
    if checked:
        if subresource:
            if subresource not in kind.subresource_verbs:
                no(f"the API server serves no subresource {subresource!r} for {kind.name} (it serves: {', '.join(sorted(kind.subresource_verbs)) or 'none'})")
            served = kind.subresource_verbs[subresource]
            if verb in ("create", "update", "patch") and served and verb not in served:
                no(f"the API server does not serve {verb} on {kind.name}/{subresource} (it serves: {', '.join(served)})")
        elif verb not in kind.verbs:
            no(f"the API server does not serve {verb} for {kind.name} (it serves: {', '.join(kind.verbs) or 'nothing'})")

    namespace = raw.get("namespace") or body_meta.get("namespace")
    if kind.namespaced:
        if not isinstance(namespace, str) or not namespace:
            no(f"{kind.name} is namespaced and the operation names no namespace")
    else:
        namespace = None
    name = raw.get("name") or (body_meta.get("name") if not subresource else None)
    if verb == "deletecollection":
        if name not in (None, "*"):
            no(f"deletecollection deletes every {kind.name} its selectors match and takes no name ({name!r} given): one object is deleted with the delete verb")
        name = None
    elif verb == "create" and not subresource:
        # A kind served for create only (a TokenReview, a SubjectAccessReview) is answered, not stored: it has no name,
        # and a name the model gives one is dropped.
        if checked and set(kind.verbs) == {"create"}:
            name = None
        elif not name and not body_meta.get("generateName"):
            no("a created object needs metadata.name (or metadata.generateName)")
    elif not isinstance(name, str) or not name:
        no(f"{verb} needs the object's name")

    op: dict = {"verb": verb, "apiVersion": kind.api_version, "kind": kind.name}
    op["resource"] = {"group": kind.group, "version": kind.version, "plural": kind.plural, "namespaced": kind.namespaced}
    if namespace:
        op["namespace"] = namespace
    if name:
        op["name"] = str(name)
    if subresource:
        op["subresource"] = subresource
    if not checked:
        op["unchecked"] = "its kind is defined by an earlier operation of this proposal"

    try:
        options = _options(verb, raw.get("options"), patch_type)
        if verb in ("create", "update"):
            if body is None and subresource in _DEFAULT_BODIES:
                body = _DEFAULT_BODIES[subresource](namespace, name)
            if not isinstance(body, dict):
                raise ValueError(f"{verb} needs a body (the object)")
            if not subresource:
                body = _own_object(kind, body, namespace, name)
                if verb == "create" and checked and set(kind.verbs) == {"create"}:
                    body["metadata"].pop("name", None)
            if verb == "create" and kind.group == "authorization.k8s.io" and kind.name.endswith("SubjectAccessReview"):
                body = _access_review_body(kind.name, body, namespace)
        elif verb == "patch":
            patch_type = patch_type or "merge"
            if patch_type not in PATCH_TYPES:
                raise ValueError(f"unknown patch_type {patch_type!r} (one of {', '.join(PATCH_TYPES)})")
            if patch_type == "json":
                if not isinstance(body, list) or not all(isinstance(step, dict) and step.get("op") and "path" in step for step in body):
                    raise ValueError("a JSON patch body is a list of {op, path, value} steps")
                _json_patch_steps(body)
            elif not isinstance(body, dict):
                raise ValueError(f"a {patch_type} patch needs a body (an object)")
            elif patch_type == "apply" and not subresource:
                body = _own_object(kind, body, namespace, name)
            op["patch_type"] = patch_type
        elif verb == "exec":
            command = raw.get("command")
            if not isinstance(command, list) or not command or not all(isinstance(part, str) for part in command):
                raise ValueError("exec needs a command as a non-empty list of strings (an argv, no shell)")
            op["command"] = list(command)
        if verb in ("exec", "attach"):
            for key in ("container", "stdin"):
                if raw.get(key) is not None:
                    if not isinstance(raw[key], str):
                        raise ValueError(f"{key} must be a string")
                    op[key] = raw[key]
            body = None
        if verb == "portforward":
            port = raw.get("port")
            if isinstance(port, str) and port.isdigit():
                port = int(port)
            elif isinstance(port, float) and port == int(port):
                port = int(port)
            if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
                raise ValueError("portforward needs the pod's port as a number between 1 and 65535 (a named port is not resolved)")
            op["port"] = port
            if raw.get("payload") is not None:
                if not isinstance(raw["payload"], str) or "\x00" in raw["payload"]:
                    raise ValueError("a port-forward payload is text (binary data cannot be shown to the approver as it is)")
                op["payload"] = raw["payload"]
            body = None
        if verb == "proxy":
            method = str(raw.get("method") or "GET").upper()
            if method not in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"):
                raise ValueError(f"unknown proxy method {method!r}")
            op["method"] = method
            op["path"] = str(raw.get("path") or "/")
            sub_path(op["path"])
            if raw.get("query") is not None:
                if not isinstance(raw["query"], dict) or not all(isinstance(v, (str, int, float)) for v in raw["query"].values()):
                    raise ValueError("query is an object of plain values")
                op["query"] = {str(k): v for k, v in raw["query"].items()}
            if raw.get("port") is not None:
                op["port"] = str(raw["port"]) if not isinstance(raw["port"], float) else str(int(raw["port"]))
                catalog.segment(op["port"], "port")
            if raw.get("scheme") is not None:
                if raw["scheme"] not in ("http", "https"):
                    raise ValueError("scheme is http or https")
                op["scheme"] = raw["scheme"]
            if body is not None and not isinstance(body, (dict, str)):
                raise ValueError("a proxy body is a JSON object or a string")
        if verb in ("delete", "deletecollection"):
            body = None
        if body is not None:
            op["body"] = _set_encodings(_check_refs(body, namespace), op["kind"], verb)
        if options:
            op["options"] = options
        if copy:
            op["copy"] = copy
        for key in ("body", "command", "stdin", "payload", "path", "query", "container", "options"):
            found = _marker_path(op.get(key), key)
            if found:
                raise ValueError(
                    f"{found} holds a masked or redacted value (\"[MASKED ...]\" and \"[REDACTED]\" stand for values a read "
                    f"did not show). Writing it would replace the real value with the marker: leave the field out, or "
                    f"reference a Secret's value with {SECRET_REF}"
                )
        hidden = _hidden_executable(op) or await _hidden_after_patch(kube, op)
        if hidden:
            raise ValueError(
                f"{hidden} is something that runs, so the approver must see it exactly as it is, and it holds what "
                "looks like a credential or an encoded blob, which is never shown. Take the secret material out of "
                f"it: a container reads it from a Secret (env valueFrom.secretKeyRef, a mounted volume), a body takes "
                f"it by {SECRET_REF}"
            )
        altered = _altered_when_shown(op)
        if altered:
            raise ValueError(
                f"{altered} decides what runs or what it may reach, so the approver must see it exactly as it is, and "
                "it holds what looks like a credential or an encoded blob, which is never shown. Write it without the "
                f"secret material (a body takes a Secret's value by {SECRET_REF})"
            )
        kind_of(op).path(namespace, name, subresource if subresource and verb != "proxy" else None)
        json.dumps(op)
    except (ValueError, TypeError) as exc:
        no(str(exc))
    return op


_COPY_FIELDS = ("verb", "kind", "apiVersion", "namespace", "name", "container", "direction", "path", "content", "options")


# What a SubjectAccessReview's spec.resourceAttributes / spec.nonResourceAttributes hold. A model writes them
# straight into spec ("spec": {"resource": "pods", "verb": "list", "user": "alice"}; claude-haiku-4-5 every time on
# test, 2026-12-14), which the API server refuses with a 422 only once the review is approved and sent.
_RESOURCE_ATTRIBUTES = ("namespace", "verb", "group", "version", "resource", "subresource", "name", "fieldSelector", "labelSelector")
_NON_RESOURCE_ATTRIBUTES = ("path", "verb")


def _access_review_body(kind: str, body: dict, namespace: str | None) -> dict:
    """`body` with the attributes a model wrote straight into spec moved to where the API server reads them."""
    spec = body.get("spec")
    if not isinstance(spec, dict) or "resourceAttributes" in spec or "nonResourceAttributes" in spec:
        return body
    if any(k in spec for k in _RESOURCE_ATTRIBUTES) or "path" in spec:
        attributes, keys = ("nonResourceAttributes", _NON_RESOURCE_ATTRIBUTES) if "path" in spec else ("resourceAttributes", _RESOURCE_ATTRIBUTES)
        # Each attribute is a string (the selectors are objects); "group": [] beside them is the user's groups, not an
        # API group, and is left where it is.
        moved = {k: spec[k] for k in keys if isinstance(spec.get(k), dict if k.endswith("Selector") else str)}
        spec = {**{k: v for k, v in spec.items() if k not in moved}, attributes: moved}
        if attributes == "resourceAttributes" and kind == "LocalSubjectAccessReview" and namespace:
            moved.setdefault("namespace", namespace)
        body = {**body, "spec": spec}
    return body


def _copy_as_exec(raw: dict) -> tuple[dict, dict]:
    """A `cp` as the exec it is, and what it copies (for the label and the display). `tar` (what kubectl cp uses) is
    not in every image; `cat` is, and `sh` with `printf` nearly always. The path and the content are arguments of their
    own, never part of the shell text, so no file name or content can become a command. Text only: the content into a
    container is part of the command, shown to the approver whole (at most MAX_STDIN_CHARS, refused when scrubbing
    would change it); a read from one
    is the command's output, scrubbed, bounded and fenced, so it is the file as people may see it, not its bytes."""
    unknown = sorted(set(raw) - set(_COPY_FIELDS))
    if unknown:
        raise ValueError(f"unknown field(s) for cp: {', '.join(unknown)} (known: {', '.join(_COPY_FIELDS)})")
    if str(raw.get("kind") or "Pod").lower() not in ("pod", "pods", "po"):
        raise ValueError("cp copies a file in a container of a Pod")
    direction, path = str(raw.get("direction") or "").lower(), raw.get("path")
    if direction not in ("from", "to"):
        raise ValueError('cp needs "direction": "from" (read the file out of the container) or "to" (write content into it)')
    if not isinstance(path, str) or not path.startswith("/") or len(path) > 4096 or any(c in path for c in "\x00\r\n"):
        raise ValueError("cp needs the file's absolute path in the container (one line, at most 4096 characters)")
    base = {k: raw[k] for k in ("apiVersion", "namespace", "name", "container", "options") if raw.get(k) is not None}
    if direction == "from":
        if raw.get("content") is not None:
            raise ValueError("cp from reads a file; content is only for cp to")
        return {**base, "verb": "exec", "kind": "Pod", "command": ["cat", "--", path]}, {"direction": "from", "path": path}
    content = raw.get("content")
    if not isinstance(content, str):
        raise ValueError("cp to needs the file's content as text")
    if "\x00" in content:
        raise ValueError("cp copies text files; binary content is refused (it cannot be shown to the approver as it is)")
    if len(content) > MAX_STDIN_CHARS:
        raise ValueError(f"cp to copies at most {MAX_STDIN_CHARS} characters (all of it is shown to the approver)")
    # The content is an argument, not stdin: on kind, an exec whose stdin was written and closed at once left the file
    # empty with exit code 0 three times, all under CPU load (cause unconfirmed). printf with "%s" writes it as is.
    command = ["sh", "-c", 'printf %s "$2" > "$1"', "sh", path, content]
    return {**base, "verb": "exec", "kind": "Pod", "command": command}, {"direction": "to", "path": path, "chars": len(content)}


_JSON_PATCH_OPS = ("add", "replace", "remove", "test")
# The only values a proposal may assert about the object: its identity and version, which hold no content.
_TESTABLE = ("/metadata/uid", "/metadata/resourceVersion")


def _json_patch_steps(body: list) -> None:
    """A JSON patch a proposal may carry: add, replace, remove, and a `test` of the object's uid or
    resourceVersion. `copy` and `move` are refused: they take a value from the object, a Secret's `data` or a
    container's env included, and put it where the dry run's diff (or the API server's error about it) shows
    it, before anyone has approved anything. Any other `test` is refused for a similar reason: the dry run
    succeeds exactly when the guess in it is right, which makes a proposal a way to check guesses of a value
    nobody was shown. (The uid check this agent adds itself when it executes is not part of the proposal.)"""
    for i, step in enumerate(body):
        kind = str(step.get("op"))
        if kind not in _JSON_PATCH_OPS:
            if kind in ("copy", "move"):
                raise ValueError(
                    f"body[{i}]: a JSON patch \"{kind}\" takes a value out of the object unseen and is not proposed; "
                    "write the value with add or replace (a Secret's value by " + SECRET_REF + ")"
                )
            raise ValueError(f"body[{i}]: unknown JSON patch op {kind!r} (one of {', '.join(_JSON_PATCH_OPS)})")
        if kind == "test" and step.get("path") not in _TESTABLE:
            raise ValueError(f"body[{i}]: a JSON patch \"test\" is accepted on {' and '.join(_TESTABLE)} only")
        if kind != "remove" and "value" not in step:
            raise ValueError(f"body[{i}]: a JSON patch {kind} needs a value")


def apply_json_patch(obj, steps: list):
    """`obj` with the add/replace/remove steps of a JSON patch applied (RFC 6902), or None when a step does not
    fit the object. `test` steps are skipped: this is for looking at the result, not for deciding whether the API
    server would accept the patch."""
    out = json.loads(json.dumps(obj))
    try:
        for step in steps:
            kind = step["op"]
            if kind == "test":
                continue
            parts = [p.replace("~1", "/").replace("~0", "~") for p in str(step["path"]).split("/")[1:]]
            if not parts:
                out = json.loads(json.dumps(step["value"]))
                continue
            parent = out
            for part in parts[:-1]:
                parent = parent[int(part)] if isinstance(parent, list) else parent[part]
            last = parts[-1]
            if isinstance(parent, list):
                index = len(parent) if last == "-" else int(last)
                if kind == "remove":
                    parent.pop(index)
                elif kind == "add":
                    parent.insert(index, json.loads(json.dumps(step["value"])))
                else:
                    parent[index] = json.loads(json.dumps(step["value"]))
            elif kind == "remove":
                del parent[last]
            else:
                parent[last] = json.loads(json.dumps(step["value"]))
    except (KeyError, IndexError, ValueError, TypeError):
        return None
    return out


async def _hidden_after_patch(kube, op: dict) -> str | None:
    """The same check as `_hidden_executable`, on what a JSON patch makes of the object. Each step alone can
    look harmless (`args: []`, then "--token", then the value): only together, in the patched pod template, do
    they read as a flag and its credential. The current object is read sanitized, so what it already holds is
    already scrubbed and never counts; only what the steps add can be found."""
    body = op.get("body")
    if op["verb"] != "patch" or op.get("patch_type") != "json" or op.get("subresource") or (op["kind"] == "Secret" and not op["resource"]["group"]):
        return None
    if not any(part in ("command", "args", "env", "containers", "initContainers", "ephemeralContainers", "template", "spec") for step in body for part in str(step.get("path")).split("/")):
        return None
    try:
        current = await kube.get_clean(kind_of(op), op["name"], op.get("namespace"))
    except Exception as exc:  # noqa: BLE001
        if api_status(exc) == 404:
            return None  # nothing to patch: the dry run says so
        raise ValueError("the object could not be read to check what the JSON patch makes of its pod template") from None
    patched = apply_json_patch(current, body)
    if patched is None:
        return None  # a step that does not fit: the API server's dry run refuses it
    found = _hidden_in_template(patched, "the patched object")
    return f"{found} (after the patch's steps are applied together)" if found else None


def _as_shown(value) -> bool:
    """Whether scrubbing leaves `value` as it is, that is whether a person shown it sees what will run."""
    return clean_value(value) == value


def _hidden_in_template(value, path: str) -> str | None:
    """Where a body holds a container's `command`, `args` or an `env` value that scrubbing would change."""
    if isinstance(value, dict):
        for key, item in value.items():
            here = f"{path}.{key}" if path else str(key)
            if key in ("command", "args") and isinstance(item, list):
                if not _as_shown(item):
                    return here
            elif key == "env" and isinstance(item, list):
                for entry in item:
                    if isinstance(entry, dict) and isinstance(entry.get("value"), str) and not _as_shown({"name": entry.get("name"), "value": entry["value"]}):
                        return f"{here}[{entry.get('name')}].value"
            else:
                found = _hidden_in_template(item, here)
                if found:
                    return found
    elif isinstance(value, list):
        for i, item in enumerate(value):
            found = _hidden_in_template(item, f"{path}[{i}]")
            if found:
                return found
    return None


def _nonresource_get(raw: dict) -> dict:
    """A get of a non-resource path (control-plane logs, /debug, /flagz, ...) as an operation: what a read may not
    fetch unapproved, because such answers are not objects and can hold anything (a log line with a token, a flag, a
    heap profile). Objects are never fetched this way: they are reads, sanitized as objects."""
    named = [k for k in ("kind", "apiVersion", "name", "namespace", "subresource", "body", "command", "stdin") if raw.get(k) not in (None, "")]
    if named:
        raise ValueError(
            f"a get operation takes a non-resource path only ({', '.join(named)} given); an object is read with a get or list "
            "read, never proposed"
        )
    if not isinstance(raw.get("path"), str):
        raise ValueError("a get operation needs the non-resource path to read (for example /logs/kube-apiserver.log)")
    path = "/" + nonresource_path(raw["path"])
    op: dict = {"verb": "get", "apiVersion": "v1", "kind": NONRESOURCE_KIND, "name": path, "path": path,
                "resource": {"group": "", "version": "v1", "plural": "", "namespaced": False}}
    if raw.get("query") is not None:
        if not isinstance(raw["query"], dict) or not all(isinstance(v, (str, int, float)) and not isinstance(v, bool) for v in raw["query"].values()):
            raise ValueError("query is an object of plain values")
        op["query"] = {str(k): v for k, v in raw["query"].items()}
    options = _options("get", raw.get("options"), None)
    if options:
        op["options"] = options
    for key in ("path", "query"):
        if _marker_path(op.get(key), key):
            raise ValueError(f"the {key} holds a masked or redacted value (a value a read did not show)")
    hidden = _hidden_executable(op)
    if hidden:
        raise ValueError(f"{hidden} must reach the approver as it is, and it holds what looks like a credential, which is never shown")
    json.dumps(op)
    return op


def _hidden_executable(op: dict) -> str | None:
    """What of an operation runs somewhere (a command, its stdin, a proxied request, a pod template's command,
    args and env) and would not reach the approver as it is, because scrubbing changes it. Such an operation is
    refused: showing the scrubbed form would get an approval for something other than what executes, and
    showing the raw form would show a credential. A Secret's `data`/`stringData` is data, not something that
    runs: it stays masked."""
    verb = op["verb"]
    if verb == "portforward":
        if "payload" in op and (len(op["payload"]) > MAX_STDIN_CHARS or not _as_shown(op["payload"])):
            return "the port-forward payload (also when it is longer than a person can read)"
        return None
    if verb in ("exec", "attach"):
        if "command" in op and not _as_shown(list(op["command"])):
            return "the command"
        if "stdin" in op and (len(op["stdin"]) > MAX_STDIN_CHARS or not _as_shown(op["stdin"])):
            return "stdin (also when it is longer than a person can read)"
        return None
    if verb in ("proxy", "get"):
        return next((f"the {verb} {key}" for key in ("path", "query", "body") if key in op and not _as_shown(op[key])), None)
    body = op.get("body")
    if op["kind"] == "Secret" and not op.get("subresource"):
        return None
    if isinstance(body, list):  # a JSON patch
        for i, step in enumerate(body):
            pointer = str(step.get("path") or "")
            touches = any(part in ("command", "args", "env") for part in pointer.split("/"))
            if "value" in step and ((touches and not _as_shown(step["value"])) or _hidden_in_template(step["value"], f"body[{i}].value")):
                return f"body[{i}] ({pointer})"
        return None
    return _hidden_in_template(body, "body") if isinstance(body, dict) else None


def _own_object(kind: catalog.Kind, body: dict, namespace: str | None, name: str | None) -> dict:
    """A whole object (create, update, apply) with the identity the operation states: what the body says must
    agree with it, and what it leaves out is filled in."""
    body = dict(body)
    if body.get("kind") not in (None, kind.name):
        raise ValueError(f"the body is a {body.get('kind')}, the operation is on a {kind.name}")
    if body.get("apiVersion") not in (None, kind.api_version):
        raise ValueError(f"the body's apiVersion is {body.get('apiVersion')}, the operation's is {kind.api_version}")
    body["apiVersion"], body["kind"] = kind.api_version, kind.name
    meta = dict(body.get("metadata") or {}) if isinstance(body.get("metadata") or {}, dict) else None
    if meta is None:
        raise ValueError("metadata must be an object")
    if name and meta.get("name") not in (None, name):
        raise ValueError(f"the body's name is {meta.get('name')}, the operation's is {name}")
    if namespace and meta.get("namespace") not in (None, namespace):
        raise ValueError(f"the body's namespace is {meta.get('namespace')}, the operation's is {namespace}")
    if name:
        meta["name"] = name
    if namespace:
        meta["namespace"] = namespace
    body["metadata"] = meta
    return body


def kind_of(op: dict) -> catalog.Kind:
    """The Kind an operation addresses, rebuilt from what `normalize` recorded: the approved operation runs
    against exactly the resource it was checked and dry-run against, whatever discovery says later."""
    r = op["resource"]
    sub = op.get("subresource")
    return catalog.custom(r["group"], r["version"], r["plural"], op["kind"], bool(r["namespaced"]), (), {sub: ()} if sub else None)


def target_of(op: dict) -> dict:
    target = {"apiVersion": op["apiVersion"], "kind": op["kind"], "namespace": op.get("namespace"), "name": op.get("name")}
    if op["verb"] == "deletecollection":
        target["selector"] = {k: v for k, v in (op.get("options") or {}).items() if k in ("labelSelector", "fieldSelector")}
    return target


def same_target(a: dict, b: dict) -> bool:
    return (a["kind"], a["resource"]["group"], a.get("namespace"), a.get("name")) == (b["kind"], b["resource"]["group"], b.get("namespace"), b.get("name"))


def traceable(op: dict) -> bool:
    """Whether the operation leaves a mark on its target that a later look can see (the object exists, is
    gone, or its spec changed). exec, attach, proxy, a status write, a token or an approval do not: nobody can
    tell afterwards from the cluster whether they were sent, so they are never sent a second time."""
    verb, sub = op["verb"], op.get("subresource")
    if verb in ("update", "patch"):
        return sub in (None, "scale")
    if verb in ("delete", "deletecollection"):
        return True
    return verb == "create" and ((not sub and bool(op.get("name"))) or sub == "eviction")


def label(op: dict) -> str:
    where = f"{op['namespace']}/" if op.get("namespace") else ""
    what = f"{op['kind']} {where}{op.get('name') or ''}".rstrip()
    if op["verb"] == "deletecollection":
        selector = ", ".join(f"{v}" for k, v in (op.get("options") or {}).items() if k in ("labelSelector", "fieldSelector"))
        return f"delete every {op['kind']} in {('namespace ' + op['namespace']) if op.get('namespace') else 'the cluster'}" + (f" matching {selector}" if selector else "")
    if op.get("copy"):
        copied = op["copy"]
        return f"copy {copied['path']} from {what}" if copied["direction"] == "from" else f"copy into {what}:{copied['path']}"
    if op["verb"] == "portforward":
        return f"portforward {what}:{op.get('port')}"
    if op["verb"] == "get":
        return f"get {op['path']}"
    if op["verb"] in CONNECT_VERBS:
        return f"{op['verb']} {what}"
    sub = f" ({op['subresource']})" if op.get("subresource") else ""
    verb = "apply" if op.get("patch_type") == "apply" else op["verb"]
    return f"{verb} {what}{sub}"


def category(op: dict) -> str:
    """The operation as a machine-readable category, `<verb>:<Kind>[/<subresource>]` ("delete:Namespace",
    "patch:Deployment/scale", "create:ServiceAccount/token"), which a caller's guardrail can key on like an action
    name. A connect verb's subresource is the verb itself and is left out ("exec:Pod", "portforward:Pod"). A
    server-side apply is "apply:<Kind>", not a patch: it creates the object when it does not exist, so a guardrail
    that allows patches but not creates must be able to tell it apart."""
    if op["verb"] == "get":
        return f"get:nonresource/{op['path'].strip('/').split('/', 1)[0]}"
    sub = op.get("subresource")
    verb = "apply" if op["verb"] == "patch" and op.get("patch_type") == "apply" else op["verb"]
    return f"{verb}:{op['kind']}" + (f"/{sub}" if sub and sub != op["verb"] else "")


def categories(ops: list[dict]) -> list[str]:
    return sorted({category(op) for op in ops})


KEDA_HPA_PREFIX = "keda-hpa-"
# Subresources a controller does not write back from its owner's spec: an object's own status, a pod's in-place
# resize and ephemeral containers, a CSR's approval, a namespace's finalizers.
_NOT_OVERWRITTEN = ("status", "resize", "ephemeralcontainers", "approval", "finalize")
# The fields a built-in controller writes on the objects it owns, by (controller kind, owned kind), as paths into the
# object; a last key ending in "/" stands for every label or annotation key with that prefix. A write to any other
# field of the object stays until someone changes it again. Checked on a kind cluster (1.37): every entry below is
# put back, and a ReplicaSet's labels and other annotations, a pod's labels, annotations and activeDeadlineSeconds, a
# CronJob's Job's labels and parallelism, an EndpointSlice's annotations and a ControllerRevision's revision stay.
_RECONCILED: dict[tuple[str, str], tuple[tuple[str, ...], ...]] = {
    # The Deployment scales its ReplicaSets, sets their minReadySeconds and replica annotations, and scales one whose
    # template is not its own down to zero in favour of one made from its template.
    ("Deployment", "ReplicaSet"): (
        ("spec", "replicas"), ("spec", "minReadySeconds"), ("spec", "template"),
        ("metadata", "annotations", "deployment.kubernetes.io/desired-replicas"),
        ("metadata", "annotations", "deployment.kubernetes.io/max-replicas"),
    ),
    # A StatefulSet keeps each pod's identity (its name and index labels, hostname and subdomain) and its volumes.
    ("StatefulSet", "Pod"): (
        ("metadata", "labels", "statefulset.kubernetes.io/pod-name"), ("metadata", "labels", "apps.kubernetes.io/pod-index"),
        ("spec", "hostname"), ("spec", "subdomain"), ("spec", "volumes"),
    ),
    ("ReplicaSet", "Pod"): (),
    ("DaemonSet", "Pod"): (),
    ("Job", "Pod"): (),
    ("CronJob", "Job"): (),
    # The EndpointSlice controller writes a Service's slices whole, labels included; annotations are left alone.
    ("Service", "EndpointSlice"): (("endpoints",), ("ports",), ("addressType",), ("metadata", "labels")),
    ("StatefulSet", "ControllerRevision"): (),
    ("DaemonSet", "ControllerRevision"): (),
}
# The API groups of the controllers and owned kinds in `_RECONCILED` ("v1" is the core group's apiVersion).
_BUILTIN_OWNER_GROUPS = ("v1", "apps", "batch")
_BUILTIN_OWNED_GROUPS = ("", "apps", "batch", "discovery.k8s.io")
# An owned object these controllers replace from a template of their own: a change to it lasts only as long as it.
_FROM_TEMPLATE = {("ReplicaSet", "Pod"), ("StatefulSet", "Pod"), ("DaemonSet", "Pod"), ("Job", "Pod"), ("CronJob", "Job")}
# Never a field a write changes: the object's identity, and what the API server keeps itself.
_IDENTITY_META = ("name", "namespace", "uid", "resourceVersion", "generateName", "creationTimestamp", "generation", "managedFields", "selfLink")


def _paths(value, prefix: tuple[str, ...]) -> list[tuple[str, ...]]:
    """The leaf paths a merge, strategic or apply patch body writes (a list is one leaf)."""
    if isinstance(value, dict) and value and not (len(prefix) == 2 and prefix[0] == "metadata" and prefix[1] not in ("labels", "annotations")):
        out = []
        for key, inner in value.items():
            if not isinstance(key, str) or key.startswith("$") or (prefix == ("metadata",) and key in _IDENTITY_META):
                continue
            if not prefix and key in ("apiVersion", "kind", "status"):
                continue
            out += _paths(inner, (*prefix, key))
        return out
    return [prefix] if prefix else []


def _changed(body, current, prefix: tuple[str, ...]) -> list[tuple[str, ...]]:
    """The leaf paths where an update's whole-object body differs from the object as it is."""
    if isinstance(body, dict) and isinstance(current, dict):
        out = []
        for key in set(body) | set(current):
            if not isinstance(key, str) or (prefix == ("metadata",) and key in _IDENTITY_META) or (not prefix and key in ("apiVersion", "kind", "status")):
                continue
            out += _changed(body.get(key), current.get(key), (*prefix, key))
        return out
    return [] if body == current else [prefix]


def written_paths(op: dict, current: dict | None) -> list[tuple[str, ...]] | None:
    """The fields an update or patch writes, as paths into the object; None when they cannot be told (an update of an
    object that could not be read, a patch whose body is not a mapping)."""
    body = op.get("body")
    if op.get("subresource") == "scale":
        return [("spec", "replicas")]
    if op["verb"] == "update":
        return _changed(body, current, ()) if isinstance(body, dict) and isinstance(current, dict) else None
    if op.get("patch_type") == "json":
        if not isinstance(body, list):
            return None
        out = []
        for step in body:
            for key in ("path", "from"):
                text = step.get(key) if isinstance(step, dict) else None
                if isinstance(text, str):
                    out.append(tuple(part.replace("~1", "/").replace("~0", "~") for part in text.strip("/").split("/") if part != ""))
        return out
    return _paths(body, ()) if isinstance(body, dict) else None


def _covers(path: tuple[str, ...], field: tuple[str, ...]) -> bool:
    """Whether writing `path` writes (part of) `field`: one lies inside the other."""
    for i in range(min(len(path), len(field))):
        want = field[i]
        if not (path[i] == want or (i == len(field) - 1 and want.endswith("/") and path[i].startswith(want))):
            return False
    return True


def controller_facts(op: dict, current: dict | None) -> dict:
    """What a controller owning the target makes of an update, patch or apply: `{"refusal", "reasons", "notes"}`.

    A HorizontalPodAutoscaler KEDA generated from a ScaledObject (owned by one, or named `keda-hpa-<name>`) is put
    back by KEDA within seconds, so changing it is refused as ineffective, naming the ScaledObject to change.

    Otherwise only the fields the controller writes count (`_RECONCILED`): a write to one of them gets a high risk
    (`reasons`) saying which controller overwrites it, such as a ReplicaSet's replicas, a StatefulSet pod's identity
    labels or an EndpointSlice's endpoints. A label or annotation on a pod a ReplicaSet owns is not overwritten and
    gets none. For a controller this agent does not know, every field outside `metadata.labels` and
    `metadata.annotations` counts, and so does any write whose fields cannot be told. A write to a pod or Job a
    controller makes from its own template that the controller leaves alone is a note at the operation's own level
    (`notes`): the pod or Job that replaces it is made without the change."""
    none = {"refusal": None, "reasons": [], "notes": []}
    if op["verb"] not in ("update", "patch") or op.get("subresource") in _NOT_OVERWRITTEN:
        return none
    meta = (current or {}).get("metadata") if isinstance(current, dict) else None
    refs = [r for r in (meta or {}).get("ownerReferences") or [] if isinstance(r, dict)]
    name = op.get("name") or ""
    if op["kind"] == "HorizontalPodAutoscaler" and op["resource"]["group"] == "autoscaling":
        owner = next((r for r in refs if r.get("kind") == "ScaledObject"), None)
        scaled = (owner or {}).get("name") or (name[len(KEDA_HPA_PREFIX):] if name.startswith(KEDA_HPA_PREFIX) else None)
        if scaled:
            where = f"{op['namespace']}/" if op.get("namespace") else ""
            return {"refusal": (
                f"HorizontalPodAutoscaler {where}{name} is generated by KEDA from ScaledObject {where}{scaled}, and KEDA puts any "
                f"change to it back within seconds, so changing it would have no lasting effect. Change ScaledObject {where}{scaled} "
                "instead (its minReplicaCount / maxReplicaCount)"
            ), "reasons": [], "notes": []}
    controller = next((r for r in refs if r.get("controller") is True), None)
    if controller is None:
        return none
    owner = f"{controller.get('kind')}/{controller.get('name')}"
    pair = (str(controller.get("kind")), op["kind"])
    builtin = str(controller.get("apiVersion") or "").split("/")[0] in _BUILTIN_OWNER_GROUPS and op["resource"]["group"] in _BUILTIN_OWNED_GROUPS
    known = _RECONCILED.get(pair) if builtin else None
    paths = written_paths(op, current)
    if known == ():
        overwritten = False
    elif paths is None:
        overwritten = True
    elif known is None:
        overwritten = any(p[:2] not in (("metadata", "labels"), ("metadata", "annotations")) for p in paths)
    else:
        overwritten = any(_covers(p, field) for p in paths for field in known)
    if overwritten:
        return {"refusal": None, "reasons": [f"controller {owner} will overwrite this; change {owner} to make it last"], "notes": []}
    if pair in _FROM_TEMPLATE and (paths is None or any(p[:1] != ("metadata",) for p in paths)):
        return {"refusal": None, "reasons": [], "notes": [
            f"the change holds for this {op['kind']} only: {owner} makes the ones that replace it from its own template; change {owner} to make it last"]}
    return none


def title(ops: list[dict]) -> str:
    text = label(ops[0])
    return bounded(text + (f" (+{len(ops) - 1} more)" if len(ops) > 1 else ""), 200)


# ---------------------------------------------------------------- facts for the caller's guardrail

_TIERS = ("low", "medium", "high", "critical")
_RBAC = ("Role", "RoleBinding", "ClusterRole", "ClusterRoleBinding")
_ADMISSION = (
    "MutatingWebhookConfiguration", "ValidatingWebhookConfiguration", "ValidatingAdmissionPolicy",
    "ValidatingAdmissionPolicyBinding", "MutatingAdmissionPolicy", "MutatingAdmissionPolicyBinding",
)
_STORAGE = ("PersistentVolume", "PersistentVolumeClaim")
# Kinds whose change reaches past the object itself: who may do what, what every request is checked
# against, what holds data, what everything else runs in or on.
SENSITIVE_KINDS = frozenset(
    (*_RBAC, *_ADMISSION, *_STORAGE, "Secret", "ServiceAccount", "Namespace", "Node", "CustomResourceDefinition", "APIService",
     "StorageClass", "CertificateSigningRequest", "PriorityClass", "NetworkPolicy")
)
# Deleting one of these takes other things with it (every object of a CRD, everything in a Namespace, a
# volume's data), and a write to one of these changes what the whole cluster allows.
_CRITICAL_ON_DELETE = frozenset((*_STORAGE, *_ADMISSION, "Namespace", "Node", "CustomResourceDefinition", "APIService", "ClusterRole", "ClusterRoleBinding"))
_CRITICAL_ON_WRITE = frozenset((*_ADMISSION, "ClusterRole", "ClusterRoleBinding", "APIService"))
# A write to one of these cannot be put back from what the proposal shows (the old value was masked, a disk
# does not shrink, a removed CRD version or field drops data).
_NOT_REVERSIBLE_WRITES = frozenset((*_STORAGE, "Secret", "CustomResourceDefinition"))


def raise_tier(a: str, b: str) -> str:
    return a if _TIERS.index(a) >= _TIERS.index(b) else b


RBAC_GROUP = "rbac.authorization.k8s.io"
DANGEROUS_RBAC_VERBS = ("escalate", "bind", "impersonate")
# Subjects that stand for every user of a kind: a binding to one of them grants its role to all of them.
EVERYONE = frozenset({("Group", "system:authenticated"), ("Group", "system:unauthenticated"), ("User", "system:anonymous"),
                      ("Group", "system:serviceaccounts")})


def rbac_rule_risks(rules, what: str) -> list[dict]:
    """`{level, message}` of RBAC rules: `critical` for a wildcard or the escalate, bind or impersonate verbs; `high` for
    reading Secrets or running commands in pods. One table for every path that writes or binds rules (the typed
    generators, set_subject, a generic write)."""
    risks = []
    for rule in rules if isinstance(rules, list) else []:
        if not isinstance(rule, dict):
            continue
        verbs, resources, groups = rule.get("verbs") or [], rule.get("resources") or [], rule.get("apiGroups") or []
        if "*" in verbs or "*" in resources or "*" in groups or "*" in (rule.get("nonResourceURLs") or []):
            risks.append({"level": "critical", "message": f"{what} grants a wildcard ({json.dumps(rule, sort_keys=True)}): every verb or resource it names, including ones added later."})
        dangerous = sorted(set(verbs) & set(DANGEROUS_RBAC_VERBS))
        if dangerous:
            risks.append({"level": "critical", "message": f"{what} grants {', '.join(dangerous)}: a holder can give itself or others more permissions than it has."})
        if "secrets" in resources and set(verbs) & {"get", "list", "watch", "*"}:
            risks.append({"level": "high", "message": f"{what} lets its holders read Secrets."})
        if set(resources) & {"pods/exec", "pods/attach", "nodes/proxy"} and set(verbs) & {"create", "get", "*"}:
            risks.append({"level": "high", "message": f"{what} lets its holders run commands in pods or on nodes."})
    return risks


def rbac_binding_risks(role_ref: dict | None, subjects, scope: str) -> list[dict]:
    """`{level, message}` of binding `subjects` to `role_ref` within `scope` ("namespace shop", "the whole cluster"):
    `critical` for cluster-admin, and for a subject that stands for everyone (`EVERYONE`). `role_ref` None: the
    role is not known here (a patch of the subjects alone), so only the subjects are judged."""
    risks = []
    ref = role_ref if isinstance(role_ref, dict) else {}
    if ref.get("kind") == "ClusterRole" and ref.get("name") == "cluster-admin":
        risks.append({"level": "critical", "message": f"It binds cluster-admin: full control of {scope}."})
    listed = subjects if isinstance(subjects, list) else []
    everyone = sorted(f"{s.get('kind')} {s.get('name')}" for s in listed if isinstance(s, dict) and (s.get("kind"), s.get("name")) in EVERYONE)
    if everyone:
        granted = f"{ref.get('kind')} {ref.get('name')}" if ref.get("name") else "its role"
        risks.append({"level": "critical", "message": f"It grants {granted} to everyone in a broad group: {', '.join(everyone)}."})
    return risks


def is_rbac_write(op: dict) -> bool:
    """A create, update or patch of a Role, ClusterRole, RoleBinding or ClusterRoleBinding itself (not a subresource)."""
    return (op["kind"] in _RBAC and op["verb"] in ("create", "update", "patch") and not op.get("subresource")
            and (op.get("resource") or {}).get("group", RBAC_GROUP) == RBAC_GROUP)


def _merged(current, body):
    """A merge patch applied (RFC 7386): null removes a key, a mapping merges, anything else (a list) replaces. RBAC's
    rules and subjects are atomic lists, so a strategic merge or a server-side apply of them replaces them the same way."""
    if not isinstance(body, dict):
        return body
    out = dict(current) if isinstance(current, dict) else {}
    for key, value in body.items():
        if value is None:
            out.pop(key, None)
        else:
            out[key] = _merged(out.get(key), value) if isinstance(value, dict) else value
    return out


def rbac_result(op: dict, current: dict | None) -> dict | None:
    """The object an RBAC write leaves: the body of a create or update; `current` with a patch applied (a JSON patch
    step by step, any other patch type as a merge). None when it cannot be told (a patch with no current object, or a
    JSON patch whose steps do not fit it)."""
    body = op.get("body")
    if op["verb"] in ("create", "update"):
        return body if isinstance(body, dict) else None
    if not isinstance(current, dict):
        return None
    if op.get("patch_type") == "json":
        return apply_json_patch(current, body) if isinstance(body, list) else None
    return _merged(current, body) if isinstance(body, dict) else None


def rbac_write_risks(op: dict, current: dict | None) -> list[dict] | None:
    """What the object an RBAC write leaves grants (`rbac_result`): its rules, or the role and subjects it binds, rated
    by the one table. None when that object cannot be told."""
    if not is_rbac_write(op):
        return []
    result = rbac_result(op, current)
    if result is None:
        return None
    kind = op["kind"]
    what = f"{kind} {op['namespace'] + '/' if op.get('namespace') else ''}{op.get('name') or ''}".rstrip()
    if kind in ("Role", "ClusterRole"):
        return rbac_rule_risks(result.get("rules"), what)
    scope = f"namespace {op.get('namespace')}" if kind == "RoleBinding" else "the whole cluster"
    return rbac_binding_risks(result.get("roleRef"), result.get("subjects") or [], scope)


# A strategic merge patch's directive that takes items out of `metadata.finalizers`.
_DROP_FINALIZERS = "$deleteFromPrimitiveList/finalizers"


# Of an object's metadata, what a write can replace without the uid or the generation showing that it changed meanwhile.
_WRITABLE_META = ("labels", "annotations", "ownerReferences", "finalizers")


def _replaces_whole(value) -> bool:
    """Whether a strategic merge patch's mapping says what stays instead of what changes: `$patch: replace` (or
    `delete`), or `$retainKeys`, which clears every key it does not name."""
    return isinstance(value, dict) and (value.get("$patch") in ("replace", "delete") or "$retainKeys" in value)


def overwritten_metadata(op: dict) -> list[str]:
    """Which of an object's labels, annotations, owners and finalizers a write replaces whole, or names by position in a
    list: one added since the proposal would be lost, or taken for another. A write that names a single label or
    annotation leaves the others alone."""
    body = op.get("body")
    if op.get("subresource") or op["verb"] not in ("update", "patch"):
        return []
    if op["verb"] == "update":
        return list(_WRITABLE_META)
    found: set = set()
    if isinstance(body, list):
        for step in body:
            for pointer in (step, {"path": step.get("from")}) if step.get("from") else (step,):
                parts = _pointer_parts(pointer)
                if step.get("op") == "test":
                    continue
                if parts in ([], [""], ["metadata"]):
                    found.update(_WRITABLE_META)
                elif parts[0] == "metadata" and (len(parts) == 2 or (parts[1] in ("ownerReferences", "finalizers") and parts[2:] != ["-"])):
                    found.add(parts[1])
    elif isinstance(body, dict):
        meta = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
        strategic = op.get("patch_type") == "strategic"
        if strategic and (_replaces_whole(body) or _replaces_whole(meta)):
            return list(_WRITABLE_META)
        # A strategic merge and an apply add to these lists; a merge patch replaces them.
        found.update(k for k, v in meta.items() if v is None or (strategic and _replaces_whole(v)) or (isinstance(v, list) and op.get("patch_type") == "merge"))
    return [k for k in _WRITABLE_META if k in found]


def _status_items(op: dict, obj: dict) -> list:
    """The items of lists under `status` that a JSON patch names by position, each by its type or name (whole when it has
    neither): the generation does not show that another item took the place."""
    if op["verb"] != "patch" or not isinstance(op.get("body"), list):
        return []
    items: list = []
    for step in op["body"]:
        parts = _pointer_parts(step)
        value = obj if parts[:1] == ["status"] else None
        for part in parts:
            if isinstance(value, list):
                value = value[int(part)] if part.isdigit() and int(part) < len(value) else None
                items.append({k: value[k] for k in ("type", "name") if k in value} or value if isinstance(value, dict) else value)
            else:
                value = value.get(part) if isinstance(value, dict) else None
    return items


def writes_finalizers(op: dict) -> bool:
    """Whether the write may change the object's finalizers: a `finalize` subresource, an update (which replaces the
    metadata whole), or a patch that names them."""
    if op["verb"] not in ("update", "patch"):
        return False
    if op.get("subresource"):
        return op["subresource"] == "finalize"
    body = op.get("body")
    if op["verb"] == "update":
        return isinstance(body, dict)
    if isinstance(body, list):
        return any(_pointer_parts(step)[:2] in ([], [""], ["metadata"], ["metadata", "finalizers"]) for step in body if step.get("op") != "test")
    meta = body.get("metadata") if isinstance(body, dict) else None
    return _replaces_whole(body) or (isinstance(meta, dict) and ("finalizers" in meta or _DROP_FINALIZERS in meta or _replaces_whole(meta)))


def removes_finalizers(op: dict) -> bool:
    """Whether the write says by itself, whatever the object holds, that finalizers are taken off."""
    if not writes_finalizers(op):
        return False
    body = op.get("body")
    if op.get("subresource") == "finalize":
        return True
    if op["verb"] == "update":
        return False
    if isinstance(body, list):
        return any(_pointer_parts(step)[:2] == ["metadata", "finalizers"] and (step.get("op") == "remove" or step.get("value") in (None, [])) for step in body)
    meta = body.get("metadata") or {}
    return _DROP_FINALIZERS in meta or ("finalizers" in meta and not meta["finalizers"])


def removed_finalizers(op: dict, current: dict | None) -> list[str]:
    """The finalizers `current` holds that the write leaves out. A strategic merge and a server-side apply add to the
    list, so only one that clears it, or takes items out by name, removes any."""
    def held(obj) -> list[str]:
        meta = obj.get("metadata") if isinstance(obj, dict) else None
        return [f for f in (meta.get("finalizers") if isinstance(meta, dict) else None) or [] if isinstance(f, str)]

    have, body = held(current), op.get("body")
    if not have or op.get("subresource") or not writes_finalizers(op):
        return []
    if op["verb"] == "update":
        left = held(body)
    elif isinstance(body, list):
        left = held(apply_json_patch(current, body))
    elif op.get("patch_type") == "strategic" and (_replaces_whole(body) or _replaces_whole(body.get("metadata"))):
        left = held(body)
    elif op.get("patch_type") in ("strategic", "apply"):
        meta = body.get("metadata") or {}
        left = [] if "finalizers" in meta and meta["finalizers"] is None else [f for f in have if f not in (meta.get(_DROP_FINALIZERS) or [])]
    else:
        left = held(_merged(current, body))
    return [f for f in have if f not in left]


def risk(op: dict) -> dict:
    """`{risk_tier, reversible, reasons}` from the verb and the kind alone: a table, not a judgement. What an RBAC
    write grants needs the object it leaves (`rbac_write_risks`), and so does which finalizers an update drops
    (`removed_finalizers`)."""
    verb, kind, sub = op["verb"], op["kind"], op.get("subresource")
    reasons: list[str] = []
    if verb in ("delete", "deletecollection"):
        tier, reversible = "high", False
        reasons.append("a delete is not undone by another operation")
        selectors = [k for k in ("labelSelector", "fieldSelector") if (op.get("options") or {}).get(k)]
        if verb == "deletecollection" and not selectors:
            tier = "critical"
            reasons.append(f"no selector: every {kind} in {'the namespace' if op.get('namespace') else 'the cluster'} is deleted")
        if kind in _CRITICAL_ON_DELETE:
            tier = "critical"
            reasons.append(f"deleting a {kind} takes what depends on it with it")
        elif kind in SENSITIVE_KINDS:
            reasons.append(f"{kind} is a sensitive kind")
    elif verb in ("exec", "attach"):
        tier, reversible = "high", False
        reasons.append(f"{verb} runs inside a container with that container's access; what it did cannot be dry-run or undone here")
        if (op.get("copy") or {}).get("direction") == "to":
            reasons.append(f"it overwrites {op['copy']['path']} in the container, and the file's earlier content is not kept")
    elif verb == "get":
        tier, reversible = "high", True
        reasons.append(
            f"it reads {op['path']}, which is not an object: control-plane logs, debug and configuration endpoints can hold "
            "credentials or memory contents that pattern scrubbing cannot be sure to catch"
        )
    elif verb == "portforward":
        tier, reversible = "high", False
        reasons.append("a port-forward sends raw bytes to a port inside the pod; what they do there cannot be dry-run or undone")
    elif verb == "proxy":
        reads = op.get("method") in ("GET", "HEAD")
        kubelet = op["kind"] == "Node" and not op["resource"]["group"]
        tier, reversible = ("medium" if reads and (not kubelet or node_proxy_safe(op)) else "high"), False
        reasons.append("a proxied request reaches the workload directly; what it does there cannot be dry-run")
        if kubelet and tier == "high":
            reasons.append(
                f"it reaches the node's kubelet API ({op.get('path') or '/'}), which serves node log files, its configuration "
                "and every pod spec on the node: data that pattern scrubbing cannot be sure to clean"
            )
    elif sub == "ephemeralcontainers":
        tier, reversible = "high", False
        reasons.append(
            "an ephemeral container runs a command inside a running pod with that pod's access, like exec, and it cannot be "
            "removed from the pod afterwards"
        )
    elif sub in ("eviction", "binding", "token", "approval"):
        tier, reversible = "high", False
        reasons.append({
            "eviction": "an eviction deletes the pod", "binding": "a binding places the pod on a node for good",
            "token": "a token request issues a credential for the ServiceAccount", "approval": "an approved certificate request is signed",
        }[sub])
    else:
        tier = "critical" if kind in _CRITICAL_ON_WRITE else ("high" if kind in SENSITIVE_KINDS else "medium")
        # A created object is undone by deleting it, whatever its kind.
        reversible = verb == "create" or kind not in _NOT_REVERSIBLE_WRITES
        if kind in _RBAC:
            # What the written object grants is rated apart, from the object as the write leaves it (rbac_write_risks).
            reasons.append("an RBAC change alters who may do what")
        elif kind in _ADMISSION:
            reasons.append("an admission change alters what every request to the cluster is checked against")
        elif kind in SENSITIVE_KINDS:
            reasons.append(f"{kind} is a sensitive kind")
        if not reversible:
            reasons.append(f"a change to a {kind} cannot be put back from what this proposal shows")
        if removes_finalizers(op):
            tier, reversible = raise_tier(tier, "high"), False
            reasons.append("it takes off finalizers: the cleanup they wait for is skipped, and an object that is being deleted is gone for good")
    return {"risk_tier": tier, "reversible": reversible, "reasons": reasons}


# kubelet paths a GET through a Node's proxy may read at the medium tier: health, resource statistics and metrics,
# which hold no log text, configuration or pod spec.
NODE_PROXY_SAFE_PATHS = ("/healthz", "/stats/summary", "/metrics", "/metrics/resource", "/metrics/cadvisor", "/metrics/probes")


def node_proxy_safe(op: dict) -> bool:
    """Whether a proxied request to a Node is a GET or HEAD of one of `NODE_PROXY_SAFE_PATHS`."""
    path = "/" + str(op.get("path") or "/").strip("/")
    return op.get("method") in ("GET", "HEAD") and path in NODE_PROXY_SAFE_PATHS


SELF_NAMESPACE_ENV = "K8S_AGENT_SELF_NAMESPACE"
SELF_NAMES_ENV = "K8S_AGENT_SELF_NAMES"
_SA_NAMESPACE_FILE = "/var/run/secrets/kubernetes.io/serviceaccount/namespace"


def self_identity() -> dict:
    """Where the agent itself runs and what its own objects are called: `K8S_AGENT_SELF_NAMESPACE` (default:
    the pod's ServiceAccount namespace) and `K8S_AGENT_SELF_NAMES` (comma-separated names of its Deployments,
    ServiceAccount, Roles, bindings, Secrets and ConfigMaps; the chart sets both)."""
    namespace = (os.getenv(SELF_NAMESPACE_ENV) or "").strip()
    if not namespace:
        try:
            with open(_SA_NAMESPACE_FILE, encoding="utf-8") as handle:
                namespace = handle.read().strip()
        except OSError:
            namespace = ""
    names = [n.strip() for n in (os.getenv(SELF_NAMES_ENV) or "").split(",") if n.strip()]
    return {"namespace": namespace or None, "names": names}


def touches_self(op: dict, identity: dict) -> bool:
    """Whether the operation lands on the agent itself: its namespace as a whole, or an object in it (or a
    cluster-scoped one) that carries one of its names, pods and ReplicaSets named after its Deployments
    included. With no names configured, everything in its namespace counts."""
    namespace, names = identity.get("namespace"), identity.get("names") or []
    if not namespace:
        return False
    name = op.get("name") or ""
    named = any(name == n or name.startswith(f"{n}-") or name.startswith(f"{n}:") for n in names)
    if not op["resource"]["namespaced"]:
        return (op["kind"] == "Namespace" and name == namespace) or named
    if op.get("namespace") != namespace:
        return False
    return op["verb"] == "deletecollection" or not names or named


def collection_touches_self(op: dict, state: dict, identity: dict) -> bool:
    """Whether a deletecollection of a cluster-scoped kind matches the agent itself, from the objects its selector
    matched (`observe`): its namespace (a Namespace delete), an object named like one of its own, or more matches
    than are listed by name (what the rest holds cannot be told)."""
    if op["verb"] != "deletecollection" or op["resource"]["namespaced"] or not identity.get("namespace"):
        return False
    matched = [m for m in state.get("matched") or [] if isinstance(m, dict)]
    if (state.get("count") or 0) > len(matched):
        return True
    return any(touches_self({**op, "verb": "delete", "name": m.get("name")}, identity) for m in matched)


# ---------------------------------------------------------------- what people see


# How much of one proposal people are shown, all operations together, with what rides beside them and grows with
# them (each dry run's diff, each target's state, the risks; `write.dry_run_operations` counts those too). Nothing
# shown is ever cut: a cut body hid a container's command behind padding. A proposal that needs more is refused instead.
#
# 256 KiB: as much as the workflow can carry, and never less than what can be sealed. A proposal travels as one
# Temporal payload (2 MiB at most) that holds it twice, as the artifact and in the step results, and each copy
# holds the display beside the sealed operations, which are hex: 2 x (2 x `sealing.MAX_PLAINTEXT_BYTES` + this) is
# 1.5 MiB, which leaves room for the rest of the proposal and the other steps' results.
MAX_SHOWN_CHARS = 256 * 1024
_CONTAINER_GROUPS = ("containers", "initContainers", "ephemeralContainers")
_CONTAINER_FIELDS = ("name", "image", "command", "args", "env", "envFrom", "workingDir", "securityContext", "volumeMounts", "volumeDevices", "lifecycle")
_PROBES = ("livenessProbe", "readinessProbe", "startupProbe")
_POD_FIELDS = (
    "serviceAccountName", "serviceAccount", "automountServiceAccountToken", "hostNetwork", "hostPID", "hostIPC", "hostUsers",
    "shareProcessNamespace", "securityContext", "runtimeClassName", "nodeName", "imagePullSecrets", "volumes",
)
_RBAC_FIELDS = ("rules", "aggregationRule", "roleRef", "subjects")
# Fields of what is listed there that are shown masked and say nothing about what runs: a certificate bundle (public,
# and an unreadable blob), a projected token's lifetime (a number under a key named like a secret).
_MASKED_AS_SHOWN = ("caBundle", "tokenExpirationSeconds")


def shown_size(shown) -> int:
    return len(json.dumps(shown, sort_keys=True, default=str))


def too_large_to_show(size: int, largest: int) -> str:
    return (
        f"this proposal is {size} characters as shown, more than the {MAX_SHOWN_CHARS} that can be shown to the approver "
        f"whole, and nothing of a proposal is cut (this operation alone is {largest}). Propose it in several smaller "
        "steps, or make the body smaller"
    )


def _pod_specs(value, path: str, out: list) -> None:
    if isinstance(value, dict):
        if any(isinstance(value.get(g), list) and any(isinstance(c, dict) for c in value[g]) for g in _CONTAINER_GROUPS):
            out.append((path or "body", value))
            return
        for key, item in value.items():
            _pod_specs(item, f"{path}.{key}" if path else str(key), out)
    elif isinstance(value, list):
        for i, item in enumerate(value):
            _pod_specs(item, f"{path}[{i}]", out)


def _executes_raw(op: dict) -> dict | None:
    """What of a write's body runs somewhere or decides what may be reached, taken out of the body as it is: every pod
    spec's containers (image, command, args, env, security context, mounts, hooks, exec probes) and the pod-level
    fields beside them (volumes, the node's namespaces, the ServiceAccount), RBAC rules and subjects, webhooks."""
    body = op.get("body")
    if op["verb"] not in ("create", "update", "patch") or body is None or _is_core(op, "Secret"):
        return None
    out: dict = {}
    specs: list = []
    if isinstance(body, list):
        for i, step in enumerate(body):
            if isinstance(step, dict) and "value" in step:
                _pod_specs(step["value"], f"body[{i}] {step.get('path')}", specs)
    else:
        _pod_specs(body, "", specs)
    shown_specs = []
    for path, spec in specs:
        entry: dict = {"at": path}
        for group in _CONTAINER_GROUPS:
            if isinstance(spec.get(group), list):
                entry[group] = [
                    {**{k: c[k] for k in _CONTAINER_FIELDS if k in c}, **{k: c[k] for k in _PROBES if isinstance(c.get(k), dict) and "exec" in c[k]}}
                    if isinstance(c, dict) else c
                    for c in spec[group]
                ]
        entry.update({k: spec[k] for k in _POD_FIELDS if k in spec})
        shown_specs.append(entry)
    if shown_specs:
        out["pod_specs"] = shown_specs
    if isinstance(body, dict):
        group = (op.get("resource") or {}).get("group")
        if group == "rbac.authorization.k8s.io":
            out.update({k: body[k] for k in _RBAC_FIELDS if k in body})
        if group == "admissionregistration.k8s.io" and "webhooks" in body:
            out["webhooks"] = body["webhooks"]
    return out or None


def _walk_pairs(raw, shown, path: str, key, out: list) -> None:
    if isinstance(raw, dict) and isinstance(shown, dict):
        for k, item in raw.items():
            _walk_pairs(item, shown.get(k), f"{path}.{k}" if path else str(k), k, out)
    elif isinstance(raw, list) and isinstance(shown, list) and len(raw) == len(shown):
        for i, item in enumerate(raw):
            _walk_pairs(item, shown[i], f"{path}[{i}]", key, out)
    elif raw != shown:
        out.append((path, key))


def _altered_when_shown(op: dict) -> str | None:
    """Where scrubbing would change something `executes` lists (an image that is not a plain reference, a hostPath,
    an RBAC rule, a webhook's URL), or None. Such an operation is refused, like a command scrubbing would change."""
    raw = _executes_raw(op)
    if raw is None:
        return None
    differing: list = []
    _walk_pairs(raw, clean_value(raw), "", None, differing)
    return next((path for path, key in differing if key not in _MASKED_AS_SHOWN), None)


def executes(op: dict) -> dict | None:
    """`_executes_raw` as people are shown it, beside the body and never cut. `normalize` has refused any operation
    in which scrubbing would change it, except the fields that are masked by design (`_MASKED_AS_SHOWN`)."""
    raw = _executes_raw(op)
    return None if raw is None else clean_value(raw)


def display(op: dict) -> dict:
    """The operation as people and models may see it, whole: nothing is cut (`write.dry_run_operations` refuses a
    proposal that is too large to show). Never the source of what is executed.

    What runs is shown as it is: an exec's command and stdin, a proxied request's path, query and body, a pod
    template's command, args and env (`normalize` has refused any of these that scrubbing would change). What
    is data is masked: a Secret's values, and without a fingerprint (`[SET len<16]`), because they come from
    the request and a fingerprint of a requester's own value would let guesses be compared with a read's."""
    with without_fingerprints():
        return _display(op)


def _step_value(step: dict):
    """A JSON patch step's value as a read would show it where the step puts it: scrubbed under the name its path ends in
    (`/data/password` is the value of a key named like a secret)."""
    named = next((p for p in reversed(_pointer_parts(step)) if not p.isdigit() and p != "-"), None)
    return clean_value({named: step["value"]})[named] if named else clean_value(step["value"])


def _display(op: dict) -> dict:
    out = {k: op[k] for k in ("verb", "apiVersion", "kind", "namespace", "name", "subresource", "patch_type", "options", "container", "method", "path", "port", "scheme", "copy", "unchecked") if k in op}
    if "payload" in op:
        out["payload"] = op["payload"]
    if "query" in op:
        out["query"] = op["query"]
    if "command" in op:
        out["command"] = list(op["command"])
    if "stdin" in op:
        out["stdin"] = op["stdin"]
    if "body" in op and op["verb"] == "proxy":
        out["body"] = op["body"]
    elif "body" in op:
        body, is_secret = op["body"], op["kind"] == "Secret" and not op.get("subresource")
        if isinstance(body, list) and op.get("patch_type") == "json":
            shown = [
                {**clean_value({k: v for k, v in step.items() if k != "value"}), **({"value": _mask_all(step["value"]) if is_secret else _step_value(step)} if "value" in step else {})}
                for step in body
            ]
        elif is_secret:
            shown = clean(None, {k: v for k, v in body.items() if k not in ("data", "stringData")})
            for key, encoded in (("data", True), ("stringData", False)):
                if isinstance(body.get(key), dict):
                    refs = {k: v for k, v in body[key].items() if isinstance(v, dict) and SECRET_REF in v}
                    shown[key] = {**mask_values({k: v for k, v in body[key].items() if k not in refs}, encoded), **refs}
                elif key in body:
                    shown[key] = None if body[key] is None else mask(json.dumps(body[key]))
        else:
            shown = clean(None, body)
        out["body"] = shown
        runs = executes(op)
        if runs:
            out["executes"] = runs
    return out


def placeholder_refs(op: dict) -> dict:
    """The operation with every `$secretRef` replaced by text that says what will stand there. A dry run is sent
    with it: the API server checks the object's shape, and no Secret is read to propose a change."""

    def walk(value):
        if isinstance(value, dict):
            if SECRET_REF in value:
                ref = value[SECRET_REF]
                text = f"<value of Secret {ref['namespace']}/{ref['name']} key {ref['key']}>"
                return base64.b64encode(text.encode("utf-8")).decode("ascii") if ref.get("encoding") == "base64" else text
            return {key: walk(item) for key, item in value.items()}
        if isinstance(value, list):
            return [walk(item) for item in value]
        return value

    return {**op, "body": walk(op["body"])} if "body" in op and has_refs(op["body"]) else op


def _supplied(op: dict) -> list[str] | None:
    """The paths (as `diff` writes them) whose values the request itself supplies; None when that is the whole
    object (a create, an update, a JSON patch of the root)."""
    body = op.get("body")
    if op["verb"] != "patch":
        return None
    paths: list[str] = []
    if isinstance(body, list):
        for step in body:
            parts = [p.replace("~1", "/").replace("~0", "~") for p in str(step.get("path") or "").split("/")[1:]]
            if not parts or parts == [""]:
                return None
            head = []
            for part in parts:
                if part.isdigit() or part == "-":  # a list position: everything below the list counts
                    break
                head.append(part)
            if not head:
                return None
            paths.append(".".join(head))
    else:
        def walk(value, path):
            if isinstance(value, dict) and value and SECRET_REF not in value:
                for key, item in value.items():
                    walk(item, f"{path}.{key}" if path else str(key))
            elif isinstance(value, list) and value:
                paths.append(path)
            else:
                paths.append(path)

        walk(body, "")
    # A Secret's stringData is answered as data.
    return paths + ["data" + p[len("stringData"):] for p in paths if p == "stringData" or p.startswith("stringData.")]


def settle_diff(changes: dict, op: dict) -> dict:
    """A dry run's diff without what only the missing fingerprints make look changed. The dry run's answer is
    masked without fingerprints (see `display`), so every masked value in it reads `[SET ...]`, also the ones
    the request did not touch; those entries are dropped, and what the request does set stays as `[SET ...]`
    whether or not it equals the value before (which a fingerprint, or a missing entry, would give away)."""
    supplied = _supplied(op)
    if supplied is None:
        return changes
    kept = [
        c for c in changes["changes"]
        if not (isinstance(c.get("after"), str) and SET_PREFIX in c["after"])
        or any(c["path"] == p or c["path"].startswith(p + ".") or c["path"].startswith(p + "[") for p in supplied)
    ]
    return {**changes, "changes": kept}


_POD_SPEC_AT = {
    "Pod": ("spec",), "Deployment": ("spec", "template", "spec"), "StatefulSet": ("spec", "template", "spec"),
    "DaemonSet": ("spec", "template", "spec"), "ReplicaSet": ("spec", "template", "spec"), "Job": ("spec", "template", "spec"),
    "CronJob": ("spec", "jobTemplate", "spec", "template", "spec"),
}
_TEMPLATE_WORDS = {
    "privileged": "it runs a privileged container", "hostPath": "it mounts a path of the node (hostPath)",
    "hostNetwork": "it uses the node's network", "hostPID": "it shares the node's process namespace", "hostIPC": "it shares the node's IPC namespace",
    "serviceAccountName": "it sets the ServiceAccount the pods run as", "serviceAccount": "it sets the ServiceAccount the pods run as", "secretKeyRef": "it reads a Secret", "secretRef": "it reads a Secret",
    "secretName": "it mounts a Secret", "imagePullSecrets": "it uses an image pull Secret",
}


# The Linux capabilities a container may add under the baseline Pod Security Standard: any other reaches beyond it.
_BASELINE_CAPABILITIES = frozenset({
    "AUDIT_WRITE", "CHOWN", "DAC_OVERRIDE", "FOWNER", "FSETID", "KILL", "MKNOD", "NET_BIND_SERVICE", "SETFCAP", "SETGID", "SETPCAP",
    "SETUID", "SYS_CHROOT",
})


def _strong_capabilities(value) -> list[str]:
    """The Linux capabilities outside the baseline that a pod spec, or any part of one, adds to a container."""
    if isinstance(value, list):
        return [name for item in value for name in _strong_capabilities(item)]
    if not isinstance(value, dict):
        return []
    held = value.get("capabilities")
    added = held.get("add") if isinstance(held, dict) else None
    names = [str(name).upper().removeprefix("CAP_") for name in (added if isinstance(added, list) else [added] if isinstance(added, str) else [])]
    return [name for name in names if name not in _BASELINE_CAPABILITIES] + [name for item in value.values() for name in _strong_capabilities(item)]


def _capability_reason(value) -> list[str]:
    names = list(dict.fromkeys(_strong_capabilities(value)))
    return [f"it adds Linux capabilities to a container ({', '.join(names)})"] if names else []


def _placed_value(step: dict):
    """What a JSON patch step writes, inside the fields its path names (positions in a list left out)."""
    value = step.get("value") if step.get("op") != "remove" else None
    for part in reversed(_pointer_parts(step)):
        value = value if part == "-" or part.isdigit() else {part: value}
    return value


def _written_pod_specs(op: dict) -> list[dict]:
    """The pod specs a write's body carries, whole or in part: where the kind keeps its own (`spec.template.spec` for a
    kind not listed, which is where a ReplicationController and the custom workloads have it), and anywhere else a
    mapping holds containers."""
    body = op.get("body")
    if not isinstance(body, dict) or _is_core(op, "Secret"):
        return []
    spec = body
    for key in _POD_SPEC_AT.get(op["kind"], ("spec", "template", "spec")):
        spec = spec.get(key) if isinstance(spec, dict) else None
    found: list = []
    _pod_specs(body, "", found)
    return [*([spec] if isinstance(spec, dict) else []), *(s for _, s in found if s is not spec)]


def _patches_a_pod_spec(op: dict) -> bool:
    """Whether a JSON patch writes into a pod template: one of a kind that has one, or of any other kind with a step that
    points into one or carries one."""
    if op["kind"] in _POD_SPEC_AT:
        return True
    if _is_core(op, "Secret"):
        return False
    found: list = []
    for step in op["body"]:
        parts = _pointer_parts(step)
        if "template" in parts or any(group in parts for group in _CONTAINER_GROUPS):
            return True
        _pod_specs(step.get("value"), "", found)
    return bool(found)


def _projects_a_secret(op: dict) -> bool:
    """Whether a JSON patch adds a Secret to a projected volume: a source `{"secret": {...}}`, which has none of the
    words (`secretName`, `secretRef`) the other ways to reach one have."""
    def sources(value) -> bool:
        if isinstance(value, dict):
            return any(isinstance(s, dict) and "secret" in s for s in (value.get("sources") if isinstance(value.get("sources"), list) else [])) or any(sources(v) for v in value.values())
        return isinstance(value, list) and any(sources(v) for v in value)

    for step in op["body"]:
        parts, value = _pointer_parts(step), step.get("value")
        if sources({parts[-1]: value} if parts else value):
            return True
        if "sources" in parts and step.get("op") != "remove" and ("secret" in parts or (isinstance(value, dict) and "secret" in value)):
            return True
    return False


def template_facts(op: dict, current: dict | None = None) -> dict:
    """What a write to a pod template (a Pod, a workload's, or that of any other kind that carries one: a
    ReplicationController, a Rollout) adds to its rating: `{"reasons", "touches_secrets"}`. A privileged container, the node's filesystem, network or
    process namespaces, another ServiceAccount, or a Secret mounted or read into the environment each make it at
    least `high`: whoever gets the pod gets what it can reach. An ephemeral container that targets a container, or
    is added to a pod (`current`, read sanitized) that shares its process namespace, can read the other
    containers' environment and mounted Secrets. A token request issues a credential and a certificate approval
    lets a certificate be signed: both touch secrets."""
    reasons: list[str] = []
    secrets = False
    body = op.get("body")
    if op["verb"] in ("create", "update", "patch") and op.get("subresource") in (None, "ephemeralcontainers"):
        if isinstance(body, dict):
            for spec in _written_pod_specs(op):
                containers = [c for group in ("containers", "initContainers", "ephemeralContainers") for c in spec.get(group) or [] if isinstance(c, dict)]
                if any((c.get("securityContext") or {}).get("privileged") is True for c in containers):
                    reasons.append(_TEMPLATE_WORDS["privileged"])
                reasons += _capability_reason(containers)
                reasons += [_TEMPLATE_WORDS[key] for key in ("hostNetwork", "hostPID", "hostIPC") if spec.get(key) is True]
                if any(isinstance(v, dict) and "hostPath" in v for v in spec.get("volumes") or []):
                    reasons.append(_TEMPLATE_WORDS["hostPath"])
                if "serviceAccountName" in spec or "serviceAccount" in spec:
                    reasons.append(_TEMPLATE_WORDS["serviceAccountName"])
                if pod_secret_refs(spec) or spec.get("imagePullSecrets"):
                    secrets = True
                    reasons.append("it mounts or reads a Secret")
            reasons = list(dict.fromkeys(reasons))
        elif isinstance(body, list) and _patches_a_pod_spec(op):  # a JSON patch: judged by the words in its paths and values
            text = json.dumps(body)
            # "serviceAccount" only as a field of its own: "serviceAccountToken" is a volume source.
            exact = {"privileged": r'"privileged": true|/privileged', "serviceAccount": r'["/]serviceAccount["/]'}
            found = [word for word in _TEMPLATE_WORDS if re.search(exact.get(word, word), text)]
            reasons += list(dict.fromkeys(_TEMPLATE_WORDS[word] for word in found))
            reasons += _capability_reason([_placed_value(step) for step in body])
            secrets = any("ecret" in word for word in found)
            if _projects_a_secret(op):
                secrets = True
                reasons.append(_TEMPLATE_WORDS["secretName"])
                reasons = list(dict.fromkeys(reasons))
    if op["verb"] in ("update", "patch") and _is_pod(op) and op.get("subresource") == "ephemeralcontainers":
        current_spec = (current or {}).get("spec") if isinstance(current, dict) else None
        shared = isinstance(current_spec, dict) and current_spec.get("shareProcessNamespace") is True
        if "targetContainerName" in json.dumps(body) or shared:
            secrets = True
            reasons.append("it shares the processes of the pod's containers, whose environment and mounted Secrets it can read")
    issues = op.get("subresource") == "token" and op["kind"] == "ServiceAccount" and not op["resource"]["group"]
    touches_secrets = secrets or (op["kind"] == "Secret" and not op["resource"]["group"]) or has_refs(body) or issues or approves_certificate(op)
    return {"reasons": reasons, "touches_secrets": touches_secrets}


def _is_pod(op: dict) -> bool:
    return op["kind"] == "Pod" and not op["resource"]["group"]


def approves_certificate(op: dict) -> bool:
    """Whether a write to a CertificateSigningRequest's `approval` subresource sets an `Approved` condition (a
    merge, strategic or apply body, an update's object, or a JSON patch value)."""
    if op["verb"] not in ("update", "patch") or op["kind"] != "CertificateSigningRequest" or op.get("subresource") != "approval":
        return False

    def approved(value) -> bool:
        if isinstance(value, dict):
            if value.get("type") == "Approved" and value.get("status") in (None, "True"):
                return True
            return any(approved(v) for v in value.values())
        if isinstance(value, list):
            return any(approved(v) for v in value)
        return False

    def other_conditions(value) -> bool:
        # Conditions that provably are not an approval: Denied or Failed ones only.
        if isinstance(value, dict) and "conditions" in value and set(value) <= {"conditions"}:
            value = value["conditions"]
        items = value if isinstance(value, list) else [value]
        return all(isinstance(c, dict) and c.get("type") in ("Denied", "Failed") for c in items)

    body = op.get("body")
    if not isinstance(body, list):
        return approved(body)
    # A JSON patch is judged fail-closed: a step whose value holds an Approved condition counts wherever it
    # points; a step that is not a well-formed pointer outside /status, and does not provably write Denied or
    # Failed conditions (a scalar written into a condition's field, a removal, a whole-document write), counts.
    for step in body:
        if not isinstance(step, dict):
            return True
        value = step.get("value")
        if approved(value):
            return True
        name = step.get("op")
        if name not in ("add", "replace", "remove", "move", "copy", "test"):
            return True
        if name == "test":
            continue
        pointers = [step.get("path"), *([step["from"]] if name in ("move", "copy") else [])]
        outside = all(isinstance(p, str) and p.startswith("/") and p[1:].split("/", 1)[0] not in ("status", "") for p in pointers)
        # Only add and replace write their value; a move, copy or removal under /status counts whatever value it carries.
        if not outside and (name in ("move", "copy", "remove") or not other_conditions(value)):
            return True
    return False


def _mask_all(value):
    if isinstance(value, dict) and SECRET_REF in value:
        return value
    if isinstance(value, dict):
        return {k: (v if isinstance(v, dict) and SECRET_REF in v else _mask_all(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [_mask_all(v) for v in value]
    return mask(value if isinstance(value, str) else json.dumps(value))


_VOLATILE_META = ("resourceVersion", "generation", "managedFields", "creationTimestamp", "uid", "selfLink", "deletionTimestamp", "deletionGracePeriodSeconds")


def _stable(obj: dict) -> dict:
    out = {k: v for k, v in obj.items() if k != "status"}
    if isinstance(out.get("metadata"), dict):
        out["metadata"] = {k: v for k, v in out["metadata"].items() if k not in _VOLATILE_META}
    return out


def fingerprint(obj: dict) -> str:
    """What stands for an object's content where the kind has no `metadata.generation` (a ConfigMap, a Secret,
    RBAC): a keyed fingerprint (as `client.mask`, so nobody can test a guess of the content against it) of the
    sanitized object without its status and the metadata the API server keeps moving."""
    content = json.dumps(_stable(obj), sort_keys=True, default=str).encode("utf-8")
    return hmac.new(sealing.fingerprint_key(), content, hashlib.sha256).hexdigest()[:16]


def _leaves(value, path: str, out: dict) -> None:
    if isinstance(value, dict) and value:
        for key, item in value.items():
            _leaves(item, f"{path}.{key}" if path else str(key), out)
    elif isinstance(value, list) and value:
        named = all(isinstance(item, dict) and isinstance(item.get("name"), str) for item in value)
        for i, item in enumerate(value):
            _leaves(item, f"{path}[{item['name']}]" if named else f"{path}[{i}]", out)
    else:
        out[path] = value


_RUNS_PATH = re.compile(
    r"(?:^|[.\[])(?:containers|initContainers|ephemeralContainers|volumes|hostNetwork|hostPID|hostIPC|serviceAccountName|serviceAccount|"
    r"securityContext|rules|subjects|roleRef|webhooks|aggregationRule)(?:$|[.\[])"
)


def diff(before: dict | None, after: dict | None, limit: int | None = 60, chars: int | None = 300) -> dict:
    """What an operation changes, from the sanitized object before it and the dry run's answer: one entry per
    field that differs, status and server-kept metadata left out. A proposal, which also shows the operation whole and
    has a size limit, lists the first `limit` with values of at most `chars` characters (None: all of it)."""
    def shown(value):
        return bounded(value, chars) if chars is not None and isinstance(value, str) else value

    a, b = {}, {}
    _leaves(_stable(before or {}), "", a)
    _leaves(_stable(after or {}), "", b)
    changes = []
    for path in sorted(set(a) | set(b)):
        if not path or a.get(path, ...) == b.get(path, ...):  # "" is an empty object as a whole (a create's before)
            continue
        entry: dict = {"path": path}
        if path in a:
            entry["before"] = shown(a[path])
        if path in b:
            entry["after"] = shown(b[path])
        changes.append(entry)
    # What runs, and what it may reach, first: when there are more changes than are listed, those are not the ones left out.
    changes.sort(key=lambda c: not _RUNS_PATH.search(c["path"]))
    return {"changes": changes[:limit], "more": max(0, len(changes) - limit) if limit is not None else 0}


# ---------------------------------------------------------------- state, and the calls themselves


def identity(obj: dict) -> dict:
    meta = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
    out = {k: meta.get(k) for k in ("namespace", "name", "uid", "generation") if meta.get(k) is not None}
    if obj.get("kind"):
        out["kind"] = obj["kind"]
    return out


async def observe(kube, op: dict) -> tuple[dict, dict | None]:
    """The operation's target as it is now: `(state, object)`. `state` is what a proposal records and an approval
    is later checked against (`exists`, `uid`, `generation` or `fingerprint`; for a deletecollection, the
    objects its selector matches); `object` is the sanitized object, for the diff. A get of a non-resource path has no
    object: nothing to compare."""
    if op["verb"] == "get":
        return {"exists": None}, None
    kind = kind_of({**op, "subresource": None})
    if op["verb"] == "deletecollection":
        options = op.get("options") or {}
        # Every match, paginated: the approval is of this set, so it is recorded whole (the first of them by
        # name, all of them as a digest of their uids) and compared whole when it is applied.
        items = await kube.list_clean(kind, op.get("namespace"), options.get("labelSelector"), options.get("fieldSelector"), max_items=MAX_COLLECTION)
        matched = [{k: (item.get("metadata") or {}).get(k) for k in ("namespace", "name", "uid") if (item.get("metadata") or {}).get(k)} for item in items]
        uids = hashlib.sha256("\n".join(sorted(str(m.get("uid")) for m in matched)).encode("utf-8")).hexdigest()
        return {"matched": matched[:MAX_MATCHED], "count": len(matched), "uids": uids, "incomplete": bool(getattr(items, "incomplete", False))}, None
    if not op.get("name"):
        return {"exists": None}, None
    try:
        obj = await kube.get_clean(kind, op["name"], op.get("namespace"))
    except Exception as exc:  # noqa: BLE001 — only "not there" is an answer; anything else is the caller's
        if api_status(exc) != 404:
            raise
        return {"exists": False}, None
    meta = obj.get("metadata") or {}
    state = {"exists": True, "uid": meta.get("uid"), "deleting": bool(meta.get("deletionTimestamp"))}
    # Labels, annotations, owners and finalizers change neither uid nor generation. A first attempt does not
    # treat that as drift, except for what the write itself replaces or names by position; a retried one does, to be sure
    # nothing of its own was sent before.
    state["metadata"] = fingerprint({"metadata": {k: meta.get(k) for k in _WRITABLE_META}})
    if replaced := overwritten_metadata(op):
        state["replaced_metadata"] = fingerprint({"metadata": {k: meta.get(k) for k in replaced}})
    if items := _status_items(op, obj):
        state["status_items"] = fingerprint({"items": items})
    if meta.get("generation") is not None:
        state["generation"] = meta["generation"]
    else:
        state["fingerprint"] = fingerprint(obj)
    return state, obj


def with_uid(op: dict, uid: str | None) -> dict:
    """The operation bound to the object that was approved, where the API has a way to say so: a delete's (and an
    eviction's) uid precondition, `metadata.uid` in an update or a merge, strategic or apply patch (immutable,
    so another object of the same name rejects it), a leading `test` step in a JSON patch. exec, attach and
    proxy have none."""
    if not uid:
        return op
    verb, sub, body = op["verb"], op.get("subresource"), op.get("body")
    if verb == "delete":
        options = dict(op.get("options") or {})
        options["preconditions"] = {"uid": uid, **(options.get("preconditions") or {})}
        return {**op, "options": options}
    if verb == "create" and sub == "eviction" and isinstance(body, dict):
        delete_options = dict(body.get("deleteOptions") or {})
        delete_options["preconditions"] = {"uid": uid, **(delete_options.get("preconditions") or {})}
        return {**op, "body": {**body, "deleteOptions": delete_options}}
    if verb == "patch" and op.get("patch_type") == "json" and isinstance(body, list):
        # On a subresource too (status, scale, resize): the step is checked against the object the
        # subresource belongs to (seen on kind: 422 on a custom resource's status and scale, and on pods/resize).
        return {**op, "body": [{"op": "test", "path": "/metadata/uid", "value": uid}, *body]}
    if verb in ("update", "patch") and isinstance(body, dict) and sub in (None, "scale", "status", "resize"):
        return {**op, "body": {**body, "metadata": {"uid": uid, **(body.get("metadata") or {})}}}
    return op


class Replaced(RuntimeError):
    """The target is no longer the object that was approved (another uid, or gone)."""


async def bind(kube, op: dict, uid: str | None) -> dict:
    """`with_uid`, plus the one case it cannot cover alone. A custom resource's `status` and `scale` handlers
    ignore `metadata.uid` in a merge, strategic or apply patch and in an update (seen on kind), so nothing in the
    request ties it to the approved object. There the object is read first: another uid is `Replaced`, and the
    request carries the `metadata.resourceVersion` of that read, which the server does check (409), so an
    object replaced between the read and the write is refused as well."""
    bound = with_uid(op, uid)
    body = bound.get("body")
    custom = op["resource"]["group"] not in discovery.BUILTIN_GROUPS
    if not uid or not custom or op.get("subresource") not in ("status", "scale") or op["verb"] not in ("update", "patch") or not isinstance(body, dict):
        return bound
    try:
        current = await kube.get_clean(kind_of({**op, "subresource": None}), op["name"], op.get("namespace"))
    except Exception as exc:  # noqa: BLE001
        if api_status(exc) == 404:
            raise Replaced(f"{op['kind']} {op.get('name')} no longer exists") from None
        raise
    meta = current.get("metadata") or {}
    if meta.get("uid") != uid:
        raise Replaced(f"{op['kind']} {op.get('name')} was deleted and created again since this was approved (another uid)")
    return {**bound, "body": {**body, "metadata": {"resourceVersion": meta.get("resourceVersion"), **(body.get("metadata") or {})}}}


async def resolve_refs(kube, op: dict) -> tuple[dict, list[str]]:
    """`(operation with every $secretRef replaced by its value, the values)`. Only for the call that executes
    an approved operation; the values go into that call's `scrub` and nowhere else."""
    values: list[str] = []

    async def walk(value):
        if isinstance(value, dict):
            if SECRET_REF in value:
                ref = value[SECRET_REF]
                text = await kube.secret_value(ref["namespace"], ref["name"], ref["key"])
                values.append(text)
                if ref.get("encoding") == "base64":
                    return base64.b64encode(text.encode("utf-8")).decode("ascii")
                return text
            return {key: await walk(item) for key, item in value.items()}
        if isinstance(value, list):
            return [await walk(item) for item in value]
        return value

    if "body" not in op or not has_refs(op["body"]):
        return op, values
    return {**op, "body": await walk(op["body"])}, values


async def execute(kube, op: dict, dry_run: bool, scrub: tuple = ()) -> dict:
    """Send one operation (its `$secretRef`s already resolved) and return the client's sanitized answer."""
    if op["verb"] == "get":
        if dry_run:
            raise NotDryRunnable("a get of a non-resource path has no dry run")
        return await kube.raw_get_any(op["path"], op.get("query"), (op.get("options") or {}).get("maxBytes"), scrub=scrub)
    kind, verb = kind_of(op), op["verb"]
    namespace, name, sub, options = op.get("namespace"), op.get("name"), op.get("subresource"), op.get("options") or {}
    if dry_run and not_dry_runnable(op):
        raise NotDryRunnable(not_dry_runnable(op))
    if verb in CONNECT_VERBS:
        if dry_run:
            raise NotDryRunnable(f"{verb} has no dry run")
        if verb == "portforward":
            return await kube.port_forward(namespace, name, op["port"], op.get("payload"), options.get("timeoutSeconds"), options.get("maxBytes"), scrub=scrub)
        if verb == "proxy":
            return await kube.proxy(kind, name, namespace, op.get("path"), op.get("method") or "GET", op.get("query"), op.get("body"),
                                    op.get("port"), op.get("scheme"), options.get("maxBytes"), scrub=scrub)
        common = {"container": op.get("container"), "stdin": op.get("stdin"), "timeout_seconds": options.get("timeoutSeconds"),
                  "max_output_bytes": options.get("maxOutputBytes"), "scrub": scrub}
        if verb == "exec":
            return await kube.exec(namespace, name, op["command"], **common)
        return await kube.attach(namespace, name, **common)
    manager = options.get("fieldManager")
    # A dry-run apply is always forced: an unforced one conflicts only when another manager's value differs from the
    # one sent, which would answer a guess of that value. The approved write keeps what the request said.
    force = True if dry_run and op.get("patch_type") == "apply" else options.get("force")
    if verb == "create" and sub == "eviction" and dry_run and isinstance(op.get("body"), dict):
        # An eviction is a delete: its dry run is read from the DeleteOptions it carries as well.
        op = {**op, "body": {**op["body"], "deleteOptions": {**(op["body"].get("deleteOptions") or {}), "dryRun": ["All"]}}}
    if verb == "create":
        return await kube.create(kind, namespace, op["body"], dry_run, sub, name if sub else None, manager, scrub=scrub)
    if verb == "update":
        return await kube.update(kind, name, namespace, op["body"], dry_run, sub, manager, scrub=scrub)
    if verb == "patch":
        return await kube.patch_clean(kind, name, namespace, op["body"], PATCH_TYPES[op["patch_type"]], dry_run, sub, manager, force, scrub=scrub)
    delete_options = {k: v for k, v in options.items() if k in ("gracePeriodSeconds", "propagationPolicy", "preconditions")}
    if verb == "delete":
        return await kube.delete_clean(kind, name, namespace, dry_run, delete_options, scrub=scrub)
    if verb == "deletecollection":
        return await kube.delete_collection(kind, namespace, dry_run, options.get("labelSelector"), options.get("fieldSelector"), delete_options, scrub=scrub)
    raise ValueError(f"unknown verb {verb!r}")


async def delete_matched(kube, op: dict, matched: list[dict], scrub: tuple = ()) -> dict:
    """An approved deletecollection run as one delete per object its selector matched when it was proposed, each with
    that object's uid as a precondition, so that nothing matching only now is deleted. An object already gone (404) or
    replaced by another of its name (409, the uid differs) is skipped. A failure before any delete is raised as it
    is (nothing was deleted); one after some were deleted is raised without a status, saying how many were."""
    kind = kind_of({**op, "subresource": None})
    options = {k: v for k, v in (op.get("options") or {}).items() if k in ("gracePeriodSeconds", "propagationPolicy")}
    deleted, skipped = [], []
    for item in matched:
        try:
            raw = await kube.delete_clean(kind, item["name"], item.get("namespace") or op.get("namespace"), False,
                                          {**options, "preconditions": {"uid": item["uid"]}}, scrub=scrub)
        except Exception as exc:  # noqa: BLE001
            status = api_status(exc)
            if status in (404, 409):
                skipped.append({"name": item["name"], "why": "already gone" if status == 404 else "replaced by another object of that name"})
                continue
            if not deleted:
                raise
            raise RuntimeError(f"{len(deleted)} of {len(matched)} object(s) were deleted, then the delete of {item['name']} failed: {safe_error(exc, scrub)}") from None
        deleted.append(identity(raw) if isinstance(raw, dict) else {"name": item["name"]})
    return {"items": deleted, "skipped": skipped, "per_object": True}


def summarize(op: dict, raw) -> dict:
    """What an answer says in a few fields: enough for a result, never the whole object."""
    if op["verb"] == "portforward":
        return {k: raw.get(k) for k in ("output", "binary", "bytes_sent", "bytes_received", "truncated", "ended", "error", "timeout_seconds")}
    if op["verb"] == "get":
        return {k: raw[k] for k in ("json", "text", "binary", "bytes", "truncated") if k in raw}
    if op["verb"] in ("exec", "attach"):
        out = {k: raw.get(k) for k in ("exit_code", "stdout", "stderr", "truncated", "timed_out", "timeout_seconds")}
        if (op.get("copy") or {}).get("direction") == "from" and isinstance(out.get("stdout"), str) and ("\x00" in out["stdout"] or "\N{REPLACEMENT CHARACTER}" in out["stdout"]):
            # A binary file: what the stream decoded of it is not its content and could not be scrubbed reliably.
            out.update(stdout=None, binary=True)
        return out
    if op["verb"] == "proxy":
        return {k: raw.get(k) for k in ("body", "truncated", "http_status", "location") if k in ("body", "truncated") or raw.get(k)}
    if not isinstance(raw, dict):
        return {}
    out = identity(raw)
    if raw.get("kind") == "Status":
        out = {"kind": "Status", "status": raw.get("status"), **({"message": bounded(str(raw["message"]), 300)} if raw.get("message") else {})}
    if op["verb"] == "deletecollection" and isinstance(raw.get("items"), list):
        out["deleted"] = len(raw["items"])
        if raw.get("skipped"):
            out["skipped"] = raw["skipped"]
    if op.get("subresource") == "scale" and isinstance(raw.get("spec"), dict):
        out["replicas"] = raw["spec"].get("replicas")
    if is_review(op) and isinstance(raw.get("status"), dict):
        # The answer is the point of a review (allowed, authenticated, the user); the client has cleaned it.
        out["status"] = mask_credential_ids({"status": raw["status"]})["status"]
    if op.get("subresource") == "token" and isinstance(raw.get("status"), dict):
        out["token"] = raw["status"].get("token")
        out["expirationTimestamp"] = raw["status"].get("expirationTimestamp")
    return out
