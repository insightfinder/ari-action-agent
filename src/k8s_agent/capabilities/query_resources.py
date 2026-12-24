"""Lists any kind the API server serves as a table: which objects, which columns, filtered, sorted, capped.
Read-only.

The model only proposes the query (kind, namespace, label selector, filters, sort, columns, limit); code
checks every part against the request and the live cluster before anything is read, and the result echoes
the query as applied plus whatever was ignored and why. A partial list presented as complete is the failure
this exists to prevent (stg, 2026-11-19: "list all pods with cpu and memory limit, usage for insightfinder"
got the unhealthy pods only), so:

- a namespace, label selector or filter value the request does not itself state is not applied (it would
  narrow the list on the model's guess); what was dropped is listed in `ignored`;
- a selection of columns counts only when the request asks for only some; mentioning one ("with their CPU usage") hides none;
- a kind the agent may not read (HTTP 403) or that the cluster does not serve is a gap, never an empty table;
- every row that matched is returned, unless the request states a limit or the table is larger than one result can carry
  (`table.carried`), which is said; pods and containers come with the most restarts first unless the request states an
  order, so rows that are cut are the least interesting ones.

Two sources of columns. The kinds in the catalog have hand-written views and columns (`catalog.py`). Every other
kind (the rest of the built-in API, any custom resource, an aggregated API, Secrets) is found through API
discovery and listed as the API server prints it, `kubectl get`'s columns (a custom resource's
additionalPrinterColumns included), typed from the Table; a server that prints none gets name, namespace, age
and the top-level scalar fields. Those columns are only known after the read, so filters, sort and columns are
checked against them then. A Secret is listed as a Secret always is: name, type and number of keys, never a
value.
"""

import asyncio
import difflib
import re

from common.capabilities_base import StepContext
from common.llm_json import extract

from ..stepkit import finish, options, refusal, request_only, request_text, scrubbed_errors, whole_text
from ..tools import catalog, discovery, read, table, table_filters

_SENTINEL = "QUERY_JSON:"
_SYSTEM = (
    "You turn a request to list or show Kubernetes objects into a table query. You only choose among the "
    "kinds and columns you are given and never invent a namespace, label, name or number the request does "
    "not state."
)


def _kinds_prompt() -> str:
    lines = []
    for kind in catalog.queryable():
        lines.append(f"- {kind}: {', '.join(table.columns(kind))}")
    return "\n".join(lines)


async def _extract(ctx: StepContext) -> dict:
    user_prompt = (
        f"{request_text(ctx)}"
        "Kinds you can list, with their columns:\n"
        f"{_kinds_prompt()}\n\n"
        "Use `Pod` for pods, also with their CPU/memory usage or usage as a % of request or limit. Use `Container` (one "
        "row per container of each running pod) only when the request asks per container, or for the CPU/memory "
        "requests or limits that are set (which ones have no limit, what the limits are). Any other kind the cluster "
        "serves (a custom resource, RBAC, ServiceAccounts, Secrets: their names, types and key counts only, never values) is listed too: give "
        "`kind` as the request names it (e.g. Certificate, certificates.cert-manager.io, rolebindings). Its "
        "columns are the ones `kubectl get` prints and are not known beforehand, so name a filter, sort or "
        "column only when the request states it, using the header `kubectl get` would show. For every kind, give a "
        "`sort` only when the request states an order (a ranking does: \"top 5 by restarts\", \"the 3 oldest\"), and "
        "`columns` only when it asks to see only certain columns (\"only the name and status\"): mentioning usage does not (code "
        "has its own default order).\n"
        f"End your response with a line reading exactly '{_SENTINEL}' followed by ONLY a JSON object:\n"
        '{"kind": "<a kind above, or any other kind the request names>", "namespace": "<namespace the request names, or null for all>", '
        '"label_selector": "<k=v[,k2=v2] exactly as written in the request, or null>", '
        '"filters": [{"column": "<column or header>", "op": "= | != | > | >= | < | <= | contains | not_contains", '
        '"value": "<see below>"}], '
        '"sort": [{"column": "<column or header>", "desc": true|false}] or [] when the request states no order, '
        '"columns": ["<column or header>", ...] or null for all (the usual case), "limit": <int the request states, or null>, '
        '"reasoning": "<one line>"}\n'
        "A filter's value is what the request says, unit included (\"1GB\", \"500 millicores\", \"10 minutes\", \"90%\"); code "
        "converts it. It can also be: null for a field that is not set (no memory limit: memory_limit = null); true or "
        "false for a yes/no column and for a pod's or workload's `ready` (not ready: ready = false; suspended: suspend = "
        "true); 0 for none or any (restarted at all: restarts > 0); the name of another column to compare the two in "
        "each row (usage above the request: memory_usage > memory_request; fewer available than wanted: available < "
        "replicas; fewer ready than desired: ready < desired). For a duration use the age or time column and the "
        "duration itself, > for older and < for newer (older than 10 minutes: created_at > \"10 minutes\"). A Pod's "
        "`status` is what `kubectl get pods` prints (Running, Completed, CrashLoopBackOff, OOMKilled, Error, "
        "Terminating), its `phase` is Pending, Running, Succeeded or Failed. Give every condition the request states as a "
        "filter."
    )
    raw = await ctx.tool("llm_complete")(ctx.config["llm"], _SYSTEM, user_prompt)
    try:
        return extract(raw, _SENTINEL)
    except RuntimeError:
        return {}


