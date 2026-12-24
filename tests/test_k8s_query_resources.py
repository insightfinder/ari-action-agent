"""`query_resources`: tables over any readable kind, end to end against the fake API.

The cluster is test_k8s_capabilities.py's: namespace `shop` with checkout-1..3, worker-1 and two DaemonSet
pods (ds-a, ds-b), each with one container `app`.
"""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

pytest.importorskip("kubernetes")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import k8s_fixtures as fx  # noqa: E402
import k8s_table_fakes as tables  # noqa: E402
import test_k8s_capabilities as base  # noqa: E402
from test_k8s_capabilities import ScriptedLLM, _ctx  # noqa: E402

from common.models.plan import Plan, Step  # noqa: E402
from k8s_agent import meta as k8s_meta  # noqa: E402
from k8s_agent.capabilities import query_resources  # noqa: E402
from k8s_agent.tools import catalog, table, table_filters  # noqa: E402

pytestmark = pytest.mark.asyncio
cluster = base.cluster


def _q(**fields):
    return "QUERY_JSON: " + json.dumps(fields)


@pytest.fixture
def shop(cluster, monkeypatch):
    tables.install(monkeypatch, cluster)
    cluster.objects["Namespace"] = [{"metadata": {"name": n}, "status": {"phase": "Active"}} for n in ("shop", "kube-system")]
    cluster.objects["PodMetrics"] = [
        {"metadata": {"name": "checkout-1", "namespace": "shop"}, "containers": [{"name": "app", "usage": {"cpu": "250m", "memory": "1843Mi"}}]},
        {"metadata": {"name": "checkout-2", "namespace": "shop"}, "containers": [{"name": "app", "usage": {"cpu": "100m", "memory": "512Mi"}}]},
    ]
    for name in ("checkout-1", "checkout-2"):
        pod = next(p for p in cluster.objects["Pod"] if p["metadata"]["name"] == name)
        pod["spec"]["containers"][0]["resources"]["limits"] = {"cpu": "1", "memory": "2Gi"}
    return cluster


async def _run(prompt, query, params=None):
    return await query_resources.run(_ctx("query_resources", prompt, llm=ScriptedLLM(_q(**query)), params=params))


def _rows(result):
    t = result["table"]
    return [dict(zip(t["columns"], r)) for r in t["rows"]]


# ---------------------------------------------------------------- the stg question


async def test_every_container_with_limits_and_usage_in_a_namespace(shop):
    prompt = "list all pods with cpu and memory limit, usage for shop"
    result = await _run(prompt, {"kind": "Container", "namespace": "shop"})
    t = result["table"]
    assert t["kind"] == "Container" and t["query"]["namespace"] == "shop" and t["query"]["all_namespaces"] is False
    rows = _rows(result)
    # Every container of every active pod, not only the unhealthy ones.
    assert sorted(r["pod"] for r in rows) == ["checkout-1", "checkout-2", "checkout-3", "ds-a", "ds-b", "worker-1"]
    assert t["matched"] == t["returned"] == 6 and t["truncated"] is False
    c1 = next(r for r in rows if r["pod"] == "checkout-1")
    assert c1["owner_kind"] == "Deployment" and c1["owner"] == "checkout"
    assert c1["memory_limit"] == "2Gi" and c1["memory_usage"] == "1843Mi" and c1["memory_usage_pct_of_limit"] == 90.0
    assert c1["cpu_usage"] == "250m" and c1["cpu_usage_pct_of_limit"] == 25.0 and c1["cpu_usage_pct_of_request"] == 50.0
    # No usage -> null, never 0 and never NaN.
    worker = next(r for r in rows if r["pod"] == "worker-1")
    assert worker["memory_usage"] is None and worker["memory_usage_pct_of_limit"] is None
    assert fx.CANARY not in json.dumps(result)
    # The artifact survives the A2A round trip unchanged in shape.
    assert fx.a2a_round_trip(t)["columns"] == t["columns"]


async def test_metrics_unavailable_is_a_gap(shop):
    shop.forbidden.add("PodMetrics")
    result = await _run("list all pods with cpu and memory limit, usage for shop", {"kind": "Container", "namespace": "shop"})
    assert any("usage columns are empty" in g for g in result["table"]["gaps"])
    assert result["table"]["returned"] == 6


# ---------------------------------------------------------------- what the model may not decide


async def test_a_namespace_the_request_does_not_name_is_not_applied(shop):
    result = await _run("list all pods with their memory limits", {"kind": "Container", "namespace": "shop"})
    t = result["table"]
    assert t["query"]["all_namespaces"] is True and any("namespace 'shop'" in i for i in t["ignored"])


async def test_a_planner_namespace_the_request_does_not_name_is_not_applied(shop):
    # The planner's param is a model's reading of the request, not the caller's choice (review, 2026-11-27).
    result = await _run("list all pods with their memory limits", {"kind": "Container"}, params={"namespace": "shop"})
    t = result["table"]
    assert t["query"]["all_namespaces"] is True and any("namespace 'shop'" in i for i in t["ignored"])


async def test_a_planner_namespace_the_request_names_is_used(shop):
    result = await _run("list all pods in shop with their memory limits", {"kind": "Container"}, params={"namespace": "shop"})
    assert result["table"]["query"]["namespace"] == "shop"


