"""`Kube.list_table` and `client.clean_table` over a stubbed HTTP transport: the request the real client sends for a
server-side printed Table (Accept header, path, paging, the 406 retry) and what leaves of the answer.

The Table fixtures are shaped like a real kube-apiserver's (captured from a kind cluster: each row's `object` is a
PartialObjectMetadata with the whole metadata, annotations and managedFields included; page two repeats the
column definitions; a Secret's `Data` column is declared `string` and holds an integer).
"""

import json
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

pytest.importorskip("kubernetes")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import k8s_fixtures as fx  # noqa: E402
from kubernetes import client as k8s  # noqa: E402
from kubernetes.client import rest  # noqa: E402

from k8s_agent.tools import catalog, client, discovery, read, table_read  # noqa: E402

pytestmark = pytest.mark.asyncio

PLAIN = "opensesame-plain-value"
LAST_APPLIED = "kubectl.kubernetes.io/last-applied-configuration"
WIDGET = catalog.custom("probe.example.com", "v1", "widgets", "Widget", True, ("get", "list"))
SECRET = catalog.custom("", "v1", "secrets", "Secret", True, ("get", "list"))


class _Raw:
    def __init__(self, status, payload):
        self.status, self.reason = status, "OK" if status < 300 else "Error"
        self.data = json.dumps(payload).encode() if payload is not None else b""
        self.headers = {"content-type": "application/json"}


class Transport:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def request(self, method, url, headers=None, body=None, post_params=None, _request_timeout=None):
        parts = urlsplit(url)
        self.calls.append({"method": method, "path": parts.path, "query": parse_qs(parts.query), "headers": headers or {}})
        status, payload = self.responses.pop(0) if self.responses else (200, {})
        return rest.RESTResponse(_Raw(status, payload))


@pytest.fixture
def kube():
    config = k8s.Configuration(host="https://k8s.test")
    config.api_key, config.api_key_prefix = {"authorization": "test-token"}, {"authorization": "Bearer"}
    api = k8s.ApiClient(config)
    transport = Transport()
    api.rest_client = transport
    return client.Kube(api), transport


def _meta(name, **extra):
    return {
        "name": name, "namespace": "shop", "uid": "u-" + name, "resourceVersion": "7", "creationTimestamp": "2026-12-09T07:13:30Z",
        "annotations": {LAST_APPLIED: json.dumps({"data": {"password": fx.CANARY}, "spec": {"nested": PLAIN}}), "note": PLAIN},
        "labels": {"app": PLAIN},
        "managedFields": [{"manager": "kubectl", "fieldsV1": {"f:data": {"f:password": {}}}}],
        **extra,
    }


def _row(name, cells):
    return {"cells": cells, "object": {"kind": "PartialObjectMetadata", "apiVersion": "meta.k8s.io/v1", "metadata": _meta(name)}}


def _columns(*columns):
    return [{"name": n, "type": t, "format": "", "description": f"text the cluster wrote about {n} {PLAIN}", "priority": p} for n, t, p in columns]


def _page(columns, rows, token=None):
    return {"kind": "Table", "apiVersion": "meta.k8s.io/v1", "metadata": {"resourceVersion": "9", **({"continue": token} if token else {})}, "columnDefinitions": columns, "rows": rows}


DEFS = _columns(("Name", "string", 0), ("Size", "integer", 0), ("Token", "string", 0), ("Since", "date", 0), ("Msg", "string", 1))


async def test_a_list_is_requested_as_a_table_with_the_objects_metadata(kube):
    kube_, t = kube
    t.responses = [(200, _page(DEFS, [_row("w1", ["w1", 5, PLAIN, "8s", None])]))]
    out = await kube_.list_table(WIDGET, "shop", "app=checkout", "metadata.name=w1")
    call = t.calls[0]
    assert call["method"] == "GET" and call["path"] == "/apis/probe.example.com/v1/namespaces/shop/widgets"
    assert call["headers"]["Accept"] == "application/json;as=Table;g=meta.k8s.io;v=v1,application/json"
    assert call["query"]["includeObject"] == ["Metadata"] and call["query"]["limit"] == ["500"]
    assert call["query"]["labelSelector"] == ["app=checkout"] and call["query"]["fieldSelector"] == ["metadata.name=w1"]
    assert call["headers"]["authorization"] == "Bearer test-token"
    assert out["items"] == [] and out["incomplete"] is False and [c["name"] for c in out["columns"]] == ["Name", "Size", "Token", "Since", "Msg"]


