"""`rollout_restart` and `delete_pod`, end to end against the fake API, plus the StatefulSet and DaemonSet
targets `find_workload` resolves. Their StatefulSet and DaemonSet forms and the other typed actions are in
test_k8s_typed_actions.py.

Uses the fake cluster of test_k8s_capabilities.py, with checkout's revision history (ReplicaSets for revisions
1-3; revision 3 is the running one), a StatefulSet `db` with pods db-0/db-1 and a DaemonSet `agent`.
"""

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

pytest.importorskip("kubernetes")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import k8s_fixtures as fx  # noqa: E402
import test_k8s_capabilities as base  # noqa: E402
from test_k8s_capabilities import ScriptedLLM, _change, _ctx, _resolved  # noqa: E402

from k8s_agent.capabilities import apply_approved_change, check_health, find_workload, propose_change  # noqa: E402
from common.capabilities_base import StepRefused  # noqa: E402
from k8s_agent.tools import policy, read, rollout, views, write  # noqa: E402

_RESTARTED_AT = "kubectl.kubernetes.io/restartedAt"


@pytest.fixture
def cluster(monkeypatch):
    return build_cluster(monkeypatch)


def build_cluster(monkeypatch):
    fake = fx.FakeClient(base._cluster(), logs={})
    monkeypatch.setattr(read, "get_client", lambda: fake)
    monkeypatch.setattr(write, "get_client", lambda: fake)
    # The key the agent fingerprints probe checks and rollback templates with (TEMPORAL_PAYLOAD_ENCRYPTION_KEY).
    monkeypatch.setattr(views, "_digest_key", lambda: b"k" * 32)
    monkeypatch.setattr(rollout, "POLL_SECONDS", 0)
    monkeypatch.setattr(rollout, "STABILITY_SECONDS", 0)
    checkout = next(d for d in fake.objects["Deployment"] if d["metadata"]["name"] == "checkout")
    checkout["metadata"]["uid"] = "uid-checkout"
    checkout["metadata"]["annotations"]["deployment.kubernetes.io/revision"] = "3"
    checkout["spec"]["template"]["metadata"]["labels"]["app"] = "checkout"
    fake.objects["ReplicaSet"] = [
        fx.replicaset("checkout", 1, "registry.example/checkout:1.0", "6b8d9f5c4"),
        fx.replicaset("checkout", 2, "registry.example/checkout:1.1", "5c8d7f6b4"),
        fx.replicaset("checkout", 3, "registry.example/checkout:1.2", fx.TEMPLATE_HASH, replicas=3),
        fx.replicaset("other", 7, "registry.example/other:9", "9f8d7c6b5"),
        *(rs for rs in fake.objects["ReplicaSet"] if not rs["metadata"]["name"].startswith("checkout-")),
    ]
    fake.objects["StatefulSet"] = [fx.statefulset("db", labels=fx.HELM_LABELS)]
    fake.objects["DaemonSet"] = [fx.daemonset("agent")]
    fake.objects["Pod"] += [
        fx.owned_pod("db-0", "StatefulSet", "db"),
        fx.owned_pod("db-1", "StatefulSet", "db", node="node-b"),
        fx.owned_pod("agent-x7k2p", "DaemonSet", "agent"),
        fx.owned_pod("agent-q9m4z", "DaemonSet", "agent", node="node-b"),
    ]
    return fake


def _workload(kind, name, namespace="shop"):
    return {"find_workload": {"resolution": {"scope": "workload", "kind": kind, "namespace": namespace, "name": name}}}


async def _propose(prompt, change, results=None):
    return await propose_change.run(_ctx("propose_change", prompt, results=results or _resolved("checkout"), llm=ScriptedLLM(change)))


async def _approved(cluster, prompt, change, results=None):
    result = await _propose(prompt, change, results)
    assert "pending_action" in result, result
    cluster.patches.clear()
    cluster.deletes.clear()
    return fx.a2a_round_trip(result["pending_action"])


async def _apply(pa, attempt=None):
    ctx = _ctx("apply_approved_change", "", params=pa, confirmed=True, attempt=attempt)
    return (await apply_approved_change.run(ctx))["action_result"]


def _obj(cluster, kind, name):
    return next(o for o in cluster.objects[kind] if o["metadata"]["name"] == name)


# ---------------------------------------------------------------- intent gates (code, not the model)


@pytest.mark.parametrize(
    "prompt",
    [
        "restart checkout",
        "do a rollout restart of deployment checkout",
        "重启 checkout",
        "please bounce the checkout pods",
        "滚动重启 db",
        "现在重启一下 checkout",
        "can you restart checkout?",
        "Why is it slow? Restart checkout.",
        "check why it fails and restart checkout",
        "检查为什么失败，然后重启 checkout",
    ],
)
def test_restart_is_asked_for(prompt):
    assert policy.asks_restart(prompt)


@pytest.mark.parametrize(
    "prompt",
    [
        "checkout-3 restarted 9 times; raise the memory limit to 4Gi",
        "the restart count of checkout is 9, why?",
        "resize pod checkout-1 in place without a restart: cpu limit 2",
        "原地修改，不重启",
        "checkout 重启了 5 次，内存加到 4Gi",
        "don't restart anything, just check checkout",
        "what is the restartPolicy of checkout?",
        # Health reports and questions, not requests.
        "pod 重启了很多次，请检查",
        "checkout 重启了好几次",
        "checkout 一直在重启",
        "checkout 重启失败了",
        "为什么 checkout 重启",
        "why does it restart?",
        "did checkout restart?",
        "kubectl rollout restart failed, check deploy checkout",
    ],
)
def test_restart_is_not_asked_for(prompt):
    assert not policy.asks_restart(prompt)