async def test_an_unknown_namespace_is_a_refusal_listing_namespaces(shop):
    result = await _run("list pods in shp", {"kind": "Pod", "namespace": "shp"})
    assert "does not exist" in result["refusal"]["reason"] and "shop" in result["refusal"]["reason"]


async def test_namespaces_not_listable_still_answers_with_a_note(shop):
    shop.forbidden.add("Namespace")
    result = await _run("list pods in shop", {"kind": "Pod", "namespace": "shop"})
    assert result["table"]["returned"] == 6 and any("not checked" in n for n in result["table"]["notes"])


async def test_a_label_selector_not_written_in_the_request_is_ignored(shop):
    result = await _run("list the checkout pods in shop", {"kind": "Pod", "namespace": "shop", "label_selector": "app=checkout"})
    t = result["table"]
    assert t["query"]["label_selector"] is None and t["returned"] == 6 and t["ignored"]
    verbatim = await _run("list pods with app=checkout in shop", {"kind": "Pod", "namespace": "shop", "label_selector": "app=checkout"})
    assert verbatim["table"]["returned"] == 3


async def test_filters_need_their_value_in_the_request(shop):
    prompt = "which containers in shop use more than 80% of their memory limit"
    applied = await _run(prompt, {"kind": "Container", "namespace": "shop", "filters": [{"column": "memory_usage_pct_of_limit", "op": ">", "value": 80}]})
    assert [r["pod"] for r in _rows(applied)] == ["checkout-1"]
    guessed = await _run("which containers in shop use a lot of memory", {"kind": "Container", "namespace": "shop", "filters": [{"column": "memory_usage_pct_of_limit", "op": ">", "value": 80}]})
    assert guessed["table"]["returned"] == 6 and any("not stated" in i for i in guessed["table"]["ignored"])


async def test_an_unknown_kind_is_a_refusal_listing_kinds(shop):
    result = await _run("list the widgets", {"kind": "Widget"})
    assert "Container" in result["refusal"]["kinds"]


async def test_a_kind_not_granted_is_a_gap_not_an_empty_table(shop):
    shop.forbidden.add("ConfigMap")
    result = await _run("list configmaps in shop", {"kind": "ConfigMap", "namespace": "shop"})
    t = result["table"]
    assert t["returned"] == 0 and any("not allowed to list ConfigMap" in g for g in t["gaps"])
    assert not any("nothing of this kind matched" in n for n in t["notes"])


async def test_a_kind_the_cluster_does_not_serve_is_a_gap(shop):
    shop.not_served.add("ScaledObject")
    result = await _run("list scaledobjects in shop", {"kind": "ScaledObject", "namespace": "shop"})
    assert any("does not serve ScaledObject" in g for g in result["table"]["gaps"])


# ---------------------------------------------------------------- sort, cap, columns


async def test_sort_descending_puts_missing_values_last(shop):
    result = await _run("containers in shop by memory usage", {"kind": "Container", "namespace": "shop", "sort": [{"column": "memory_usage", "desc": True}]})
    pods = [r["pod"] for r in _rows(result)]
    assert pods[:2] == ["checkout-1", "checkout-2"] and set(pods[2:]) == {"checkout-3", "ds-a", "ds-b", "worker-1"}


async def test_every_row_is_returned_whatever_page_it_came_in(shop):
    shop.page_size = 100
    shop.objects["Pod"] = [fx.pod(f"bulk-{i}", app="bulk") for i in range(250)]
    result = await _run("list pods in shop", {"kind": "Pod", "namespace": "shop"})
    t = result["table"]
    assert t["matched"] == 250 and t["returned"] == 250 and t["truncated"] is False and t["query"]["limit"] is None
    assert len({r["name"] for r in _rows(result)}) == 250


async def test_a_limit_the_request_states_is_applied(shop):
    result = await _run("top 2 containers in shop by cpu usage", {"kind": "Container", "namespace": "shop", "limit": 2, "sort": [{"column": "cpu_usage", "desc": True}]})
    assert result["table"]["returned"] == 2 and result["table"]["matched"] == 6


async def test_selected_columns_keep_the_identity_columns(shop):
    result = await _run("containers in shop, only the memory limit", {"kind": "Container", "namespace": "shop", "columns": ["memory_limit"]})
    assert result["table"]["columns"] == ["namespace", "pod", "container", "memory_limit"] and result["table"]["ignored"] == []


@pytest.mark.parametrize("kind, prompt, columns", [
    ("Pod", "list the pods in namespace shop with their CPU and memory usage", ["cpu_usage", "memory_usage"]),
    ("Pod", "show pods in shop with memory usage as a percentage of limit", ["memory_usage_pct_of_limit"]),
    ("Container", "list each container's CPU and memory in shop", ["cpu_usage", "memory_usage"]),
    ("Container", "list container requests and limits in shop", ["cpu_request", "cpu_limit", "memory_request", "memory_limit"]),
    ("Deployment", "list deployments in shop with their replicas", ["replicas"]),
])
async def test_mentioning_a_column_hides_no_other(shop, kind, prompt, columns):
    t = (await _run(prompt, {"kind": kind, "namespace": "shop", "columns": columns}))["table"]
    assert t["columns"] == table.columns(kind) and all(len(r) == len(t["columns"]) for r in t["rows"])
    assert t["ignored"] == [f"columns {', '.join(columns)} (the request does not ask for only these; every column is returned)"]


