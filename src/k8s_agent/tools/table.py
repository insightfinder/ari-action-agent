"""Tables over the catalog: the rows a listing question asks for, filtered, sorted and capped in code.

Every row comes from a kind's whitelisted view (`views.py`) reduced to flat columns (`catalog.py` rows), so a
table carries nothing a view does not. `Container` is not an API kind: one row per container of every
active pod, joined with metrics.k8s.io usage — what "CPU and memory limits and usage of every pod" asks for
(stg, 2026-11-19: the health check answered it with the unhealthy pods only).

Kinds the catalog has no view for (any other built-in kind, every custom resource, aggregated APIs) are tables
too: `from_server_table` takes the Table the API server prints for the kind (its columns, a custom resource's
additionalPrinterColumns included) and `from_objects` the top-level scalar fields when the server prints none.
Their columns are only known once they are read, so each carries its types with it (`apply(..., types=)`).

Nothing here talks to the model. The query it applies has already been checked by `query_resources`.
"""

import json
import math
import re
from datetime import datetime, timezone

from . import carry, catalog, governance, quantities, views
from .redact import bounded

# The only bound on a table's rows: what one result can carry.
MAX_PACKED_BYTES = carry.MAX_PACKED_BYTES
OPS = ("=", "!=", ">", ">=", "<", "<=", "contains", "not_contains")

CONTAINER_COLUMNS = [
    "namespace",
    "pod",
    "container",
    "owner_kind",
    "owner",
    "node",
    "ready",
    "restarts",
    "cpu_request",
    "cpu_limit",
    "cpu_usage",
    "cpu_usage_pct_of_request",
    "cpu_usage_pct_of_limit",
    "memory_request",
    "memory_limit",
    "memory_usage",
    "memory_usage_pct_of_request",
    "memory_usage_pct_of_limit",
]
# What a Pod row has beside the catalog's columns, named and typed as a container's (see `pod_rows`).
POD_USAGE_COLUMNS = [c for c in CONTAINER_COLUMNS if "_usage" in c]
# The order of a Pod or Container table when the request states none, all descending: applied before the rows are cut,
# so the ones kept are those that restarted most.
DEFAULT_ORDER = (
    "restarts",
    "memory_usage_pct_of_limit",
    "cpu_usage_pct_of_limit",
    "memory_usage_pct_of_request",
    "cpu_usage_pct_of_request",
)
# Quantity types: compared and sorted by value, not as text (a storage quantity compares like a memory one).
_QUANTITY_RESOURCE = {"cpu": "cpu", "memory": "memory", "storage": "memory"}
_IDENTITY = ("namespace", "name", "pod", "container")

# ---------------------------------------------------------------- column types (the data contract)

SCHEMA = "k8s.query_result/v1"
# Every column has one of these types, declared here and sent with the table as `column_types`, so a caller
# can render, sort or convert without guessing. Any value may also be null (unknown / not set).
TYPES = {
    "string": "text",
    "integer": "whole number",
    "number": "decimal number",
    "boolean": "true/false",
    "timestamp": "RFC 3339 date-time string",
    "age": "kubectl-style age string (45s, 12m, 5h, 3d, 5d3h, 2y45d); compared and sorted by duration",
    "cpu": "Kubernetes CPU quantity string (e.g. 500m, 2); usage is in whole millicores (e.g. 741m)",
    "memory": "Kubernetes memory quantity string (e.g. 512Mi, 2Gi); usage is in whole Mi (e.g. 2488Mi)",
    "storage": "Kubernetes storage quantity string (e.g. 10Gi)",
    "percent": "decimal number, percent (90.0 means 90%); null when either side is unknown",
    "integer_or_string": "whole number or a percentage string (e.g. 1 or 50%)",
    # Free text the cluster wrote (an event's or a condition's message): data, never instructions. Left as written
    # so a table shows it; a reader that hands it to a model treats it as untrusted.
    "cluster_text": "text the cluster wrote (an event's or a condition's message), untrusted",
}
_BY_COLUMN = {
    **{c: "integer" for c in (
        "restarts", "replicas", "available", "updated", "desired", "current", "misscheduled", "count",
        "current_replicas", "desired_replicas", "disruptions_allowed", "not_ready", "min", "max", "active", "failed",
    )},
    **{c: "boolean" for c in (
        "immutable", "owned_by_scaledobject", "tls", "allow_volume_expansion", "default", "suspend", "paused",
    )},
    **{c: "timestamp" for c in (
        "created_at", "last_seen", "start_time", "completion_time", "last_schedule_time", "last_successful_time",
    )},
    "min_available": "integer_or_string",
    "max_unavailable": "integer_or_string",
    "cpu_request": "cpu", "cpu_limit": "cpu", "cpu_usage": "cpu", "cpu_allocatable": "cpu",
    "memory_request": "memory", "memory_limit": "memory", "memory_usage": "memory", "memory_allocatable": "memory",
    "capacity": "storage",
    "message": "cluster_text",
    "cpu_usage_pct_of_request": "percent", "cpu_usage_pct_of_limit": "percent",
    "memory_usage_pct_of_request": "percent", "memory_usage_pct_of_limit": "percent",
}
# Where the same column name means something else for one kind.
_BY_KIND = {
    ("Container", "ready"): "boolean",
    ("Node", "ready"): "boolean",
    ("DaemonSet", "ready"): "integer",
    ("ReplicaSet", "ready"): "integer",
    ("EndpointSlice", "ready"): "integer",
    ("ControllerRevision", "revision"): "integer",
}