async def test_a_cluster_scoped_kind_is_listed_without_a_namespace(kube):
    kube_, t = kube
    t.responses = [(200, _page(_columns(("Name", "string", 0)), []))]
    await kube_.list_table(catalog.custom("rbac.authorization.k8s.io", "v1", "clusterroles", "ClusterRole", False, ("list",)), "shop")
    assert t.calls[0]["path"] == "/apis/rbac.authorization.k8s.io/v1/clusterroles"


async def test_paging_follows_the_continue_token_and_joins_the_rows(kube):
    kube_, t = kube
    t.responses = [
        (200, _page(DEFS, [_row("w1", ["w1", 1, None, "8s", None])], token="tok-1")),
        (200, _page(DEFS, [_row("w2", ["w2", 2, None, "9s", None])])),  # page two repeats the column definitions
    ]
    out = await kube_.list_table(WIDGET, "shop")
    assert [r["name"] for r in out["rows"]] == ["w1", "w2"] and len(out["columns"]) == 5 and out["incomplete"] is False
    assert "continue" not in t.calls[0]["query"] and t.calls[1]["query"]["continue"] == ["tok-1"]


async def test_more_than_one_read_takes_is_incomplete_and_cut_at_the_cap(kube):
    kube_, t = kube
    t.responses = [(200, _page(DEFS, [_row(f"w{i}", [f"w{i}", i, None, "1s", None]) for i in range(3)], token="more"))]
    out = await kube_.list_table(WIDGET, "shop", max_items=2)
    assert [r["name"] for r in out["rows"]] == ["w0", "w1"] and out["incomplete"] is True and len(t.calls) == 1
    assert t.calls[0]["query"]["limit"] == ["2"]


async def test_a_row_keeps_only_name_namespace_and_creation_time(kube):
    kube_, t = kube
    t.responses = [(200, _page(DEFS, [_row("w1", ["w1", 5, None, "8s", None])]))]
    out = await kube_.list_table(WIDGET, "shop")
    assert out["rows"] == [{"name": "w1", "namespace": "shop", "created_at": "2026-12-09T07:13:30Z", "cells": ["w1", 5, None, "8s", None]}]
    blob = json.dumps(out)
    for leaked in (fx.CANARY, PLAIN, "managedFields", LAST_APPLIED, "u-w1", "annotations", "labels"):
        assert leaked not in blob


async def test_a_column_description_never_leaves_and_columns_are_capped(kube):
    kube_, t = kube
    many = _columns(*[(f"Col {i}", "integer", 0) for i in range(80)])
    t.responses = [(200, _page(many, [_row("w1", list(range(80)))]))]
    out = await kube_.list_table(WIDGET, "shop")
    assert len(out["columns"]) == client.MAX_TABLE_COLUMNS and len(out["rows"][0]["cells"]) == client.MAX_TABLE_COLUMNS
    assert all(set(c) == {"name", "type", "priority"} for c in out["columns"]) and PLAIN not in json.dumps(out)


async def test_every_cell_of_a_column_named_like_a_secret_is_masked(kube):
    kube_, t = kube
    defs = _columns(("Name", "string", 0), ("Token", "string", 0), ("API Key", "string", 0), ("Password", "string", 0), ("Client Secret", "string", 0), ("Label", "string", 0))
    t.responses = [(200, _page(defs, [_row("a", ["a", PLAIN, PLAIN, PLAIN, PLAIN, PLAIN]), _row("b", ["b", None, None, None, None, "kept"])]))]
    out = await kube_.list_table(WIDGET, "shop")
    assert [r["cells"] for r in out["rows"]] == [["a", "[REDACTED]", "[REDACTED]", "[REDACTED]", "[REDACTED]", PLAIN], ["b", None, None, None, None, "kept"]]