@pytest.mark.parametrize("prompt, columns", [
    ("list pods in shop, only name and status", ["name", "status"]),
    ("only show me the name and node of the pods in shop", ["name", "node"]),
    ("show only the pods' names in shop", ["name"]),
    ("show just the CPU and memory usage of the pods in shop", ["cpu_usage", "memory_usage"]),
    ("list pods in shop with only their restart counts", ["restarts"]),
    ("list pods in shop with the columns name, node and restarts", ["name", "node", "restarts"]),
    ("list pods in shop, status and restarts columns", ["status", "restarts"]),
    ("list the pods in shop, columns: name, age", ["name", "created_at"]),
    ("list pods in shop sorted by age, columns name and node", ["name", "node"]),
    ("list pods in all namespaces with the columns name and node, shop included", ["name", "node"]),
    ("list the pods in shop, names only", ["name"]),
    ("list pods in shop with their memory usage and nothing else", ["memory_usage"]),
    ("only the memory usage percentages of the pods in shop", ["memory_usage_pct_of_limit", "memory_usage_pct_of_request"]),
])
async def test_a_request_for_only_some_columns_gets_those(shop, prompt, columns):
    assert table_filters.columns_stated(columns, prompt, "Pod")
    t = (await _run(prompt, {"kind": "Pod", "namespace": "shop", "columns": columns}))["table"]
    assert set(t["columns"]) == {"namespace", "name", *columns} and t["ignored"] == []


@pytest.mark.parametrize("prompt, columns", [
    ("list only the running pods in shop with their memory usage", ["memory_usage"]),
    ("show only ready pods in shop", ["ready"]),
    ("only list pods in shop with memory usage above 80% of limit", ["memory_usage_pct_of_limit"]),
    ("just list the pods in shop with their CPU and memory usage", ["cpu_usage", "memory_usage"]),
    ("just show the CPU usage of the pods in shop", ["cpu_usage"]),
    ("list pods in shop sorted by the restarts column", ["restarts"]),
    ("list pods in shop with all columns", ["name", "status"]),
    ("list pods in shop including the usage columns", ["cpu_usage", "memory_usage"]),
    ("list pods in shop without the images column", ["name", "status"]),
    ("list pods and their status, only for namespace shop", ["status"]),
    ("list pods in shop with their status only if they are not ready", ["status"]),
    ("list the pods in shop", ["name"]),
    ("", ["name"]),
])
async def test_only_said_of_something_else_hides_no_column(prompt, columns):
    assert not table_filters.columns_stated(columns, prompt, "Pod")


@pytest.mark.parametrize("kind", catalog.queryable())
async def test_no_queryable_kind_leaks_the_canary(cluster, kind):
    result = await _run(f"list every {kind}", {"kind": kind})
    assert fx.CANARY not in json.dumps(result)


@pytest.mark.parametrize("kind", catalog.queryable())
async def test_every_value_has_its_declared_column_type(shop, kind):
    shop.objects["Job"] = [{"metadata": {"name": "j", "namespace": "shop", "creationTimestamp": fx.iso(5)}, "spec": {"completions": 1}, "status": {"active": 1, "startTime": fx.iso(5)}}]
    shop.objects["CronJob"] = [{"metadata": {"name": "c", "namespace": "shop"}, "spec": {"schedule": "*/5 * * * *", "suspend": False}, "status": {"active": [{"name": "c-1"}]}}]
    t = (await _run(f"list every {kind}", {"kind": kind}))["table"]
    assert t["schema"] == "k8s.query_result/v1" and len(t["column_types"]) == len(t["columns"])
    assert all(ty in table.TYPES for ty in t["column_types"])
    for row in t["rows"]:
        for column, ty, value in zip(t["columns"], t["column_types"], row):
            assert table.conforms(ty, value), (kind, column, ty, value)


# ---------------------------------------------------------------- planning


async def test_a_listing_plan_keeps_query_resources_alone():
    plan = Plan(steps=[Step(capability="query_resources", params={"namespace": "insightfinder"})])
    steps = k8s_meta._keep_plans_safe(plan, {})
    assert [s.capability for s in steps] == ["query_resources"]



async def test_a_filter_value_must_stand_on_its_own_in_the_request(shop):
    result = await _run("list the running pods", {"kind": "Pod", "filters": [{"column": "phase", "op": "contains", "value": "in"}]})
    t = result["table"]
    assert t["query"]["filters"] == [] and any("filter phase contains 'in'" in i for i in t["ignored"])


async def test_a_limit_must_stand_on_its_own_in_the_request(shop):
    result = await _run("show the top 50 pods", {"kind": "Pod", "limit": 5})
    # The model's 5 is only part of the request's 50: it is dropped, and the number the request states is used.
    assert result["table"]["query"]["limit"] == 50 and any("limit 5" in i for i in result["table"]["ignored"])



async def test_a_listing_the_api_cut_short_is_a_gap_not_a_complete_table(shop, monkeypatch):
    from k8s_agent.tools import client, read

    real = read.list_views

    async def capped(kind, namespace=None, label_selector=None):
        views = client.Listing(await real(kind, namespace, label_selector))
        views.incomplete = True
        return views

    monkeypatch.setattr(read, "list_views", capped)
    t = (await _run("list all pods", {"kind": "Pod"}))["table"]
    assert t["truncated"] is True and any("more Pod objects than one listing reads" in g for g in t["gaps"])