@pytest.mark.parametrize(
    "prompt", ["delete pod checkout-1", "kill the pod checkout-1 in shop", "删除 pod checkout-1", "checkout-1 这个 pod 删掉", "restart pod checkout-1", "重启 pod checkout-1"]
)
def test_delete_pod_is_asked_for(prompt):
    assert policy.asks_delete_pod(prompt)


@pytest.mark.parametrize(
    "prompt",
    [
        "do not delete the pod checkout-1, check it",
        "pod checkout-1 is crashing",
        "delete nothing",
        "pod checkout-1 restarted 9 times",
        "pod checkout-3 restart count is 9, raise memory to 4Gi",
        "pod checkout-3 重启了 5 次",
        "pod checkout-3 的重启次数是 9",
        "pod 重启了很多次，请检查",
        "pod checkout-1 一直在重启",
        "why does pod checkout-1 restart",
        "pod checkout-1 restart failed",
        # The negation stands between the pod and the verb.
        "checkout-1 这个 pod 不要删掉",
    ],
)
def test_delete_pod_is_not_asked_for(prompt):
    assert not policy.asks_delete_pod(prompt)


@pytest.mark.asyncio
async def test_a_restart_the_request_does_not_ask_for_is_refused(cluster):
    result = await _propose("checkout-3 restarted 9 times, what is wrong?", _change(action="rollout_restart"))
    assert result["refusal"]["asked_for"] == "rollout_restart"
    assert "does not itself ask for a restart" in result["refusal"]["reason"]
    assert not cluster.patches


@pytest.mark.asyncio
async def test_a_proposal_whose_target_kind_its_action_does_not_take_is_not_applied(cluster):
    # The guard is checked with a kind rollout_restart never takes.
    pa = await _approved(cluster, "restart checkout", _change(action="rollout_restart"))
    pa.update({"workload_kind": "CronJob", "workload": "report", "deployment": None, "target": {"kind": "CronJob", "namespace": "shop", "name": "report"}})
    with pytest.raises(RuntimeError, match="does not change a CronJob"):
        await _apply(pa)
    assert not cluster.patches


# ---------------------------------------------------------------- rollout_restart


@pytest.mark.asyncio
async def test_restart_of_a_deployment_is_proposed(cluster):
    result = await _propose("restart checkout", _change(action="rollout_restart"))
    pa = result["pending_action"]
    assert pa["action"] == "rollout_restart" and pa["target"] == {"kind": "Deployment", "namespace": "shop", "name": "checkout"}
    assert pa["deployment"] == "checkout" and pa["workload_kind"] == "Deployment"
    assert pa["restarted_at"].endswith("Z") and pa["after"] == {"restarted_at": pa["restarted_at"]}
    [dry] = cluster.patches
    assert dry["dry_run"] is True and dry["content_type"] == "application/merge-patch+json"
    assert dry["body"] == {"spec": {"template": {"metadata": {"annotations": {_RESTARTED_AT: pa["restarted_at"]}}}}}
    assert pa["risk_tier"] == "medium"
    assert any("replaces every pod of this Deployment (3)" in r["message"] for r in pa["risks"])
    assert pa["persistence"]["needed"] is False and pa["persistence"]["changes"] == []
    assert "nothing to keep in Git" in pa["drift_notice"]
    assert fx.CANARY not in json.dumps(result)


@pytest.mark.asyncio
async def test_restart_of_a_paused_deployment_is_refused(cluster):
    _obj(cluster, "Deployment", "checkout")["spec"]["paused"] = True
    result = await _propose("restart checkout", _change(action="rollout_restart"))
    assert "is paused" in result["refusal"]["reason"]


@pytest.mark.asyncio
async def test_restart_under_recreate_is_high_risk(cluster):
    _obj(cluster, "Deployment", "checkout")["spec"]["strategy"] = {"type": "Recreate"}
    pa = (await _propose("restart checkout", _change(action="rollout_restart")))["pending_action"]
    assert pa["risk_tier"] == "high" and any("Recreate" in r["message"] for r in pa["risks"])


@pytest.mark.asyncio
async def test_restart_apply_writes_once_and_verifies(cluster):
    pa = await _approved(cluster, "restart checkout", _change(action="rollout_restart"))
    cluster.auto_rollout = True
    result = await _apply(pa)
    assert result["status"] == "succeeded" and result["target"]["kind"] == "Deployment"
    template = _obj(cluster, "Deployment", "checkout")["spec"]["template"]
    assert template["metadata"]["annotations"][_RESTARTED_AT] == pa["restarted_at"]
    assert result["persistence"]["needed"] is False
    # A retried attempt finds the annotation in place and only verifies.
    cluster.patches.clear()
    again = await _apply(pa)
    assert again["applied"]["already_at_target"] is True and not cluster.patches


@pytest.mark.asyncio
async def test_restart_is_not_applied_after_a_rollout_replaced_the_pods(cluster):
    # Image automation or a Helm upgrade rolled the Deployment while the approval waited: its pods are new already.
    pa = await _approved(cluster, "restart checkout", _change(action="rollout_restart"))
    assert pa["snapshot"]["revision"] == "3"
    _obj(cluster, "Deployment", "checkout")["metadata"]["annotations"]["deployment.kubernetes.io/revision"] = "4"
    with pytest.raises(RuntimeError, match=r"already replaced its pods \(revision 3 -> 4\)"):
        await _apply(pa)
    assert not cluster.patches


@pytest.mark.asyncio
async def test_a_retried_restart_verifies_although_its_own_rollout_moved_the_revision(cluster):
    pa = await _approved(cluster, "restart checkout", _change(action="rollout_restart"))
    cluster.auto_rollout = True
    await _apply(pa)
    _obj(cluster, "Deployment", "checkout")["metadata"]["annotations"]["deployment.kubernetes.io/revision"] = "4"
    cluster.patches.clear()
    again = await _apply(pa)
    assert again["applied"]["already_at_target"] is True and not cluster.patches
    assert any("revision 3 -> 4" in c for c in again["applied"]["changed_since_proposal"])


