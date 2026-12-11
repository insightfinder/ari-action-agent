"""`query_resources` on any kind, against a real kube-apiserver (a local kind cluster; see conftest.py).

What the fake cannot show: the Table the real API server prints (CRD printer columns of every type, an Age column
declared `string`, a Secret's key count declared `string`), real paging tokens, the plain list a server answers when
Table is not asked for, a real 403 from RBAC, and real discovery (a kind with no list verb, one served by two
groups). Everything reads; the only writes are this module's own fixtures in namespace `qr-it` (and two CRDs).
Reading changes nothing, and a test proves it by comparing resourceVersions before and after.
"""

import asyncio
import copy
import json
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("kubernetes")

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import k8s_fixtures as fx  # noqa: E402
from kubernetes import client as k8s  # noqa: E402
from test_k8s_capabilities import ScriptedLLM, _ctx  # noqa: E402

from k8s_agent.capabilities import query_resources  # noqa: E402
from k8s_agent.tools import client, discovery, read, table, table_read  # noqa: E402

pytestmark = [pytest.mark.kind, pytest.mark.asyncio]

NAMESPACE = "qr-it"
GROUP = "qr.example.com"
# Values that must never come back: one no scrubbing pattern recognises (only structure or column masking can keep
# it out), and one that is also base64-encoded the way a Secret's data is.
PLAIN = "opensesame-plain-value"
SECRET_VALUE = "hunter2-secret-value"
LAST_APPLIED = "kubectl.kubernetes.io/last-applied-configuration"


def _crd(group, kind, plural, columns, schema_spec):
    return {
        "apiVersion": "apiextensions.k8s.io/v1",
        "kind": "CustomResourceDefinition",
        "metadata": {"name": f"{plural}.{group}"},
        "spec": {
            "group": group,
            "scope": "Namespaced",
            "names": {"kind": kind, "plural": plural, "singular": kind.lower(), "shortNames": [kind.lower()[:2] + "x"]},
            "versions": [
                {
                    "name": "v1", "served": True, "storage": True,
                    "schema": {"openAPIV3Schema": {"type": "object", "properties": {
                        "spec": {"type": "object", "properties": schema_spec, "x-kubernetes-preserve-unknown-fields": True},
                        "status": {"type": "object", "properties": {"message": {"type": "string"}}},
                    }}},
                    "additionalPrinterColumns": columns,
                }
            ],
        },
    }


WIDGET_CRD = _crd(
    GROUP, "Widget", "widgets",
    [
        {"name": "Size", "type": "integer", "jsonPath": ".spec.size"},
        {"name": "Ratio", "type": "number", "jsonPath": ".spec.ratio"},
        {"name": "Enabled", "type": "boolean", "jsonPath": ".spec.enabled"},
        {"name": "Label", "type": "string", "jsonPath": ".spec.label"},
        {"name": "Token", "type": "string", "jsonPath": ".spec.token"},
        {"name": "Since", "type": "date", "jsonPath": ".metadata.creationTimestamp"},
        {"name": "Msg", "type": "string", "jsonPath": ".status.message", "priority": 1},
        {"name": "Missing", "type": "integer", "jsonPath": ".spec.nothing"},
    ],
    {"size": {"type": "integer"}, "ratio": {"type": "number"}, "enabled": {"type": "boolean"}, "label": {"type": "string"}, "token": {"type": "string"}},
)
# The same Kind in a second group: a bare "Gadget" is ambiguous.
GADGET_CRDS = [_crd(g, "Gadget", "gadgets", [], {}) for g in (f"alpha.{GROUP}", f"beta.{GROUP}")]


def _widget(name, spec, status=None, annotations=None):
    return {
        "apiVersion": f"{GROUP}/v1", "kind": "Widget",
        "metadata": {"name": name, "namespace": NAMESPACE, "annotations": annotations or {}},
        "spec": spec, **({"status": status} if status else {}),
    }


def _cluster_text(result):
    return json.dumps(result)


async def _kind(kube, name, api_version=None):
    return await discovery.resolve(kube, name, api_version)