async def test_a_limit_the_model_left_out_is_taken_from_the_request(shop):
    limited, whole = (await _run("list 2 pods", {"kind": "Pod"}))["table"], (await _run("list pods", {"kind": "Pod"}))["table"]
    assert limited["returned"] == limited["query"]["limit"] == 2 and whole["query"]["limit"] is None and whole["returned"] == whole["matched"] > 2


async def test_a_number_that_describes_the_cluster_does_not_cut_the_table(shop):
    for asked in ({}, {"limit": 2}):
        t = (await _run("Only 2 pods are running in shop. List all pods in shop.", {"kind": "Pod", "namespace": "shop", **asked}))["table"]
        assert t["query"]["limit"] is None and t["returned"] == t["matched"] == 6 and t["truncated"] is False
    assert any("limit 2" in i for i in t["ignored"])


@pytest.mark.parametrize("limit", [{"limit": 2}, {}])
async def test_the_last_objects_of_a_kind_are_the_newest(shop, limit):
    """The API lists by name, here oldest first."""
    shop.objects["Job"] = [{"metadata": {"name": f"backup-{i}", "namespace": "shop", "creationTimestamp": fx.iso(1000 - 100 * i)}, "spec": {}, "status": {}} for i in range(6)]
    shop.objects["HorizontalPodAutoscaler"] = [fx.hpa(f"hpa-{i}", "web") for i in range(4)]
    for i, hpa in enumerate(shop.objects["HorizontalPodAutoscaler"]):
        hpa["metadata"]["creationTimestamp"] = fx.iso(1000 - 100 * i)

    async def names(prompt, kind):
        result = await _run(prompt, {"kind": kind, "namespace": "shop", **limit})
        return [r["name"] for r in _rows(result)], result["table"]

    newest, t = await names("show the last 2 jobs in shop", "Job")
    assert newest == ["backup-5", "backup-4"] and t["query"]["sort"] == [{"column": "created_at", "desc": True}]
    assert (await names("show the 2 oldest jobs in shop", "Job"))[0] == ["backup-0", "backup-1"]
    assert (await names("show 2 jobs in shop", "Job"))[0] == ["backup-0", "backup-1"]
    # An HPA's table has no time column to sort by.
    newest, t = await names("the latest 2 hpas in shop", "HorizontalPodAutoscaler")
    assert newest == ["hpa-3", "hpa-2"] and any("newest first" in n for n in t["notes"])


async def test_events_are_listed_newest_first(shop):
    shop.objects["Event"] = [fx.event("BackOff", f"p{i}", f"m{i}", minutes_ago=m) for i, m in enumerate((30, 5, 50, 1))]
    whole = (await _run("list all events", {"kind": "Event"}))["table"]
    some = (await _run("show the last two events", {"kind": "Event", "limit": 2}))["table"]
    at = whole["columns"].index("object")
    assert [r[at] for r in whole["rows"]] == ["Pod/p3", "Pod/p1", "Pod/p0", "Pod/p2"] and [r[at] for r in some["rows"]] == ["Pod/p3", "Pod/p1"]
    assert some["matched"] == 4 and some["truncated"] is True and some["query"]["limit"] == 2


@pytest.mark.asyncio
async def test_an_event_message_column_is_cluster_text(shop):
    shop.objects["Event"] = [fx.event("BackOff", "checkout-1", "Back-off restarting failed container")]
    t = (await _run("list all events", {"kind": "Event"}))["table"]
    types = dict(zip(t["columns"], t["column_types"]))
    assert types["message"] == "cluster_text"
    # Left as written: a table shows it; the type says it is untrusted.
    assert t["rows"][0][t["columns"].index("message")] == "Back-off restarting failed container"



@pytest.mark.parametrize("prompt", ["list pods in all namespaces", "kubectl get pods -A", "kubectl get pods --all-namespaces", "list pods across the cluster"])
@pytest.mark.asyncio
async def test_an_explicit_all_namespaces_request_is_not_narrowed_to_the_default_namespace(shop, prompt):
    ctx = _ctx("query_resources", prompt, llm=ScriptedLLM("QUERY_JSON: " + json.dumps({"kind": "Pod", "namespace": None})), options={"namespace": "kube-system"})
    result = (await query_resources.run(ctx))["table"]
    assert result["query"]["all_namespaces"] is True, result["query"]


# ---------------------------------------------------------------- filters as a request words them

NOW = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)


def _prepare(request, column, op, value, types, rows=(), kind="Container"):
    return table_filters.prepare(kind, {"column": column, "op": op, "value": value}, lambda n: n if n in types else None, types, list(rows), request, NOW)[0]


@pytest.mark.parametrize("request_, column, value, applied", [
    ("more than 1GB of memory", "memory_usage", "1GB", "1G"), ("more than 1 GB of memory", "memory_usage", "1Gi", "1G"), ("more than 1 GB of memory", "memory_usage", 1, "1G"),
    ("over 512Mi", "memory_usage", "512Mi", "512Mi"), ("over 500 megabytes", "memory_usage", "500 MB", "500M"), ("over 512m of memory", "memory_usage", "512m", "512M"),
    ("more than two gigs", "memory_usage", "2GB", "2G"), ("over 0.2 cores", "cpu_usage", "0.2 cores", "0.2"), ("over 0.2 cores", "cpu_usage", "200m", "0.2"),
    ("over 250 millicores", "cpu_usage", 250, "250m"), ("above 2", "cpu_usage", 2, "2"),
])
async def test_an_amount_is_read_in_the_requests_own_unit(request_, column, value, applied):
    assert _prepare(request_, column, ">", value, {"memory_usage": "memory", "cpu_usage": "cpu"}) == {"column": column, "op": ">", "value": applied}


