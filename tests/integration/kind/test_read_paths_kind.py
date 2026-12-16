"""The read paths against a real kube-apiserver and real kubelets (a local kind cluster; see conftest.py).

What the fakes cannot show: that the API server answers a metadata-only list (PartialObjectMetadataList) and counts the
rest of a list (remainingItemCount), that a watch from a fresh list's resourceVersion reports only what changes after
it, that a real stream is cut at its byte cap, and what a real kubelet serves through a Node's proxy (its /pods with
every pod spec, a container's log, /stats/summary). Each test works in a namespace of its own (the `namespace`
fixture), deleted afterwards.
"""

import asyncio
import base64
import json
import time

import pytest

pytest.importorskip("kubernetes")

from test_k8s_capabilities import ScriptedLLM, _ctx  # noqa: E402

from k8s_agent.capabilities import check_health, find_workload, query_resources  # noqa: E402
from k8s_agent.tools import client, discovery, kube_read, read, typed_objects  # noqa: E402

pytestmark = [pytest.mark.kind, pytest.mark.asyncio]

BUSYBOX = "busybox:1.36"
PAUSE = "registry.k8s.io/pause:3.10"
# Values no scrubbing pattern recognises: only structure (an env name/value pair) or literal replacement keeps them out.
LITERAL_PASSWORD = "opensesame-plain-0451"
SECRET_VALUE = "Zq7vLm2xWkQ9rT-kind"


@pytest.fixture
def reads(kind_kube, monkeypatch):
    """Every module's `get_client()` answers with the kind cluster's client."""
    monkeypatch.setattr(client, "_kube", kind_kube)
    discovery.forget(kind_kube)
    return kind_kube


def _deployment(name, namespace, replicas=0):
    return {"apiVersion": "apps/v1", "kind": "Deployment",
            "metadata": {"name": name, "namespace": namespace, "annotations": {"note": "x" * 2000}},
            "spec": {"replicas": replicas, "selector": {"matchLabels": {"app": name}},
                     "template": {"metadata": {"labels": {"app": name}},
                                  "spec": {"terminationGracePeriodSeconds": 1, "containers": [{"name": "app", "image": PAUSE, "imagePullPolicy": "IfNotPresent"}]}}}}


def _configmap(name, namespace):
    return {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": name, "namespace": namespace}, "data": {"k": "v"}}


async def _printing_pod(kube, namespace, name="printer"):
    """A pod with a literal env password and a mounted Secret, which prints both to its log; running, with its node."""
    secret = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "creds", "namespace": namespace},
              "data": {"password": base64.b64encode(SECRET_VALUE.encode()).decode()}}
    await kube.create(await discovery.resolve(kube, "Secret", "v1"), namespace, secret, False)
    pod = {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "namespace": namespace, "labels": {"app": name}},
           "spec": {"terminationGracePeriodSeconds": 1, "containers": [{
               "name": "app", "image": BUSYBOX, "imagePullPolicy": "IfNotPresent",
               "command": ["sh", "-c", "echo mounted=$(cat /etc/creds/password); echo DB_PASSWORD=$DB_PASSWORD; sleep 3600"],
               "env": [{"name": "DB_PASSWORD", "value": LITERAL_PASSWORD}],
               "volumeMounts": [{"name": "creds", "mountPath": "/etc/creds"}]}],
               "volumes": [{"name": "creds", "secret": {"secretName": "creds"}}]}}
    await kube.create("Pod", namespace, pod, False)
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        live = await kube.get_clean("Pod", name, namespace)
        if (live.get("status") or {}).get("phase") == "Running":
            await asyncio.sleep(2)  # its first lines are written
            return live["spec"]["nodeName"]
        await asyncio.sleep(1)
    raise AssertionError(f"pod {namespace}/{name} did not start")


# ---------------------------------------------------------------- metadata-only listings, counts, concurrent reads