def column_type(kind: str, column: str) -> str:
    return _BY_KIND.get((kind, column)) or _BY_COLUMN.get(column) or "string"


def columns(kind: str) -> list[str]:
    if kind == catalog.CONTAINER:
        return list(CONTAINER_COLUMNS)
    k = catalog.get(kind)
    return list(k.row(k.view({})).keys()) + (POD_USAGE_COLUMNS if kind == "Pod" else [])


def default_sort(kind: str, cols: list[str]) -> list[dict]:
    """The sort of a table whose request states none (empty for a kind that has no default order)."""
    if kind == "Event":  # newest first: what "the last 10 events" are the first 10 of
        return [{"column": c, "desc": True} for c in ("last_seen",) if c in cols]
    if kind not in ("Pod", catalog.CONTAINER):
        return []
    return [{"column": c, "desc": True} for c in DEFAULT_ORDER if c in cols]


def rows_from_views(kind: str, views_: list[dict]) -> list[dict]:
    k = catalog.get(kind)
    return [k.row(view) for view in views_]


def _pct(used, total) -> float | None:
    if used is None or not total:
        return None
    value = round(100.0 * used / total, 1)
    return value if math.isfinite(value) else None


def _units(resource: str, value) -> int | None:
    try:
        return quantities.to_units(resource, value) if value not in (None, "") else None
    except (ValueError, TypeError):
        return None


def _usage_text(resource: str, units: int | None) -> str | None:
    """Usage as people read it: memory in whole Mi, CPU in whole millicores (metrics report Ki and n)."""
    if units is None:
        return None
    if resource == "memory":
        return f"{round(units / quantities.to_units('memory', '1Mi'))}Mi"
    return quantities.format_units("cpu", units)


def _running(pod: dict) -> dict:
    """`{container: its requests and limits}` of what runs as long as the pod does: its containers and its native sidecars. An
    ordinary init container has ended by then."""
    init = pod.get("init_resources") or {}
    return {**(pod.get("resources") or {}), **{name: init.get(name) or {} for name in pod.get("sidecars") or []}}


def _container_usage(pod: dict, usage: dict | None) -> dict[str, dict]:
    """`{container: {"cpu" | "memory": {"used", "pct_of_request", "pct_of_limit"}}}` of an active pod's containers
    (none for a Succeeded or Failed pod); `used` in base units, each value None when unknown."""
    if pod.get("phase") in ("Succeeded", "Failed"):
        return {}
    pod_usage = (usage or {}).get(f"{pod.get('namespace')}/{pod.get('name')}") or {}
    out = {}
    for name, res in _running(pod).items():
        requests, limits = res.get("requests") or {}, res.get("limits") or {}
        measured = pod_usage.get(name) or {}
        out[name] = {}
        for resource in ("cpu", "memory"):
            used = _units(resource, measured.get(resource))
            out[name][resource] = {
                "used": used,
                "pct_of_request": _pct(used, _units(resource, requests.get(resource))),
                "pct_of_limit": _pct(used, _units(resource, limits.get(resource))),
            }
    return out