@pytest.mark.parametrize("column, op, value, found", [
    ("enabled", "=", "false", ["off"]), ("enabled", "!=", "true", ["off", "unset"]), ("enabled", "=", True, ["on"]), ("enabled", "!=", "false", ["on", "unset"]),
    ("suspend", "=", "false", ["off", "unset"]), ("suspend", "!=", "true", ["off", "unset"]), ("suspend", "=", "true", ["on"]),
])
async def test_an_unset_flag_is_false_only_where_the_api_says_so(column, op, value, found):
    """`suspend` left out is false; what a custom resource's own column means when it is unset is not known."""
    rows, types = [{"name": "on", column: True}, {"name": "off", column: False}, {"name": "unset", column: None}], {"name": "string", column: "boolean"}
    applied = _prepare(f"which have {column} {value}", column, op, value, types, rows)
    assert [r["name"] for r in rows if table._matches(r, applied, types)] == found


@pytest.mark.parametrize("request_, column, value, why", [
    ("more than 2 of memory", "memory_usage", 2, "no unit"), ("more memory than usual", "memory_usage", "1Gi", "not stated"), ("over 5 cores", "memory_usage", "5 cores", "not an amount"),
    ("a lot of memory", "memory_usage", "a lot", "not an amount"), ("restarted often", "restarts", "often", "not a number"), ("restarted 3 times", "restarts", 5, "not stated"),
    ("names above web", "name", "web", "no order"), ("pods 10 minutes", "created_at", "10 minutes", "older or newer"), ("recent pods", "created_at", "10 minutes", "not stated"),
    ("recent pods", "created_at", "recently", "neither a duration"), ("above nothing", "restarts", None, "empty value"),
])
async def test_a_filter_that_cannot_be_compared_is_refused_with_the_reason(request_, column, value, why):
    types = {"memory_usage": "memory", "restarts": "integer", "name": "string", "created_at": "timestamp"}
    with pytest.raises(table_filters.NotApplied, match=why):
        _prepare(request_, column, ">", value, types, [{"name": "checkout"}])


@pytest.mark.parametrize("request_, value, op, age_op, at", [
    ("pods older than 10 minutes", "10 minutes", "<", ">", "2026-05-01T11:50:00Z"), ("pods created more than an hour ago", "1h", "<", ">", "2026-05-01T11:00:00Z"),
    ("pods created in the last hour", "1 hour", ">", "<", "2026-05-01T11:00:00Z"), ("pods newer than 2h", "2h", ">", "<", "2026-05-01T10:00:00Z"),
    ("pods running for less than 3 days", "3d", ">", "<", "2026-04-28T12:00:00Z"), ("pods no older than 2 days", "2 days", ">", "<", "2026-04-29T12:00:00Z"),
    ("pods not created within the last week", "1 week", "<", ">", "2026-04-24T12:00:00Z"), ("not ready pods older than 2h", "2h", "<", ">", "2026-05-01T10:00:00Z"),
    ("pods 2 days old or older", "2 days", "<", ">", "2026-04-29T12:00:00Z"),
])
@pytest.mark.parametrize("said", [">", "<", "="])
async def test_a_duration_is_turned_the_way_the_request_says(request_, value, op, age_op, at, said):
    """Whatever operator the model picked: for a creation time both directions are natural readings of "older"."""
    assert _prepare(request_, "created_at", said, value, {"created_at": "timestamp"}) == {"column": "created_at", "op": op, "value": at}
    assert _prepare(request_, "age", said, value, {"age": "age"})["op"] == age_op


async def test_a_date_stays_a_date():
    applied = _prepare("created after 2026-04-01", "created_at", ">", "2026-04-01T00:00:00Z", {"created_at": "timestamp"})
    assert applied == {"column": "created_at", "op": ">", "value": "2026-04-01T00:00:00Z"}


async def _matched(prompt, kind, *filters):
    result = (await _run(prompt, {"kind": kind, "namespace": "shop", "filters": [dict(zip(("column", "op", "value"), f)) for f in filters]}))["table"]
    at = result["columns"].index("pod" if kind == "Container" else "name")
    return result, [r[at] for r in result["rows"]]


async def test_units_durations_and_unset_fields_filter_real_rows(shop):
    assert (await _matched("which containers in shop use more than 1GB of memory", "Container", ("memory_usage", ">", "1GB")))[1] == ["checkout-1"]
    assert (await _matched("which containers in shop have no memory limit", "Container", ("memory_limit", "=", None)))[1] == ["checkout-3", "worker-1", "ds-a", "ds-b"]
    table_, names = await _matched("list pods in shop older than 10 minutes", "Pod", ("created_at", "<", "10 minutes"))
    assert len(names) == 6 and any("before this read" in n for n in table_["notes"])
    assert (await _matched("list pods in shop newer than 10 minutes", "Pod", ("created_at", ">", "10 minutes")))[1] == []


