"""Lists any kind the API server serves as rows, for `query_resources`: the kinds the catalog has no view for.

`resolve_kind` turns what a request calls a kind into one API discovery serves (`discovery.py`); `list_table` reads
it through the client's sanitized `list_table` (the API server's own Table, or the objects when it prints none)
and returns the rows `table.py` filters and sorts. Both only read, and every answer has passed
`client.clean`, so a Secret's values are masked and credentials are scrubbed like everywhere else.

Nothing here limits which kinds can be listed (the caller decides that). A kind the API server does not
serve, one it serves without `list`, or a 403 is reported as what it is.
"""

import re

from . import discovery, table
from .client import PodText, api_status, get_client, safe_error
from .read import MAX_LISTED, KindNotServed, ReadForbidden, _retry, relisted


_KIND_NAME = re.compile(r"[A-Za-z][A-Za-z0-9._-]{0,62}")
_VERB = re.compile(r"[a-z]{1,30}")
_MAX_VERBS = 20


async def resolve_kind(name: str, api_version: str | None = None) -> dict:
    """The kind `name` means (a kind, plural, singular, short name, or `<name>.<group>`) as the facts a listing
    needs: `{name, api_version, group, version, plural, namespaced, verbs}`. `discovery.UnknownKind` when the API
    server serves nothing by that name, or several things and the name does not say which."""
    try:
        kind = await discovery.resolve(get_client(), name, api_version)
    except discovery.UnknownKind:
        raise
    except Exception as exc:  # noqa: BLE001
        if api_status(exc) == 403:
            raise ReadForbidden(f"not allowed to read API discovery ({safe_error(exc)})") from None
        raise RuntimeError(f"could not read API discovery: {safe_error(exc)}") from None
    # What discovery says (an aggregated API controls it) is bounded before it reaches a result, a note or a refusal.
    return {
        "name": kind.name if _KIND_NAME.fullmatch(kind.name or "") else kind.plural,
        "api_version": kind.api_version,
        "group": kind.group,
        "version": kind.version,
        "plural": kind.plural,
        "namespaced": kind.namespaced,
        "verbs": [v for v in kind.verbs if _VERB.fullmatch(v)][:_MAX_VERBS],
    }


async def _events_scrubbed(kube, listed: dict) -> dict:
    """A list of Events with what a pod produced scrubbed of its Secrets' values (`client.PodText`). In the server's
    Table a row says which object it is about in its Object column ("pod/<name>") and what was said in Message; a
    row about a pod whose Message cannot be matched to one that way is withheld."""
    text = PodText(kube)
    if listed.get("columns") is None:
        return {**listed, "items": await text.objects("Event", listed.get("items") or [])}
    names = [str((c or {}).get("name") or "").strip().lower() for c in listed["columns"]]
    if "message" not in names:
        return listed
    at, about = names.index("message"), names.index("object") if "object" in names else None
    source = names.index("source") if "source" in names else None

    async def scrubbed(row):
        cells = list(row.get("cells") or [])
        subject = str(cells[about]) if about is not None and about < len(cells) and cells[about] is not None else ""
        own_words = source is not None and source < len(cells) and str(cells[source] or "").split(",")[0].strip() in ("default-scheduler", "cluster-autoscaler")
        if at < len(cells) and cells[at] and not own_words and (about is None or subject.lower().startswith("pod/")):
            cells[at] = await text.scrub(row.get("namespace"), subject.split("/", 1)[1] if "/" in subject else None, str(cells[at]))
        return {**row, "cells": cells}

    return {**listed, "rows": await text.each(scrubbed, listed.get("rows") or [])}


async def list_table(plural: str, api_version: str, namespace: str | None = None, label_selector: str | None = None) -> dict:
    """Every object of the resource `plural` in `api_version` (as `resolve_kind` returned them) as
    `{"source", "columns", "types", "rows", "incomplete"}`. `source` is `server_table` (the columns the API server
    prints for the kind) or `fields` (it prints none: name, namespace, age and the top-level scalar fields).
    A 403 or 404 raises `ReadForbidden` / `KindNotServed`, reported by the caller as a gap, never as an empty table."""
    kube = get_client()
    kind = await discovery.resolve(kube, plural, api_version)
    try:
        listed = await _retry(lambda: relisted(lambda: kube.list_table(kind, namespace if kind.namespaced else None, label_selector, max_items=MAX_LISTED)))
    except Exception as exc:  # noqa: BLE001
        status = api_status(exc)
        if status == 403:
            raise ReadForbidden(f"not allowed to list {kind.name} ({safe_error(exc)})") from None
        if status == 404:
            raise KindNotServed(f"this cluster does not serve {kind.name}") from None
        raise RuntimeError(f"could not list {kind.name}: {safe_error(exc)}") from None
    if kind.name == "Event" and kind.group in ("", "events.k8s.io"):
        listed = await _events_scrubbed(kube, listed)
    if listed.get("columns") is not None:
        return {"source": "server_table", **table.from_server_table(listed, kind.namespaced), "incomplete": bool(listed.get("incomplete"))}
    return {"source": "fields", **table.from_objects(list(listed.get("items") or []), kind.namespaced), "incomplete": bool(listed.get("incomplete"))}