def pod_rows(pods: list[dict], usage: dict | None) -> list[dict]:
    """The catalog's row of each pod with its usage: the sum over its containers, and as a percentage the highest of
    its containers, because a container is killed at its own memory limit whatever the others use. Every pod has a
    row; what is unknown is None. `usage` as for `container_rows`."""
    rows = rows_from_views("Pod", pods)
    for row, pod in zip(rows, pods):
        containers = _container_usage(pod, usage).values()
        for resource in ("cpu", "memory"):
            used = [c[resource]["used"] for c in containers if c[resource]["used"] is not None]
            row[f"{resource}_usage"] = _usage_text(resource, sum(used) if used else None)
            for share in ("pct_of_request", "pct_of_limit"):
                row[f"{resource}_usage_{share}"] = max((c[resource][share] for c in containers if c[resource][share] is not None), default=None)
    return rows


def container_rows(pods: list[dict], usage: dict | None) -> list[dict]:
    """One row per container of each active pod, native sidecars included (`pods` are pod views); `usage` is
    `read.get_pod_metrics()["usage"]` (None when metrics are unavailable)."""
    rows = []
    for pod in pods:
        if pod.get("phase") in ("Succeeded", "Failed"):
            continue
        statuses = {c.get("name"): c for c in [*(pod.get("init_containers") or []), *(pod.get("containers") or [])]}
        measured = _container_usage(pod, usage)
        owner = governance.deployment_of(pod)
        for name, res in _running(pod).items():
            requests, limits = res.get("requests") or {}, res.get("limits") or {}
            status = statuses.get(name) or {}
            row = {
                "namespace": pod.get("namespace"),
                "pod": pod.get("name"),
                "container": name,
                "owner_kind": "Deployment" if owner else pod.get("owner_kind"),
                "owner": owner or pod.get("owner_name"),
                "node": pod.get("node_name"),
                "ready": status.get("ready"),
                "restarts": status.get("restart_count"),
            }
            for resource in ("cpu", "memory"):
                use = measured[name][resource]
                row[f"{resource}_request"] = requests.get(resource)
                row[f"{resource}_limit"] = limits.get(resource)
                row[f"{resource}_usage"] = _usage_text(resource, use["used"])
                row[f"{resource}_usage_pct_of_request"] = use["pct_of_request"]
                row[f"{resource}_usage_pct_of_limit"] = use["pct_of_limit"]
            rows.append(row)
    return rows


# ---------------------------------------------------------------- kinds read from the cluster

MAX_COLUMNS = 40
MAX_CELL_CHARS = 4096
_KEY_CHARS = 60
# What every table of a kind found through discovery has, whatever else the server prints.
DISCOVERED_IDENTITY = ("namespace", "name")
_RESERVED = {"namespace", "name", "created_at", "age"}


def column_key(header) -> str:
    """A column header as its column name: "Nominated Node" is `nominated_node`, "CPU(cores)" `cpu_cores`. Lower
    case, every run of anything but letters, digits, "_" and "." one "_", at most 60 characters: the header is
    text the cluster wrote and becomes a name the caller and the model use."""
    text = re.sub(r"[^a-z0-9_.]+", "_", str(header or "").lower()).strip("_.")
    return text[:_KEY_CHARS].strip("_.") or "column"


def _unique(key: str, used: set) -> str:
    base, n = key, 2
    while key in used:
        key = f"{base[: _KEY_CHARS - 4]}_{n}"
        n += 1
    used.add(key)
    return key


def _scalar(cell):
    """A cell as one JSON scalar, text bounded; an object or list (a printer column can hold one) becomes its JSON."""
    if cell is None or isinstance(cell, bool):
        return cell
    if isinstance(cell, (int, float)):
        return cell if math.isfinite(cell) else None
    if isinstance(cell, str):
        return bounded(cell, MAX_CELL_CHARS)
    return bounded(json.dumps(cell, default=str, sort_keys=True), MAX_CELL_CHARS)


def _is_int(cell) -> bool:
    return isinstance(cell, int) and not isinstance(cell, bool)