async def test_fewer_ready_than_desired_compares_within_the_row(shop):
    next(d for d in shop.objects["Deployment"] if d["metadata"]["name"] == "checkout")["status"].update(readyReplicas=1, availableReplicas=1)
    prompt = "which deployments in shop have fewer ready replicas than desired"
    for f in (("ready", "<", "desired"), ("ready", "=", False), ("available", "<", "replicas"), ("ready", "<", "replicas")):
        result, names = await _matched(prompt, "Deployment", f)
        assert names == ["checkout"] and result["ignored"] == [], f
    assert (await _matched(prompt, "Deployment", ("available", "<", "replicas")))[0]["query"]["filters"] == [
        {"column": "available", "op": "<", "value": "replicas", "value_is_column": True}]
    result, names = await _matched(prompt, "Deployment", ("available", "<", "created_at"))
    assert len(names) == 3 and "cannot be compared" in result["ignored"][0]


async def test_usage_above_the_request_compares_quantities(shop):
    assert (await _matched("containers in shop using more memory than they request", "Container", ("memory_usage", ">", "memory_request")))[1] == ["checkout-1"]


async def test_yes_no_filters_need_no_literal_in_the_request(shop):
    shop.objects["CronJob"] = [fx.cronjob("a", suspend=True), fx.cronjob("b")]
    assert (await _matched("list suspended cronjobs in shop", "CronJob", ("suspend", "=", True)))[1] == ["a"]
    assert (await _matched("list cronjobs in shop that are not suspended", "CronJob", ("suspend", "=", "false")))[1] == ["b"]
    shop.objects["Node"][0]["status"]["conditions"] = [{"type": "Ready", "status": "False"}]
    shop.objects["Node"][0]["spec"]["unschedulable"] = True
    for f in (("ready", "=", False), ("status", "=", "NotReady"), ("status", "=", "SchedulingDisabled")):
        assert (await _matched("which nodes are not ready or cordoned", "Node", f))[1] == ["node-a"], f
    result, names = await _matched("list pods in shop", "Pod", ("name", "=", "checkout-1"))
    assert len(names) == 6 and "not stated" in result["ignored"][0]


async def test_any_restart_at_all_is_a_filter(shop):
    assert (await _matched("which pods in shop have restarted", "Pod", ("restarts", ">", 0)))[1] == ["checkout-3"]


# ---------------------------------------------------------------- a pod's status as kubectl prints it


def _status_of(shop, **status):
    raw = fx.pod("p", **{k: status.pop(k) for k in ("phase", "containers", "conditions") if k in status})
    raw["spec"]["initContainers"] = status.pop("init_spec", [])
    raw["metadata"].update(status.pop("metadata", {}))
    raw["status"].update(status)
    return catalog.get("Pod").row(catalog.get("Pod").view(raw))


def _container(name="app", ready=False, restarts=0, **state):
    return {"name": name, "ready": ready, "restartCount": restarts, "state": state}


RUNNING = {"running": {"startedAt": "2026-05-01T12:00:00Z"}}


@pytest.mark.parametrize("fields, status, ready", [
    ({"phase": "Succeeded", "containers": [_container(terminated={"exitCode": 0, "reason": "Completed"})]}, "Completed", "0/1"),
    ({"containers": [_container(terminated={"exitCode": 137, "reason": "OOMKilled"})]}, "OOMKilled", "0/1"),
    ({"containers": [_container(terminated={"exitCode": 3})]}, "ExitCode:3", "0/1"),
    ({"containers": [_container(waiting={"reason": "CrashLoopBackOff"})]}, "CrashLoopBackOff", "0/1"),
    ({"phase": "Failed", "containers": [], "reason": "Evicted"}, "Evicted", "1/1"),
    ({"containers": [_container(ready=True, **RUNNING)], "metadata": {"deletionTimestamp": "2026-05-01T12:00:00Z"}}, "Terminating", "1/1"),
    ({"phase": "Pending", "containers": [_container(waiting={"reason": "PodInitializing"})], "initContainerStatuses": [_container("init", waiting={"reason": "CrashLoopBackOff"})]}, "Init:CrashLoopBackOff", "0/1"),
    ({"phase": "Pending", "containers": [_container(waiting={"reason": "PodInitializing"})], "initContainerStatuses": [_container("a", terminated={"exitCode": 0}), _container("b", **RUNNING)]}, "Init:1/2", "0/1"),
    ({"phase": "Pending", "containers": [_container(waiting={"reason": "PodInitializing"})], "initContainerStatuses": [_container("a", terminated={"exitCode": 1, "reason": "Error"})]}, "Init:Error", "0/1"),
    ({"containers": [_container(ready=True, **RUNNING)], "init_spec": [{"name": "proxy", "restartPolicy": "Always"}], "initContainerStatuses": [_container("proxy", ready=True, **RUNNING)]}, "Running", "2/2"),
])
async def test_a_pods_status_is_the_one_kubectl_prints(shop, fields, status, ready):
    if fields.get("containers") == []:
        fields = {**fields, "containers": None}
    row = _status_of(shop, **{k: (dict(v) if isinstance(v, dict) else v) for k, v in fields.items()})
    assert (row["status"], row["ready"]) == (status, ready)