@pytest.mark.asyncio
async def test_restart_apply_refuses_after_someone_else_restarted(cluster):
    pa = await _approved(cluster, "restart checkout", _change(action="rollout_restart"))
    _obj(cluster, "Deployment", "checkout")["spec"]["template"]["metadata"]["annotations"] = {_RESTARTED_AT: "2026-11-24T00:00:00Z"}
    with pytest.raises(RuntimeError, match="restarted since the proposal"):
        await _apply(pa)
    assert not cluster.patches


# ---------------------------------------------------------------- delete_pod


@pytest.mark.asyncio
async def test_delete_of_a_named_pod_is_proposed(cluster):
    result = await _propose("delete pod checkout-1", _change(action="delete_pod", pod="checkout-1"))
    pa = result["pending_action"]
    assert pa["target"] == {"kind": "Pod", "namespace": "shop", "name": "checkout-1"} and pa["pod_uid"] == "uid-checkout-1"
    [dry] = cluster.deletes
    assert dry == {"kind": "Pod", "name": "checkout-1", "namespace": "shop", "dry_run": True, "preconditions": {"uid": "uid-checkout-1"}}
    assert pa["risk_tier"] == "medium"
    assert any("PodDisruptionBudget checkout-pdb" in r["message"] and "does not wait for this budget" in r["message"] for r in pa["risks"])
    assert pa["persistence"]["needed"] is False
    assert fx.CANARY not in json.dumps(result)


@pytest.mark.asyncio
async def test_delete_needs_the_pod_named(cluster):
    result = await _propose("delete a checkout pod", _change(action="delete_pod"))
    assert result["refusal"]["pods"] == ["checkout-1", "checkout-2", "checkout-3"]
    assert not cluster.deletes


@pytest.mark.asyncio
async def test_delete_of_the_only_ready_pod_is_proposed_as_critical(cluster):
    result = await _propose("delete pod worker-1", _change(action="delete_pod", pod="worker-1"), _resolved("worker"))
    pa = result["pending_action"]
    assert pa["risk_tier"] == "critical" and any(r["level"] == "critical" and "No other pod" in r["message"] for r in pa["risks"])
    assert not [d for d in cluster.deletes if not d["dry_run"]]  # only the proposal's dry run was sent


@pytest.mark.asyncio
async def test_delete_apply_verifies_the_replacement(cluster):
    pa = await _approved(cluster, "delete pod checkout-1", _change(action="delete_pod", pod="checkout-1"))
    cluster.auto_replace = True
    result = await _apply(pa)
    assert result["status"] == "succeeded" and result["verification"]["replacement"] == ["checkout-1-r"]
    [write] = cluster.deletes
    assert write["dry_run"] is False and write["preconditions"] == {"uid": "uid-checkout-1"}
    assert result["target"] == {"kind": "Pod", "namespace": "shop", "name": "checkout-1"}


@pytest.mark.asyncio
async def test_delete_already_done_is_not_repeated_and_not_claimed(cluster):
    """A retry (attempt 2) after the first attempt's delete landed: not deleted again, and not reported as this
    agent's delete either. This test used to expect `already_at_target`; a gone pod records nobody, so the retry
    cannot tell its own delete from someone else's and reports the operation as unknown."""
    pa = await _approved(cluster, "delete pod checkout-1", _change(action="delete_pod", pod="checkout-1"))
    cluster.auto_replace = True
    await _apply(pa, attempt=1)
    cluster.deletes.clear()
    again = await _apply(pa, attempt=2)
    assert not cluster.deletes and again["status"] == "partially_applied" and "already_at_target" not in again["applied"]
    assert again["operations"] == [{"index": 0, "verb": "delete", "target": {"kind": "Pod", "namespace": "shop", "name": "checkout-1"},
                                    "outcome": "unknown", "now": ["pod checkout-1 no longer exists"]}]


@pytest.mark.asyncio
async def test_a_pod_already_gone_at_the_first_attempt_is_not_reported_as_deleted(cluster):
    """Someone else deleted the pod before the approval: this agent deleted nothing, so it is a refusal, not a
    success."""
    pa = await _approved(cluster, "delete pod checkout-1", _change(action="delete_pod", pod="checkout-1"))
    cluster.objects["Pod"].remove(_obj(cluster, "Pod", "checkout-1"))
    with pytest.raises(StepRefused, match="pod checkout-1 no longer exists.*Nothing was changed"):
        await _apply(pa, attempt=1)
    assert not cluster.deletes


@pytest.mark.asyncio
async def test_a_pod_already_terminating_at_the_first_attempt_is_not_reported_as_deleted(cluster):
    pa = await _approved(cluster, "delete pod checkout-1", _change(action="delete_pod", pod="checkout-1"))
    _obj(cluster, "Pod", "checkout-1")["metadata"]["deletionTimestamp"] = fx.iso(0)
    with pytest.raises(StepRefused, match="pod checkout-1 is already being deleted"):
        await _apply(pa, attempt=1)
    assert not cluster.deletes


@pytest.mark.asyncio
async def test_a_pod_deleted_by_someone_else_just_before_the_write_is_not_reported_as_deleted(cluster, monkeypatch):
    """Gone between the re-check and the delete call: the API's 404 says this write did nothing."""
    pa = await _approved(cluster, "delete pod checkout-1", _change(action="delete_pod", pod="checkout-1"))
    real_delete = cluster.delete

    async def someone_else_first(kind, name, namespace, dry_run, grace_period_seconds=None, preconditions=None):
        if not dry_run:
            cluster.objects["Pod"].remove(_obj(cluster, "Pod", name))
        return await real_delete(kind, name, namespace, dry_run, grace_period_seconds, preconditions)

    monkeypatch.setattr(cluster, "delete", someone_else_first)
    with pytest.raises(StepRefused, match="had already been changed by someone else when this agent's write reached the API"):
        await _apply(pa, attempt=1)
    assert not cluster.deletes