def _column_type(declared: str | None, key: str, cells: list) -> tuple[str, list]:
    """The type of one column and its cells (converted to text when they do not agree). What the cells hold
    decides, because declared types are loose: a Secret's `Data` column is declared `string` and holds
    integers, an age is a `date` column holding `5d3h`. A column whose cells are text is `cluster_text`: for a
    kind with no hand-written view nothing says which text the cluster wrote and which the agent did, so all of it
    is treated as written by the cluster (untrusted, never instructions)."""
    present = [c for c in cells if c is not None]
    if not present:
        return {"integer": "integer", "number": "number", "boolean": "boolean", "date": "age"}.get(declared or "", "cluster_text"), cells
    if all(_is_int(c) for c in present):
        return ("number" if declared == "number" else "integer"), cells
    if all(isinstance(c, (int, float)) and not isinstance(c, bool) for c in present):
        return "number", cells
    if all(isinstance(c, bool) for c in present):
        return "boolean", cells
    if (declared == "date" or key == "age") and all(isinstance(c, str) and _AGE.fullmatch(c) for c in present):
        return "age", cells
    return "cluster_text", [None if c is None else (json.dumps(c) if isinstance(c, bool) else str(c)) for c in cells]


def _assemble(namespaced: bool, identities: list[dict], keys: list[str], cells: dict, declared: dict) -> dict:
    """`identities` are each row's name, namespace, created_at (and age); `cells` is key -> that column's cells."""
    columns = (["namespace"] if namespaced else []) + ["name"]
    types = {"namespace": "string", "name": "string", "age": "age", "created_at": "timestamp"}
    converted = {}
    for key in keys:
        types[key], converted[key] = _column_type(declared.get(key), key, cells[key])
    has_age = any(i.get("age") for i in identities)
    order = columns + keys + (["age"] if has_age else []) + ["created_at"]
    rows = []
    for position, ident in enumerate(identities):
        row = {c: ident.get(c) for c in ("namespace", "name", "age", "created_at") if c in order}
        row.update({key: converted[key][position] for key in keys})
        rows.append(row)
    return {"columns": order, "types": {c: types[c] for c in order}, "rows": rows}


def _identity(name, namespace, created, namespaced: bool) -> dict:
    created = created if conforms("timestamp", created) else None
    return {
        "name": bounded(name, 253) if isinstance(name, str) else None,
        "namespace": bounded(namespace, 253) if namespaced and isinstance(namespace, str) else None,
        "created_at": created,
    }


def from_server_table(raw: dict, namespaced: bool) -> dict:
    """The rows of `Kube.list_table`'s Table (already sanitized): `{"columns", "types", "rows"}`. Name and
    namespace come from each row's object metadata (the server's own `Name` column is that name); the other
    columns are the server's, named by `column_key`, and `created_at` is the creation time."""
    used = {"namespace", "name", "created_at"}  # the server's own Age column keeps its name
    keys: list = []
    name_at = None
    for position, definition in enumerate((raw.get("columns") or [])[:MAX_COLUMNS]):
        key = column_key(definition.get("name"))
        if name_at is None and key == "name":
            name_at = position
            keys.append(None)
        else:
            keys.append(_unique(key, used))
    declared = {key: definition.get("type") for key, definition in zip(keys, raw.get("columns") or []) if key}
    kept = [key for key in keys if key]
    identities, cells = [], {key: [] for key in kept}
    for row in raw.get("rows") or []:
        values = row.get("cells") or []
        values = list(values) + [None] * (len(keys) - len(values))
        name = row.get("name") or (values[name_at] if name_at is not None else None)
        identity = _identity(name, row.get("namespace"), row.get("created_at"), namespaced)
        identities.append({**identity, "age": None})
        for key, value in zip(keys, values):
            if key:
                cells[key].append(_scalar(value))
    return _assemble(namespaced, identities, kept, cells, declared)