def _in_prompt(value, prompt: str) -> bool:
    text = str(value if value is not None else "").strip()
    return bool(text) and re.sub(r"\s+", " ", text).casefold() in re.sub(r"\s+", " ", prompt or "").casefold()


def _column(name, cols: list[str]) -> str | None:
    """The column `name` stands for: exactly, or by its header as `kubectl get` prints it ("Nominated Node")."""
    if not isinstance(name, str):
        return None
    return name if name in cols else (table.column_key(name) if table.column_key(name) in cols else None)


async def _find_kind(ctx: StepContext, asked) -> tuple[str | None, dict | None, dict | None]:
    """`(catalog kind, discovered kind, refusal)`: the catalog's own name for what was asked when it has one, else the
    kind API discovery serves under that name (a catalog kind named with its group, `deployments.apps`, is still the
    catalog's)."""
    name = asked.strip() if isinstance(asked, str) else ""
    kind = catalog.resolve(name)
    if kind or not name:
        return kind, None, None if kind else refusal(
            f"What to list is not clear ({asked!r} is not a kind this agent can list). Kinds: " + ", ".join(catalog.queryable()),
            kinds=catalog.queryable(),
        )
    try:
        found = await ctx.tool("resolve_kind")(name)
    except discovery.UnknownKind as exc:
        return None, None, refusal(f"{str(exc)[:300]}. Name the kind as the cluster serves it, with its group when several do (certificates.cert-manager.io).", kinds=catalog.queryable())
    except RuntimeError as exc:  # API discovery could not be read (not permitted, or unreachable)
        return None, None, refusal(f"What to list could not be looked up: {str(exc)[:300]}")
    mapped = catalog.by_resource(found["group"], found["plural"])
    if mapped:
        return mapped, None, None
    if "list" not in found["verbs"]:
        return None, None, refusal(f"The API server does not serve list for {found['name']} (it serves: {', '.join(found['verbs']) or 'nothing'}).")
    return None, found, None


# A request that states every namespace: the caller's default namespace does not narrow it. "-A" is kubectl's flag,
# case-sensitive and on its own.
_ALL_NAMESPACES = re.compile(
    r"(?i:\ball\s+(?:the\s+)?namespaces\b|--all-namespaces\b|\bevery\s+namespace\b|\bacross\s+(?:all\s+)?(?:the\s+)?(?:cluster|namespaces)\b"
    r"|\bcluster[\s-]?wide\b|所有命名空间|全部命名空间)|(?<![\w-])-A(?![\w-])"
)


async def _views(ctx: StepContext, kind: str, namespace: str | None, selector: str | None) -> tuple[list, dict | None]:
    """`(views, None)` of a catalog kind, or `([], discovered kind)` when the cluster serves it only in another version
    than the one the catalog reads: it is then listed as the API server prints it."""
    try:
        return await ctx.tool("list_views")(kind, namespace, selector), None
    except read.KindNotServed:
        k = catalog.get(kind)
        try:
            found = await ctx.tool("resolve_kind")(f"{k.plural}.{k.group}" if k.group else k.plural)
        except (discovery.UnknownKind, RuntimeError):
            found = None
        if found is None or found["api_version"] == k.api_version or "list" not in found["verbs"]:
            raise
        return [], found


