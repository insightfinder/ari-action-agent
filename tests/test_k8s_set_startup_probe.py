"""`set_startup_probe`: the time one container of a Deployment may take to start, end to end against the fake API.

Uses the fake cluster of test_k8s_change_actions.py. Its `checkout` has a startup probe (initialDelaySeconds 60,
10 x 10s: 160s); the tests give it a liveness probe whose exec check carries the canary, or remove its startup
probe, as each case needs.
"""

import json
import sys
from pathlib import Path

import pytest

pytest.importorskip("kubernetes")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import k8s_fixtures as fx  # noqa: E402
import test_k8s_change_actions as ca  # noqa: E402
from test_k8s_capabilities import _change  # noqa: E402

from common.capabilities_base import StepRefused  # noqa: E402
from k8s_agent.tools import policy, views  # noqa: E402

LIVENESS = {"exec": {"command": ["sh", "-c", f"curl -f --user admin:{fx.CANARY} localhost:15672/health"]}, "periodSeconds": 30,  # gitleaks:allow
            "failureThreshold": 6, "initialDelaySeconds": 120, "timeoutSeconds": 20}


@pytest.fixture
def cluster(monkeypatch):
    # The worker's key for check fingerprints (its payload encryption key); not set in unit tests otherwise.
    monkeypatch.setattr(views, "_digest_key", lambda: b"k" * 32)
    return ca.build_cluster(monkeypatch)


def _container(cluster):
    return ca._obj(cluster, "Deployment", "checkout")["spec"]["template"]["spec"]["containers"][0]


def _no_startup_probe(cluster, liveness=True):
    c = _container(cluster)
    c.pop("startupProbe", None)
    if liveness:
        c["livenessProbe"] = json.loads(json.dumps(LIVENESS))
    return c


def _time(quote):
    return _change(action="set_startup_probe", startup_time_quote=quote)


@pytest.mark.parametrize(
    "prompt,asked",
    [
        ("give deployment checkout 20 minutes to start", True),
        ("checkout needs 10 minutes to start up, add a startup probe", True),
        ("set the startupProbe failureThreshold of checkout to 60", True),
        ("checkout 启动需要 10 分钟，加一个启动探针", True),
        ("checkout restarted 5 times, fix it", False),
        ("set the liveness timeout of checkout to 30s", False),
    ],
)
def test_asks_startup_change(prompt, asked):
    assert policy.asks_startup_change(prompt) is asked


@pytest.mark.asyncio
async def test_a_startup_probe_is_added_by_copying_the_liveness_check(cluster):
    _no_startup_probe(cluster)
    prompt = "checkout needs 20 minutes to start, add a startup probe"
    result = await ca._propose(prompt, _time("20 minutes"))
    pa = result["pending_action"]
    assert pa["action"] == "set_startup_probe" and pa["container"] == "app"
    # 20 min at the liveness probe's 30s period.
    assert (pa["failure_threshold"], pa["period_seconds"]) == (40, 30)
    assert pa["copy_check_from"] == "livenessProbe" and pa["check_digest"]
    assert pa["after"]["startupProbe"].startswith("exec check copied from the liveness probe")
    assert pa["risk_tier"] == "medium"
    assert any("progressDeadlineSeconds" in r["message"] for r in pa["risks"])
    assert any(c["field"] == "startupProbe" for c in pa["persistence"]["changes"])
    # The check is copied into the dry run, never into the proposal.
    [dry] = cluster.patches
    probe = dry["body"]["spec"]["template"]["spec"]["containers"][0]["startupProbe"]
    assert dry["dry_run"] and probe["exec"] == LIVENESS["exec"] and probe["failureThreshold"] == 40 and probe["periodSeconds"] == 30
    assert probe["initialDelaySeconds"] == 0 and probe["timeoutSeconds"] == 20
    assert fx.CANARY not in json.dumps(result)