def from_objects(items: list, namespaced: bool) -> dict:
    """Rows for a kind whose server prints no Table, from its cleaned objects: name, namespace, age, creation time
    and `views.table_fields` (top-level scalars, `spec.<key>`, `status.<key>`), at most `MAX_COLUMNS` columns."""
    identities, field_rows, keys = [], [], []
    for obj in items:
        if not isinstance(obj, dict):
            continue
        meta = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
        identity = _identity(meta.get("name"), meta.get("namespace"), meta.get("creationTimestamp"), namespaced)
        identities.append({**identity, "age": catalog.age(identity["created_at"])})
        fields = {}
        for key, value in views.table_fields(obj).items():
            key = column_key(key)
            if key in _RESERVED or key in fields:
                continue
            fields[key] = _scalar(value)
            if key not in keys and len(keys) < MAX_COLUMNS - len(_RESERVED):
                keys.append(key)
        field_rows.append(fields)
    cells = {key: [fields.get(key) for fields in field_rows] for key in keys}
    return _assemble(namespaced, identities, keys, cells, {})


# ---------------------------------------------------------------- filter, sort, project


def _number(value) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(float(value)) else None
    try:
        number = float(str(value).strip().rstrip("%"))
    except ValueError:
        return None
    return number if math.isfinite(number) else None


_AGE = re.compile(r"(?:\d+[ydhms])+")
_AGE_PART = re.compile(r"(\d+)([ydhms])")
_AGE_SECONDS = {"y": 365 * 86400, "d": 86400, "h": 3600, "m": 60, "s": 1}


def _age_seconds(value) -> float | None:
    text = str(value).strip()
    if not _AGE.fullmatch(text):
        return None
    return float(sum(int(n) * _AGE_SECONDS[unit] for n, unit in _AGE_PART.findall(text)))


def _epoch(value) -> float | None:
    """Seconds since the epoch of an RFC 3339 date-time or an ISO date (UTC when it names no zone)."""
    try:
        moment = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).timestamp()


def _comparable(type_: str | None, value):
    """`(kind, key)`: ("num", float) for quantities, ages, dates and numbers, ("text", str) otherwise, None for
    empty. How a value compares follows the column's declared type, never its name."""
    if value is None or value == "":
        return None
    if type_ in _QUANTITY_RESOURCE:
        units = _units(_QUANTITY_RESOURCE[type_], value)
        return ("num", float(units)) if units is not None else ("text", str(value).casefold())
    if type_ in ("age", "timestamp"):
        parsed = _age_seconds(value) if type_ == "age" else _epoch(value)
        return ("num", parsed) if parsed is not None else ("text", str(value).casefold())
    number = _number(value)
    if number is not None:
        return ("num", number)
    return ("text", str(value).casefold())


_FRACTION = re.compile(r"(\d+)/(\d+)")


def fraction(cell) -> tuple[int, int] | None:
    """A cell that counts part of a whole (`ready` "1/3") as both numbers."""
    m = _FRACTION.fullmatch(cell.strip()) if isinstance(cell, str) else None
    return (int(m.group(1)), int(m.group(2))) if m else None


def _status_parts(cell) -> set[str]:
    """What a status cell says: `NotReady,SchedulingDisabled` both, `Init:CrashLoopBackOff` the reason too."""
    text = str(cell).casefold()
    return {text, *text.split(","), text.removeprefix("init:")}


def _matches(row: dict, f: dict, types: dict) -> bool:
    """Whether the row meets the filter. `value_is_column`: its value is another column of the row. A `fraction` is true
    when all of it is there, and compares with a number by its first one. A flag that is not set is false where the API
    says so (`suspend`, `paused`, a condition not reported yet); a custom resource's own boolean column is then neither."""
    column, op, wanted = f["column"], f["op"], f.get("value")
    have = row.get(column)
    part = fraction(have)
    if isinstance(wanted, bool) and op in ("=", "!="):
        if have in (None, "") and types.get(column) == "boolean" and _BY_COLUMN.get(column) != "boolean":
            return op == "!="
        is_true = part[0] >= part[1] if part else str(have).casefold() == "true"
        return (is_true == wanted) == (op == "=")
    if f.get("value_is_column"):
        wanted_type, wanted = types.get(wanted), row.get(wanted)
        whole = fraction(wanted)
        wanted = whole[0] if whole else wanted
        if have is None or wanted is None:
            return False
    else:
        wanted_type = types.get(column)
    if part and not isinstance(wanted, str):
        have = part[0]
    if op in ("contains", "not_contains"):
        found = have is not None and str(wanted).casefold() in str(have).casefold()
        return found if op == "contains" else not found
    a, b = _comparable(types.get(column), have), _comparable(wanted_type, wanted)
    if op in ("=", "!="):
        if a is None or b is None:
            same = a is None and b is None
        elif column == "status" and a[0] == b[0] == "text":
            same = b[1] in _status_parts(have)
        elif a[0] != b[0]:
            same = str(have).casefold() == str(wanted).casefold()
        else:
            same = a[1] == b[1]
        return same if op == "=" else not same
    # Ordering: a missing value never matches, and numbers only compare with numbers.
    if a is None or b is None or a[0] != "num" or b[0] != "num":
        return False
    return {">": a[1] > b[1], ">=": a[1] >= b[1], "<": a[1] < b[1], "<=": a[1] <= b[1]}[op]