async def test_status_questions_find_their_pods(shop):
    pods = {p["metadata"]["name"]: p for p in shop.objects["Pod"]}
    pods["checkout-1"]["status"].update(phase="Succeeded", containerStatuses=[_container(terminated={"exitCode": 0, "reason": "Completed"})])
    pods["worker-1"]["status"].update(phase="Pending", containerStatuses=[_container(waiting={"reason": "PodInitializing"})],
                                      initContainerStatuses=[_container("init", waiting={"reason": "CrashLoopBackOff"})])
    assert (await _matched("list completed pods in shop", "Pod", ("status", "=", "Completed")))[1] == ["checkout-1"]
    assert (await _matched("which pods in shop are crash looping", "Pod", ("status", "=", "CrashLoopBackOff")))[1] == ["checkout-3", "worker-1"]
    result, names = await _matched("list pending pods in shop", "Pod", ("status", "=", "pending"))
    assert names == ["worker-1"] and result["query"]["filters"] == [{"column": "phase", "op": "=", "value": "Pending"}]
    assert (await _matched("which pods in shop are not ready", "Pod", ("status", "=", "NotReady")))[1] == ["checkout-3", "checkout-1", "worker-1"]  # most restarts first


# ---------------------------------------------------------------- pods: usage and the order they come in

_SHARES = [f"{r}_usage_pct_of_{of}" for r in ("cpu", "memory") for of in ("request", "limit")]
_DEFAULT_SORT = [{"column": c, "desc": True} for c in (
    "restarts", "memory_usage_pct_of_limit", "cpu_usage_pct_of_limit", "memory_usage_pct_of_request", "cpu_usage_pct_of_request")]


def _pods(shop, *specs):
    """The cluster's pods: `(name, restarts, {container: (memory used, memory limit)})`, a None is not reported or not set."""
    shop.objects["Pod"], shop.objects["PodMetrics"] = [], []
    for name, restarts, containers in specs:
        raw = fx.pod(name)
        raw["spec"]["containers"] = [
            {"name": c, "resources": {"requests": {}, "limits": {"memory": limit} if limit else {}}} for c, (_used, limit) in containers.items()
        ]
        raw["status"]["containerStatuses"] = [
            {"name": c, "ready": True, "restartCount": restarts if i == 0 else 0, "state": {"running": {}}} for i, c in enumerate(containers)
        ]
        shop.objects["Pod"].append(raw)
        used = [{"name": c, "usage": {"cpu": "100m", "memory": u}} for c, (u, _limit) in containers.items() if u]
        if used:
            shop.objects["PodMetrics"].append({"metadata": {"name": name, "namespace": "shop"}, "containers": used})


async def test_a_pod_shows_its_total_usage_and_its_fullest_container(shop):
    _pods(
        shop,
        ("two", 0, {"app": ("950Mi", "1Gi"), "sidecar": ("10Mi", "1Gi")}),
        ("one-limit", 0, {"app": ("300Mi", None), "sidecar": ("256Mi", "512Mi")}),
        ("no-limit", 0, {"app": ("300Mi", None)}),
        ("no-metrics", 0, {"app": (None, "1Gi")}),
    )
    t = (await _run("list pods in shop", {"kind": "Pod", "namespace": "shop"}))["table"]
    rows = {r["name"]: r for r in (dict(zip(t["columns"], r)) for r in t["rows"])}
    types = dict(zip(t["columns"], t["column_types"]))
    assert types["cpu_usage"] == "cpu" and types["memory_usage"] == "memory" and all(types[c] == "percent" for c in _SHARES)
    assert (rows["two"]["memory_usage"], rows["two"]["memory_usage_pct_of_limit"], rows["two"]["cpu_usage"]) == ("960Mi", 92.8, "200m")
    assert (rows["one-limit"]["memory_usage"], rows["one-limit"]["memory_usage_pct_of_limit"]) == ("556Mi", 50.0)
    assert (rows["no-limit"]["memory_usage"], rows["no-limit"]["memory_usage_pct_of_limit"]) == ("300Mi", None)
    assert all(rows["no-metrics"][c] is None for c in table.POD_USAGE_COLUMNS)
    # The same numbers as the pod's rows in a Container table.
    for name, row in rows.items():
        containers = [c for c in _rows(await _run("containers in shop", {"kind": "Container", "namespace": "shop"})) if c["pod"] == name]
        for share in _SHARES:
            assert row[share] == max((c[share] for c in containers if c[share] is not None), default=None)


async def test_a_native_sidecars_usage_counts_and_an_init_containers_does_not(shop):
    raw = fx.pod("mesh")
    raw["spec"]["containers"][0]["resources"] = {"limits": {"memory": "1Gi"}}
    raw["spec"]["initContainers"] = [
        {"name": "migrate", "resources": {"limits": {"memory": "10Mi"}}},
        {"name": "proxy", "restartPolicy": "Always", "resources": {"limits": {"memory": "100Mi"}}},
    ]
    raw["status"]["initContainerStatuses"] = [_container("migrate", terminated={"exitCode": 0}), {**_container("proxy", ready=True, **RUNNING), "restartCount": 2}]
    shop.objects["Pod"] = [raw]
    used = {"app": ("10m", "100Mi"), "proxy": ("500m", "98Mi"), "migrate": ("1m", "9Mi")}
    shop.objects["PodMetrics"] = [{"metadata": {"name": "mesh", "namespace": "shop"}, "containers": [{"name": n, "usage": {"cpu": c, "memory": m}} for n, (c, m) in used.items()]}]
    [pod] = _rows(await _run("list pods in shop", {"kind": "Pod", "namespace": "shop"}))
    assert (pod["cpu_usage"], pod["memory_usage"], pod["memory_usage_pct_of_limit"]) == ("510m", "198Mi", 98.0)
    containers = {c["container"]: c for c in _rows(await _run("containers in shop", {"kind": "Container", "namespace": "shop"}))}
    assert set(containers) == {"app", "proxy"}
    assert (containers["proxy"]["memory_limit"], containers["proxy"]["restarts"], containers["proxy"]["ready"]) == ("100Mi", 2, True)