async def test_names_are_listed_as_metadata_only_by_the_real_server(reads, namespace):
    for i in range(3):
        await reads.create("Deployment", namespace, _deployment(f"meta-{i}", namespace), False)
    page = reads._request("GET", f"/apis/apps/v1/namespaces/{namespace}/deployments", [("limit", 1)], accept=client._METADATA_LIST_ACCEPT)
    assert page["kind"] == "PartialObjectMetadataList" and "spec" not in page["items"][0]
    listed = await reads.list_metadata("Deployment", namespace)
    assert sorted(i["metadata"]["name"] for i in listed) == ["meta-0", "meta-1", "meta-2"]
    assert all(set(i) == {"metadata"} and "annotations" not in i["metadata"] and i["metadata"].get("uid") for i in listed)
    workloads = await read.list_workloads(namespace)
    assert sorted((w["kind"], w["name"]) for w in workloads) == [("Deployment", f"meta-{i}") for i in range(3)]
    assert namespace in await read.namespace_names()
    found = await find_workload.run(_ctx("find_workload", f"why is meta-1 in {namespace} not running?", llm=ScriptedLLM()))
    assert found["resolution"] == {"scope": "deployment", "namespace": namespace, "name": "meta-1"}


async def test_counts_come_from_the_servers_own_count_beyond_one_page(reads, namespace):
    for i in range(12):
        await reads.create("ConfigMap", namespace, _configmap(f"cm-{i}", namespace), False)
    listed = await reads.list_clean("ConfigMap", namespace)  # the 12 and kube-root-ca.crt
    page = reads._request("GET", f"/api/v1/namespaces/{namespace}/configmaps", [("limit", 1)], accept=client._METADATA_LIST_ACCEPT)
    assert page["metadata"].get("continue") and page["metadata"].get("remainingItemCount") == len(listed) - 1
    assert await reads.count("ConfigMap", namespace) == (len(listed), True)
    # A field selector: the server gives no remainingItemCount, so the metadata pages are counted.
    assert await reads.count("ConfigMap", namespace, None, "metadata.name!=nothing") == (len(listed), True)
    assert await reads.count("ConfigMap", namespace, None, "metadata.name!=nothing", max_items=5) == (5, False)
    contents = {c["kind"]: c for c in (await typed_objects.namespace_contents(reads, namespace))["contents"]}
    assert contents["ConfigMap"]["count"] == len(listed) and contents["ConfigMap"]["more"] is False


async def test_health_and_listing_read_at_once_against_the_real_server(reads, namespace):
    await _printing_pod(reads, namespace)
    resolution = {"find_workload": {"resolution": {"scope": "namespace", "namespace": namespace, "name": None}}}
    health, table = await asyncio.gather(
        check_health.run(_ctx("check_health", f"check namespace {namespace}", results=resolution)),
        query_resources.run(_ctx("query_resources", f"cpu and memory of every container in namespace {namespace}",
                                 llm=ScriptedLLM(f'QUERY_JSON: {{"kind": "Container", "namespace": "{namespace}"}}'))),
    )
    assert health["report"]["summary"]["pods"] == 1 and health["report"]["scope"]["namespace"] == namespace
    assert table["table"]["returned"] == 1 and table["table"]["rows"][0][:2] == [namespace, "printer"]
    text = json.dumps([health, table])
    assert LITERAL_PASSWORD not in text and SECRET_VALUE not in text


# ---------------------------------------------------------------- watches and waits


async def test_a_collection_watch_reports_what_changes_after_it_starts(reads, namespace):
    for i in range(3):
        await reads.create("ConfigMap", namespace, _configmap(f"before-{i}", namespace), False)
    kind = await discovery.resolve(reads, "ConfigMap", "v1")

    async def later():
        await asyncio.sleep(2)
        await reads.create("ConfigMap", namespace, _configmap("after", namespace), False)

    started = time.monotonic()
    watched, _ = await asyncio.gather(reads.watch(kind, namespace, timeout_seconds=20, max_events=1), later())
    assert [(e["type"], e["object"]["metadata"]["name"]) for e in watched["events"]] == [("ADDED", "after")]
    assert watched["truncated"] is True and time.monotonic() - started < 15
    # A named object starts with its current state.
    named = await reads.watch(kind, namespace, name="before-1", timeout_seconds=2)
    assert [(e["type"], e["object"]["metadata"]["name"]) for e in named["events"]] == [("ADDED", "before-1")]