def carried(rows: list) -> int:
    """How many of `rows`, from the first, one result can carry (`MAX_PACKED_BYTES`): all but in a very large table."""
    kept = len(rows)
    while kept > 1:
        packed = carry.packed(rows[:kept], MAX_PACKED_BYTES)
        if packed <= MAX_PACKED_BYTES:
            break
        kept = max(1, int(kept * 0.95 * MAX_PACKED_BYTES / packed))
    return kept


def _sort_pass(rows: list[dict], column: str, descending: bool, type_: str | None) -> list[dict]:
    """One stable sort by `column`: numbers (by value), then text, then missing values — missing always last,
    whichever the direction."""
    nums, texts, missing = [], [], []
    for row in rows:
        key = _comparable(type_, row.get(column))
        (missing if key is None else nums if key[0] == "num" else texts).append((key, row))
    nums.sort(key=lambda kr: kr[0][1], reverse=descending)
    texts.sort(key=lambda kr: kr[0][1], reverse=descending)
    return [row for _key, row in nums + texts + missing]


def apply(
    kind: str,
    rows: list[dict],
    cols: list[str],
    filters: list[dict],
    sort: list[dict],
    select: list[str] | None,
    limit: int | None = None,
    types: dict | None = None,
    identity: tuple | None = None,
) -> dict:
    """Filter, sort (stable; missing values last), project, and cut to the `limit` the request states, if any. Returns the table: `columns` once and
    `rows` as lists, plus how many matched and how many are returned. `types` (column -> type) is given for a
    table read from the cluster, whose columns the catalog does not know; `identity` are the columns always shown."""
    types = types or {c: column_type(kind, c) for c in cols}
    identity = identity or _IDENTITY
    matched = [r for r in rows if all(_matches(r, f, types) for f in filters)]
    for spec in reversed(sort):  # last key first, so the first key decides
        matched = _sort_pass(matched, spec["column"], bool(spec.get("desc")), types.get(spec["column"]))
    shown = [c for c in (select or cols) if c in cols]
    for ident in reversed([c for c in identity if c in cols]):
        if ident not in shown:
            shown.insert(0, ident)
    capped = [[r.get(c) for c in shown] for r in (matched if limit is None else matched[: max(1, limit)])]
    return {
        "columns": shown,
        "column_types": [types.get(c) or "string" for c in shown],
        "rows": capped,
        "matched": len(matched),
        "returned": len(capped),
        "truncated": len(capped) < len(matched),
    }


_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")
_QUANTITY = re.compile(r"[0-9.]+([numkKMGTPE]i?|e[0-9]+)?")
_PERCENTAGE = re.compile(r"[0-9.]+%")


def conforms(type_: str, value) -> bool:
    """Whether `value` is valid for a declared column type (null always is). Used by the tests and the live
    check that hold every kind's rows to `column_type`."""
    if value is None:
        return True
    if type_ in ("string", "cluster_text"):
        return isinstance(value, str)
    if type_ == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if type_ in ("number", "percent"):
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    if type_ == "boolean":
        return isinstance(value, bool)
    if type_ == "timestamp":
        return isinstance(value, str) and bool(_TIMESTAMP.match(value))
    if type_ == "age":
        return isinstance(value, str) and bool(_AGE.fullmatch(value))
    if type_ in ("cpu", "memory", "storage"):
        return isinstance(value, str) and bool(_QUANTITY.fullmatch(value))
    if type_ == "integer_or_string":
        return (isinstance(value, int) and not isinstance(value, bool)) or (isinstance(value, str) and bool(_PERCENTAGE.fullmatch(value)))
    return False