@pytest.mark.asyncio
async def test_adding_one_is_applied_once_and_verified(cluster):
    _no_startup_probe(cluster)
    pa = await ca._approved(cluster, "give checkout 20 minutes to start", _time("20 minutes"))
    cluster.auto_rollout = True
    result = await ca._apply(pa)
    assert result["status"] == "succeeded"
    assert _container(cluster)["startupProbe"]["exec"] == LIVENESS["exec"]
    assert fx.CANARY not in json.dumps(result)
    cluster.patches.clear()
    again = await ca._apply(pa, attempt=2)
    assert again["applied"]["already_at_target"] is True and not cluster.patches


@pytest.mark.asyncio
async def test_a_changed_liveness_check_is_not_copied(cluster):
    _no_startup_probe(cluster)
    pa = await ca._approved(cluster, "give checkout 20 minutes to start", _time("20 minutes"))
    _container(cluster)["livenessProbe"]["exec"]["command"] = ["true"]
    with pytest.raises(RuntimeError, match="probes changed since the proposal"):
        await ca._apply(pa)
    assert not cluster.patches


@pytest.mark.asyncio
async def test_an_existing_startup_probe_gets_more_time_and_keeps_its_check(cluster):
    _container(cluster)["startupProbe"]["httpGet"] = {"path": "/ready", "port": 8080}
    pa = await ca._approved(cluster, "give checkout 10 minutes to start", _time("10 minutes"))
    # (600 - initialDelaySeconds 60) / periodSeconds 10.
    assert (pa["failure_threshold"], pa["period_seconds"], pa["copy_check_from"]) == (54, 10, None)
    cluster.auto_rollout = True
    result = await ca._apply(pa)
    assert result["status"] == "succeeded"
    probe = _container(cluster)["startupProbe"]
    assert probe["failureThreshold"] == 54 and probe["httpGet"] == {"path": "/ready", "port": 8080}


@pytest.mark.asyncio
async def test_probe_fields_this_action_does_not_set_go_the_generic_way(cluster, monkeypatch):
    """The coordinator's wording on stg: every field of the probe. Only failureThreshold and periodSeconds are this
    action's, so the request is written out as operations and no stated value (timeoutSeconds 10) is dropped."""
    from k8s_agent.capabilities import propose_change
    from k8s_agent.tools import kube_read, sealing

    monkeypatch.setattr(kube_read, "get_client", lambda: cluster)
    monkeypatch.setenv(sealing.KEY_ENV, "test-sealing-key-0123456789-abcdefghij")  # gitleaks:allow
    prompt = ("Set the startup probe of container app in deployment checkout in namespace shop to initialDelaySeconds 0, "
              "timeoutSeconds 10, periodSeconds 10, failureThreshold 30. This extends the startup window to 300 seconds.")
    probe = {"initialDelaySeconds": 0, "timeoutSeconds": 10, "periodSeconds": 10, "failureThreshold": 30}
    op = {"verb": "patch", "kind": "Deployment", "namespace": "shop", "name": "checkout", "patch_type": "strategic",
          "body": {"spec": {"template": {"spec": {"containers": [{"name": "app", "startupProbe": probe}]}}}}}
    llm = ca.ScriptedLLM(_change(action="set_startup_probe", failure_threshold=30, failure_threshold_quote="failureThreshold 30"),
                         "OPERATIONS_JSON: " + json.dumps({"operations": [op]}))
    result = await propose_change.run(ca._ctx("propose_change", prompt, results=ca._resolved("checkout"), llm=llm))
    pa = result["pending_action"]
    assert pa["action"] == "kube_operations" and len(llm.prompts) == 2 and "OPERATIONS_JSON" in llm.prompts[1]
    changes = {c["path"].rsplit(".", 1)[-1]: c["after"] for c in pa["dry_run"][0]["diff"]["changes"]}
    assert changes == {"failureThreshold": 30, "initialDelaySeconds": 0, "timeoutSeconds": 10}
    # One field, or a time: still this action.
    assert policy.asks_startup_change("set the startupProbe failureThreshold of checkout to 30")
    spec = __import__("k8s_agent.actions", fromlist=["REGISTRY"]).REGISTRY["set_startup_probe"]
    assert not spec.beyond.search("set the startupProbe failureThreshold of checkout to 30")
    assert not spec.beyond.search("give checkout 10 minutes to start, its startup timed out")