async def test_the_name_of_a_secret_and_a_count_of_secrets_are_shown(kube):
    kube_, t = kube
    defs = _columns(("Name", "string", 0), ("Secret", "string", 0), ("Secrets", "integer", 0))
    t.responses = [(200, _page(defs, [_row("a", ["a", "api-tls-secret", 2]), _row("b", ["b", "Hunter2!", 0])]))]
    out = await kube_.list_table(WIDGET, "shop")
    assert [r["cells"] for r in out["rows"]] == [["a", "api-tls-secret", 2], ["b", "[REDACTED]", 0]]


async def test_a_credential_in_a_cell_or_header_is_scrubbed_by_the_same_choke_point(kube):
    kube_, t = kube
    defs = _columns(("Name", "string", 0), ("Url password=hunter2hunter2", "string", 0))
    t.responses = [(200, _page(defs, [_row("a", ["a", "postgres://user:hunter2hunter2@db/x token=abcdef0123456789"])]))]  # gitleaks:allow
    out = await kube_.list_table(WIDGET, "shop")
    assert "hunter2hunter2" not in json.dumps(out) and "abcdef0123456789" not in json.dumps(out)


async def test_resolved_secret_values_are_scrubbed_from_cells(kube):
    kube_, t = kube
    t.responses = [(200, _page(DEFS, [_row("a", ["a", 1, None, "1s", f"value is {PLAIN}"])]))]
    out = await kube_.list_table(WIDGET, "shop", scrub=client.scrub_literals([PLAIN]))
    assert PLAIN not in json.dumps(out) and "[REDACTED]" in json.dumps(out)


async def test_a_secrets_table_holds_no_value_and_no_last_applied_data(kube):
    kube_, t = kube
    defs = _columns(("Name", "string", 0), ("Type", "string", 0), ("Data", "string", 0), ("Age", "string", 0))
    t.responses = [(200, _page(defs, [_row("db", ["db", "Opaque", 2, "8s"])]))]
    out = await kube_.list_table(SECRET, "shop")
    assert out["rows"][0]["cells"] == ["db", "Opaque", 2, "8s"] and fx.CANARY not in json.dumps(out)


# ---------------------------------------------------------------- a server that prints no Table


async def test_a_plain_list_comes_back_as_cleaned_objects_with_a_secrets_values_masked(kube):
    kube_, t = kube
    secret = {"metadata": _meta("db"), "type": "Opaque", "data": {"password": "Q0FOQVJZ", "user": "YWRtaW4="}}
    t.responses = [(200, {"kind": "SecretList", "apiVersion": "v1", "metadata": {}, "items": [secret]})]
    out = await kube_.list_table(SECRET, "shop")
    assert out["columns"] is None and out["rows"] == [] and len(out["items"]) == 1
    item = out["items"][0]
    assert all(v.startswith("[MASKED") for v in item["data"].values()) and "managedFields" not in item["metadata"] and LAST_APPLIED not in item["metadata"]["annotations"]
    assert "Q0FOQVJZ" not in json.dumps(out) and fx.CANARY not in json.dumps(out).replace("[MASKED", "")


async def test_plain_pages_are_followed_and_capped_like_any_list(kube):
    kube_, t = kube
    t.responses = [
        (200, {"kind": "WidgetList", "metadata": {"continue": "c1"}, "items": [{"metadata": {"name": "a"}}]}),
        (200, {"kind": "WidgetList", "metadata": {}, "items": [{"metadata": {"name": "b"}}]}),
    ]
    out = await kube_.list_table(WIDGET, "shop")
    assert [i["metadata"]["name"] for i in out["items"]] == ["a", "b"] and out["incomplete"] is False and t.calls[1]["query"]["continue"] == ["c1"]


async def test_a_server_that_answers_406_to_the_table_accept_is_asked_for_plain_json(kube):
    kube_, t = kube
    t.responses = [(406, {"kind": "Status", "code": 406}), (200, {"kind": "WidgetList", "metadata": {}, "items": [{"metadata": {"name": "a"}}]})]
    out = await kube_.list_table(WIDGET, "shop")
    assert out["columns"] is None and len(out["items"]) == 1
    assert t.calls[1]["headers"]["Accept"] == "application/json" and "includeObject" not in t.calls[1]["query"]


async def test_a_second_406_is_an_error_not_a_loop(kube):
    kube_, t = kube
    t.responses = [(406, {}), (406, {})]
    with pytest.raises(Exception) as raised:
        await kube_.list_table(WIDGET, "shop")
    assert client.api_status(raised.value) == 406 and len(t.calls) == 2