def _reads_fail(cluster, monkeypatch, kind):
    real_get = cluster.get

    async def get(k, name, namespace=None):
        if k == kind:
            raise fx.api_error(403, f"{k} is forbidden right now", "Forbidden")
        return await real_get(k, name, namespace)

    monkeypatch.setattr(cluster, "get", get)


@pytest.mark.asyncio
async def test_a_delete_that_fails_before_it_is_sent_ends_the_step(cluster, monkeypatch):
    """No retry for a delete after a failure before the DELETE: a retry that then found the pod
    gone could not tell this agent's delete from someone else's."""
    pa = await _approved(cluster, "delete pod checkout-1", _change(action="delete_pod", pod="checkout-1"))
    _reads_fail(cluster, monkeypatch, "Pod")
    with pytest.raises(StepRefused, match="failed before its change was sent .*Forbidden.*Nothing was changed. It is not retried"):
        await _apply(pa, attempt=1)
    assert not cluster.deletes


@pytest.mark.asyncio
async def test_a_patch_that_fails_before_it_is_sent_is_still_retried(cluster, monkeypatch):
    """A patch's retry tells its own write by the field owner, so the failure stays retryable."""
    pa = await _approved(cluster, "scale checkout to 5", _SCALE5)
    _reads_fail(cluster, monkeypatch, "Deployment")
    with pytest.raises(Exception, match="forbidden right now") as failed:
        await _apply(pa, attempt=1)
    assert not isinstance(failed.value, StepRefused) and not cluster.patches


@pytest.mark.asyncio
async def test_a_scale_someone_else_already_made_is_not_reported_as_applied(cluster):
    """The same rule for every action: replicas already at the approved number on the first
    attempt were set by someone else, so the approval is refused, not reported as this agent's change."""
    from k8s_agent.tools.client import PATCH_MERGE

    pa = await _approved(cluster, "scale checkout to 5", _SCALE5)
    # Someone else's kubectl scale, before the approval.
    await cluster.patch("Deployment", "checkout", "shop", {"spec": {"replicas": 5}}, PATCH_MERGE, False)
    with pytest.raises(StepRefused, match="replicas changed from 3 to 5; it already holds what was approved, done by someone else"):
        await _apply(pa, attempt=1)
    assert len(cluster.patches) == 1  # only someone else's


@pytest.mark.asyncio
async def test_a_retry_after_its_own_scale_still_verifies(cluster):
    pa = await _approved(cluster, "scale checkout to 5", _SCALE5)
    cluster.auto_rollout = True
    await _apply(pa, attempt=1)
    cluster.patches.clear()
    again = await _apply(pa, attempt=2)
    assert again["applied"]["already_at_target"] is True and again["status"] == "succeeded" and not cluster.patches
    assert again["applied"]["field_manager"] == "ari-k8s-agent"


@pytest.mark.asyncio
async def test_a_retry_refuses_a_scale_someone_else_made_after_the_first_attempt_failed(cluster):
    """The first attempt failed before writing; someone scaled by hand before the retry. The replicas field is
    owned by kubectl, not this agent: refused, not reported as applied."""
    from k8s_agent.tools.client import PATCH_MERGE

    pa = await _approved(cluster, "scale checkout to 5", _SCALE5)
    await cluster.patch("Deployment", "checkout", "shop", {"spec": {"replicas": 5}}, PATCH_MERGE, False, "scale", field_manager="kubectl")
    cluster.patches.clear()
    with pytest.raises(StepRefused, match="replicas changed from 3 to 5; it already holds what was approved, done by someone else"):
        await _apply(pa, attempt=2)
    assert not cluster.patches


@pytest.mark.asyncio
async def test_a_retry_counts_a_field_it_shares_with_an_applier_as_its_own(cluster):
    """A server-side apply of the same value makes its manager a co-owner; this agent's write still counts."""
    pa = await _approved(cluster, "scale checkout to 5", _SCALE5)
    cluster.auto_rollout = True
    await _apply(pa, attempt=1)
    managed = _obj(cluster, "Deployment", "checkout")["metadata"]["managedFields"]
    managed.append({"manager": "flux", "operation": "Apply", "fieldsV1": {"f:spec": {"f:replicas": {}}}})
    cluster.patches.clear()
    again = await _apply(pa, attempt=2)
    assert again["applied"]["already_at_target"] is True and not cluster.patches


def _failing_write(cluster, monkeypatch, manager):
    """The write lands as `manager` (this agent's own, or someone else's just ahead of it), then the call fails."""
    real = cluster.patch

    async def patch(kind, name, namespace, body, content_type, dry_run, subresource=None, field_manager="ari-k8s-agent"):
        if dry_run:
            return await real(kind, name, namespace, body, content_type, dry_run, subresource, field_manager=field_manager)
        await real(kind, name, namespace, body, content_type, dry_run, subresource, field_manager=manager)
        raise fx.api_error(500, "etcdserver: request timed out", "InternalError")

    monkeypatch.setattr(cluster, "patch", patch)


@pytest.mark.asyncio
async def test_a_write_that_failed_after_someone_elses_same_change_is_refused(cluster, monkeypatch):
    pa = await _approved(cluster, "scale checkout to 5", _SCALE5)
    _failing_write(cluster, monkeypatch, "kubectl")
    with pytest.raises(StepRefused, match="had already been changed by someone else"):
        await _apply(pa, attempt=1)


