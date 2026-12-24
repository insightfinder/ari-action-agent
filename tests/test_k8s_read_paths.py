"""How the read paths read: names as metadata only, independent reads at once, one step's pod Secrets read once, a
pod's spec taken from the read that holds it, and the response model's copy of long lists one line per record."""

import asyncio
import base64
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import k8s_coverage_fakes as cf  # noqa: E402
import test_k8s_kubectl_reads as _kubectl_reads  # noqa: E402

from k8s_agent import stepkit  # noqa: E402
from k8s_agent.tools import client, read  # noqa: E402

pytestmark = pytest.mark.asyncio
# The kubectl reads' fixture: a coverage fake cluster.
cluster = _kubectl_reads.cluster


@pytest.fixture
def reads(cluster, monkeypatch):
    monkeypatch.setattr(read, "get_client", lambda: cluster)
    return cluster


async def test_workloads_and_namespaces_are_listed_as_names_only_and_at_once(reads, monkeypatch):
    full, names, running, peak = [], [], [0], [0]
    original_list, original_meta = reads.list, reads.list_metadata

    async def listed(kind, *args, **kwargs):
        full.append(kind)
        return await original_list(kind, *args, **kwargs)

    async def metadata(kind, *args, **kwargs):
        names.append(getattr(kind, "name", kind))
        running[0] += 1
        peak[0] = max(peak[0], running[0])
        await asyncio.sleep(0.01)
        running[0] -= 1
        return await original_meta(kind, *args, **kwargs)

    monkeypatch.setattr(reads, "list", listed)
    monkeypatch.setattr(reads, "list_metadata", metadata)
    workloads = await read.list_workloads()
    assert {"kind": "Deployment", "namespace": "shop", "name": "checkout"} in workloads and {"kind": "StatefulSet", "namespace": "shop", "name": "db"} in workloads
    assert sorted(names) == ["CronJob", "DaemonSet", "Deployment", "StatefulSet"] and peak[0] == 4
    assert await read.namespace_names() == ["ari", "shop"]
    # `list` is reached only through list_metadata (the fake builds one from the other); no full-object list is asked for.
    assert all(k in names for k in full)


async def test_a_metadata_list_carries_identity_only(reads):
    listed = await reads.list_metadata("Secret", "shop")
    assert listed and set(listed[0]) == {"metadata"} and "annotations" not in listed[0]["metadata"] and "labels" not in listed[0]["metadata"]
    assert client.identity_metadata({"metadata": {"name": "a", "annotations": {"x": "y"}, "managedFields": [1], "uid": "u"}}) == {"name": "a", "uid": "u"}


async def test_one_steps_pod_text_reads_each_namespace_and_pod_once(reads, monkeypatch):
    pod_reads = []
    original = reads.pod_secret_values

    async def counted(namespace, pod, **kwargs):
        pod_reads.append(pod)
        return await original(namespace, pod, **kwargs)

    monkeypatch.setattr(reads, "pod_secret_values", counted)
    with client.pod_text_scope():
        for _ in range(3):
            text = client.PodText(reads)
            assert await text.scrub("shop", "checkout-1", f"failed with {cf.SECRET_VALUE}") == "failed with [REDACTED]"
            await text.scrub("shop", "checkout-2", "x")
    assert pod_reads == ["checkout-1", "checkout-2"] and reads.namespace_secret_reads == 1
    # Outside a step's scope every instance reads for itself.
    await client.PodText(reads).scrub("shop", "checkout-1", "x")
    assert reads.namespace_secret_reads == 2


async def test_a_capability_step_runs_inside_one_pod_text_scope():
    seen = []

    @stepkit.scrubbed_errors
    async def run(ctx):
        seen.append(client._pod_text_scope.get())
        return {}

    await run(None)
    assert seen == [{}] and client._pod_text_scope.get() is None


async def test_the_spec_a_read_holds_is_not_read_again():
    class _Kube(client.Kube):
        def __init__(self):
            self.paths = []

        def _request(self, method, path, query=None, body=None, content_type=None, accept="application/json"):
            self.paths.append(path)
            if path.endswith("/secrets/db"):
                return {"data": {"password": base64.b64encode(cf.SECRET_VALUE.encode()).decode()}}
            if path.endswith("/secrets"):
                return {"items": [], "metadata": {}}
            raise AssertionError(path)

    kube = _Kube()
    pod = {"metadata": {"namespace": "shop", "name": "p1"},
           "spec": {"volumes": [{"name": "v", "secret": {"secretName": "db"}}]},
           "status": {"containerStatuses": [{"name": "c", "lastState": {"terminated": {"message": f"pw {cf.SECRET_VALUE}"}}}]}}
    out = await client.PodText(kube).pod(pod)
    assert cf.SECRET_VALUE not in json.dumps(out) and not any(p.endswith("/pods/p1") for p in kube.paths)


async def test_the_response_prompt_carries_long_lists_one_line_per_record_and_loses_nothing():
    rows = [["shop", f"pod-{i}", "app", "100m", None, 3] for i in range(50)]
    findings = [{"kind": "Pod", "name": f"pod-{i}", "reason": "CrashLoopBackOff", "evidence": ["restarted 7 times"]} for i in range(10)]
    results = {"query_resources": {"table": {"columns": ["namespace", "name", "container", "cpu", "memory", "restarts"], "rows": rows}},
               "check_health": {"report": {"findings": findings, "gaps": ["a", "b", "c", "d"]}},
               "propose_change": {"pending_action": {"operations_display": [{"summary": f"op {i}"} for i in range(6)]}}}
    view = stepkit.prompt_view(results)
    assert [json.loads(r) for r in view["query_resources"]["table"]["rows"]] == rows
    assert [json.loads(f) for f in view["check_health"]["report"]["findings"]] == findings
    # Lists of plain values, and what the approver is shown, keep their shape.
    assert view["check_health"]["report"]["gaps"] == ["a", "b", "c", "d"]
    assert view["propose_change"]["pending_action"]["operations_display"][0] == {"summary": "op 0"}
    assert len(json.dumps(view, indent=2)) < len(json.dumps(results, indent=2)) * 0.6
    assert results["query_resources"]["table"]["rows"] == rows  # the results themselves are untouched