@scrubbed_errors
async def run(ctx: StepContext) -> dict:
    ctx = request_only(ctx)
    # A read may take a namespace or a value the background states ("Namespace: shop"); it changes nothing.
    stated_in = whole_text(ctx)
    query = await _extract(ctx)
    kind, found, refused = await _find_kind(ctx, query.get("kind"))
    if refused:
        return refused
    ignored: list[str] = []
    notes: list[str] = []
    gaps: list[str] = []
    # A discovered kind's columns are known only once it is read; a catalog kind's are fixed.
    cols = table.columns(kind) if kind else []
    display = found["name"] if found else kind

    # ---- namespace: stated in the request, or the caller's default (options.namespace); never a model's guess.
    # The planner's `namespace` param is a model's reading of the request too: applied only when the request
    # states it, like the query's own.
    namespaced = found["namespaced"] if found else (kind == catalog.CONTAINER or catalog.get(kind).namespaced)
    namespace = None
    given = options(ctx).get("namespace")
    if namespaced:
        for candidate in (query.get("namespace"), ctx.params.get("namespace")):
            if not candidate or namespace:
                continue
            if table_filters.word_in(str(candidate), stated_in):
                namespace = str(candidate)
            elif f"namespace {candidate!r} (not stated in the request)" not in ignored:
                ignored.append(f"namespace {candidate!r} (not stated in the request)")
        if namespace is None and given and _ALL_NAMESPACES.search(ctx.prompt or ""):
            notes.append("every namespace, as the request asks; the caller's default namespace is not applied")
        elif namespace is None and given:
            namespace = str(given)
            notes.append(f"namespace {namespace} is the caller's default; the request names none")
        if namespace:
            names = await ctx.tool("namespace_names")()
            if names is not None and namespace not in names:
                close = difflib.get_close_matches(namespace, names, n=5, cutoff=0.6) or [
                    n for n in names if namespace.lower() in n.lower() or n.lower() in namespace.lower()
                ]
                return refusal(
                    f"Namespace {namespace!r} does not exist in this cluster."
                    + (f" Similar: {', '.join(close)}." if close else ""),
                    namespaces=names,
                )
            if names is None:
                notes.append("namespaces could not be listed (not permitted), so the namespace name was not checked")

    # ---- label selector: only as written in the request
    selector = query.get("label_selector")
    if selector and not (re.fullmatch(r"[\w./-]+(!?=[\w./-]*)?(,[\w./-]+(!?=[\w./-]*)?)*", str(selector)) and _in_prompt(selector, stated_in)):
        ignored.append(f"label selector {selector!r} (not written that way in the request)")
        selector = None

    # ---- limit
    limit = None
    raw_limit = query.get("limit")
    if isinstance(raw_limit, (int, float)) and not isinstance(raw_limit, bool) and raw_limit >= 1:
        if table_filters.limit_stated(raw_limit, ctx.prompt, display):
            limit = int(raw_limit)
        else:
            ignored.append(f"limit {raw_limit} (not stated in the request as how many to return)")
    if limit is None:  # "list 10 pods": the number is in the request, whether or not the model passed it on
        limit = table_filters.stated_count(ctx.prompt, display)
    # "the last 3 jobs", "the 5 newest pods": which ones the first rows have to be, when no other order is given.
    by_time = table_filters.time_order(ctx.prompt, display, limit) if limit else None

    # ---- read
    source, types, count, incomplete = "catalog", None, 0, False
    rows: list = []
    listed: list = []

    async def read_table() -> None:
        nonlocal source, cols, types, rows, count, incomplete
        listed = await ctx.tool("list_table")(found["plural"], found["api_version"], namespace, selector)
        source, cols, types, rows = listed["source"], listed["columns"], listed["types"], listed["rows"]
        count, incomplete = len(rows), listed["incomplete"]

    metrics: dict = {}
    try:
        if kind == "Pod":
            (listed, found), metrics = await asyncio.gather(_views(ctx, kind, namespace, selector), ctx.tool("get_pod_metrics")(namespace))
        elif not found and kind != catalog.CONTAINER:
            listed, found = await _views(ctx, kind, namespace, selector)
        if found:
            await read_table()
            if kind:
                notes.append(f"this cluster serves {display} as {found['api_version']}, not as {catalog.get(kind).api_version}")
            if source == "fields":
                notes.append(f"the API server prints no table for {display}: the rows show name, namespace, age and the top-level scalar fields of spec and status")
            else:
                notes.append(f"the columns are what the API server prints for {display}, as kubectl get -o wide shows them")
        elif kind == catalog.CONTAINER:
            listed, metrics = await asyncio.gather(ctx.tool("list_views")("Pod", namespace, selector), ctx.tool("get_pod_metrics")(namespace))
            count, incomplete = len(listed), getattr(listed, "incomplete", False)
            rows = table.container_rows(listed, metrics.get("usage"))
            notes.append("one row per container of each pod that is not Succeeded/Failed")
        else:
            count, incomplete = len(listed), getattr(listed, "incomplete", False)
            rows = table.pod_rows(listed, metrics.get("usage")) if kind == "Pod" else table.rows_from_views(kind, listed)
        if rows and not found and metrics.get("gap"):
            gaps.append(f"usage columns are empty: {metrics['gap']}")
    except (read.ReadForbidden, read.KindNotServed) as exc:
        gaps.append(str(exc))
        rows = []
        if found:
            cols, types = (["namespace"] if namespaced else []) + ["name"], None

    # ---- filters, sort, columns: checked against the columns the read found
    available = f"; columns: {', '.join(cols[:table.MAX_COLUMNS])}" if found else ""
    column_types = types or {c: table.column_type(display, c) for c in cols}
    filters = []
    for f in query.get("filters") or []:
        if not isinstance(f, dict):
            continue
        try:
            applied, note = table_filters.prepare(display, f, lambda name: _column(name, cols), column_types, rows, stated_in)
        except table_filters.NotApplied as exc:
            why = f"{exc}{available}" if _column(f.get("column"), cols) is None else str(exc)
            ignored.append(f"filter {f.get('column')} {f.get('op')} {f.get('value')!r} ({why})")
            continue
        filters.append(applied)
        if note:
            notes.append(note)
    sort = []
    for s in query.get("sort") or []:
        column = _column(s.get("column"), cols) if isinstance(s, dict) else None
        if column:
            sort.append({"column": column, "desc": bool(s.get("desc"))})
        elif isinstance(s, dict):
            ignored.append(f"sort {s.get('column')} (unknown column{available})")
    if not sort and by_time:
        column = next((c for c in ("last_seen", "created_at") if c in cols), None)
        sort = [{"column": column, "desc": by_time == "newest"}] if column else []
        if not column and kind != catalog.CONTAINER and len(listed) == len(rows) and all("created_at" in v for v in listed):
            # The kind's table has no time column: its rows are put in order here.
            order = sorted(range(len(rows)), key=lambda i: str(listed[i]["created_at"] or ""), reverse=by_time == "newest")
            rows = [rows[i] for i in order]
            notes.append(f"the rows are the {by_time} first, by creation time, which this table has no column for")
    # A discovered kind's columns are the server's own; the default orders are about the catalog's.
    sort = sort or (table.default_sort(display, cols) if display != "Event" or not found else [])
    select = []
    for name in query.get("columns") or []:
        column = _column(name, cols)
        if column:
            select.append(column)
        else:
            ignored.append(f"column {name} (unknown column{available})")
    if select and not table_filters.columns_stated(select, ctx.prompt, display):
        ignored.append(f"columns {', '.join(select)} (the request does not ask for only these; every column is returned)")
        select = []

    result = table.apply(
        display, rows, cols, filters, sort, select or None, limit, types=types,
        identity=table.DISCOVERED_IDENTITY if found else None,
    )
    kept = await asyncio.to_thread(table.carried, result["rows"])
    if kept < result["returned"]:
        result.update(rows=result["rows"][:kept], returned=kept, truncated=True)
        notes.append(f"the table is larger than one result can carry: its first {kept} rows are returned; narrow the query to see the rest")
    if incomplete:
        # The API had more than one read takes: `matched` counts only what was read.
        listed_kind = "Pod" if kind == catalog.CONTAINER else display
        gaps.append(f"the cluster has more {listed_kind} objects than one listing reads ({count}); rows and counts cover only those")
        result["truncated"] = True
    if not rows and not gaps:
        notes.append("nothing of this kind matched" + (f" in namespace {namespace}" if namespace else ""))
    return finish(
        {
            "table": {
                "schema": table.SCHEMA,
                "kind": display,
                "api_version": found["api_version"] if found else (None if kind == catalog.CONTAINER else catalog.get(kind).api_version),
                "source": source,
                "query": {
                    "namespace": namespace if namespaced else None,
                    "all_namespaces": namespaced and namespace is None,
                    "label_selector": selector,
                    "filters": filters,
                    "sort": sort,
                    "limit": limit,
                },
                "ignored": ignored,
                **result,
                "gaps": gaps,
                "notes": notes,
            }
        }
    )