# ---------------------------------------------------------------- errors, and the tools over the real client


async def test_other_errors_keep_their_status(kube):
    kube_, t = kube
    t.responses = [(403, {"kind": "Status", "message": f"forbidden {PLAIN}"})]
    with pytest.raises(Exception) as raised:
        await kube_.list_table(WIDGET, "shop")
    assert client.api_status(raised.value) == 403


async def test_a_discovered_kind_is_listed_only_through_the_sanitized_verbs(kube):
    kube_, _ = kube
    with pytest.raises(ValueError, match="sanitized verbs only"):
        await kube_.list(WIDGET, "shop")


@pytest.fixture
def served(kube, monkeypatch):
    """The table tools over the real client: discovery answers from the stub, then the Table."""
    kube_, t = kube
    discovery._cache.pop(kube_, None)

    async def api_resources():
        return [fx.api_resource("probe.example.com", "v1", "widgets", "Widget", short_names=("wg",))]

    monkeypatch.setattr(kube_, "api_resources", api_resources)
    monkeypatch.setattr(table_read, "get_client", lambda: kube_)
    monkeypatch.setattr(read.asyncio, "sleep", lambda _s: _sleep())
    return kube_, t


async def _sleep():
    return None


async def test_the_table_tool_types_the_servers_columns(served):
    _, t = served
    t.responses = [(200, _page(DEFS, [_row("w1", ["w1", 5, PLAIN, "8s", None])]))]
    out = await table_read.list_table("widgets", "probe.example.com/v1", "shop")
    assert out["source"] == "server_table" and out["incomplete"] is False
    assert out["columns"] == ["namespace", "name", "size", "token", "since", "msg", "created_at"]
    assert out["types"]["size"] == "integer" and out["types"]["since"] == "age" and out["rows"][0]["token"] == "[REDACTED]"


async def test_the_table_tool_falls_back_to_fields_for_a_plain_list(served):
    _, t = served
    t.responses = [(200, {"kind": "WidgetList", "metadata": {}, "items": [{"metadata": _meta("w1"), "spec": {"size": 3, "token": PLAIN}}]})]
    out = await table_read.list_table("widgets", "probe.example.com/v1", "shop")
    assert out["source"] == "fields" and out["rows"][0]["spec.size"] == 3 and PLAIN not in json.dumps(out)


@pytest.mark.parametrize("status, error, text", [(403, read.ReadForbidden, "not allowed to list Widget"), (404, read.KindNotServed, "does not serve Widget")])
async def test_the_table_tool_reports_403_and_404_as_typed_errors(served, status, error, text):
    _, t = served
    # The API server's message can echo object content: it is scrubbed like every error text (a pattern the scrubber
    # knows, since no scrubber can know an arbitrary value).
    t.responses = [(status, {"kind": "Status", "message": f"forbidden: password={PLAIN}"})]
    with pytest.raises(error, match=text) as raised:
        await table_read.list_table("widgets", "probe.example.com/v1", "shop")
    assert PLAIN not in str(raised.value)


async def test_the_table_tool_retries_a_transient_failure_and_gives_up_after_three(served):
    _, t = served
    t.responses = [(503, {}), (200, _page(DEFS, [_row("w1", ["w1", 1, None, "1s", None])]))]
    assert (await table_read.list_table("widgets", "probe.example.com/v1", "shop"))["rows"][0]["name"] == "w1" and len(t.calls) == 2
    t.calls.clear()
    t.responses = [(500, {}), (500, {}), (500, {})]
    with pytest.raises(RuntimeError, match="could not list Widget"):
        await table_read.list_table("widgets", "probe.example.com/v1", "shop")
    assert len(t.calls) == 3


async def test_resolve_kind_returns_the_facts_a_listing_needs(served):
    out = await table_read.resolve_kind("wg")
    assert out == {"name": "Widget", "api_version": "probe.example.com/v1", "group": "probe.example.com", "version": "v1", "plural": "widgets", "namespaced": True,
                   "verbs": ["create", "delete", "deletecollection", "get", "list", "patch", "update", "watch"]}
    with pytest.raises(discovery.UnknownKind):
        await table_read.resolve_kind("nothing")