async def test_a_finished_pod_keeps_its_row_without_usage(shop):
    next(p for p in shop.objects["Pod"] if p["metadata"]["name"] == "checkout-1")["status"]["phase"] = "Succeeded"
    row = next(r for r in _rows(await _run("list pods in shop", {"kind": "Pod", "namespace": "shop"})) if r["name"] == "checkout-1")
    assert all(row[c] is None for c in table.POD_USAGE_COLUMNS)


async def test_pods_without_metrics_are_listed_in_order_with_a_gap(shop):
    shop.forbidden.add("PodMetrics")
    result = await _run("list pods in shop", {"kind": "Pod", "namespace": "shop"})
    assert any("usage columns are empty" in g for g in result["table"]["gaps"])
    rows = _rows(result)
    assert len(rows) == 6 and rows[0]["name"] == "checkout-3" and all(r[c] is None for r in rows for c in table.POD_USAGE_COLUMNS)
    shop.objects["Pod"] = []
    empty = (await _run("list pods in shop", {"kind": "Pod", "namespace": "shop"}))["table"]
    assert empty["gaps"] == [] and any("nothing of this kind matched" in n for n in empty["notes"])


@pytest.mark.parametrize("kind, name", [("Pod", "name"), ("Container", "pod")])
async def test_with_no_order_stated_most_restarts_come_first_then_the_fullest(shop, kind, name):
    _pods(
        shop,
        ("unknown", 0, {"app": (None, "1Gi")}),
        ("half", 0, {"app": ("512Mi", "1Gi")}),
        ("full", 0, {"app": ("1000Mi", "1Gi")}),
        ("restarted", 7, {"app": (None, None)}),
    )
    result = await _run("list them in shop", {"kind": kind, "namespace": "shop"})
    assert [r[name] for r in _rows(result)] == ["restarted", "full", "half", "unknown"]
    assert result["table"]["query"]["sort"] == _DEFAULT_SORT


async def test_a_stated_limit_keeps_the_pods_that_restarted_most(shop):
    _pods(shop, *((f"p-{i:03}", i, {"app": ("1Mi", "1Gi")}) for i in range(250)))
    result = await _run("list 10 pods in shop", {"kind": "Pod", "namespace": "shop", "limit": 10})
    assert result["table"]["matched"] == 250 and [r["restarts"] for r in _rows(result)] == list(range(249, 239, -1))


async def test_a_listing_past_what_one_reads_says_so(shop, monkeypatch):
    from k8s_agent.tools import read

    monkeypatch.setattr(read, "MAX_LISTED", 150)
    shop.page_size = 100
    shop.objects["Pod"] = [fx.pod(f"bulk-{i}") for i in range(250)]
    t = (await _run("list pods in shop", {"kind": "Pod", "namespace": "shop"}))["table"]
    assert t["returned"] == 150 and t["truncated"] is True and any("one listing reads (150)" in g for g in t["gaps"])


async def test_a_stated_order_replaces_the_default(shop):
    stated = [{"column": "name", "desc": True}]
    result = await _run("list pods in shop by name, descending", {"kind": "Pod", "namespace": "shop", "sort": stated})
    names = [r["name"] for r in _rows(result)]
    assert result["table"]["query"]["sort"] == stated and names == sorted(names, reverse=True)


async def test_other_kinds_have_no_default_order_and_no_usage(shop):
    t = (await _run("list deployments in shop", {"kind": "Deployment", "namespace": "shop"}))["table"]
    assert t["query"]["sort"] == [] and not set(table.POD_USAGE_COLUMNS) & set(t["columns"])


# ---------------------------------------------------------------- a kind served in another version


async def test_a_kind_served_in_another_version_is_listed_as_the_server_prints_it(shop, monkeypatch):
    from k8s_agent.tools import discovery, read

    async def not_served(*_args, **_kwargs):
        raise read.KindNotServed("this cluster does not serve OCIRepository")

    monkeypatch.setattr(read, "list_views", not_served)
    shop.objects["OCIRepository"] = [{"metadata": {"name": "charts", "namespace": "shop"}}]
    discovery.forget()
    unserved = (await _run("list ocirepositories in shop", {"kind": "OCIRepository", "namespace": "shop"}))["table"]
    shop.extra_resources = [fx.api_resource("source.toolkit.fluxcd.io", "v1beta2", "ocirepositories", "OCIRepository")]
    discovery.forget()
    served = (await _run("list ocirepositories in shop", {"kind": "OCIRepository", "namespace": "shop"}))["table"]
    discovery.forget()
    assert unserved["gaps"] == ["this cluster does not serve OCIRepository"] and unserved["matched"] == 0
    assert served["gaps"] == [] and served["matched"] == 1 and served["api_version"] == "source.toolkit.fluxcd.io/v1beta2"
    assert any("v1beta2" in n for n in served["notes"])