@pytest.mark.asyncio
async def test_failure_threshold_stated_in_the_request(cluster):
    result = await ca._propose(
        "set the startupProbe failureThreshold of checkout to 30",
        _change(action="set_startup_probe", failure_threshold=30, failure_threshold_quote="failureThreshold of checkout to 30"),
    )
    assert result["pending_action"]["failure_threshold"] == 30


@pytest.mark.asyncio
async def test_less_time_is_proposed_as_a_high_risk(cluster):
    pa = (await ca._propose("give checkout 2 minutes to start", _time("2 minutes")))["pending_action"]
    # (120 - initialDelaySeconds 60) / periodSeconds 10: written as asked, not raised back to what it was.
    assert (pa["failure_threshold"], pa["period_seconds"]) == (6, 10)
    [shortened] = [r for r in pa["risks"] if "shortens" in r["message"]]
    assert shortened["level"] == "high" and "from 160s to 2 min (120s)" in shortened["message"]
    assert pa["risk_tier"] == "high"


@pytest.mark.asyncio
async def test_the_values_the_startup_probe_already_has_are_refused_as_nothing_to_change(cluster):
    result = await ca._propose(
        "set the startupProbe failureThreshold of checkout to 10",
        _change(action="set_startup_probe", failure_threshold=10, failure_threshold_quote="failureThreshold of checkout to 10"),
    )
    assert "nothing to change" in result["refusal"]["reason"] and not cluster.patches


@pytest.mark.asyncio
async def test_no_probe_to_copy_is_refused(cluster):
    _no_startup_probe(cluster, liveness=False)
    _container(cluster).pop("readinessProbe")
    result = await ca._propose("give checkout 20 minutes to start", _time("20 minutes"))
    assert "no liveness or startup probe" in result["refusal"]["reason"]


@pytest.mark.asyncio
async def test_more_than_an_hour_is_proposed_as_a_high_risk(cluster):
    pa = (await ca._propose("give checkout 2 hours to start", _time("2 hours")))["pending_action"]
    assert pa["failure_threshold"] == 714  # (7200 - initialDelaySeconds 60) / periodSeconds 10, as asked
    [long] = [r for r in pa["risks"] if "over 60 min (3600s)" in r["message"]]
    assert long["level"] == "high" and "120 min (7200s)" in long["message"] and "restarted only after that long" in long["message"]
    assert pa["risk_tier"] == "high"


@pytest.mark.asyncio
async def test_exactly_an_hour_is_proposed(cluster):
    _no_startup_probe(cluster)
    pa = (await ca._propose("give checkout 1 hour to start", _time("1 hour")))["pending_action"]
    assert (pa["failure_threshold"], pa["period_seconds"]) == (120, 30)


@pytest.mark.asyncio
async def test_a_time_not_in_the_request_is_refused(cluster):
    result = await ca._propose("give checkout more time to start", _time("30 minutes"))
    assert "does not state one start time" in result["refusal"]["reason"]


@pytest.mark.asyncio
async def test_not_asked_for_is_refused(cluster):
    result = await ca._propose("checkout restarted 5 times", _time("20 minutes"))
    assert result["refusal"]["asked_for"] == "set_startup_probe"


@pytest.mark.asyncio
async def test_the_same_probe_set_by_someone_else_is_refused(cluster):
    _no_startup_probe(cluster)
    pa = await ca._approved(cluster, "give checkout 20 minutes to start", _time("20 minutes"))
    # kubectl sets exactly the approved probe before the approval arrives.
    body = {"spec": {"template": {"spec": {"containers": [{"name": "app", "startupProbe": {
        **LIVENESS, "initialDelaySeconds": 0, "failureThreshold": 40, "periodSeconds": 30}}]}}}}
    await cluster.patch("Deployment", "checkout", "shop", body, "application/strategic-merge-patch+json", False,
                        field_manager="kubectl-patch")
    cluster.patches.clear()
    with pytest.raises(StepRefused, match="done by someone else"):
        await ca._apply(pa, attempt=1)
    # A retry (the worker lost) reads who set it: kubectl, not this agent.
    with pytest.raises(StepRefused, match="done by someone else"):
        await ca._apply(pa, attempt=2)
    assert not cluster.patches


