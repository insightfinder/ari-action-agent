"""The API server's Table printing, for the listing tests of any kind.

`k8s_fixtures.FakeClient` stores raw objects by kind name and has no `list_table`; `install` gives it one that
prints a Table the way the API server does (column definitions, each row's cells and an object carrying the whole
metadata, annotations and managedFields included) and returns it through the real `client.clean_table`, so the
reduction and masking under test are the production ones. Per fake, set:

- `table_columns[kind]`: `[(header, declared type, source)]`, where source is `"name"`, `"age"`, a dotted path
  into the object or a function of it (default: Name and Age, what a ServiceAccount prints);
- `no_table`: kinds whose server prints no Table (a plain list comes back);
- `table_cap`: the most items one read takes (the rest is `incomplete`);
- `table_reads`: what was asked, in order.
"""

import copy

import k8s_fixtures as fx
from k8s_agent.tools import catalog, client, table_read

DEFAULT_COLUMNS = [("Name", "string", "name"), ("Age", "string", "age")]


def _cell(obj: dict, source):
    meta = obj.get("metadata") or {}
    if callable(source):
        return source(obj)
    if source == "name":
        return meta.get("name")
    if source == "age":
        return catalog.age(meta.get("creationTimestamp"))
    value = obj
    for part in source.split("."):
        value = value.get(part) if isinstance(value, dict) else None
    return copy.deepcopy(value)


async def list_table(self, kind, namespace=None, label_selector=None, field_selector=None, max_items=5000, scrub=()):
    name = fx._kind_name(kind)
    if name in self.forbidden:
        raise fx.api_error(403, f"{name} is forbidden", "Forbidden")
    if name in self.not_served:
        raise fx._not_found(name, "")
    self.table_reads.append({"kind": name, "namespace": namespace, "label_selector": label_selector})
    items = await self.list(name, namespace, label_selector, field_selector, max_items=10**6)
    cap = min(max_items, self.table_cap or max_items)
    kept, incomplete = items[:cap], len(items) > cap
    kind_object = kind if not isinstance(kind, str) else catalog.get(kind)
    if name in self.no_table:
        raw = {"columns": None, "rows": [], "items": client.Listing(kept), "incomplete": incomplete}
    else:
        spec = self.table_columns.get(name) or DEFAULT_COLUMNS
        raw = {
            "columns": [{"name": header, "type": declared, "format": "", "description": f"printer column {header}", "priority": 0} for header, declared, _ in spec],
            "rows": [
                {
                    "cells": [_cell(obj, source) for _, _, source in spec],
                    "object": {"kind": "PartialObjectMetadata", "apiVersion": "meta.k8s.io/v1", "metadata": copy.deepcopy(obj.get("metadata") or {})},
                }
                for obj in kept
            ],
            "items": client.Listing(),
            "incomplete": incomplete,
        }
    return client.clean_table(kind_object, raw, scrub)


def install(monkeypatch, fake) -> None:
    """Teach `fake` (an `fx.FakeClient`) to print Tables and point the table tools at it."""
    monkeypatch.setattr(fx.FakeClient, "list_table", list_table, raising=False)
    fake.table_columns, fake.no_table, fake.table_cap, fake.table_reads = {}, set(), None, []
    monkeypatch.setattr(table_read, "get_client", lambda: fake)