async def test_a_named_wait_sees_a_creation_and_a_quiet_object_times_out(reads, namespace):
    async def later():
        await asyncio.sleep(3)
        await reads.create("ConfigMap", namespace, _configmap("later", namespace), False)

    created, _ = await asyncio.gather(
        kube_read.kube_read({"verb": "wait", "kind": "ConfigMap", "namespace": namespace, "name": "later", "for": "create", "timeoutSeconds": 40}),
        later(),
    )
    assert created["satisfied"] is True and "error" not in created
    await reads.create("Deployment", namespace, _deployment("quiet", namespace), False)
    started = time.monotonic()
    quiet = await kube_read.kube_read({"verb": "wait", "kind": "Deployment", "namespace": namespace, "name": "quiet",
                                       "for": "condition=Bogus", "timeoutSeconds": 8})
    assert quiet["timed_out"] is True and "error" not in quiet and time.monotonic() - started < 25


# ---------------------------------------------------------------- streaming caps


async def test_a_real_answer_is_cut_at_its_byte_cap(reads):
    metrics = await reads.raw_get_any("/metrics", max_bytes=2000)
    assert metrics["truncated"] is True and "apiserver" in metrics["text"] and len(metrics["text"]) < 3000
    node = (await reads.list_clean("Node"))[0]["metadata"]["name"]
    proxied = await reads.proxy("Node", node, path="/metrics", max_bytes=1500)
    assert proxied["truncated"] is True and len(proxied["body"]) < 2500


# ---------------------------------------------------------------- a real kubelet through the Node's proxy


async def test_a_real_kubelet_answers_through_the_nodes_proxy_scrubbed(reads, namespace):
    node = await _printing_pod(reads, namespace)
    nodes = await discovery.resolve(reads, "Node", "v1")

    # /pods: every pod on the node, as write.py sends it: the scrub list of every pod there, then cleaned as Pods.
    values, complete = await reads.node_pod_secret_values(node)
    assert complete is True and SECRET_VALUE in values
    pods = await reads.proxy(nodes, node, path="/pods", scrub=client.scrub_literals(values))
    assert "printer" in pods["body"] and "DB_PASSWORD" in pods["body"]
    assert LITERAL_PASSWORD not in pods["body"] and SECRET_VALUE not in pods["body"] and "last-applied-configuration" not in pods["body"]
    # Bounded below the answer's size: still cleaned as Pods first, then cut.
    raw, _ = reads._send_capped("GET", f"/api/v1/nodes/{node}/proxy/pods", accept="*/*", max_bytes=client.MAX_KUBELET_PODS_BYTES)
    assert b"managedFields" in raw and len(raw) > 4000
    cut = await reads.proxy(nodes, node, path="/pods", max_bytes=4000, scrub=client.scrub_literals(values))
    assert cut["truncated"] is True and "managedFields" not in cut["body"] and LITERAL_PASSWORD not in cut["body"]

    # A container's log, which prints the mounted Secret and the env password: scrubbed of the pod's Secret values.
    path = f"/containerLogs/{namespace}/printer/app"
    assert client.kubelet_pod(path) == (namespace, "printer")
    values, complete = await reads.pod_secret_values(namespace, "printer")
    assert complete is True
    logs = await reads.proxy(nodes, node, path=path, scrub=client.scrub_literals(values))
    assert "mounted=[REDACTED]" in logs["body"] and SECRET_VALUE not in logs["body"] and LITERAL_PASSWORD not in logs["body"]

    # A kubelet path that holds no pod's text is read as it is.
    summary = await reads.proxy(nodes, node, path="/stats/summary")
    assert '"node"' in summary["body"] and node in summary["body"]