@pytest.mark.asyncio
async def test_a_write_that_failed_after_landing_is_reported_applied(cluster, monkeypatch):
    pa = await _approved(cluster, "scale checkout to 5", _SCALE5)
    cluster.auto_rollout = True
    _failing_write(cluster, monkeypatch, "ari-k8s-agent")
    result = await _apply(pa, attempt=1)
    assert "etcdserver" in result["applied"]["applied_despite_error"] and result["status"] == "succeeded"


async def _unreadable_owners(*_args):
    raise RuntimeError("could not read Deployment shop/checkout: HTTP 503")


@pytest.mark.asyncio
async def test_a_retry_that_cannot_read_who_set_it_does_not_claim_it(cluster, monkeypatch):
    from k8s_agent.tools import read

    pa = await _approved(cluster, "scale checkout to 5", _SCALE5)
    cluster.auto_rollout = True
    await _apply(pa, attempt=1)
    cluster.patches.clear()
    monkeypatch.setattr(read, "get_field_owners", _unreadable_owners)
    with pytest.raises(StepRefused, match=r"who set it could not be read \(RuntimeError: could not read Deployment") as refused:
        await _apply(pa, attempt=2)
    assert "Nothing was changed" not in str(refused.value) and not cluster.patches


@pytest.mark.asyncio
async def test_a_write_error_keeps_its_outcome_when_the_owner_cannot_be_read(cluster, monkeypatch):
    from k8s_agent.tools import read

    pa = await _approved(cluster, "scale checkout to 5", _SCALE5)
    cluster.auto_rollout = True
    _failing_write(cluster, monkeypatch, "ari-k8s-agent")
    monkeypatch.setattr(read, "get_field_owners", _unreadable_owners)
    result = await _apply(pa, attempt=1)
    assert "etcdserver" in result["applied"]["applied_despite_error"]


@pytest.mark.asyncio
async def test_an_approval_for_a_deployments_pod_that_names_another_workloads_pod_is_refused(cluster):
    # The pod must still belong to the workload the approver saw.
    pa = await _approved(cluster, "delete pod checkout-1", _change(action="delete_pod", pod="checkout-1"))
    uid = _obj(cluster, "Pod", "db-1")["metadata"]["uid"]
    pa.update({"pod": "db-1", "pod_uid": uid, "target": {"kind": "Pod", "namespace": "shop", "name": "db-1"}})
    pa["snapshot"]["pod_uid"] = uid
    with pytest.raises(RuntimeError, match="no longer a pod of Deployment checkout"):
        await _apply(pa)
    assert not cluster.deletes


@pytest.mark.asyncio
async def test_a_pod_name_only_inside_a_longer_one_is_not_taken(cluster):
    import copy

    longer = copy.deepcopy(_obj(cluster, "Pod", "checkout-1"))
    longer["metadata"].update({"name": "checkout-10", "uid": "uid-checkout-10"})
    cluster.objects["Pod"].append(longer)
    result = await _propose("delete pod checkout-10", _change(action="delete_pod", pod="checkout-1"))
    assert "not clear" in result["refusal"]["reason"] and not cluster.deletes


@pytest.mark.asyncio
async def test_delete_apply_on_an_older_chart_is_refused_with_the_rule(cluster, monkeypatch):
    async def forbidden(*_a, **_k):
        raise fx.api_error(403, 'pods "checkout-1" is forbidden: cannot delete resource "pods"', "Forbidden")

    monkeypatch.setattr(cluster, "delete", forbidden)
    result = await _propose("delete pod checkout-1", _change(action="delete_pod", pod="checkout-1"))
    assert 'lacks delete on "pods"' in result["refusal"]["reason"]


# ---------------------------------------------------------------- find_workload / check_health with other kinds


@pytest.mark.asyncio
async def test_find_workload_resolves_a_statefulset_by_name(cluster):
    llm = ScriptedLLM()
    result = await find_workload.run(_ctx("find_workload", "restart statefulset db", llm=llm))
    assert result["resolution"] == {"scope": "workload", "kind": "StatefulSet", "namespace": "shop", "name": "db"}
    assert llm.prompts == []


@pytest.mark.asyncio
async def test_find_workload_resolves_statefulset_and_daemonset_pods(cluster):
    result = await find_workload.run(_ctx("find_workload", "delete pod db-1", llm=ScriptedLLM()))
    assert result["resolution"]["kind"] == "StatefulSet"
    result = await find_workload.run(_ctx("find_workload", "delete pod agent-x7k2p", llm=ScriptedLLM()))
    assert result["resolution"]["kind"] == "DaemonSet" and result["resolution"]["name"] == "agent"


@pytest.mark.asyncio
async def test_find_workload_takes_a_statefulset_from_the_model(cluster):
    llm = ScriptedLLM('RESOLUTION_JSON: {"scope": "workload", "kind": "StatefulSet", "namespace": "shop", "name": "db", "confident": true}')
    result = await find_workload.run(_ctx("find_workload", "restart the database", llm=llm, options={"namespace": "shop"}))
    assert result["resolution"]["kind"] == "StatefulSet"
    assert '"shop/db (StatefulSet)"' in llm.prompts[0]


@pytest.mark.asyncio
async def test_check_health_of_a_statefulset_looks_at_its_own_pods_only(cluster):
    _obj(cluster, "StatefulSet", "db")["status"]["readyReplicas"] = 1
    result = await check_health.run(_ctx("check_health", "check db", results=_workload("StatefulSet", "db"), options={"include_logs": False}))
    report = result["report"]
    assert report["scope"] == {"type": "workload", "namespace": "shop", "deployment": None, "kind": "StatefulSet", "name": "db"}
    assert report["summary"]["pods"] == 2 and report["summary"]["deployments"] == 0
    assert {f["name"] for f in report["findings"]} <= {"db", "db-0", "db-1"}
    assert any(f["kind"] == "StatefulSet" and f["reason"] == "ReplicasUnavailable" and "1/2" in f["evidence"] for f in report["findings"])
    assert list(report["container_resources"]) == ["shop/db"]


