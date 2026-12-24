"""CronJob resolution, health and the routing of a CronJob change, and the example requests refusals suggest.
`suspend_cronjob`, `resume_cronjob` and `create_job_from_cronjob` are typed actions (their own tests are in
test_k8s_typed_actions.py), and a CronJob change none of them covers takes the generic path.

Uses the cluster of test_k8s_change_actions.py (checkout with its ReplicaSets, StatefulSet `db`, DaemonSet
`agent`) and adds a CronJob `report` with one past run's pod.
"""

import sys
from pathlib import Path

import pytest

pytest.importorskip("kubernetes")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import k8s_fixtures as fx  # noqa: E402
from test_k8s_capabilities import ScriptedLLM, _change, _ctx, _resolved  # noqa: E402
from test_k8s_change_actions import _obj, _workload, build_cluster  # noqa: E402

from k8s_agent.capabilities import check_health, find_workload, propose_change  # noqa: E402
from k8s_agent.tools import governance  # noqa: E402

_CRON = _workload("CronJob", "report")


@pytest.fixture
def cluster(monkeypatch):
    fake = build_cluster(monkeypatch)
    fake.objects["CronJob"] = [fx.cronjob("report")]
    fake.objects["Job"] = []
    fake.objects["Pod"].append(fx.job_pod("report-29410560-x7k2p", "report-29410560"))
    return fake


async def _propose(prompt, change, results=None):
    return await propose_change.run(_ctx("propose_change", prompt, results=results or _resolved("checkout"), llm=ScriptedLLM(change)))


async def _approved(cluster, prompt, change, results=None):
    result = await _propose(prompt, change, results)
    assert "pending_action" in result, result
    cluster.patches.clear()
    return fx.a2a_round_trip(result["pending_action"])


# ---------------------------------------------------------------- example requests


def test_every_example_request_passes_its_own_gate():
    """What a refusal tells the user to ask, and what the live script asks, must be proposable."""
    import re

    import k8s_agent.actions as registry
    from test_k8s_live_script import live

    for name, spec in registry.REGISTRY.items():
        for kind in spec.workload_kinds:
            text = spec.not_asked.format(kind=kind, name="insightfinder-dailyreportworker", namespace="insightfinder")
            for example in re.findall(r'"([^"]+)"', text):
                assert spec.accepts(example), (name, example)
    ns = live.NAMESPACE
    for name, prompt in [
        ("delete_pod", f"delete pod e2e-plain-abc12 in namespace {ns}"),
        ("rollout_restart", f"restart the deployment e2e-plain in namespace {ns}"),
    ]:
        assert registry.get(name).accepts(prompt), prompt


# ---------------------------------------------------------------- CronJob resolution and health


@pytest.mark.asyncio
async def test_find_workload_resolves_a_cronjob_by_name(cluster):
    llm = ScriptedLLM()
    result = await find_workload.run(_ctx("find_workload", "suspend cronjob report", llm=llm))
    assert result["resolution"] == {"scope": "workload", "kind": "CronJob", "namespace": "shop", "name": "report"}
    assert llm.prompts == []


@pytest.mark.asyncio
async def test_find_workload_resolves_a_scheduled_run_pod_to_its_cronjob(cluster):
    result = await find_workload.run(_ctx("find_workload", "why did report-29410560-x7k2p fail?", llm=ScriptedLLM()))
    assert result["resolution"]["kind"] == "CronJob" and result["resolution"]["name"] == "report"


@pytest.mark.asyncio
async def test_check_health_of_a_cronjob_looks_at_its_runs_pods(cluster):
    _obj(cluster, "CronJob", "report")["spec"]["suspend"] = True
    result = await check_health.run(_ctx("check_health", "check report", results=_CRON, options={"include_logs": False}))
    report = result["report"]
    assert report["summary"]["pods"] == 1
    assert any(f["kind"] == "CronJob" and f["reason"] == "Suspended" and f["severity"] == "info" for f in report["findings"])


def test_a_cronjob_owns_its_scheduled_runs_and_the_runs_this_agent_started():
    # A manual run named by create_job_from_cronjob (`<cronjob>-manual-<5>`) is the CronJob's; one a person named is not.
    assert governance.is_cronjob_job("report-29410560", "report")
    assert governance.is_cronjob_job("report-manual-x2k4q", "report")
    assert not governance.is_cronjob_job("report-v2-29410560", "report")
    assert not governance.is_cronjob_job("reporter-29410560", "report")
    assert not governance.is_cronjob_job("report-manual-X2K4Q", "report")
    assert not governance.is_cronjob_job("report-adhoc", "report")
    long = "c" * 60
    assert governance.is_cronjob_job("c" * 50 + "-manual-ab12c", long)


def test_a_manual_runs_name_is_valid_wherever_a_long_name_is_cut():
    from k8s_agent.actions import planned
    from k8s_agent.actions.cronjob import manual_job_name

    for name in ("report", "c" * 60, "c" * 49 + ".daily", "c" * 49 + "-daily", "c" * 48 + ".d.daily"):
        job = manual_job_name(name)
        assert planned.dns_subdomain(job) and len(job) <= 63 and governance.is_cronjob_job(job, name), job


@pytest.mark.asyncio
async def test_a_cronjob_suspend_is_typed_and_another_change_goes_generic(cluster, monkeypatch):
    """A suspend is the typed suspend_cronjob; a change no typed action covers (the schedule) is written out by the
    model, checked and dry-run."""
    import json

    from k8s_agent.tools import kube_read, sealing

    typed = await propose_change.run(_ctx("propose_change", "suspend cronjob report", results=_CRON, llm=ScriptedLLM(_change(action="suspend_cronjob"))))
    assert typed["pending_action"]["action"] == "suspend_cronjob" and "sealed_operations" not in typed["pending_action"]

    monkeypatch.setattr(kube_read, "get_client", lambda: cluster)
    monkeypatch.setenv(sealing.KEY_ENV, "test-sealing-key-0123456789-abcdefghij")  # gitleaks:allow
    cluster.patches.clear()
    op = {"verb": "patch", "kind": "CronJob", "namespace": "shop", "name": "report", "body": {"spec": {"schedule": "0 3 * * *"}}}
    llm = ScriptedLLM(_change(action="other"), "OPERATIONS_JSON: " + json.dumps({"operations": [op]}))
    result = await propose_change.run(_ctx("propose_change", "move cronjob report to 3am", results=_CRON, llm=llm))
    pa = result["pending_action"]
    assert pa["action"] == "kube_operations" and pa["target"] == {"kind": "CronJob", "namespace": "shop", "name": "report"}
    assert pa["dry_run"][0]["diff"]["changes"] == [{"path": "spec.schedule", "before": "0 2 * * *", "after": "0 3 * * *"}]
    assert len(llm.prompts) == 2 and "CHANGE_JSON" in llm.prompts[0] and "OPERATIONS_JSON" in llm.prompts[1]
    assert cluster.patches and all(p["dry_run"] for p in cluster.patches) and _obj(cluster, "CronJob", "report")["spec"]["schedule"] == "0 2 * * *"
    # Nothing is proposed when the model writes no operations.
    nothing = await propose_change.run(_ctx("propose_change", "move cronjob report to 3am", results=_CRON, llm=ScriptedLLM(_change(action="other"))))
    assert "refusal" in nothing