async def _ensure(kube, kind, namespace, body):
    """Create `body`, or leave what is already there (a rerun on the same cluster)."""
    try:
        await kube.create(kind, namespace, copy.deepcopy(body), False)
    except Exception as exc:  # noqa: BLE001
        if client.api_status(exc) != 409:
            raise


async def _served(kube, plural, group, deadline=30):
    """Wait until discovery serves `plural.group` (a CRD takes a moment to be established)."""
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        discovery.forget(kube)
        try:
            return await _kind(kube, f"{plural}.{group}")
        except discovery.UnknownKind:
            await asyncio.sleep(0.5)
    raise AssertionError(f"{plural}.{group} was not served within {deadline}s")


async def _setup(kube):
    crd_kind = await _kind(kube, "customresourcedefinitions")
    for crd in (WIDGET_CRD, *GADGET_CRDS):
        await _ensure(kube, crd_kind, None, crd)
    widget = await _served(kube, "widgets", GROUP)
    for g in GADGET_CRDS:
        await _served(kube, "gadgets", g["spec"]["group"])
    await _ensure(kube, await _kind(kube, "namespaces"), None, {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": NAMESPACE}})
    for name, spec, status, annotations in [
        ("w-small", {"size": 5, "ratio": 1.5, "enabled": True, "label": "alpha", "token": PLAIN, "nested": {"inner": PLAIN}}, {"message": "ready"}, {LAST_APPLIED: json.dumps({"spec": {"nested": PLAIN}}), "note": PLAIN}),
        ("w-big", {"size": 12, "enabled": False, "label": "beta"}, None, None),
        ("w-mid", {"size": 7, "ratio": 2.25, "label": "gamma"}, None, None),
    ]:
        await _ensure(kube, widget, NAMESPACE, _widget(name, spec, status, annotations))
    secret = await _kind(kube, "secrets")
    await _ensure(kube, secret, NAMESPACE, {
        "apiVersion": "v1", "kind": "Secret", "type": "Opaque",
        "metadata": {"name": "db", "annotations": {LAST_APPLIED: json.dumps({"data": {"password": SECRET_VALUE}})}},
        "stringData": {"password": SECRET_VALUE, "user": "admin-user-name"},
    })
    await _ensure(kube, await _kind(kube, "serviceaccounts"), NAMESPACE, {"apiVersion": "v1", "kind": "ServiceAccount", "metadata": {"name": "builder"}})


@pytest.fixture(scope="module")
def world(kind_kube):
    """The CRDs, a namespace, three Widgets, a Secret and a ServiceAccount: what the tests list (made once, rerun-safe)."""
    asyncio.run(_setup(kind_kube))
    return kind_kube


@pytest.fixture
def wired(world, monkeypatch):
    """The capability's tools over the real client."""
    monkeypatch.setattr(read, "get_client", lambda: world)
    monkeypatch.setattr(table_read, "get_client", lambda: world)
    return world


async def _run(prompt, query, llm=None):
    llm = llm or ScriptedLLM("QUERY_JSON: " + json.dumps(query))
    return await query_resources.run(_ctx("query_resources", prompt, llm=llm))


def _rows(result):
    t = result["table"]
    return [dict(zip(t["columns"], r)) for r in t["rows"]]


def _types(result):
    t = result["table"]
    return dict(zip(t["columns"], t["column_types"]))


# ---------------------------------------------------------------- the server's own Table


async def test_a_custom_resource_is_listed_with_the_columns_the_real_server_prints(wired):
    result = await _run(f"list all widgets in {NAMESPACE}", {"kind": "widgets.qr.example.com", "namespace": NAMESPACE})
    t = result["table"]
    assert t["kind"] == "Widget" and t["api_version"] == f"{GROUP}/v1" and t["source"] == "server_table" and t["gaps"] == []
    assert t["columns"] == ["namespace", "name", "size", "ratio", "enabled", "label", "token", "since", "msg", "missing", "created_at"]
    assert t["matched"] == t["returned"] == 3 and t["query"]["namespace"] == NAMESPACE
    assert _types(result) == {
        "namespace": "string", "name": "string", "size": "integer", "ratio": "number", "enabled": "boolean", "label": "cluster_text", "token": "cluster_text",
        "since": "age", "msg": "cluster_text", "missing": "integer", "created_at": "timestamp",
    }
    small = next(r for r in _rows(result) if r["name"] == "w-small")
    assert (small["size"], small["ratio"], small["enabled"], small["label"], small["msg"], small["missing"]) == (5, 1.5, True, "alpha", "ready", None)
    for row in t["rows"]:
        for column, ty, value in zip(t["columns"], t["column_types"], row):
            assert table.conforms(ty, value), (column, ty, value)
    assert fx.a2a_round_trip(t)["columns"] == t["columns"]


async def test_filters_and_sorts_run_on_the_real_tables_columns(wired):
    ask = {"kind": "Widget", "namespace": NAMESPACE}
    big = await _run(f"widgets in {NAMESPACE} with size > 6 by size", {**ask, "filters": [{"column": "size", "op": ">", "value": 6}], "sort": [{"column": "Size", "desc": True}]})
    assert [r["name"] for r in _rows(big)] == ["w-big", "w-mid"]  # 12 before 7: by value
    enabled = await _run(f"widgets in {NAMESPACE} that have enabled false", {**ask, "filters": [{"column": "enabled", "op": "=", "value": "false"}]})
    assert [r["name"] for r in _rows(enabled)] == ["w-big"]
    young = await _run(f"widgets in {NAMESPACE} older than 1h", {**ask, "filters": [{"column": "since", "op": ">", "value": "1h"}]})
    assert young["table"]["returned"] == 0 and young["table"]["gaps"] == []  # all were created a moment ago
    # The other side of the same bound: every widget is younger than an hour. (A bound of seconds races the widgets'
    # creation: the server prints "0s" for one made within the second.)
    fresh = await _run(f"widgets in {NAMESPACE} younger than 1h", {**ask, "filters": [{"column": "since", "op": "<", "value": "1h"}]})
    assert fresh["table"]["matched"] == 3 and fresh["table"]["gaps"] == []


async def test_a_secret_column_and_the_objects_own_annotations_never_come_back(wired):
    result = await _run(f"list all widgets in {NAMESPACE}", {"kind": "Widget", "namespace": NAMESPACE})
    assert {r["name"]: r["token"] for r in _rows(result)} == {"w-small": "[REDACTED]", "w-big": None, "w-mid": None}
    blob = _cluster_text(result)
    for leaked in (PLAIN, "last-applied", "managedFields", "kubectl.kubernetes.io"):
        assert leaked not in blob


async def test_a_builtin_kind_without_a_view_is_listed(wired):
    result = await _run(f"list the serviceaccounts in {NAMESPACE}", {"kind": "serviceaccounts", "namespace": NAMESPACE})
    t = result["table"]
    assert t["kind"] == "ServiceAccount" and t["api_version"] == "v1" and t["source"] == "server_table"
    assert {"builder", "default"} <= {r["name"] for r in _rows(result)} and _types(result)["age"] == "age"


async def test_a_cluster_scoped_kind_lists_across_the_cluster(wired):
    result = await _run("list all clusterroles", {"kind": "ClusterRole"})
    t = result["table"]
    assert t["query"]["all_namespaces"] is False and t["columns"][0] == "name" and "cluster-admin" in {r["name"] for r in _rows(result)}


async def test_a_catalog_kind_named_with_its_group_keeps_its_hand_written_columns(wired):
    result = await _run("list all deployments in kube-system", {"kind": "deployments.apps", "namespace": "kube-system"})
    assert result["table"]["source"] == "catalog" and "replicas" in result["table"]["columns"]


# ---------------------------------------------------------------- Secrets


async def test_secrets_are_listed_with_key_counts_and_no_value(wired):
    llm = ScriptedLLM("QUERY_JSON: " + json.dumps({"kind": "Secret", "namespace": NAMESPACE}))
    result = await _run(f"list the secrets in {NAMESPACE}", {}, llm=llm)
    row = _rows(result)[0]
    assert row["name"] == "db" and row["type"] == "Opaque" and row["data"] == 2 and _types(result)["data"] == "integer"
    blob = _cluster_text(result) + "\n".join(llm.prompts)
    for leaked in (SECRET_VALUE, "admin-user-name", "aHVudGVyMi", "last-applied"):
        assert leaked not in blob


async def test_a_secret_listed_as_plain_objects_is_masked(wired, monkeypatch):
    # A server that prints no Table answers a plain list: the real server does the same when Table is not asked for.
    monkeypatch.setattr(client, "_TABLE_ACCEPT", "application/json")
    result = await _run(f"list the secrets in {NAMESPACE}", {"kind": "Secret", "namespace": NAMESPACE})
    t = result["table"]
    assert t["source"] == "fields" and _rows(result)[0]["type"] == "Opaque" and not any(c.startswith("data") for c in t["columns"])
    blob = _cluster_text(result)
    for leaked in (SECRET_VALUE, "admin-user-name", "aHVudGVyMi", "last-applied"):
        assert leaked not in blob


async def test_masked_objects_come_back_from_the_client_itself(world):
    secret = await _kind(world, "secrets")
    listed = await world.list_table(secret, NAMESPACE)
    assert [r["name"] for r in listed["rows"]] == ["db"] and set(listed["rows"][0]) == {"name", "namespace", "created_at", "cells"}
    monkey_items = await world.list_clean(secret, NAMESPACE)
    assert all(str(v).startswith("[MASKED") for v in monkey_items[0]["data"].values())


# ---------------------------------------------------------------- a server that prints no Table, paging


async def test_the_fallback_rows_of_a_custom_resource_on_the_real_server(wired, monkeypatch):
    monkeypatch.setattr(client, "_TABLE_ACCEPT", "application/json")
    result = await _run(f"list all widgets in {NAMESPACE} with spec.size > 6", {"kind": "Widget", "namespace": NAMESPACE, "filters": [{"column": "spec.size", "op": ">", "value": 6}]})
    t = result["table"]
    assert t["source"] == "fields" and any("prints no table for Widget" in n for n in t["notes"])
    assert {"spec.size", "spec.ratio", "spec.enabled", "spec.label", "status.message", "age", "created_at"} <= set(t["columns"]) and "spec.nested" not in t["columns"]
    assert sorted(r["name"] for r in _rows(result)) == ["w-big", "w-mid"]
    assert PLAIN not in _cluster_text(result).replace("[REDACTED]", "")


async def test_paging_uses_the_real_continue_tokens(world, monkeypatch):
    widget = await _kind(world, "widgets.qr.example.com")
    monkeypatch.setattr(client, "_PAGE_SIZE", 1)
    paged = await world.list_table(widget, NAMESPACE)
    assert sorted(r["name"] for r in paged["rows"]) == ["w-big", "w-mid", "w-small"] and paged["incomplete"] is False and len(paged["columns"]) == 9  # Name and the CRD's eight
    capped = await world.list_table(widget, NAMESPACE, max_items=2)
    assert len(capped["rows"]) == 2 and capped["incomplete"] is True
    monkeypatch.setattr(client, "_TABLE_ACCEPT", "application/json")
    plain = await world.list_table(widget, NAMESPACE)
    assert plain["columns"] is None and sorted(i["metadata"]["name"] for i in plain["items"]) == ["w-big", "w-mid", "w-small"]


async def test_a_listing_the_server_cut_short_is_a_gap(wired, monkeypatch):
    monkeypatch.setattr(client, "_PAGE_SIZE", 1)

    async def capped(plural, api_version, namespace=None, label_selector=None):
        kube = table_read.get_client()
        kind = await discovery.resolve(kube, plural, api_version)
        listed = await kube.list_table(kind, namespace, label_selector, max_items=2)
        return {"source": "server_table", **table.from_server_table(listed, kind.namespaced), "incomplete": listed["incomplete"]}

    ctx = _ctx("query_resources", f"list all widgets in {NAMESPACE}", llm=ScriptedLLM("QUERY_JSON: " + json.dumps({"kind": "Widget", "namespace": NAMESPACE})))
    ctx.tools["list_table"] = capped
    result = await query_resources.run(ctx)
    t = result["table"]
    assert t["truncated"] is True and t["matched"] == 2 and any("more Widget objects than one listing reads (2)" in g for g in t["gaps"])


# ---------------------------------------------------------------- refusals and gaps, on real discovery


async def test_a_kind_two_groups_serve_asks_for_the_group(wired):
    reason = (await _run("list all gadgets", {"kind": "Gadget"}))["refusal"]["reason"]
    assert f"alpha.{GROUP}/v1" in reason and f"beta.{GROUP}/v1" in reason
    named = await _run("list all gadgets", {"kind": f"gadgets.beta.{GROUP}"})
    assert named["table"]["api_version"] == f"beta.{GROUP}/v1" and named["table"]["returned"] == 0 and named["table"]["gaps"] == []


async def test_a_kind_the_server_does_not_let_anyone_list_is_refused(wired):
    reason = (await _run("list the tokenreviews", {"kind": "TokenReview"}))["refusal"]["reason"]
    assert "does not serve list for TokenReview (it serves: create)" in reason


async def test_an_unknown_kind_is_refused(wired):
    result = await _run("list the frobnitzes", {"kind": "Frobnitz"})
    assert "serves no resource called 'Frobnitz'" in result["refusal"]["reason"] and "Container" in result["refusal"]["kinds"]


async def test_a_forbidden_list_is_a_gap_not_an_empty_table(world, kind_cluster, monkeypatch):
    """A ServiceAccount with no rights lists nothing: the real 403 comes back as a gap."""
    _, config, _ = kind_cluster
    core = k8s.CoreV1Api(k8s.ApiClient(config))
    core.create_namespaced_service_account(NAMESPACE, k8s.V1ServiceAccount(metadata=k8s.V1ObjectMeta(name="nobody"))) if not _has_sa(core, "nobody") else None
    token = core.create_namespaced_service_account_token("nobody", NAMESPACE, k8s.AuthenticationV1TokenRequest(spec=k8s.V1TokenRequestSpec(audiences=[], expiration_seconds=600))).status.token
    limited = k8s.Configuration()
    limited.host, limited.ssl_ca_cert, limited.verify_ssl = config.host, config.ssl_ca_cert, config.verify_ssl
    limited.api_key, limited.api_key_prefix = {"authorization": token}, {"authorization": "Bearer"}
    nobody = client.Kube(k8s.ApiClient(limited))
    monkeypatch.setattr(read, "get_client", lambda: nobody)
    monkeypatch.setattr(table_read, "get_client", lambda: nobody)
    result = await _run(f"list all widgets in {NAMESPACE}", {"kind": "Widget", "namespace": NAMESPACE})
    t = result["table"]
    assert t["returned"] == 0 and t["columns"] == ["namespace", "name"] and any("not allowed to list Widget" in g for g in t["gaps"])
    assert not any("nothing of this kind matched" in n for n in t["notes"]) and token not in _cluster_text(result)


def _has_sa(core, name):
    try:
        core.read_namespaced_service_account(name, NAMESPACE)
        return True
    except k8s.ApiException:
        return False


# ---------------------------------------------------------------- reading changes nothing


async def _fingerprint(kube):
    out = {}
    for plural, group in (("widgets", GROUP), ("secrets", ""), ("serviceaccounts", "")):
        kind = await _served(kube, plural, group) if group else await _kind(kube, plural)
        for item in await kube.list_clean(kind, NAMESPACE):
            meta = item["metadata"]
            out[(plural, meta["name"])] = (meta["uid"], meta["resourceVersion"], meta.get("generation"))
    return out


async def test_listing_changes_nothing_on_the_server(wired):
    before = await _fingerprint(wired)
    assert len(before) >= 5
    for kind in ("Widget", "Secret", "serviceaccounts", "ClusterRole", "Pod", "Node", "Container"):
        await _run(f"list every {kind}", {"kind": kind})
    assert await _fingerprint(wired) == before