# ---------------------------------------------------------------- a late approval


_SCALE5 = _change(action="scale", replicas=5, replicas_quote="to 5")


def _aged(pa, hours):
    return {**pa, "created_at": (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()}


async def _apply_with(pa, options):
    ctx = _ctx("apply_approved_change", "", params=pa, confirmed=True, options=options)
    return (await apply_approved_change.run(ctx))["action_result"]


@pytest.mark.asyncio
async def test_a_change_approved_after_the_deployment_was_made_again_is_not_applied(cluster):
    pa = await _approved(cluster, "scale checkout to 5", _SCALE5)
    _obj(cluster, "Deployment", "checkout")["metadata"]["uid"] = "uid-checkout-recreated"
    with pytest.raises(RuntimeError, match="deleted and created again"):
        await _apply(pa)
    assert not cluster.patches


@pytest.mark.asyncio
async def test_a_proposal_from_before_the_uid_was_recorded_still_applies(cluster):
    pa = await _approved(cluster, "scale checkout to 5", _SCALE5)
    pa["snapshot"].pop("deployment_uid")
    cluster.auto_rollout = True
    assert (await _apply(pa))["status"] == "succeeded"


@pytest.mark.asyncio
async def test_resources_someone_changed_while_the_approval_waited_refuse_the_change(cluster):
    pa = await _approved(cluster, "set the memory limit of checkout to 3Gi", _change(action="set_resources", container="app", resources={"limits": {"memory": {"value": "3Gi", "quote": "memory limit of checkout to 3Gi"}}}))
    container = _obj(cluster, "Deployment", "checkout")["spec"]["template"]["spec"]["containers"][0]
    container["resources"]["requests"]["cpu"] = "750m"
    with pytest.raises(RuntimeError, match="container app resources changed since the proposal"):
        await _apply(pa)
    assert not cluster.patches


@pytest.mark.asyncio
async def test_an_approval_older_than_a_day_is_not_applied(cluster):
    pa = _aged(await _approved(cluster, "scale checkout to 5", _SCALE5), 25)
    with pytest.raises(RuntimeError, match="more than the 24 hours an approval stays valid"):
        await _apply(pa)
    assert not cluster.patches


@pytest.mark.parametrize(
    "seconds,said",
    [(1, "1 second"), (7.2, "7 seconds"), (89, "89 seconds"), (600, "10 minutes"), (3600, "60 minutes"),
     (86400, "24 hours"), (91800, "25.5 hours"), (3 * 86400, "3 days"), (3.5 * 86400, "3.5 days")],
)
def test_ages_and_limits_read_as_people_say_them(seconds, said):
    """Not "0.0 hours" or "0.002 hours"."""
    assert apply_approved_change._duration(seconds) == said


@pytest.mark.parametrize("options", [{"proposal_max_age_hours": 48}, {"proposal_max_age_hours": 0}])
@pytest.mark.asyncio
async def test_the_age_limit_is_an_option(cluster, options):
    pa = _aged(await _approved(cluster, "scale checkout to 5", _SCALE5), 25)
    cluster.auto_rollout = True
    assert (await _apply_with(pa, options))["status"] == "succeeded"


@pytest.mark.asyncio
async def test_a_change_already_written_is_verified_however_old_its_proposal(cluster):
    # The step's first attempt wrote it; a retry after the limit must not turn that into "nothing was changed".
    pa = await _approved(cluster, "scale checkout to 5", _SCALE5)
    cluster.auto_rollout = True
    await _apply(pa)
    cluster.patches.clear()
    again = await _apply(_aged(pa, 30))
    assert again["applied"]["already_at_target"] is True and again["status"] == "succeeded" and not cluster.patches


@pytest.mark.asyncio
async def test_a_scale_up_after_someone_changed_the_pods_cpu_or_memory_is_not_applied(cluster):
    # The proposal's estimate of where the new pods fit was made from the old requests.
    pa = await _approved(cluster, "scale checkout to 5", _SCALE5)
    _obj(cluster, "Deployment", "checkout")["spec"]["template"]["spec"]["containers"][0]["resources"]["requests"]["memory"] = "4Gi"
    with pytest.raises(RuntimeError, match="estimate of where the new pods fit no longer holds"):
        await _apply(pa)
    assert not cluster.patches


@pytest.mark.asyncio
async def test_a_scale_down_does_not_depend_on_the_pods_cpu_or_memory(cluster):
    pa = await _approved(cluster, "scale checkout to 2", _change(action="scale", replicas=2, replicas_quote="to 2"))
    _obj(cluster, "Deployment", "checkout")["spec"]["template"]["spec"]["containers"][0]["resources"]["requests"]["memory"] = "4Gi"
    cluster.auto_rollout = True
    assert (await _apply(pa))["status"] == "succeeded"


# ---------------------------------------------------------------- a write that errored


async def _failing_delete(*_args, **_kwargs):
    raise fx.api_error(500, "etcdserver: request timed out", "InternalError")


@pytest.mark.asyncio
async def test_a_failed_delete_is_refused_not_retried(cluster, monkeypatch):
    # Retried, the step would find the pod deleted by someone else meanwhile and count it as its own.
    pa = await _approved(cluster, "delete pod checkout-1", _change(action="delete_pod", pod="checkout-1"))
    monkeypatch.setattr(cluster, "delete", _failing_delete)
    with pytest.raises(StepRefused, match="still as it was right after. It is not retried"):
        await _apply(pa, attempt=1)


@pytest.mark.asyncio
async def test_a_failed_delete_whose_outcome_cannot_be_read_is_refused(cluster, monkeypatch):
    from k8s_agent.tools import read

    pa = await _approved(cluster, "delete pod checkout-1", _change(action="delete_pod", pod="checkout-1"))
    monkeypatch.setattr(cluster, "delete", _failing_delete)
    real_get_pod = read.get_pod
    calls = []

    async def get_pod(namespace, name):
        calls.append(name)
        if len(calls) > 1:  # the re-read after the failed DELETE
            raise RuntimeError("could not read Pod shop/checkout-1: HTTP 503")
        return await real_get_pod(namespace, name)

    monkeypatch.setattr(read, "get_pod", get_pod)
    with pytest.raises(StepRefused, match="could not be read afterwards"):
        await _apply(pa, attempt=1)


@pytest.mark.asyncio
async def test_a_failed_patch_that_did_not_land_is_retried(cluster, monkeypatch):
    pa = await _approved(cluster, "scale checkout to 5", _SCALE5)

    async def patch(*_args, **_kwargs):
        raise fx.api_error(500, "etcdserver: request timed out", "InternalError")

    monkeypatch.setattr(cluster, "patch", patch)
    with pytest.raises(RuntimeError, match="etcdserver") as failed:
        await _apply(pa, attempt=1)
    assert not isinstance(failed.value, StepRefused)


@pytest.mark.asyncio
async def test_a_write_error_with_no_owner_on_record_is_refused(cluster, monkeypatch):
    from k8s_agent.tools import read

    pa = await _approved(cluster, "scale checkout to 5", _SCALE5)
    cluster.auto_rollout = True
    _failing_write(cluster, monkeypatch, "ari-k8s-agent")

    async def no_owner(*_args):
        return {"owners": [[]]}

    monkeypatch.setattr(read, "get_field_owners", no_owner)
    with pytest.raises(StepRefused, match="records no field manager for it"):
        await _apply(pa, attempt=1)


# ---------------------------------------------------------------- whose pod it is


def _rollout_owned(cluster, deployment="checkout"):
    """The ReplicaSet behind the deployment's pods is controlled by an Argo Rollout of the same name."""
    rs = _obj(cluster, "ReplicaSet", f"{deployment}-{fx.TEMPLATE_HASH}")
    rs["metadata"]["ownerReferences"] = [{"apiVersion": "argoproj.io/v1alpha1", "kind": "Rollout", "name": deployment, "controller": True}]


@pytest.mark.asyncio
async def test_a_pod_whose_replicaset_another_controller_owns_is_not_deleted(cluster):
    _rollout_owned(cluster)
    result = await _propose("delete pod checkout-1", _change(action="delete_pod", pod="checkout-1"))
    assert "Rollout checkout" in result["refusal"]["reason"] and not cluster.deletes


@pytest.mark.asyncio
async def test_a_delete_approved_before_another_controller_took_the_pod_is_refused(cluster):
    pa = await _approved(cluster, "delete pod checkout-1", _change(action="delete_pod", pod="checkout-1"))
    _rollout_owned(cluster)
    with pytest.raises(StepRefused, match=r"no longer a pod of Deployment checkout \(now: ReplicaSet checkout-7d9f5c6b8 \(Rollout checkout\)\)"):
        await _apply(pa, attempt=1)
    assert not [d for d in cluster.deletes if not d["dry_run"]]


# ---------------------------------------------------------------- the write names the approved object


@pytest.mark.asyncio
async def test_template_writes_carry_the_deployment_uid(cluster):
    cluster.auto_rollout = True
    pa = await _approved(cluster, "restart checkout", _change(action="rollout_restart"))
    await _apply(pa, attempt=1)
    real = [p for p in cluster.patches if not p["dry_run"]]
    assert real and real[0]["body"]["metadata"] == {"uid": "uid-checkout"}


@pytest.mark.asyncio
async def test_a_template_write_to_a_deployment_made_again_is_rejected(cluster, monkeypatch):
    pa = await _approved(cluster, "restart checkout", _change(action="rollout_restart"))
    # Deleted and made again between the approval-time re-read and the write: the API rejects the uid.
    from k8s_agent.actions import rollout_restart

    real_ops = rollout_restart.RolloutRestart.operations

    def operations(self, action):
        _obj(cluster, "Deployment", "checkout")["metadata"]["uid"] = "uid-checkout-new"
        return real_ops(self, action)

    monkeypatch.setattr(rollout_restart.RolloutRestart, "operations", operations)
    with pytest.raises(RuntimeError, match="metadata.uid"):
        await _apply(pa, attempt=1)
    assert not [p for p in cluster.patches if not p["dry_run"] and "uid-checkout-new" == p["body"].get("metadata", {}).get("uid")]



# ---------------------------------------------------------------- approval-time edges


@pytest.mark.parametrize("raw,hours", [(True, 24.0), ("soon", 24.0), (None, 24.0), (0, None), (-1, None), ("2", 2.0), (1.5, 1.5)])
def test_proposal_max_age_option(raw, hours):
    ctx = _ctx("apply_approved_change", "", options={"proposal_max_age_hours": raw})
    assert apply_approved_change._max_age_hours(ctx) == hours


@pytest.mark.asyncio
@pytest.mark.parametrize("created_at", [None, "", "yesterday"])
async def test_a_proposal_whose_age_cannot_be_told_is_refused(cluster, created_at):
    pa = await _approved(cluster, "scale checkout to 5", _SCALE5)
    pa["created_at"] = created_at
    with pytest.raises(StepRefused, match="does not say when it was made"):
        await _apply(pa, attempt=1)
    assert not [p for p in cluster.patches if not p["dry_run"]]


@pytest.mark.asyncio
async def test_a_proposal_without_target_is_still_applied(cluster):
    # Made before `target` existed: namespace and deployment name the Deployment.
    cluster.auto_rollout = True
    pa = await _approved(cluster, "scale checkout to 5", _SCALE5)
    pa.pop("target")
    result = await _apply(pa, attempt=1)
    assert result["status"] == "succeeded" and result["target"] == {"kind": "Deployment", "namespace": "shop", "name": "checkout"}


@pytest.mark.asyncio
async def test_bounds_that_cannot_be_re_read_after_the_wait_are_noted(cluster, monkeypatch):
    from k8s_agent.tools import read

    verification = {"status": "succeeded"}

    async def unreadable(*_args):
        raise RuntimeError("HTTP 503")

    monkeypatch.setattr(read, "find_autoscaler", unreadable)
    ctx = _ctx("apply_approved_change", "", params={}, confirmed=True)
    out = await apply_approved_change._check_bounds_held(ctx, {"namespace": "shop", "deployment": "web", "min": 2, "max": 9}, verification)
    assert out["status"] == "succeeded" and "could not be re-read" in out["note"]



_MEMORY_LIMIT = _change(action="set_resources", container="app", resources={"limits": {"memory": {"value": "3Gi", "quote": "memory limit to 3Gi"}}})


@pytest.mark.asyncio
async def test_resources_of_a_paused_deployment_are_refused_and_a_pause_since_the_proposal_refuses_the_approval(cluster):
    _obj(cluster, "Deployment", "checkout")["spec"]["paused"] = True
    result = await _propose("set the memory limit to 3Gi on checkout", _MEMORY_LIMIT)
    assert "is paused" in result["refusal"]["reason"], result
    _obj(cluster, "Deployment", "checkout")["spec"]["paused"] = False
    pa = await _approved(cluster, "set the memory limit to 3Gi on checkout", _MEMORY_LIMIT)
    _obj(cluster, "Deployment", "checkout")["spec"]["paused"] = True
    with pytest.raises(StepRefused, match="paused"):
        await _apply(pa)
    assert not cluster.patches



@pytest.mark.asyncio
async def test_a_value_quoted_for_another_resource_side_is_refused(cluster):
    swapped = _change(action="set_resources", container="app", resources={"requests": {"memory": {"value": "1536Mi", "quote": "memory limit to 1536Mi"}}})
    result = await _propose("set the memory limit to 1536Mi on checkout", swapped)
    assert "refusal" in result and "limit" in result["refusal"]["reason"], result
    both = _change(action="set_resources", container="app", resources={"requests": {"cpu": {"value": "500m", "quote": "cpu request and limit to 500m"}},
                                                                         "limits": {"cpu": {"value": "500m", "quote": "cpu request and limit to 500m"}}})
    assert "pending_action" in await _propose("set the cpu request and limit to 500m on checkout", both)



@pytest.mark.asyncio
async def test_an_autoscaler_bound_quoted_from_the_other_bound_is_refused(cluster):
    result = await _propose("set the HPA max to 3 for web", _change(action="set_autoscaler_bounds", min=3, min_quote="HPA max to 3"), _resolved("web"))
    assert "refusal" in result and "max" in result["refusal"]["reason"], result



@pytest.mark.asyncio
async def test_delete_of_a_lone_pod_that_is_not_ready_is_not_critical(cluster):
    # Critical only for the workload's only ready pod: a pod that is not ready takes nothing away that serves.
    pod = _obj(cluster, "Pod", "worker-1")
    pod["status"]["containerStatuses"] = [{"name": "app", "ready": False, "restartCount": 7, "state": {"waiting": {"reason": "CrashLoopBackOff"}}}]
    result = await _propose("delete pod worker-1", _change(action="delete_pod", pod="worker-1"), _resolved("worker"))
    pa = result["pending_action"]
    assert not [r for r in pa["risks"] if r["level"] == "critical"], pa["risks"]
    assert pa["risk_tier"] == "medium"


@pytest.mark.asyncio
async def test_autoscaler_bounds_are_written_to_the_autoscaler_that_was_read(cluster):
    """An HPA has no generation: one made again under the same name with the same bounds shows only in its uid."""
    hpa = fx.hpa("web", "checkout", min_=2, max_=10)
    hpa["metadata"]["uid"] = "uid-hpa-1"
    cluster.objects["HorizontalPodAutoscaler"], cluster.objects["ScaledObject"] = [hpa], []
    change = _change(action="set_autoscaler_bounds", max=12, max_quote="HPA max of checkout to 12")
    pa = await _approved(cluster, "set the HPA max of checkout to 12", change)
    hpa["metadata"]["uid"] = "uid-hpa-2"
    with pytest.raises(StepRefused):
        await _apply(pa)
    assert not [p for p in cluster.patches if not p["dry_run"]] and hpa["spec"]["maxReplicas"] == 10
    hpa["metadata"]["uid"] = "uid-hpa-1"
    assert (await _apply(pa))["status"] == "succeeded"
    [sent] = [p for p in cluster.patches if not p["dry_run"]]
    assert sent["body"]["metadata"]["uid"] == "uid-hpa-1"


@pytest.mark.asyncio
async def test_a_change_in_place_when_the_window_ends_is_succeeded_with_a_note(cluster, monkeypatch):
    monkeypatch.setattr(rollout, "STABILITY_SECONDS", 45)
    done = await rollout.wait_workload_rollout("StatefulSet", "shop", "db", fx.iso(60), 0)
    assert done["status"] == "succeeded" and done["stable_for_seconds"] == 0 and "the wait window ended" in done["note"], done
    replacement = next(p for p in cluster.objects["Pod"] if p["metadata"]["name"] == "db-0")
    replacement["metadata"].update(uid="uid-new", creationTimestamp=fx.iso(0))
    done = await rollout.wait_pod_replaced("shop", "db-0", "uid-old", "StatefulSet", "db", fx.iso(1), 0)
    assert done["status"] == "succeeded" and "the wait window ended" in done["note"], done