@pytest.mark.asyncio
async def test_the_write_itself_refuses_a_check_that_changed_after_the_re_check(cluster):
    # Between the approval-time re-check and the write, the liveness check changes: the copy is not made.
    from k8s_agent.actions import get

    _no_startup_probe(cluster)
    pa = await ca._approved(cluster, "give checkout 20 minutes to start", _time("20 minutes"))
    spec = get("set_startup_probe")
    _container(cluster)["livenessProbe"]["exec"]["command"] = ["true"]
    # A refusal, not a failure: a retry would find the same changed check.
    with pytest.raises(StepRefused, match="changed since the proposal, so it was not copied"):
        await spec.build_operations(cluster, spec.patch_action(pa))


def test_the_fingerprint_is_keyed():
    probe = {"exec": {"command": ["redis-cli", "-a", "secret", "ping"]}}
    import hashlib

    plain = hashlib.sha256(json.dumps(views.probe_check(probe), sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]
    original = views._digest_key
    try:
        views._digest_key = lambda: b"a" * 32
        a = views.probe_digest(probe)
        views._digest_key = lambda: b"b" * 32
        b = views.probe_digest(probe)
        views._digest_key = lambda: None
        none = views.probe_digest(probe)
    finally:
        views._digest_key = original
    assert a and b and a != b and plain not in (a, b) and none is None


@pytest.mark.asyncio
async def test_without_the_key_no_check_is_copied(cluster, monkeypatch):
    _no_startup_probe(cluster)
    monkeypatch.setattr(views, "_digest_key", lambda: None)
    result = await ca._propose("give checkout 20 minutes to start", _time("20 minutes"))
    assert "TEMPORAL_PAYLOAD_ENCRYPTION_KEY" in result["refusal"]["reason"] and not cluster.patches


@pytest.mark.parametrize(
    "quote,seconds",
    [("2 minutes (120 seconds)", 120), ("10 minutes", 600), ("600s", 600), ("10分钟", 600), ("2 minutes or 3 minutes", None),
     ("5", None)],
)
def test_stated_duration(quote, seconds):
    assert policy.stated_duration(quote, f"give it {quote} to start") == seconds


@pytest.mark.asyncio
async def test_a_readiness_probe_alone_gets_no_startup_probe(cluster):
    # No startup or liveness probe: nothing restarts the container while it starts today, so a startup probe gives
    # it no more time and only adds restarts. Refused as ineffective.
    c = _no_startup_probe(cluster, liveness=False)
    c["readinessProbe"] = {"httpGet": {"path": "/ready", "port": 8080}, "periodSeconds": 10, "failureThreshold": 3}
    result = await ca._propose("give checkout 20 seconds to start", _time("20 seconds"))
    reason = result["refusal"]["reason"]
    assert "no liveness or startup probe" in reason and "generic operation" in reason
    assert not cluster.patches


@pytest.mark.asyncio
async def test_a_write_time_read_error_is_redacted(cluster, monkeypatch):
    from k8s_agent.tools import write

    _no_startup_probe(cluster)
    pa = await ca._approved(cluster, "give checkout 20 minutes to start", _time("20 minutes"))

    async def get(*_args, **_kwargs):
        raise fx.api_error(503, f"etcd unavailable token={fx.CANARY}", "ServiceUnavailable")

    monkeypatch.setattr(cluster, "get", get)
    from k8s_agent.actions import get as spec_of

    with pytest.raises(RuntimeError, match="building the change failed") as failed:
        await write.patch_workload(spec_of("set_startup_probe").patch_action(pa))
    assert fx.CANARY not in str(failed.value)
