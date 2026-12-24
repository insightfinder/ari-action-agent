"""The typed actions planned as exact operations (`actions/planned.py`): label, annotate, taint, set_env,
set_service_account, set_selector, set_subject, scale of any kind with a scale subresource, autoscale, expose, run
and debug, on a fake cluster.

Proposals go through `propose_change` (the request-level router, or the typed branch for a resolved workload or
node) with a scripted model and are applied through `apply_approved_change` after the A2A round trip, so the
checks, the dry run, the sealing, the drift check, the writes and the verification are the agent's real code.
"""

import asyncio
import base64
import copy
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import k8s_coverage_fakes as cov  # noqa: E402
import k8s_fixtures as fx  # noqa: E402
from test_k8s_capabilities import ScriptedLLM, _ctx  # noqa: E402

from common.capabilities_base import StepRefused  # noqa: E402
from k8s_agent import actions  # noqa: E402
from k8s_agent.actions import kube_operations  # noqa: E402
from k8s_agent.capabilities import apply_approved_change, propose_change  # noqa: E402
from k8s_agent.tools import kube_read, operations, read, rollout, sealing, typed_objects, write  # noqa: E402

KEY = "test-sealing-key-0123456789-abcdefghij"  # gitleaks:allow
NOTHING = {"find_workload": {"resolution": None, "candidates": []}}
RS = f"checkout-{fx.TEMPLATE_HASH}"


def _named_merge(base: list, patch: list, merge) -> list:
    out = copy.deepcopy(base)
    for change in patch:
        existing = next((item for item in out if isinstance(item, dict) and item.get("name") == change.get("name")), None)
        if change.get("$patch") == "delete":
            if existing is not None:
                out.remove(existing)
        elif existing is None:
            out.append(copy.deepcopy(change))
        else:
            out[out.index(existing)] = merge(existing, change, True)
    return out


def _strategic(base, patch, strategic=False):
    """The fake's merge with what a strategic merge patch does to the lists these actions write: containers, env,
    ports and ephemeral containers merge by name, and `$patch: delete` removes an entry."""
    out = copy.deepcopy(base)
    for key, value in patch.items():
        if strategic and key in ("containers", "env", "ephemeralContainers") and isinstance(value, list):
            out[key] = _named_merge(out.get(key) or [], value, _strategic)
        elif isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _strategic(out[key], value, strategic)
        else:
            out[key] = copy.deepcopy(value)
    return out


def _pod(name, labels=None, node="node-a", owner=True, namespace="shop", tolerations=None, phase="Running"):
    pod = fx.pod(name, namespace=namespace, node=node, phase=phase)
    pod["kind"] = "Pod"
    pod["apiVersion"] = "v1"
    if labels is not None:
        pod["metadata"]["labels"] = labels
    pod["metadata"]["ownerReferences"] = [{"kind": "ReplicaSet", "name": RS, "uid": "uid-rs-checkout", "controller": True}] if owner else []
    if tolerations:
        pod["spec"]["tolerations"] = tolerations
    return pod


def _kinded(kind, obj, api_version="v1"):
    return {"kind": kind, "apiVersion": api_version, **obj}


@pytest.fixture
def cluster(monkeypatch):
    rs = fx.replicaset("checkout", 3, template_hash=fx.TEMPLATE_HASH, replicas=3)
    rs["metadata"]["uid"] = "uid-rs-checkout"
    rs["spec"] = {**(rs.get("spec") or {}), "replicas": 3, "selector": {"matchLabels": {"app": "checkout", "pod-template-hash": fx.TEMPLATE_HASH}}}
    fake = cov.CoverageClient(
        {
            "Namespace": [_kinded("Namespace", {"metadata": {"name": n, "uid": f"uid-ns-{n}", "labels": {}}}) for n in ("shop", "ari", "kube-system")],
            "Deployment": [fx.deployment("checkout"), fx.deployment("ari-k8s-agent", namespace="ari")],
            "ReplicaSet": [_kinded("ReplicaSet", rs, "apps/v1")],
            "Pod": [_pod("checkout-1", {"app": "checkout", "pod-template-hash": fx.TEMPLATE_HASH}), _pod("checkout-2", {"app": "checkout", "pod-template-hash": fx.TEMPLATE_HASH})],
            "Service": [_kinded("Service", {"metadata": {"name": "checkout", "namespace": "shop", "uid": "uid-svc-checkout"},
                                            "spec": {"selector": {"app": "checkout"}, "ports": [{"port": 80, "targetPort": 8080}]}})],
            "Node": [_kinded("Node", fx.node("node-a", labels={"pool": "general"}))],
            "DaemonSet": [_kinded("DaemonSet", {**fx.daemonset("gpu-agent", namespace="kube-system"), "spec": {
                "selector": {"matchLabels": {"app": "gpu-agent"}},
                "template": {"metadata": {"labels": {"app": "gpu-agent"}}, "spec": {"nodeSelector": {"gpu": "true"}, "containers": [{"name": "a", "image": "agent:1"}]}}}}, "apps/v1")],
            "StatefulSet": [fx.statefulset("db")],
        },
    )
    fake.auto_rollout = True
    for module in (read, write, kube_read, typed_objects):
        monkeypatch.setattr(module, "get_client", lambda: fake)
    monkeypatch.setattr(fx, "_deep_merge", _strategic)
    monkeypatch.setattr(rollout, "POLL_SECONDS", 0)
    monkeypatch.setattr(rollout, "STABILITY_SECONDS", 0)
    monkeypatch.setenv(sealing.KEY_ENV, KEY)
    monkeypatch.setenv(operations.SELF_NAMESPACE_ENV, "ari")
    monkeypatch.setenv(operations.SELF_NAMES_ENV, "ari-k8s-agent, ari-k8s-agent-worker")
    return fake


def _answer(action, **params):
    return "CHANGE_JSON: " + json.dumps({"action": action, "params": params})


async def _propose(prompt, *responses, results=NOTHING, options=None):
    llm = ScriptedLLM(*responses)
    result = await propose_change.run(_ctx("propose_change", prompt, results=results, llm=llm, options=options))
    if fx.CANARY not in prompt:
        # The planted canary (a pod template's env, a pod's env) never reaches the model.
        assert all(fx.CANARY not in p for p in llm.prompts)
    return result, llm


async def _proposed(prompt, *responses, results=NOTHING):
    result, _ = await _propose(prompt, *responses, results=results)
    assert "pending_action" in result, result
    return result["pending_action"]


async def _apply(pending_action, attempt=1):
    params = fx.a2a_round_trip(pending_action)
    ctx = _ctx("apply_approved_change", "ok", params=params, confirmed=True, attempt=attempt)
    return (await asyncio.wait_for(apply_approved_change.run(ctx), 30))["action_result"]


def _obj(cluster, kind, name):
    return next(o for o in cluster.objects.get(kind, []) if o["metadata"]["name"] == name)


def _refused(result, *words):
    assert "refusal" in result, result
    for word in words:
        assert word in result["refusal"]["reason"], result["refusal"]["reason"]
    return result["refusal"]["reason"]


def _guardrail(pa, categories, target):
    assert pa["kubernetes_change"] is True and pa["categories"] == categories
    assert pa["categories"] == sorted(set(pa["categories"]))
    assert pa["sealed_operations"].startswith("v1.") and pa["operations_digest"]
    assert {(t["kind"], t.get("namespace"), t.get("name")) for t in pa["targets"]} >= {target}
    assert pa["operations_display"] and all(d.get("category") in categories for d in pa["operations_display"])
    assert isinstance(pa["reversible"], bool) and isinstance(pa["touches_secrets"], bool) and isinstance(pa["touches_agent_itself"], bool)
    assert pa["dry_run"]


def _no_canary(*values):
    for value in values:
        assert fx.CANARY not in json.dumps(value, default=str)


def _levels(pa):
    return [r["level"] for r in pa["risks"]]


# ---------------------------------------------------------------- label and annotate


@pytest.mark.asyncio
async def test_label_a_pod_by_name_is_proposed_sealed_and_applied(cluster):
    pa = await _proposed("label pod checkout-1 in namespace shop tier=web",
                         _answer("label", kind="pod", namespace="shop", name="checkout-1", labels=[{"key": "tier", "value": "web"}]))
    assert pa["action"] == "label" and pa["target"] == {"kind": "Pod", "namespace": "shop", "name": "checkout-1"}
    _guardrail(pa, ["patch:Pod"], ("Pod", "shop", "checkout-1"))
    assert pa["after"] == {"labels": {"tier": "web"}} and pa["reversible"] is True
    # No selector reads tier, and a pod's labels are not something its ReplicaSet writes: nothing to warn about.
    assert pa["risks"] == []
    assert _obj(cluster, "Pod", "checkout-1")["metadata"]["labels"].get("tier") is None
    done = await _apply(pa)
    assert done["action"] == "label" and done["status"] == "succeeded"
    assert _obj(cluster, "Pod", "checkout-1")["metadata"]["labels"]["tier"] == "web"
    sent = [p for p in cluster.patches if not p["dry_run"]]
    assert len(sent) == 1 and sent[0]["body"]["metadata"]["labels"] == {"tier": "web"} and sent[0]["body"]["metadata"]["uid"] == "uid-checkout-1"


@pytest.mark.asyncio
async def test_removing_a_label_a_service_and_a_replicaset_select_on_says_what_follows(cluster):
    pa = await _proposed("remove label app from pod checkout-1 in namespace shop",
                         _answer("label", kind="pod", namespace="shop", name="checkout-1", labels=[{"key": "app", "value": None}]))
    messages = " ".join(r["message"] for r in pa["risks"])
    assert "Service checkout stops selecting this pod" in messages and f"ReplicaSet {RS} stops selecting its own pod" in messages
    assert pa["risk_tier"] == "high" and pa["before"] == {"labels": {"app": "checkout"}} and pa["after"] == {"labels": {}}
    done = await _apply(pa)
    assert done["status"] == "succeeded" and "app" not in _obj(cluster, "Pod", "checkout-1")["metadata"]["labels"]


@pytest.mark.asyncio
async def test_a_node_label_a_daemonset_selects_on_says_it_starts_a_pod_there(cluster):
    pa = await _proposed("label node node-a gpu=true", _answer("label", kind="node", name="node-a", labels=[{"key": "gpu", "value": "true"}]))
    assert pa["target"] == {"kind": "Node", "namespace": None, "name": "node-a"}
    assert any("DaemonSet kube-system/gpu-agent" in r["message"] and "starts a pod" in r["message"] for r in pa["risks"])
    _guardrail(pa, ["patch:Node"], ("Node", None, "node-a"))
    assert (await _apply(pa))["status"] == "succeeded" and _obj(cluster, "Node", "node-a")["metadata"]["labels"]["gpu"] == "true"


@pytest.mark.asyncio
async def test_overwriting_a_label_is_a_risk_not_a_refusal(cluster):
    pa = await _proposed("label node node-a pool=batch --overwrite", _answer("label", kind="node", name="node-a", labels=[{"key": "pool", "value": "batch"}]))
    assert any(r["level"] == "medium" and "overwrites the label pool (now general)" in r["message"] for r in pa["risks"])


@pytest.mark.parametrize("prompt,params,words", [
    ("label pod checkout-1 in shop tier=web", {"kind": "pod", "namespace": "shop", "name": "checkout-1", "labels": [{"key": "tier", "value": "api"}]}, ["does not state the label tier"]),
    ("label pod checkout-1 in shop tier=web", {"kind": "pod", "namespace": "shop", "name": "checkout-9", "labels": [{"key": "tier", "value": "web"}]}, ["does not name the pod 'checkout-9'"]),
    ("label pod checkout-1 in shop tier=web", {"kind": "pod", "namespace": "shop", "name": "checkout-1", "labels": []}, ["does not say which label"]),
    ("label pod checkout-1 in shop app=checkout", {"kind": "pod", "namespace": "shop", "name": "checkout-1", "labels": [{"key": "app", "value": "checkout"}]}, ["already has", "nothing to change"]),
    ("label pod checkout-1 in shop bad/key/x=y", {"kind": "pod", "namespace": "shop", "name": "checkout-1", "labels": [{"key": "bad/key/x", "value": "y"}]}, ["not a valid label key"]),
    ("label pod checkout-1 in shop tier=a b", {"kind": "pod", "namespace": "shop", "name": "checkout-1", "labels": [{"key": "tier", "value": "a b"}]}, ["not a valid label value"]),
    ("label pod ghost in shop tier=web", {"kind": "pod", "namespace": "shop", "name": "ghost", "labels": [{"key": "tier", "value": "web"}]}, ["does not exist"]),
    ("label pod checkout-1 tier=web", {"kind": "pod", "name": "checkout-1", "labels": [{"key": "tier", "value": "web"}]}, ["which namespace"]),
    ("label pod checkout-1 in shop tier", {"kind": "pod", "namespace": "shop", "name": "checkout-1", "labels": [{"key": "tier", "value": None}]}, ["to be removed as written"]),
])
@pytest.mark.asyncio
async def test_label_refuses_what_is_not_stated_impossible_or_already_so(cluster, prompt, params, words):
    result, _ = await _propose(prompt, _answer("label", **params))
    _refused(result, *words, "Nothing was proposed")
    assert not cluster.patches


@pytest.mark.asyncio
async def test_annotate_a_resolved_deployment_through_the_typed_branch(cluster):
    llm_answer = "CHANGE_JSON: " + json.dumps({"action": "annotate", "annotations": [{"key": "kustomize.toolkit.fluxcd.io/reconcile", "value": "disabled"}]})
    pa = await _proposed("annotate deployment checkout kustomize.toolkit.fluxcd.io/reconcile=disabled", llm_answer,
                         results={"find_workload": {"resolution": {"scope": "deployment", "namespace": "shop", "name": "checkout"}}})
    assert pa["action"] == "annotate" and pa["deployment"] == "checkout" and pa["risk_tier"] == "high"
    assert any("stops Flux reconciling" in r["message"] for r in pa["risks"])
    done = await _apply(pa)
    assert done["status"] == "succeeded"
    assert _obj(cluster, "Deployment", "checkout")["metadata"]["annotations"]["kustomize.toolkit.fluxcd.io/reconcile"] == "disabled"


@pytest.mark.asyncio
async def test_an_annotation_value_that_looks_like_a_credential_never_shows(cluster):
    prompt = f"annotate pod checkout-1 in shop api-token={fx.CANARY}"
    result, llm = await _propose(prompt, _answer("annotate", kind="pod", namespace="shop", name="checkout-1", annotations=[{"key": "api-token", "value": fx.CANARY}]))
    pa = result["pending_action"]
    _no_canary(pa["action_name"], pa["after"], pa["operations_display"], pa["dry_run"], pa["risks"], pa["notes"])
    done = await _apply(pa)
    assert done["status"] in ("succeeded", "applied_unverified")
    _no_canary(done)
    assert _obj(cluster, "Pod", "checkout-1")["metadata"]["annotations"]["api-token"] == fx.CANARY


@pytest.mark.asyncio
async def test_a_label_changed_after_the_proposal_refuses_the_apply(cluster):
    pa = await _proposed("label pod checkout-1 in namespace shop tier=web",
                         _answer("label", kind="pod", namespace="shop", name="checkout-1", labels=[{"key": "tier", "value": "web"}]))
    _obj(cluster, "Pod", "checkout-1")["metadata"]["labels"]["owner"] = "someone"
    with pytest.raises(StepRefused, match="cluster changed after this proposal"):
        await _apply(pa)
    assert not [p for p in cluster.patches if not p["dry_run"]]


@pytest.mark.asyncio
async def test_a_failed_write_is_reported_not_retried(cluster):
    pa = await _proposed("label pod checkout-1 in namespace shop tier=web",
                         _answer("label", kind="pod", namespace="shop", name="checkout-1", labels=[{"key": "tier", "value": "web"}]))
    cluster.fail_on[("patch", "Pod", "checkout-1")] = fx.api_error(500, "etcd timeout", "InternalError")
    done = await _apply(pa)
    assert done["action"] == "label" and done["status"] == "partially_applied" and done["operations"][0]["outcome"] == "unknown"
    assert "nothing is retried" in done["verification"]["detail"] and "check" not in done["verification"]
    cluster.fail_on[("patch", "Pod", "checkout-1")] = fx.api_error(422, "metadata.labels: Invalid value", "Invalid")
    with pytest.raises(StepRefused, match="was refused"):
        await _apply(pa)


@pytest.mark.asyncio
async def test_a_retried_apply_goes_on_only_when_nothing_was_sent(cluster):
    pa = await _proposed("label pod checkout-1 in namespace shop tier=web",
                         _answer("label", kind="pod", namespace="shop", name="checkout-1", labels=[{"key": "tier", "value": "web"}]))
    done = await _apply(pa, attempt=2)
    assert done["status"] == "succeeded" and _obj(cluster, "Pod", "checkout-1")["metadata"]["labels"]["tier"] == "web"


@pytest.mark.asyncio
async def test_a_retried_run_whose_create_landed_sends_nothing_again(cluster):
    _pods_start(cluster)
    pa = await _proposed("kubectl run tmp -n shop --image=busybox:1.36", _answer("run", namespace="shop", name="tmp", image="busybox:1.36"))
    await _apply(pa)
    creates = len([c for c in cluster.creates if not c["dry_run"]])
    done = await _apply(pa, attempt=2)
    assert done["action"] == "run" and done["status"] == "partially_applied" and "may have applied part" in done["verification"]["detail"]
    assert len([c for c in cluster.creates if not c["dry_run"]]) == creates


@pytest.mark.asyncio
async def test_without_a_sealing_key_nothing_is_proposed(cluster, monkeypatch):
    monkeypatch.delenv(sealing.KEY_ENV)
    result, _ = await _propose("label pod checkout-1 in namespace shop tier=web",
                               _answer("label", kind="pod", namespace="shop", name="checkout-1", labels=[{"key": "tier", "value": "web"}]))
    _refused(result, "no sealing key")


@pytest.mark.asyncio
async def test_a_planned_proposal_without_its_sealed_operations_is_refused(cluster):
    pa = await _proposed("label pod checkout-1 in namespace shop tier=web",
                         _answer("label", kind="pod", namespace="shop", name="checkout-1", labels=[{"key": "tier", "value": "web"}]))
    pa.pop("sealed_operations")
    with pytest.raises(StepRefused, match="not one this agent made"):
        await _apply(pa)


LABEL = ("label pod checkout-1 in namespace shop tier=web",
         _answer("label", kind="pod", namespace="shop", name="checkout-1", labels=[{"key": "tier", "value": "web"}]))


@pytest.mark.parametrize("tamper,match", [
    (lambda pa: pa.update(operations=[{"verb": "delete", "apiVersion": "v1", "kind": "Pod", "namespace": "shop", "name": "checkout-2"}]), None),
    (lambda pa: pa.update(targets=[{"apiVersion": "v1", "kind": "Pod", "namespace": "shop", "name": "checkout-2"}]), "targets shown"),
    (lambda pa: pa.pop("sealed_operations"), "no sealed operations"),
    (lambda pa: pa.pop("operations_digest"), "no sealed operations"),
    (lambda pa: pa.update(id="another-id"), "not sealed by this worker for this proposal"),
    (lambda pa: pa.update(created_at="2099-01-01T00:00:00+00:00"), "created_at is not the one it was sealed with"),
    (lambda pa: pa.update(check={"evicts": [{"namespace": "shop", "name": "checkout-2"}]}), None),
])
@pytest.mark.asyncio
async def test_a_confirmation_changed_on_the_way_is_refused_or_runs_only_what_was_sealed(cluster, tamper, match):
    pa = await _proposed(*LABEL)
    tamper(pa)
    if match is None:
        # Plain operations or a check beside the seal are never read: what runs is the sealed label patch of checkout-1.
        done = await _apply(pa)
        sent = [p for p in cluster.patches if not p["dry_run"]]
        assert done["status"] == "succeeded" and [p["name"] for p in sent] == ["checkout-1"] and not cluster.deletes, done
        return
    with pytest.raises(StepRefused, match=match):
        await _apply(pa)
    assert not [p for p in cluster.patches if not p["dry_run"]]


@pytest.mark.asyncio
async def test_another_proposals_seal_or_a_verb_the_action_never_sends_is_refused(cluster):
    first = await _proposed(*LABEL)
    second = await _proposed("label pod checkout-2 in namespace shop tier=web",
                             _answer("label", kind="pod", namespace="shop", name="checkout-2", labels=[{"key": "tier", "value": "web"}]))
    with pytest.raises(StepRefused, match="not sealed by this worker for this proposal"):
        await _apply({**first, "sealed_operations": second["sealed_operations"], "operations_digest": second["operations_digest"]})
    # Sealed by this worker for this very proposal, but holding a delete: label never sends one.
    payload = sealing.unseal(first["sealed_operations"], first["id"], first["operations_digest"])
    payload["operations"] = [{**payload["operations"][0], "verb": "delete", "body": None}]
    sealed, digest = sealing.seal(payload, first["id"])
    with pytest.raises(StepRefused, match="label never sends"):
        await _apply({**first, "sealed_operations": sealed, "operations_digest": digest})
    assert not [p for p in cluster.patches if not p["dry_run"]] and not cluster.deletes


@pytest.mark.asyncio
async def test_a_sealed_scale_stripped_of_its_seal_is_refused(cluster):
    # `scale` is typed for a Deployment or StatefulSet and sealed for any other kind: the action and the target's kind
    # decide which, never the fields that came back.
    cluster.objects["ReplicaSet"].append(_kinded("ReplicaSet", {"metadata": {"name": "standalone", "namespace": "shop", "uid": "uid-rs-standalone"},
                                                                "spec": {"replicas": 1, "selector": {"matchLabels": {"app": "s"}}}, "status": {"replicas": 1}}, "apps/v1"))
    pa = await _proposed("scale replicaset standalone to 3 in namespace shop",
                         _answer("scale", kind="replicaset", namespace="shop", name="standalone", replicas=3, replicas_quote="to 3"))
    pa.pop("sealed_operations")
    with pytest.raises(StepRefused, match="no sealed operations"):
        await _apply(pa)
    assert not [p for p in cluster.patches if not p["dry_run"]]


@pytest.mark.asyncio
async def test_a_namespace_label_says_what_pod_security_and_network_policies_it_changes(cluster):
    cluster.objects["NetworkPolicy"] = [{"kind": "NetworkPolicy", "metadata": {"name": "from-team-a", "namespace": "db", "uid": "uid-np"},
                                         "spec": {"podSelector": {"matchLabels": {"app": "db"}}, "ingress": [{"from": [{"namespaceSelector": {"matchLabels": {"team": "a"}}}]}]}}]
    pa = await _proposed("label namespace shop team=a pod-security.kubernetes.io/enforce=restricted",
                         _answer("label", kind="namespace", name="shop", labels=[{"key": "team", "value": "a"}, {"key": "pod-security.kubernetes.io/enforce", "value": "restricted"}]),
                         results={"find_workload": {"resolution": {"scope": "namespace", "namespace": "shop", "name": None}}})
    messages = " ".join(r["message"] for r in pa["risks"])
    assert "Pod Security level" in messages and "NetworkPolicy db/from-team-a starts allowing traffic" in messages and pa["risk_tier"] == "high"
    _guardrail(pa, ["patch:Namespace"], ("Namespace", None, "shop"))
    assert (await _apply(pa))["status"] == "succeeded" and _obj(cluster, "Namespace", "shop")["metadata"]["labels"]["team"] == "a"


@pytest.mark.asyncio
async def test_kubectl_slash_and_flag_forms_name_the_object(cluster):
    _bindings(cluster)
    pa = await _proposed("kubectl label pod/checkout-1 -n shop tier=web",
                         _answer("label", kind="pod", namespace="shop", name="checkout-1", labels=[{"key": "tier", "value": "web"}]))
    assert pa["target"]["name"] == "checkout-1"
    pa = await _proposed("kubectl set subject rolebinding viewers -n shop --serviceaccount=shop:reader",
                         _answer("set_subject", kind="rolebinding", namespace="shop", name="viewers", subjects=[{"kind": "ServiceAccount", "name": "reader", "namespace": "shop"}]))
    assert pa["after"]["subjects"][-1] == "ServiceAccount shop/reader"


@pytest.mark.parametrize("prompt,name", [
    ("remove label app from pod checkout-1 in namespace shop", "label"),
    ("remove env var FOO from deployment web", "set_env"),
    ("remove the taint dedicated from node node-a", "taint"),
    ("Remove the dedicated taint from node node-a.", "taint"),
    ("Please remove the dedicated=gpu:NoSchedule taint from node node-a", "taint"),
    ("Add the taint dedicated=gpu:NoSchedule to node node-a.", "taint"),
    ("remove user alice from rolebinding viewers in shop", "set_subject"),
])
def test_a_removal_inside_an_object_offers_only_its_action(prompt, name):
    from k8s_agent.actions import request_level

    assert [spec.name for spec in request_level.offered(prompt)] == [name]


@pytest.mark.parametrize("prompt,label,annotate", [
    ("label pod checkout-1 team=a", True, False),
    ("please add a label team=a to node node-a", True, False),
    ("the pod has the label team=a, why is it slow?", False, False),
    ("don't label the pod", False, False),
    ("annotate deployment checkout owner=team-a", False, True),
    ("why was the annotation removed?", False, False),
])
def test_label_and_annotate_are_offered_only_when_the_request_asks(prompt, label, annotate):
    assert actions.REGISTRY["label"].accepts(prompt) is label and actions.REGISTRY["annotate"].accepts(prompt) is annotate


@pytest.mark.parametrize("name,prompt,asked", [
    # Plain wordings a caller uses for these changes.
    ("label", "Tag deployment web in namespace shop with the label team=a.", True),
    ("set_env", "Set E2E_MODE to debug on deployment web in namespace shop.", True),
    ("set_env", "Set the environment variable LOG_LEVEL to debug on deployment web.", True),
    ("autoscale", "Put an HPA on deployment web in namespace shop: min 1, max 3.", True),
    ("expose", "Make deployment web in namespace shop reachable inside the cluster as the service web-svc on port 80.", True),
    # The same words that ask for nothing.
    ("label", "Which tag does deployment web run, and does it have the label team=a?", False),
    ("label", "Don't tag deployment web with the label team=a.", False),
    ("set_env", "Set the replicas of deployment web to 3.", False),
    ("set_env", "Set CPU to 2 on deployment web.", False),
    ("set_env", "Why was E2E_MODE set to debug on deployment web?", False),
    ("autoscale", "Is there an HPA on deployment web?", False),
    ("expose", "Is deployment web reachable inside the cluster through a service?", False),
    ("expose", "Make sure deployment web has 3 replicas.", False),
])
def test_plain_wordings_of_a_change_pass_its_gate(name, prompt, asked):
    assert actions.REGISTRY[name].accepts(prompt) is asked


@pytest.mark.parametrize("prompt,top", [
    ("Which nodes are using the most memory right now?", True),
    ("show the top 5 pods by cpu in namespace shop", True),
    ("Which are the busiest nodes?", True),
    ("top twenty-five pods in shop", True),
    ("top 5 pods in terms of memory use", True),
    ("top pods with more than 2 containers by cpu", True),
    ("top pods in shop by container", True),
    ("kubectl top pods", True),
    ("top pods. Most of them are in shop. by cpu", True),
    ("top 5 pods by actual usage not requests", True),
    ("top 5 pods with highest cpu utilization vs their limits", True),
    ("top 10 pods by working set", True),
    ("top 5 pods in shop, the most important namespace, by memory", True),
    # Ranked by something a top read does not have.
    ("show the top 2 pods by restarts", False),
    ("top 5 pods by age in namespace shop", False),
    ("top 3 pods with the most restarts", False),
    ("top 5 pods that restarted the most", False),
    ("top 5 containers by memory limit", False),
    ("top 3 nodes by number of pods", False),
    ("Which nodes have the label pool=batch?", False),
    ("list all nodes with their allocatable memory", False),
])
def test_ranking_nodes_by_usage_is_a_top_read(prompt, top):
    from k8s_agent.tools import policy

    assert policy.asks_top(prompt) is top


@pytest.mark.parametrize("prompt,asked", [
    ("Show me the rollout status of deployment e2e-plain in namespace ari-k8s-e2e.", True),
    ("kubectl rollout status deploy/checkout -n shop", True),
    ("What is the status of the rollout of checkout?", True),
    ("Has the rollout of checkout finished yet?", True),
    ("Restart the deployment checkout and check its pods", False),
    ("show the rollout history of checkout", False),
    ("don't check the rollout status, just list the pods", False),
])
def test_a_rollout_status_question_is_a_rollout_status_read(prompt, asked):
    from k8s_agent.tools import policy

    assert policy.asks_rollout_status(prompt) is asked


@pytest.mark.parametrize("prompt,cordon,uncordon", [
    ("Mark node node-a unschedulable.", True, False),
    # A node named as EKS names them: the dots inside the name do not end the sentence.
    ("Mark node ip-10-1-20-84.us-west-1.compute.internal unschedulable.", True, False),
    ("Mark node ip-10-1-20-84.us-west-1.compute.internal schedulable again.", False, True),
    ("Why is node ip-10-1-20-84.us-west-1.compute.internal marked unschedulable?", False, False),
    ("Mark the deploy as done. The node is unschedulable.", False, False),
])
def test_marking_a_node_unschedulable_is_a_cordon(prompt, cordon, uncordon):
    from k8s_agent.tools import policy

    assert policy.asks_cordon(prompt) is cordon and policy.asks_uncordon(prompt) is uncordon


# ---------------------------------------------------------------- taint


def _node_pods(cluster):
    cluster.objects["Pod"] += [
        _pod("bare-1", {"run": "bare-1"}, owner=False),
        _pod("tolerant-1", {"app": "t"}, tolerations=[{"key": "maintenance", "operator": "Exists", "effect": "NoExecute"}]),
    ]


@pytest.mark.asyncio
async def test_taint_a_resolved_node_no_schedule(cluster):
    llm_answer = "CHANGE_JSON: " + json.dumps({"action": "taint", "taints": [{"key": "dedicated", "value": "gpu", "effect": "NoSchedule"}]})
    pa = await _proposed("taint node node-a dedicated=gpu:NoSchedule", llm_answer,
                         results={"find_workload": {"resolution": {"scope": "node", "kind": "Node", "namespace": None, "name": "node-a"}}})
    assert pa["action"] == "taint" and pa["after"] == {"taints": ["dedicated=gpu:NoSchedule"]} and pa["before"] == {"taints": []}
    _guardrail(pa, ["patch:Node"], ("Node", None, "node-a"))
    assert "medium" in _levels(pa) and pa["reversible"] is True
    done = await _apply(pa)
    assert done["status"] == "succeeded" and "check" not in done["verification"]
    assert _obj(cluster, "Node", "node-a")["spec"]["taints"] == [{"key": "dedicated", "value": "gpu", "effect": "NoSchedule"}]


@pytest.mark.asyncio
async def test_a_no_execute_taint_names_the_pods_it_evicts_and_waits_for_them(cluster, monkeypatch):
    _node_pods(cluster)
    pa = await _proposed("taint node node-a maintenance=true:NoExecute",
                         _answer("taint", kind="node", name="node-a", taints=[{"key": "maintenance", "value": "true", "effect": "NoExecute"}]))
    risk = next(r for r in pa["risks"] if "evicts" in r["message"])
    assert risk["level"] == "critical" and "bare-1" in risk["message"] and "have no controller" in risk["message"]
    assert "tolerant-1" not in risk["message"] and pa["risk_tier"] == "critical" and pa["reversible"] is False
    assert {(p["name"]) for p in pa["check"]["evicts"]} == {"checkout-1", "checkout-2", "bare-1"}
    monkeypatch.setattr(kube_operations, "MAX_CHECK_SECONDS", 0)
    done = await _apply(pa)
    # Nothing evicts in the fake: the check says which pods are still there, and the change is in progress.
    assert done["status"] == "in_progress" and len(done["verification"]["check"]["still_on_node"]) == 3
    cluster.objects["Pod"] = [p for p in cluster.objects["Pod"] if p["metadata"]["name"] == "tolerant-1"]
    node = _obj(cluster, "Node", "node-a")
    node["spec"]["taints"] = []
    pa = await _proposed("taint node node-a maintenance=true:NoExecute",
                         _answer("taint", kind="node", name="node-a", taints=[{"key": "maintenance", "value": "true", "effect": "NoExecute"}]))
    assert not pa["check"]["evicts"] and (await _apply(pa))["status"] == "succeeded"


@pytest.mark.asyncio
async def test_removing_a_taint_and_the_refusals(cluster):
    _obj(cluster, "Node", "node-a")["spec"]["taints"] = [{"key": "dedicated", "value": "gpu", "effect": "NoSchedule"}]
    pa = await _proposed("taint node node-a dedicated-", _answer("taint", kind="node", name="node-a", taints=[{"key": "dedicated", "remove": True}]))
    # The generic layer rates every write to a Node high.
    assert pa["after"] == {"taints": []} and pa["risk_tier"] == "high"
    assert (await _apply(pa))["status"] == "succeeded" and not _obj(cluster, "Node", "node-a")["spec"].get("taints")
    for prompt, taints, words in (
        ("taint node node-a dedicated=gpu", [{"key": "dedicated", "value": "gpu", "effect": None}], ["does not say the effect"]),
        ("taint node node-a dedicated=gpu:NoSchedule", [{"key": "dedicated", "value": "gpu", "effect": "NoExecute"}], ["does not state the effect NoExecute"]),
        ("taint node node-a dedicated=gpu:NoSchedule", [{"key": "dedicated", "value": "cpu", "effect": "NoSchedule"}], ["does not state the taint dedicated=cpu"]),
        ("taint node node-a dedicated-", [{"key": "dedicated", "remove": True}], ["has no taint dedicated to remove", "nothing to change"]),
        ("add taint a=b:NoSchedule to node node-a and delete pod x", [{"key": "a", "remove": True}], ["does not ask for the taint a to be removed"]),
        ("taint node node-a x=y:Sometimes", [{"key": "x", "value": "y", "effect": "Sometimes"}], ["is not a taint effect"]),
    ):
        result, _ = await _propose(prompt, _answer("taint", kind="node", name="node-a", taints=taints))
        _refused(result, *words)
    # A taint named before the word "taint", removed in words.
    _obj(cluster, "Node", "node-a")["spec"]["taints"] = [{"key": "dedicated", "value": "gpu", "effect": "NoSchedule"}]
    pa = await _proposed("Remove the dedicated taint from node node-a.", _answer("taint", kind="node", name="node-a", taints=[{"key": "dedicated", "remove": True}]))
    assert pa["action"] == "taint" and pa["after"] == {"taints": []} and pa["targets"][0]["kind"] == "Node"
    result, _ = await _propose("taint pod checkout-1 in shop a=b:NoSchedule", _answer("taint", kind="pod", namespace="shop", name="checkout-1", taints=[{"key": "a", "value": "b", "effect": "NoSchedule"}]))
    _refused(result, "set on nodes")


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt, effect, left", [
    ("taint node node-a dedicated:NoSchedule-", "NoSchedule", ["dedicated=gpu:NoExecute"]),
    ("taint node node-a dedicated=gpu:NoSchedule-", "NoSchedule", ["dedicated=gpu:NoExecute"]),
    ("Remove the taint dedicated=gpu:NoSchedule from node node-a", "NoSchedule", ["dedicated=gpu:NoExecute"]),
    ("taint node node-a dedicated-", None, []),
])
async def test_a_taint_is_removed_by_its_key_and_effect(cluster, prompt, effect, left):
    _obj(cluster, "Node", "node-a")["spec"]["taints"] = [{"key": "dedicated", "value": "gpu", "effect": e} for e in ("NoSchedule", "NoExecute")]
    pa = await _proposed(prompt, _answer("taint", kind="node", name="node-a", taints=[{"key": "dedicated", "effect": effect, "remove": True}]))
    assert pa["after"] == {"taints": left}


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt, taint, words", [
    # The effect of a removal that was not read would take off more than asked.
    ("Remove the taint dedicated:NoSchedule from node node-a", {"key": "dedicated", "remove": True}, "writes the effect NoSchedule"),
    ("taint node node-a dedicated:NoSchedule-", {"key": "dedicated", "remove": True}, "does not ask for the taint dedicated to be removed"),
    ("taint node node-a dedicated:NoSchedule-", {"key": "dedicated", "effect": "NoExecute", "remove": True}, "does not state the effect NoExecute"),
    ("taint node node-a other:NoSchedule-", {"key": "dedicated", "effect": "NoSchedule", "remove": True}, "does not ask for the taint dedicated to be removed"),
])
async def test_a_taint_removal_the_request_does_not_write_is_refused(cluster, prompt, taint, words):
    _obj(cluster, "Node", "node-a")["spec"]["taints"] = [{"key": "dedicated", "value": "gpu", "effect": e} for e in ("NoSchedule", "NoExecute")]
    result, _ = await _propose(prompt, _answer("taint", kind="node", name="node-a", taints=[taint]))
    _refused(result, words)


@pytest.mark.asyncio
async def test_a_taint_changed_after_the_proposal_refuses_the_apply(cluster):
    pa = await _proposed("taint node node-a dedicated=gpu:NoSchedule",
                         _answer("taint", kind="node", name="node-a", taints=[{"key": "dedicated", "value": "gpu", "effect": "NoSchedule"}]))
    _obj(cluster, "Node", "node-a")["spec"]["taints"] = [{"key": "other", "effect": "NoSchedule"}]
    with pytest.raises(StepRefused, match="cluster changed after this proposal"):
        await _apply(pa)
    assert _obj(cluster, "Node", "node-a")["spec"]["taints"] == [{"key": "other", "effect": "NoSchedule"}]


@pytest.mark.asyncio
async def test_a_no_execute_taint_reports_pods_that_tolerate_it_only_for_a_time(cluster):
    for pod in cluster.objects["Pod"]:
        pod["spec"]["tolerations"] = [{"key": "maintenance", "operator": "Exists", "effect": "NoExecute"}]
    cluster.objects["Pod"].append(_pod("slow-1", {"app": "s"}, tolerations=[{"key": "maintenance", "operator": "Exists", "effect": "NoExecute", "tolerationSeconds": 30}]))
    pa = await _proposed("taint node node-a maintenance=true:NoExecute",
                         _answer("taint", kind="node", name="node-a", taints=[{"key": "maintenance", "value": "true", "effect": "NoExecute"}]))
    risk = next(r for r in pa["risks"] if "evicts" in r["message"])
    assert risk["level"] == "high" and "slow-1" in risk["message"] and "tolerationSeconds" in risk["message"] and "30s" in risk["message"]
    assert pa["reversible"] is False and pa["check"]["evicts"] == [{"namespace": "shop", "name": "slow-1", "after_seconds": 30}]
    assert not any("tolerates the NoExecute taint for good" in r["message"] for r in pa["risks"])


def test_the_eviction_delay_follows_the_taint_manager():
    from k8s_agent.actions.taint import eviction_delay

    taints = [{"key": "k", "effect": "NoExecute"}, {"key": "j", "effect": "NoExecute"}]
    pod = lambda *t: {"spec": {"tolerations": list(t)}}  # noqa: E731
    both = [{"key": "k", "operator": "Exists", "tolerationSeconds": 300}, {"key": "j", "operator": "Exists", "tolerationSeconds": 60}]
    assert eviction_delay(pod(*both), taints) == 60
    assert eviction_delay(pod(both[0]), taints) == 0
    assert eviction_delay(pod({"operator": "Exists"}), taints) is None
    assert eviction_delay(pod(), taints) == 0
    assert eviction_delay(pod({"key": "k", "operator": "Exists", "tolerationSeconds": -5}, {"key": "j", "operator": "Exists"}), taints) == 0


def test_tolerations_match_as_the_scheduler_matches_them():
    from k8s_agent.actions.taint import tolerates

    taint = {"key": "k", "value": "v", "effect": "NoExecute"}
    pod = lambda *t: {"spec": {"tolerations": list(t)}}  # noqa: E731
    assert tolerates(pod({"operator": "Exists"}), taint)
    assert tolerates(pod({"key": "k", "operator": "Exists", "effect": "NoExecute"}), taint)
    assert tolerates(pod({"key": "k", "operator": "Equal", "value": "v"}), taint)
    assert not tolerates(pod({"key": "k", "operator": "Equal", "value": "w"}), taint)
    assert not tolerates(pod({"key": "k", "operator": "Exists", "effect": "NoSchedule"}), taint)
    assert not tolerates(pod(), taint)


# ---------------------------------------------------------------- set_env and set_service_account


def _flat(action, **fields):
    return "CHANGE_JSON: " + json.dumps({"action": action, **fields})


CHECKOUT = {"find_workload": {"resolution": {"scope": "deployment", "namespace": "shop", "name": "checkout"}}}


def _env(cluster, name="checkout", namespace="shop"):
    dep = next(o for o in cluster.objects["Deployment"] if o["metadata"]["name"] == name and o["metadata"]["namespace"] == namespace)
    return {e["name"]: e for e in dep["spec"]["template"]["spec"]["containers"][0].get("env") or []}


@pytest.mark.asyncio
async def test_set_env_written_as_a_name_set_to_a_value(cluster):
    pa = await _proposed("Set LOG_LEVEL to debug on deployment checkout in namespace shop.",
                         _flat("set_env", env=[{"name": "LOG_LEVEL", "value": "debug"}]), results=CHECKOUT)
    assert pa["action"] == "set_env" and pa["after"] == {"env": {"app.LOG_LEVEL": "debug"}}


@pytest.mark.asyncio
async def test_set_env_adds_a_literal_and_keeps_the_rest(cluster):
    pa = await _proposed("set env LOG_LEVEL=debug on deployment checkout", _flat("set_env", env=[{"name": "LOG_LEVEL", "value": "debug"}]), results=CHECKOUT)
    assert pa["action"] == "set_env" and pa["after"] == {"env": {"app.LOG_LEVEL": "debug"}} and pa["before"] == {"env": {}}
    _guardrail(pa, ["patch:Deployment"], ("Deployment", "shop", "checkout"))
    assert "medium" in _levels(pa)
    _no_canary(pa)
    done = await _apply(pa)
    assert done["status"] == "succeeded" and done["verification"]["rollouts"]
    env = _env(cluster)
    assert env["LOG_LEVEL"] == {"name": "LOG_LEVEL", "value": "debug"} and env["DB_PASSWORD"]["value"] == fx.CANARY
    sent = [p for p in cluster.patches if not p["dry_run"]][-1]
    assert sent["body"]["spec"]["template"]["spec"]["containers"] == [{"name": "app", "env": [{"name": "LOG_LEVEL", "value": "debug"}]}]
    _no_canary(done)


@pytest.mark.asyncio
async def test_set_env_from_a_secret_key_references_it(cluster):
    pa = await _proposed("set env DB_URL from secret db-creds key url on deployment checkout",
                         _flat("set_env", env=[{"name": "DB_URL", "secret": "db-creds", "key": "url"}]), results=CHECKOUT)
    assert pa["touches_secrets"] is True and pa["after"] == {"env": {"app.DB_URL": "from Secret db-creds key url"}}
    assert (await _apply(pa))["status"] == "succeeded"
    assert _env(cluster)["DB_URL"] == {"name": "DB_URL", "valueFrom": {"secretKeyRef": {"name": "db-creds", "key": "url"}}}


@pytest.mark.asyncio
async def test_set_env_copying_a_secret_value_resolves_it_only_when_it_runs(cluster):
    cluster.objects["Secret"] = [{"kind": "Secret", "metadata": {"name": "db-creds", "namespace": "shop", "uid": "uid-s"},
                                  "data": {"url": base64.b64encode(cov.SECRET_VALUE.encode()).decode()}}]
    pa = await _proposed("copy the value of secret db-creds key url into env DB_URL of deployment checkout",
                         _flat("set_env", env=[{"name": "DB_URL", "secret": "db-creds", "key": "url", "copy": True}]), results=CHECKOUT)
    assert any(r["level"] == "high" and "Secret's value itself" in r["message"] for r in pa["risks"])
    assert cov.SECRET_VALUE not in json.dumps(pa)
    done = await _apply(pa)
    assert done["status"] == "succeeded" and cov.SECRET_VALUE not in json.dumps(done)
    assert _env(cluster)["DB_URL"]["value"] == cov.SECRET_VALUE


@pytest.mark.asyncio
async def test_set_env_with_a_credential_literal_is_refused_without_showing_it(cluster):
    token = "ghp_" + "Ab3dEf6hIj9kLm2nOp5qRs8tUv1wXy4zAb7d"
    result, _ = await _propose(f"set env GITHUB_TOKEN={token} on deployment checkout", _flat("set_env", env=[{"name": "GITHUB_TOKEN", "value": token}]), results=CHECKOUT)
    _refused(result, "Nothing was proposed")
    assert token not in json.dumps(result) and not [p for p in cluster.patches if not p["dry_run"]]


@pytest.mark.asyncio
async def test_set_env_removes_a_variable_without_showing_its_value(cluster):
    pa = await _proposed("set env DB_PASSWORD- on deployment checkout", _flat("set_env", env=[{"name": "DB_PASSWORD", "remove": True}]), results=CHECKOUT)
    assert pa["after"] == {"env": {"app.DB_PASSWORD": None}} and "app.DB_PASSWORD" in pa["before"]["env"]
    _no_canary(pa)
    done = await _apply(pa)
    assert done["status"] == "succeeded" and "DB_PASSWORD" not in _env(cluster)
    _no_canary(done)


@pytest.mark.parametrize("prompt,fields,words", [
    ("set env LOG_LEVEL=debug on deployment checkout", {"env": [{"name": "LOG_LEVEL", "value": "info"}]}, ["does not state the value of LOG_LEVEL"]),
    ("set env LOG_LEVEL=debug on container web of deployment checkout", {"container": "web", "env": [{"name": "LOG_LEVEL", "value": "debug"}]}, ["has no container web"]),
    ("set env LOG_LEVEL=debug on deployment checkout", {"env": []}, ["does not say which environment variable"]),
    ("set env NOPE- on deployment checkout", {"env": [{"name": "NOPE", "remove": True}]}, ["already has the environment", "nothing to change"]),
    ("set env 1BAD=x on deployment checkout", {"env": [{"name": "1BAD=x", "value": "x"}]}, ["not a valid environment variable name"]),
    ("set env DB_URL=x on deployment checkout", {"env": [{"name": "DB_URL", "secret": "other", "key": "url"}]}, ["does not name the Secret 'other'"]),
])
@pytest.mark.asyncio
async def test_set_env_refusals(cluster, prompt, fields, words):
    result, _ = await _propose(prompt, _flat("set_env", **fields), results=CHECKOUT)
    _refused(result, *words)
    assert not cluster.patches


@pytest.mark.asyncio
async def test_set_env_on_the_agent_itself_is_flagged(cluster):
    pa = await _proposed("set env LOG_LEVEL=debug on deployment ari-k8s-agent in namespace ari",
                         _answer("set_env", kind="deployment", namespace="ari", name="ari-k8s-agent", env=[{"name": "LOG_LEVEL", "value": "debug"}]))
    assert pa["touches_agent_itself"] is True and pa["risk_tier"] == "critical"


@pytest.mark.asyncio
async def test_set_service_account_names_a_missing_account_as_a_risk(cluster):
    pa = await _proposed("set serviceaccount of deployment checkout to reader", _flat("set_service_account", service_account="reader"), results=CHECKOUT)
    assert pa["before"] == {"serviceAccountName": "default"} and pa["after"] == {"serviceAccountName": "reader"}
    assert any("does not exist" in r["message"] and r["level"] == "high" for r in pa["risks"])
    _guardrail(pa, ["patch:Deployment"], ("Deployment", "shop", "checkout"))
    done = await _apply(pa)
    assert done["status"] == "succeeded"
    assert _obj(cluster, "Deployment", "checkout")["spec"]["template"]["spec"]["serviceAccountName"] == "reader"
    result, _ = await _propose("set serviceaccount of deployment checkout to reader", _flat("set_service_account", service_account="reader"), results=CHECKOUT)
    _refused(result, "already runs as ServiceAccount reader")
    result, _ = await _propose("set serviceaccount of deployment checkout to reader", _flat("set_service_account", service_account="writer"), results=CHECKOUT)
    _refused(result, "does not name the ServiceAccount 'writer'")


# ---------------------------------------------------------------- set_selector and set_subject


def _slices(cluster, ready=1):
    cluster.objects["EndpointSlice"] = [{"kind": "EndpointSlice", "metadata": {"name": "checkout-abc", "namespace": "shop", "uid": "uid-es",
                                         "labels": {"kubernetes.io/service-name": "checkout"}},
                                         "endpoints": [{"addresses": [f"10.0.0.{i}"], "conditions": {"ready": True}} for i in range(ready)]}]


@pytest.mark.asyncio
async def test_set_selector_moves_a_services_traffic_and_checks_its_endpoints(cluster):
    cluster.objects["Pod"].append(_pod("web-1", {"app": "web"}))
    _slices(cluster)
    pa = await _proposed("kubectl set selector service checkout app=web -n shop",
                         _answer("set_selector", kind="service", namespace="shop", name="checkout", selector=[{"key": "app", "value": "web"}]))
    assert pa["before"] == {"selector": {"app": "checkout"}, "pods": ["checkout-1", "checkout-2"]} and pa["after"]["pods"] == ["web-1"]
    assert any(r["level"] == "high" and "moves to web-1" in r["message"] for r in pa["risks"])
    _guardrail(pa, ["patch:Service"], ("Service", "shop", "checkout"))
    done = await _apply(pa)
    assert done["status"] == "succeeded" and done["verification"]["check"]["ready_endpoints"] == 1
    assert _obj(cluster, "Service", "checkout")["spec"]["selector"] == {"app": "web"}


@pytest.mark.asyncio
async def test_set_selector_of_a_service_the_model_called_a_deployment(cluster):
    # Seen live: the model wrote kind Deployment for "service e2e-rollout-svc" (named like a Deployment).
    pa = await _proposed("set the selector of service checkout in namespace shop to app=web",
                         _answer("set_selector", kind="Deployment", namespace="shop", name="checkout", selector=[{"key": "app", "value": "web"}]))
    assert pa["action"] == "set_selector" and pa["target"]["kind"] == "Service"
    # The same when the target passed in is a resolved Deployment of another name (find_workload matched e2e-rollout
    # for "service e2e-rollout-svc").
    from k8s_agent.actions import planned

    ctx = _ctx("propose_change", "set the selector of service checkout in namespace shop to app=web")
    _, where = await planned.named_object(ctx, {"kind": "Deployment", "namespace": "shop", "name": "web"},
                                          {"kind": "Deployment", "namespace": "shop", "name": "checkout"}, default_kind="Service")
    assert where["kind"] == "Service" and where["name"] == "checkout"
    # Its name is not the Service's: with no name from the model, the resolved Deployment's name is not taken for a
    # Service the request does not name.
    ctx = _ctx("propose_change", "set the selector of the service in namespace shop to app=web")
    with pytest.raises(planned.Refuse, match="does not name the Service 'web' as written|does not name the Service to change"):
        await planned.named_object(ctx, {"kind": "Deployment", "namespace": "shop", "name": "web"}, {"kind": "Deployment"}, default_kind="Service")
    # A kind the request writes is kept: a Deployment's selector is refused, not swapped for a Service's.
    result, _ = await _propose("set the selector of deployment checkout in namespace shop to app=web",
                               _answer("set_selector", kind="Deployment", namespace="shop", name="checkout", selector=[{"key": "app", "value": "web"}]))
    assert "pending_action" not in result


@pytest.mark.asyncio
async def test_set_selector_that_matches_nothing_says_so_and_a_missing_endpoint_is_unverified(cluster, monkeypatch):
    _slices(cluster, ready=0)
    pa = await _proposed("set the selector of service checkout to app=checkout,tier=web in shop",
                         _answer("set_selector", kind="service", namespace="shop", name="checkout", selector=[{"key": "app", "value": "checkout"}, {"key": "tier", "value": "web"}]))
    assert any("has no endpoints and its traffic fails" in r["message"] for r in pa["risks"]) and pa["after"]["pods"] == []
    assert (await _apply(pa))["status"] == "succeeded"
    cluster.objects["Pod"].append(_pod("web-1", {"app": "web"}))
    pa = await _proposed("set the selector of service checkout to app=web in shop",
                         _answer("set_selector", kind="service", namespace="shop", name="checkout", selector=[{"key": "app", "value": "web"}]))
    assert pa["after"]["selector"] == {"app": "web"}
    monkeypatch.setattr(kube_operations, "MAX_CHECK_SECONDS", 0)
    done = await _apply(pa)
    assert done["status"] == "applied_unverified" and "no ready endpoint" in done["verification"]["check"]["detail"]
    sent = [p for p in cluster.patches if not p["dry_run"]][-1]
    assert sent["body"]["spec"]["selector"] == {"tier": None, "app": "web"}


@pytest.mark.parametrize("prompt,params,words", [
    ("set the selector of deployment checkout to app=web in shop", {"kind": "deployment", "namespace": "shop", "name": "checkout", "selector": [{"key": "app", "value": "web"}]}, ["cannot be changed"]),
    ("set the selector of service checkout to app=checkout in shop", {"kind": "service", "namespace": "shop", "name": "checkout", "selector": [{"key": "app", "value": "checkout"}]}, ["already has this selector"]),
    ("set the selector of service checkout to app=web in shop", {"kind": "service", "namespace": "shop", "name": "checkout", "selector": [{"key": "app", "value": "api"}]}, ["does not state the selector pair app=api"]),
])
@pytest.mark.asyncio
async def test_set_selector_refusals(cluster, prompt, params, words):
    result, _ = await _propose(prompt, _answer("set_selector", **params))
    _refused(result, *words)


def _bindings(cluster):
    cluster.objects["ClusterRole"] = [{"kind": "ClusterRole", "metadata": {"name": "view", "uid": "uid-cr-view"}, "rules": [{"verbs": ["get", "list"], "resources": ["pods"]}]},
                                      {"kind": "ClusterRole", "metadata": {"name": "cluster-admin", "uid": "uid-cr-admin"}, "rules": [{"verbs": ["*"], "resources": ["*"]}]}]
    cluster.objects["RoleBinding"] = [{"kind": "RoleBinding", "apiVersion": "rbac.authorization.k8s.io/v1", "metadata": {"name": "viewers", "namespace": "shop", "uid": "uid-rb"},
                                       "roleRef": {"kind": "ClusterRole", "name": "view", "apiGroup": "rbac.authorization.k8s.io"},
                                       "subjects": [{"kind": "ServiceAccount", "name": "ari-k8s-agent", "namespace": "ari"}]}]
    cluster.objects["ClusterRoleBinding"] = [{"kind": "ClusterRoleBinding", "apiVersion": "rbac.authorization.k8s.io/v1", "metadata": {"name": "admins", "uid": "uid-crb"},
                                              "roleRef": {"kind": "ClusterRole", "name": "cluster-admin", "apiGroup": "rbac.authorization.k8s.io"}, "subjects": []}]


@pytest.mark.asyncio
async def test_set_subject_adds_a_user_with_what_the_role_grants(cluster):
    _bindings(cluster)
    pa = await _proposed("add user alice to rolebinding viewers in shop",
                         _answer("set_subject", kind="rolebinding", namespace="shop", name="viewers", subjects=[{"kind": "User", "name": "alice"}]))
    assert pa["risk_tier"] == "high" and any("grants User alice everything ClusterRole view allows in namespace shop" in r["message"] for r in pa["risks"])
    _guardrail(pa, ["patch:RoleBinding"], ("RoleBinding", "shop", "viewers"))
    done = await _apply(pa)
    assert done["status"] == "succeeded"
    assert _obj(cluster, "RoleBinding", "viewers")["subjects"][-1] == {"kind": "User", "name": "alice", "apiGroup": "rbac.authorization.k8s.io"}


@pytest.mark.asyncio
async def test_set_subject_on_cluster_admin_is_critical_and_removing_the_agent_is_critical(cluster):
    _bindings(cluster)
    pa = await _proposed("add group devs to clusterrolebinding admins",
                         _answer("set_subject", kind="clusterrolebinding", name="admins", subjects=[{"kind": "Group", "name": "devs"}]))
    assert pa["risk_tier"] == "critical" and pa["target"] == {"kind": "ClusterRoleBinding", "namespace": None, "name": "admins"}
    pa = await _proposed("remove serviceaccount ari-k8s-agent in ari from rolebinding viewers in shop",
                         _answer("set_subject", kind="rolebinding", namespace="shop", name="viewers", remove=True,
                                 subjects=[{"kind": "ServiceAccount", "name": "ari-k8s-agent", "namespace": "ari"}]))
    assert pa["risk_tier"] == "critical" and pa["after"] == {"subjects": []}
    assert (await _apply(pa))["status"] == "succeeded" and not _obj(cluster, "RoleBinding", "viewers").get("subjects")


@pytest.mark.asyncio
async def test_set_subject_refusals(cluster):
    _bindings(cluster)
    for prompt, params, words in (
        ("add user alice to rolebinding viewers in shop", {"kind": "rolebinding", "namespace": "shop", "name": "viewers", "subjects": [{"kind": "User", "name": "bob"}]}, ["does not name the User 'bob'"]),
        ("add robot alice to rolebinding viewers in shop", {"kind": "rolebinding", "namespace": "shop", "name": "viewers", "subjects": [{"kind": "Robot", "name": "alice"}]}, ["not a subject kind"]),
        ("add serviceaccount ari-k8s-agent in ari to rolebinding viewers in shop",
         {"kind": "rolebinding", "namespace": "shop", "name": "viewers", "subjects": [{"kind": "ServiceAccount", "name": "ari-k8s-agent", "namespace": "ari"}]}, ["already has these subjects"]),
        # The request writes the kind (an unwritten kind is refused before the object is read).
        ("add user alice to rolebinding of service checkout in shop", {"kind": "service", "namespace": "shop", "name": "checkout", "subjects": [{"kind": "User", "name": "alice"}]}, ["not on a Service"]),
    ):
        result, _ = await _propose(prompt, _answer("set_subject", **params))
        _refused(result, *words)
    assert not [p for p in cluster.patches if not p["dry_run"]]


# ---------------------------------------------------------------- autoscale


def _hpa_status(cluster, active="True", reason="ValidMetricFound"):
    original = cluster.create

    async def create(kind, namespace, body, dry_run, *args, **kwargs):
        answer = await original(kind, namespace, body, dry_run, *args, **kwargs)
        if fx._kind_name(kind) == "HorizontalPodAutoscaler" and not dry_run:
            stored = _obj(cluster, "HorizontalPodAutoscaler", body["metadata"]["name"])
            stored["status"] = {"conditions": [{"type": "AbleToScale", "status": "True", "reason": "SucceededGetScale"},
                                               {"type": "ScalingActive", "status": active, "reason": reason, "message": f"token={fx.CANARY}"}]}
        return answer

    cluster.create = create


@pytest.mark.asyncio
async def test_autoscale_creates_an_hpa_and_reads_its_conditions(cluster):
    _hpa_status(cluster)
    pa = await _proposed("autoscale deployment checkout --min=2 --max=10 --cpu-percent=70",
                         _flat("autoscale", min=2, min_quote="--min=2", max=10, max_quote="--max=10", cpu_percent=70, cpu_percent_quote="--cpu-percent=70"),
                         results=CHECKOUT)
    assert pa["action"] == "autoscale" and pa["after"] == {"autoscaler": "checkout", "min": 2, "max": 10, "cpu_percent": 70}
    _guardrail(pa, ["create:HorizontalPodAutoscaler"], ("HorizontalPodAutoscaler", "shop", "checkout"))
    assert pa["target"] == {"kind": "Deployment", "namespace": "shop", "name": "checkout"}
    done = await _apply(pa)
    assert done["status"] == "succeeded" and done["verification"]["check"]["conditions"]["ScalingActive"]["status"] == "True"
    _no_canary(done)
    hpa = _obj(cluster, "HorizontalPodAutoscaler", "checkout")
    assert hpa["spec"]["scaleTargetRef"] == {"apiVersion": "apps/v1", "kind": "Deployment", "name": "checkout"}
    assert hpa["spec"]["minReplicas"] == 2 and hpa["spec"]["maxReplicas"] == 10
    assert hpa["spec"]["metrics"][0]["resource"]["target"]["averageUtilization"] == 70


@pytest.mark.asyncio
async def test_an_hpa_that_cannot_read_metrics_is_reported_unverified(cluster, monkeypatch):
    _hpa_status(cluster, active="False", reason="FailedGetResourceMetric")
    cluster.removed_kinds.add("PodMetrics")
    pa = await _proposed("autoscale deployment checkout --max=2", _flat("autoscale", max=2, max_quote="--max=2"), results=CHECKOUT)
    messages = " ".join(r["message"] for r in pa["risks"])
    assert "metrics API does not answer" in messages and "above the maximum" in messages and pa["risk_tier"] == "high"
    assert any("default, 1" in n for n in pa["notes"]) and any("80%" in n for n in pa["notes"])
    monkeypatch.setattr(kube_operations, "MAX_CHECK_SECONDS", 0)
    done = await _apply(pa)
    assert done["status"] == "applied_unverified" and "FailedGetResourceMetric" in done["verification"]["check"]["detail"]
    assert "minReplicas" not in _obj(cluster, "HorizontalPodAutoscaler", "checkout")["spec"]


@pytest.mark.asyncio
async def test_autoscale_refusals(cluster):
    nocpu = fx.deployment("nocpu", containers=[{"name": "app", "image": "a:1", "resources": {}}])
    cluster.objects["Deployment"].append(nocpu)
    cases = [
        ("autoscale deployment checkout up to 10", {"max": 10, "max_quote": "up to 12"}, CHECKOUT, ["does not state the maximum"]),
        ("autoscale deployment checkout --min=5 --max=3", {"min": 5, "min_quote": "--min=5", "max": 3, "max_quote": "--max=3"}, CHECKOUT, ["above the maximum"]),
        ("autoscale deployment nocpu --max=3", {"max": 3, "max_quote": "--max=3"}, {"find_workload": {"resolution": {"scope": "deployment", "namespace": "shop", "name": "nocpu"}}}, ["no CPU request"]),
    ]
    for prompt, fields, results, words in cases:
        result, _ = await _propose(prompt, _flat("autoscale", **fields), results=results)
        _refused(result, *words)
    cluster.objects["HorizontalPodAutoscaler"] = [fx.hpa("checkout-hpa", "checkout")]
    result, _ = await _propose("autoscale deployment checkout --max=3", _flat("autoscale", max=3, max_quote="--max=3"), results=CHECKOUT)
    _refused(result, "already scales", "set_autoscaler_bounds")
    cluster.objects["HorizontalPodAutoscaler"] = []
    cluster.objects["ScaledObject"] = [fx.scaledobject("checkout-so", "checkout")]
    result, _ = await _propose("autoscale deployment checkout --max=3", _flat("autoscale", max=3, max_quote="--max=3"), results=CHECKOUT)
    _refused(result, "KEDA ScaledObject checkout-so already scales")
    result, _ = await _propose("autoscale service checkout in shop --max=3", _answer("autoscale", kind="service", namespace="shop", name="checkout", max=3, max_quote="--max=3"))
    _refused(result, "no scale subresource")
    assert not [c for c in cluster.creates if not c["dry_run"]]


# ---------------------------------------------------------------- scale of any kind with a scale subresource


@pytest.mark.asyncio
async def test_scale_a_replicaset_through_its_scale_subresource(cluster):
    cluster.objects["ReplicaSet"].append(_kinded("ReplicaSet", {"metadata": {"name": "standalone", "namespace": "shop", "uid": "uid-rs-standalone"},
                                                                "spec": {"replicas": 1, "selector": {"matchLabels": {"app": "s"}}}, "status": {"replicas": 1}}, "apps/v1"))
    pa = await _proposed("scale replicaset standalone to 3 in namespace shop",
                         _answer("scale", kind="replicaset", namespace="shop", name="standalone", replicas=3, replicas_quote="to 3"))
    assert pa["action"] == "scale" and pa["before"] == {"replicas": 1} and pa["after"] == {"replicas": 3}
    _guardrail(pa, ["patch:ReplicaSet/scale"], ("ReplicaSet", "shop", "standalone"))
    original = cluster.patch_clean

    async def patch_clean(kind, name, namespace, body, *args, **kwargs):
        answer = await original(kind, name, namespace, body, *args, **kwargs)
        rs = _obj(cluster, "ReplicaSet", "standalone")
        rs["status"]["replicas"] = rs["spec"]["replicas"]
        return answer

    cluster.patch_clean = patch_clean
    done = await _apply(pa)
    assert done["action"] == "scale" and done["status"] == "succeeded" and done["verification"]["check"]["replicas"] == 3
    assert _obj(cluster, "ReplicaSet", "standalone")["spec"]["replicas"] == 3


@pytest.mark.asyncio
async def test_a_sealed_scale_is_refused_at_approval_when_an_autoscaler_now_scales_the_object(cluster):
    cluster.objects["ReplicaSet"].append(_kinded("ReplicaSet", {"metadata": {"name": "standalone", "namespace": "shop", "uid": "uid-rs-standalone"},
                                                                "spec": {"replicas": 1, "selector": {"matchLabels": {"app": "s"}}}, "status": {"replicas": 1}}, "apps/v1"))
    pa = await _proposed("scale replicaset standalone to 3 in namespace shop",
                         _answer("scale", kind="replicaset", namespace="shop", name="standalone", replicas=3, replicas_quote="to 3"))
    # An HPA made between the proposal and the approval would undo the change: refused like drift, nothing sent.
    hpa = fx.hpa("standalone-hpa", "standalone")
    hpa["spec"]["scaleTargetRef"] = {"apiVersion": "apps/v1", "kind": "ReplicaSet", "name": "standalone"}
    cluster.objects["HorizontalPodAutoscaler"] = [hpa]
    cluster.patches.clear()
    with pytest.raises(StepRefused, match="HorizontalPodAutoscaler standalone-hpa now scales ReplicaSet shop/standalone.*Nothing was changed"):
        await _apply(pa)
    assert not [p for p in cluster.patches if not p.get("dry_run")] and _obj(cluster, "ReplicaSet", "standalone")["spec"]["replicas"] == 1


def _standalone(cluster, replicas=3):
    cluster.objects["ReplicaSet"].append(_kinded("ReplicaSet", {"metadata": {"name": "solo", "namespace": "shop", "uid": "uid-rs-solo"},
                                                                "spec": {"replicas": replicas, "selector": {"matchLabels": {"app": "solo"}}}, "status": {"replicas": replicas}}, "apps/v1"))


@pytest.mark.asyncio
async def test_scale_of_any_kind_rates_its_count_and_works_out_a_relative_one(cluster):
    _standalone(cluster)

    async def scaled(prompt, replicas, quote):
        return await _proposed(prompt, _answer("scale", kind="replicaset", namespace="shop", name="solo", replicas=replicas, replicas_quote=quote))

    high = await scaled("scale replicaset solo to 500 in shop", 500, "to 500")
    assert high["risk_tier"] == "critical" and any("target replica count exceeds" in r["message"] for r in high["risks"])
    few = await scaled("scale replicaset solo to 4 in shop", 4, "to 4")
    assert few["risk_tier"] != "critical" and few["requested"] is None
    more = await scaled("add 2 replicas to replicaset solo in shop", 2, "add 2 replicas")
    assert more["after"] == {"replicas": 5} and more["requested"]["computed"] == "3 + 2 = 5"


@pytest.mark.asyncio
async def test_scale_of_any_kind_to_zero_beside_an_hpa_holds_at_approval(cluster):
    _standalone(cluster)
    hpa = fx.hpa("solo-hpa", "solo")
    hpa["spec"]["scaleTargetRef"] = {"apiVersion": "apps/v1", "kind": "ReplicaSet", "name": "solo"}
    cluster.objects["HorizontalPodAutoscaler"] = [hpa]
    answer = {"kind": "replicaset", "namespace": "shop", "name": "solo"}
    pa = await _proposed("scale replicaset solo to 0 in shop", _answer("scale", **answer, replicas=0, replicas_quote="to 0"))
    assert any("is off while the replica count is 0" in n for n in pa["notes"])
    real = cluster.patch_clean

    async def patch_clean(*args, **kwargs):
        answer = await real(*args, **kwargs)
        solo = _obj(cluster, "ReplicaSet", "solo")
        solo["status"]["replicas"] = solo["spec"]["replicas"]
        return answer

    cluster.patch_clean = patch_clean
    assert (await _apply(pa))["status"] == "succeeded"
    assert _obj(cluster, "ReplicaSet", "solo")["spec"]["replicas"] == 0
    result, _ = await _propose("scale replicaset solo to 5 in shop", _answer("scale", **answer, replicas=5, replicas_quote="to 5"))
    assert "pending_action" in result, result
    # The HPA counts again once there are pods: an approval that comes after that would be overwritten.
    _obj(cluster, "ReplicaSet", "solo")["spec"]["replicas"] = 2
    with pytest.raises(StepRefused):
        await _apply(result["pending_action"])


@pytest.mark.asyncio
async def test_an_approval_time_check_that_cannot_run_changes_nothing(cluster, monkeypatch):
    from k8s_agent import actions

    cluster.objects["ReplicaSet"].append(_kinded("ReplicaSet", {"metadata": {"name": "standalone", "namespace": "shop", "uid": "uid-rs-standalone"},
                                                                "spec": {"replicas": 1, "selector": {"matchLabels": {"app": "s"}}}, "status": {"replicas": 1}}, "apps/v1"))
    pa = await _proposed("scale replicaset standalone to 3 in namespace shop",
                         _answer("scale", kind="replicaset", namespace="shop", name="standalone", replicas=3, replicas_quote="to 3"))

    async def broken(self, ctx, sealed, observed):
        raise RuntimeError("autoscalers could not be listed")

    monkeypatch.setattr(type(actions.REGISTRY["scale"]), "approval_drift", broken)
    with pytest.raises(StepRefused, match="could not be read again before it was sent.*Nothing was changed"):
        await _apply(pa)
    assert _obj(cluster, "ReplicaSet", "standalone")["spec"]["replicas"] == 1


@pytest.mark.asyncio
async def test_scale_of_any_kind_refusals_and_the_typed_kinds_go_their_own_way(cluster):
    cluster.objects["ReplicaSet"].append(_kinded("ReplicaSet", {"metadata": {"name": "solo", "namespace": "shop", "uid": "uid-rs-solo"},
                                                                "spec": {"replicas": 3, "selector": {"matchLabels": {"app": "solo"}}}, "status": {"replicas": 3}}, "apps/v1"))
    for prompt, params, words in (
        ("scale replicaset solo-x to 3 in shop", {"kind": "replicaset", "namespace": "shop", "name": "solo", "replicas": 3, "replicas_quote": "to 3"}, ["does not name the replicaset"]),
        ("scale replicaset solo to 3 in shop", {"kind": "replicaset", "namespace": "shop", "name": "solo", "replicas": 3, "replicas_quote": "to 3"}, ["already has 3 replicas"]),
        ("scale replicaset solo to 4 in shop", {"kind": "replicaset", "namespace": "shop", "name": "solo", "replicas": 5, "replicas_quote": "to 4"}, ["does not state the replica count"]),
        ("scale service checkout to 2 in shop", {"kind": "service", "namespace": "shop", "name": "checkout", "replicas": 2, "replicas_quote": "to 2"}, ["no scale subresource"]),
    ):
        result, _ = await _propose(prompt, _answer("scale", **params))
        _refused(result, *words)
    result, _ = await _propose(f"scale replicaset {RS} to 5 in shop", _answer("scale", kind="replicaset", namespace="shop", name=RS, replicas=5, replicas_quote="to 5"))
    _refused(result, "Deployment checkout controls", "scale the Deployment instead")
    # A Deployment find_workload did not resolve is not planned here: the request is written out as operations.
    op = {"verb": "patch", "kind": "Deployment", "namespace": "shop", "name": "checkout", "subresource": "scale", "body": {"spec": {"replicas": 4}}}
    result, llm = await _propose("scale deployment checkout to 4 in shop", _answer("scale", kind="deployment", namespace="shop", name="checkout", replicas=4, replicas_quote="to 4"),
                                 "OPERATIONS_JSON: " + json.dumps({"operations": [op]}))
    assert result["pending_action"]["action"] == "kube_operations" and len(llm.prompts) == 2



# ---------------------------------------------------------------- expose


@pytest.mark.asyncio
async def test_expose_a_deployment_with_the_port_the_request_states(cluster):
    _slices(cluster)
    cluster.objects["Service"] = []
    pa = await _proposed("expose deployment checkout --port=80 --target-port=8080 --name=checkout-web",
                         _flat("expose", ports=[{"port": 80, "target_port": 8080}], service_name="checkout-web"), results=CHECKOUT)
    assert pa["action"] == "expose" and pa["after"]["selector"] == {"app": "checkout"} and pa["after"]["pods"] == ["checkout-1", "checkout-2"]
    _guardrail(pa, ["create:Service"], ("Service", "shop", "checkout-web"))
    assert pa["risk_tier"] in ("low", "medium")
    original = cluster.create

    async def create(kind, namespace, body, dry_run, *args, **kwargs):
        answer = await original(kind, namespace, body, dry_run, *args, **kwargs)
        if not dry_run and fx._kind_name(kind) == "Service":
            cluster.objects["EndpointSlice"][0]["metadata"]["labels"]["kubernetes.io/service-name"] = body["metadata"]["name"]
        return answer

    cluster.create = create
    done = await _apply(pa)
    assert done["status"] == "succeeded" and done["verification"]["check"]["ready_endpoints"] == 1
    svc = _obj(cluster, "Service", "checkout-web")
    assert svc["spec"] == {"type": "ClusterIP", "selector": {"app": "checkout"}, "ports": [{"port": 80, "protocol": "TCP", "targetPort": 8080}]}


@pytest.mark.asyncio
async def test_expose_inside_the_cluster_is_a_cluster_ip_service_without_the_type_written(cluster):
    pa = await _proposed("Make deployment checkout in namespace shop reachable inside the cluster as the service checkout-web on port 80, "
                         "forwarding to container port 8080.",
                         _answer("expose", kind="deployment", namespace="shop", name="checkout", service_type="ClusterIP",
                                 service_name="checkout-web", ports=[{"port": 80, "target_port": 8080}]))
    assert pa["action"] == "expose" and pa["after"]["type"] == "ClusterIP"


@pytest.mark.asyncio
async def test_expose_a_pod_as_a_load_balancer_with_the_containers_ports(cluster):
    pod = _obj(cluster, "Pod", "checkout-1")
    pod["spec"]["containers"][0]["ports"] = [{"containerPort": 8080, "name": "http"}, {"containerPort": 9090}]
    pa = await _proposed("expose pod checkout-1 in shop as a LoadBalancer named public-checkout",
                         _answer("expose", kind="pod", namespace="shop", name="checkout-1", service_type="LoadBalancer", service_name="public-checkout"))
    assert pa["risk_tier"] == "high" and any("outside the cluster" in r["message"] for r in pa["risks"])
    assert [p["port"] for p in pa["after"]["ports"]] == [8080, 9090] and all(p.get("name") for p in pa["after"]["ports"])


@pytest.mark.asyncio
async def test_expose_refusals(cluster):
    for prompt, fields, words in (
        ("expose deployment checkout", {}, ["states no port"]),
        ("expose deployment checkout --port=80", {"ports": [{"port": 81}]}, ["does not state the port 81"]),
        ("expose deployment checkout --port=80", {"ports": [{"port": 80}]}, ["Service named checkout already exists"]),
        ("expose deployment checkout --port=80 --type=NodePort", {"ports": [{"port": 80}], "service_type": "LoadBalancer", "service_name": "x1"}, ["does not name the Service 'x1'"]),
        ("expose deployment checkout --port=80 --name=web --type=NodePort", {"ports": [{"port": 80}], "service_type": "LoadBalancer", "service_name": "web"}, ["does not ask for a LoadBalancer"]),
    ):
        result, _ = await _propose(prompt, _flat("expose", **fields), results=CHECKOUT)
        _refused(result, *words)
    result, _ = await _propose("expose node node-a --port=80", _answer("expose", kind="node", name="node-a", ports=[{"port": 80}]))
    _refused(result, "cannot be exposed")

@pytest.mark.asyncio
@pytest.mark.parametrize("words", [
    "on port 80 and 3 replicas are enough", "on port 80, 2 pods are behind it", "on port 80, 24 hours from now it is needed", "on port 80. It was on port 81 before.",
    "on port 80 so that clients of the old port 9090 can move over",
])
async def test_a_number_that_is_no_port_of_the_service_stays_typed(cluster, words):
    pa = await _proposed(f"Expose deployment checkout in namespace shop as service web-1 {words}",
                         _answer("expose", kind="deployment", namespace="shop", name="checkout", service_name="web-1", ports=[{"port": 80}]))
    assert [p["port"] for p in pa["after"]["ports"]] == [80]


@pytest.mark.asyncio
@pytest.mark.parametrize("words, ports", [
    ("on port 80 with target port 8080", [{"port": 80}]),
    ("on port 80 to container port 8080", [{"port": 80}]),
    ("on port 80 targeting 8080", [{"port": 80}]),
    ("on ports 80 and 443", [{"port": 80}]),
    ("with ports 80:8080", [{"port": 80}]),
    ("on port 81", []),
])
async def test_a_port_the_request_states_and_the_model_left_out_goes_the_generic_way(cluster, words, ports):
    result, llm = await _propose(f"Expose deployment checkout in namespace shop {words} as service web-1", _answer("expose", kind="deployment", namespace="shop", name="checkout",
                                                                                                                 service_name="web-1", ports=ports), 'OPERATIONS_JSON: {"none": true}')
    assert len(llm.prompts) == 2 and "pending_action" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("words, ports, shown", [
    ("on port 80 with target port 8080", [{"port": 80, "target_port": 8080}], [(80, 8080)]),
    ("on ports 80, 443 and 8443", [{"port": 80}, {"port": 443}, {"port": 8443}], [(80, None), (443, None), (8443, None)]),
    ("on port 53/UDP", [{"port": 53, "protocol": "UDP"}], [(53, None)]),
    ("on port 80 to the port named http", [{"port": 80, "target_port": "http"}], [(80, "http")]),
])
async def test_every_port_that_was_read_is_exposed(cluster, words, ports, shown):
    pa = await _proposed(f"Expose deployment checkout in namespace shop {words} as service web-1", _answer("expose", kind="deployment", namespace="shop", name="checkout",
                                                                                                          service_name="web-1", ports=ports))
    assert [(p["port"], p.get("targetPort")) for p in pa["after"]["ports"]] == shown


# ---------------------------------------------------------------- run and debug


def _pods_start(cluster, waiting=None):
    """Pods the fake creates run at once (or wait for `waiting`), and an ephemeral container added runs."""
    original_create, original_patch = cluster.create, cluster.patch_clean

    def state():
        return {"waiting": {"reason": waiting}} if waiting else {"running": {"startedAt": fx.iso(0)}}

    async def create(kind, namespace, body, dry_run, *args, **kwargs):
        answer = await original_create(kind, namespace, body, dry_run, *args, **kwargs)
        if fx._kind_name(kind) == "Pod" and not dry_run:
            pod = _obj(cluster, "Pod", body["metadata"]["name"])
            pod["status"] = {"phase": "Pending" if waiting else "Running",
                             "containerStatuses": [{"name": c["name"], "state": state()} for c in pod["spec"]["containers"]]}
        return answer

    async def patch_clean(kind, name, namespace, body, content_type, dry_run, subresource=None, *args, **kwargs):
        answer = await original_patch(kind, name, namespace, body, content_type, dry_run, subresource, *args, **kwargs)
        if subresource == "ephemeralcontainers" and not dry_run:
            pod = _obj(cluster, "Pod", name)
            pod["status"]["ephemeralContainerStatuses"] = [{"name": c["name"], "state": state()} for c in pod["spec"]["ephemeralContainers"]]
        return answer

    cluster.create, cluster.patch_clean = create, patch_clean


@pytest.mark.asyncio
async def test_run_creates_one_pod_and_waits_for_it_to_run(cluster):
    _pods_start(cluster)
    pa = await _proposed("kubectl run tmp -n shop --image=busybox:1.36 --restart=Never --env=MODE=test -- sleep 3600",
                         _answer("run", namespace="shop", name="tmp", image="busybox:1.36", args=["sleep", "3600"], restart="Never",
                                 env=[{"name": "MODE", "value": "test"}]))
    assert pa["action"] == "run" and pa["target"] == {"kind": "Pod", "namespace": "shop", "name": "tmp"}
    _guardrail(pa, ["create:Pod"], ("Pod", "shop", "tmp"))
    assert pa["reversible"] is False
    assert any("has no controller" in r["message"] for r in pa["risks"])
    done = await _apply(pa)
    assert done["status"] == "succeeded" and done["verification"]["check"]["phase"] == "Running"
    pod = _obj(cluster, "Pod", "tmp")
    assert pod["metadata"]["labels"] == {"run": "tmp"} and pod["spec"]["restartPolicy"] == "Never"
    assert pod["spec"]["containers"] == [{"name": "tmp", "image": "busybox:1.36", "args": ["sleep", "3600"], "env": [{"name": "MODE", "value": "test"}]}]


@pytest.mark.asyncio
async def test_a_pod_whose_image_cannot_be_pulled_is_reported_failing(cluster):
    _pods_start(cluster, waiting="ImagePullBackOff")
    pa = await _proposed("run a pod named tmp in shop with image registry.example/missing:9",
                         _answer("run", namespace="shop", name="tmp", image="registry.example/missing:9"))
    done = await _apply(pa)
    assert done["status"] == "new_pods_failing" and done["verification"]["check"]["failing"] == [{"container": "tmp", "reason": "ImagePullBackOff"}]


@pytest.mark.parametrize("prompt,params,words", [
    ("kubectl run tmp -n shop --image=busybox:1.36", {"namespace": "shop", "name": "tmp", "image": "busybox:1.37"}, ["does not state the image"]),
    ("kubectl run tmp -n shop --image=busybox:1.36", {"namespace": "shop", "name": "tmp2", "image": "busybox:1.36"}, ["does not name the pod 'tmp2'"]),
    ("kubectl run checkout-1 -n shop --image=busybox:1.36", {"namespace": "shop", "name": "checkout-1", "image": "busybox:1.36"}, ["already exists"]),
    ("kubectl run tmp -n shop --image=busybox:1.36 -- sleep 10", {"namespace": "shop", "name": "tmp", "image": "busybox:1.36", "command": ["rm", "-rf"]}, ["does not write the command"]),
    ("kubectl run tmp --image=busybox:1.36", {"name": "tmp", "image": "busybox:1.36"}, ["which namespace"]),
])
@pytest.mark.asyncio
async def test_run_refusals(cluster, prompt, params, words):
    result, _ = await _propose(prompt, _answer("run", **params))
    _refused(result, *words)
    assert not cluster.creates


@pytest.mark.asyncio
async def test_debug_adds_an_ephemeral_container_that_shares_a_containers_processes(cluster):
    _pods_start(cluster)
    pa = await _proposed("kubectl debug pod checkout-1 -n shop -it --image=busybox:1.36 --target=app",
                         _answer("debug", kind="pod", namespace="shop", name="checkout-1", mode="ephemeral", image="busybox:1.36", container="app"))
    assert pa["action"] == "debug" and pa["reversible"] is False and pa["touches_secrets"] is True and pa["risk_tier"] in ("high", "critical")
    _guardrail(pa, ["patch:Pod/ephemeralcontainers"], ("Pod", "shop", "checkout-1"))
    name = pa["after"]["ephemeral_container"]
    assert name.startswith("debugger-")
    done = await _apply(pa)
    assert done["status"] == "succeeded" and done["verification"]["check"]["container"] == name
    added = _obj(cluster, "Pod", "checkout-1")["spec"]["ephemeralContainers"]
    assert added == [{"name": name, "image": "busybox:1.36", "stdin": True, "tty": True, "terminationMessagePolicy": "File", "targetContainerName": "app"}]
    _no_canary(pa, done)


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt, target", [
    ("Add an ephemeral container with image busybox:1.36 to pod checkout-1 in namespace shop targeting container app", "app"),
    ("Add an ephemeral container with image busybox:1.36 to pod checkout-1 in namespace shop that can see the processes of container app", "app"),
    ("Add an ephemeral container with image busybox:1.36 to pod checkout-1 in namespace shop, the app is slow", None),
])
async def test_the_container_to_target_is_taken_from_the_request_when_the_model_left_it_out(cluster, prompt, target):
    pa = await _proposed(prompt, _answer("debug", kind="pod", namespace="shop", name="checkout-1", mode="ephemeral", image="busybox:1.36"))
    assert pa["after"]["target"] == target and pa["touches_secrets"] is bool(target)


@pytest.mark.asyncio
async def test_a_node_debugging_pod_goes_in_the_namespace_the_request_names(cluster):
    result, _ = await _propose("debug node node-a with image busybox:1.36 in namespace ari", _answer("debug", kind="node", name="node-a", mode="node", image="busybox:1.36"),
                               options={"namespace": "shop"})
    assert result["pending_action"]["operations_display"][0]["namespace"] == "ari"


@pytest.mark.asyncio
async def test_a_quoted_environment_value_or_annotation_is_read_without_its_quotes(cluster):
    pa = await _proposed("Set the env var GREETING=\"hello world\" on deployment checkout in namespace shop", _flat("set_env", env=[{"name": "GREETING", "value": "hello world"}]), results=CHECKOUT)
    assert pa["action"] == "set_env"
    pa = await _proposed("Annotate deployment checkout in namespace shop with description='my web app'",
                         _flat("annotate", annotations=[{"key": "description", "value": "my web app"}]), results=CHECKOUT)
    assert pa["after"] == {"annotations": {"description": "my web app"}}


@pytest.mark.asyncio
async def test_an_ephemeral_container_in_a_pod_that_shares_its_processes_touches_secrets_without_a_target(cluster):
    _pods_start(cluster)
    plain = await _proposed("kubectl debug pod checkout-1 -n shop --image=busybox:1.36",
                            _answer("debug", kind="pod", namespace="shop", name="checkout-1", mode="ephemeral", image="busybox:1.36"))
    assert plain["touches_secrets"] is False
    _obj(cluster, "Pod", "checkout-1")["spec"]["shareProcessNamespace"] = True
    shared = await _proposed("kubectl debug pod checkout-1 -n shop --image=busybox:1.36",
                             _answer("debug", kind="pod", namespace="shop", name="checkout-1", mode="ephemeral", image="busybox:1.36"))
    assert shared["touches_secrets"] is True and any("share one process namespace" in r["message"] for r in shared["risks"])


@pytest.mark.asyncio
async def test_a_malformed_model_answer_is_a_refusal_not_a_crash(cluster):
    for prompt, action, params, words in (
        ("expose deployment checkout in namespace shop on port 80", "expose", {"kind": "deployment", "name": "checkout", "namespace": "shop", "ports": [80]}, ["port was not understood"]),
        ("expose deployment checkout in namespace shop on port 80", "expose", {"kind": "deployment", "name": "checkout", "namespace": "shop", "ports": "80"}, ["ports were not understood"]),
        ("kubectl run tmp -n shop --image=busybox:1.36", "run", {"namespace": "shop", "name": "tmp", "image": "busybox:1.36", "labels": [5]}, ["label was not understood"]),
        ("kubectl run tmp -n shop --image=busybox:1.36", "run", {"namespace": "shop", "name": "tmp", "image": "busybox:1.36", "labels": "a=b"}, ["not understood"]),
        ("kubectl run tmp -n shop --image=busybox:1.36", "run", {"namespace": "shop", "name": "tmp", "image": "busybox:1.36", "env": 5}, ["not understood"]),
    ):
        result, _ = await _propose(prompt, _answer(action, **params))
        _refused(result, *words)
    assert not cluster.creates


@pytest.mark.asyncio
async def test_debug_a_node_is_critical_and_mounts_the_host(cluster):
    _pods_start(cluster)
    pa = await _proposed("debug node node-a with image busybox:1.36 in namespace shop",
                         _answer("debug", kind="node", name="node-a", namespace="shop", mode="node", image="busybox:1.36"))
    assert pa["risk_tier"] == "critical" and pa["target"] == {"kind": "Node", "namespace": None, "name": "node-a"} and pa["reversible"] is False
    _guardrail(pa, ["create:Pod"], ("Pod", "shop", pa["after"]["pod"]))
    assert (await _apply(pa))["status"] == "succeeded"
    pod = _obj(cluster, "Pod", pa["after"]["pod"])
    assert pod["spec"]["nodeName"] == "node-a" and pod["spec"]["hostPID"] is True and pod["spec"]["volumes"][0]["hostPath"] == {"path": "/"}


@pytest.mark.asyncio
async def test_debug_a_copy_of_a_pod_and_a_copy_that_would_hide_a_credential_is_refused(cluster):
    _pods_start(cluster)
    clean = _pod("plain-1", {"app": "plain"})
    clean["spec"]["containers"][0]["env"] = [{"name": "MODE", "value": "prod"}]
    cluster.objects["Pod"].append(clean)
    pa = await _proposed("kubectl debug pod plain-1 -n shop --copy-to=plain-1-debug --image=busybox:1.36",
                         _answer("debug", kind="pod", namespace="shop", name="plain-1", mode="copy", image="busybox:1.36", copy_name="plain-1-debug"))
    _guardrail(pa, ["create:Pod"], ("Pod", "shop", "plain-1-debug"))
    assert pa["reversible"] is False
    assert (await _apply(pa))["status"] == "succeeded"
    copy_ = _obj(cluster, "Pod", "plain-1-debug")
    assert "nodeName" not in copy_["spec"] and not copy_["metadata"].get("labels") and [c["name"] for c in copy_["spec"]["containers"]] == ["app", "debugger"]
    # checkout-1's container holds API_KEY=<a credential>: the read masks it, so the copy is refused, and nothing shows it.
    result, _ = await _propose("kubectl debug pod checkout-1 -n shop --copy-to=c1-debug",
                               _answer("debug", kind="pod", namespace="shop", name="checkout-1", mode="copy", copy_name="c1-debug"))
    _refused(result, "masked or redacted value", "Nothing was proposed")
    _no_canary(result)
    assert not _has_pod(cluster, "c1-debug")


def _has_pod(cluster, name):
    return any(p["metadata"]["name"] == name for p in cluster.objects["Pod"])


@pytest.mark.asyncio
async def test_debug_refusals(cluster):
    for prompt, params, words in (
        ("kubectl debug pod checkout-1 -n shop --image=busybox:1.36", {"kind": "pod", "namespace": "shop", "name": "checkout-1", "image": "busybox:1.36"}, ["does not say whether"]),
        ("kubectl debug pod checkout-1 -n shop", {"kind": "pod", "namespace": "shop", "name": "checkout-1", "mode": "ephemeral", "image": "busybox:1.36"}, ["does not state the debugging image"]),
        ("kubectl debug pod checkout-1 -n shop --image=busybox:1.36 --target=web", {"kind": "pod", "namespace": "shop", "name": "checkout-1", "mode": "ephemeral", "image": "busybox:1.36", "container": "web"}, ["has no container 'web'"]),
    ):
        result, _ = await _propose(prompt, _answer("debug", **params))
        _refused(result, *words)
    _obj(cluster, "Pod", "checkout-1")["status"]["phase"] = "Pending"
    result, _ = await _propose("kubectl debug pod checkout-1 -n shop --image=busybox:1.36", _answer("debug", kind="pod", namespace="shop", name="checkout-1", mode="ephemeral", image="busybox:1.36"))
    _refused(result, "not running")



class _PodReader:
    """A context whose kube_read answers one pod."""

    def __init__(self, pod):
        self.pod = pod

    def tool(self, name):
        assert name == "kube_read"

        async def kube_read(request):
            return {"object": self.pod}

        return kube_read


@pytest.mark.parametrize("state,status,words", [
    ({"terminated": {"exitCode": 0, "reason": "Completed"}}, "succeeded", ["exited", "Completed", "exit code 0"]),
    ({"terminated": {"exitCode": 128, "reason": "StartError", "message": 'exec: "bash": executable file not found'}}, "new_pods_failing",
     ["StartError", "exit code 128", "executable file not found"]),
])
@pytest.mark.asyncio
async def test_an_ephemeral_container_that_already_exited_is_reported_as_it_ended(monkeypatch, state, status, words):
    import time

    from k8s_agent.actions import planned

    monkeypatch.setattr(rollout, "POLL_SECONDS", 0)
    pod = {"status": {"phase": "Running", "ephemeralContainerStatuses": [{"name": "debugger-abcde", "state": state}]}}
    out = await planned.check_pod(_PodReader(pod), "shop", "web-1", time.monotonic() + 0.05, ephemeral="debugger-abcde")
    assert out["status"] == status, out
    assert all(w in json.dumps(out) for w in words), out



@pytest.mark.asyncio
async def test_set_env_and_service_account_are_refused_where_the_controller_would_roll_out_nothing(cluster):
    _obj(cluster, "Deployment", "checkout")["spec"]["paused"] = True
    result, _ = await _propose("set env FOO=bar on deployment checkout in namespace shop",
                               _answer("set_env", kind="deployment", name="checkout", namespace="shop", env=[{"name": "FOO", "value": "bar"}]))
    _refused(result, "is paused")
    _obj(cluster, "StatefulSet", "db")["spec"]["updateStrategy"] = {"type": "OnDelete"}
    result, _ = await _propose("set serviceaccount of statefulset db in namespace shop to builder",
                               _answer("set_service_account", kind="statefulset", name="db", namespace="shop", service_account="builder"))
    _refused(result, "OnDelete")
    assert not [p for p in cluster.patches if not p["dry_run"]]



@pytest.mark.parametrize("prompt,subject", [
    ("add user system:anonymous to rolebinding viewers in shop", {"kind": "User", "name": "system:anonymous"}),
    ("add group system:unauthenticated to rolebinding viewers in shop", {"kind": "Group", "name": "system:unauthenticated"}),
    ("add group system:authenticated to rolebinding viewers in shop", {"kind": "Group", "name": "system:authenticated"}),
])
@pytest.mark.asyncio
async def test_set_subject_granting_a_role_to_everyone_is_critical_as_create_rolebinding_is(cluster, prompt, subject):
    _bindings(cluster)
    pa = await _proposed(prompt, _answer("set_subject", kind="rolebinding", namespace="shop", name="viewers", subjects=[subject]))
    assert pa["risk_tier"] == "critical", pa["risks"]
    assert any(r["level"] == "critical" and subject["name"] in r["message"] for r in pa["risks"])



@pytest.mark.asyncio
async def test_set_subject_direction_must_be_the_one_the_request_asks_for(cluster):
    _bindings(cluster)
    result, _ = await _propose("remove user alice from rolebinding viewers in namespace shop",
                               _answer("set_subject", kind="rolebinding", namespace="shop", name="viewers", subjects=[{"kind": "User", "name": "alice"}], remove=False))
    _refused(result, "does not ask for a subject to be added")
    result, _ = await _propose("add user alice to rolebinding viewers in namespace shop",
                               _answer("set_subject", kind="rolebinding", namespace="shop", name="viewers", subjects=[{"kind": "User", "name": "alice"}], remove=True))
    _refused(result, "does not ask for a subject to be removed")
    result, _ = await _propose("add user alice to rolebinding viewers in shop and remove serviceaccount ari-k8s-agent from rolebinding viewers",
                               _answer("set_subject", kind="rolebinding", namespace="shop", name="viewers", subjects=[{"kind": "User", "name": "alice"}]))
    _refused(result, "both to add and to remove")
    pa = await _proposed("Add the user alice as a subject of rolebinding viewers in namespace shop",
                         _answer("set_subject", kind="rolebinding", namespace="shop", name="viewers", subjects=[{"kind": "User", "name": "alice"}]))
    assert "add User alice" in pa["action_name"]
    pa = await _proposed("kubectl set subject rolebinding viewers -n shop --user=alice",
                         _answer("set_subject", kind="rolebinding", namespace="shop", name="viewers", subjects=[{"kind": "User", "name": "alice"}]))
    assert "add User alice" in pa["action_name"]
    assert not [p for p in cluster.patches if not p["dry_run"]]


@pytest.mark.asyncio
async def test_a_kind_the_request_does_not_write_is_refused_unless_it_is_the_resolved_ones(cluster):
    cluster.objects["ConfigMap"] = [_kinded("ConfigMap", {"metadata": {"name": "checkout", "namespace": "shop", "uid": "uid-cm-checkout", "labels": {}}, "data": {}})]
    resolved = {"find_workload": {"resolution": {"scope": "deployment", "namespace": "shop", "name": "checkout"}}}
    typed = lambda **fields: "CHANGE_JSON: " + json.dumps({"action": "label", **fields})  # noqa: E731
    result, _ = await _propose("label deployment checkout in namespace shop team=payments",
                               typed(kind="configmap", name="checkout", namespace="shop", labels=[{"key": "team", "value": "payments"}]), results=resolved)
    _refused(result, "does not name a configmap")
    # A kind written another way than the request writes it, on the resolved object itself, is that object.
    pa = await _proposed("label checkout in namespace shop team=payments",
                         typed(kind="Deployment", name="checkout", namespace="shop", labels=[{"key": "team", "value": "payments"}]), results=resolved)
    assert pa["categories"] == ["patch:Deployment"]



@pytest.mark.asyncio
async def test_a_label_on_a_deployment_is_applied_after_an_unrelated_spec_change(cluster):
    pa = await _proposed("label deployment checkout in namespace shop team=payments",
                         _answer("label", kind="deployment", name="checkout", namespace="shop", labels=[{"key": "team", "value": "payments"}]))
    dep = _obj(cluster, "Deployment", "checkout")
    # Image automation or a Helm upgrade moves the spec: the labels this change sets are untouched.
    dep["metadata"]["generation"] = (dep["metadata"].get("generation") or 1) + 1
    done = await _apply(pa)
    assert done["status"] == "succeeded" and _obj(cluster, "Deployment", "checkout")["metadata"]["labels"]["team"] == "payments"


@pytest.mark.asyncio
async def test_a_label_the_change_sets_that_someone_else_changed_refuses_the_apply(cluster):
    pa = await _proposed("label deployment checkout in namespace shop team=payments",
                         _answer("label", kind="deployment", name="checkout", namespace="shop", labels=[{"key": "team", "value": "payments"}]))
    _obj(cluster, "Deployment", "checkout")["metadata"]["labels"]["team"] = "search"
    with pytest.raises(StepRefused, match="labels this change sets"):
        await _apply(pa)
    assert not [p for p in cluster.patches if not p["dry_run"]]


@pytest.mark.asyncio
async def test_set_env_still_refuses_any_spec_change_since_the_proposal(cluster):
    pa = await _proposed("set env FOO=bar on deployment checkout in namespace shop",
                         _answer("set_env", kind="deployment", name="checkout", namespace="shop", env=[{"name": "FOO", "value": "bar"}]))
    dep = _obj(cluster, "Deployment", "checkout")
    dep["metadata"]["generation"] = (dep["metadata"].get("generation") or 1) + 1
    with pytest.raises(StepRefused, match="generation"):
        await _apply(pa)


@pytest.mark.asyncio
async def test_a_replicaset_scale_is_applied_after_an_unrelated_spec_change_but_not_after_its_replicas_moved(cluster):
    cluster.objects["ReplicaSet"].append(_kinded("ReplicaSet", {"metadata": {"name": "standalone", "namespace": "shop", "uid": "uid-rs-standalone", "generation": 1},
                                                                "spec": {"replicas": 1, "selector": {"matchLabels": {"app": "s"}}}, "status": {"replicas": 1}}, "apps/v1"))
    ask = ("scale replicaset standalone to 3 in namespace shop", _answer("scale", kind="replicaset", namespace="shop", name="standalone", replicas=3, replicas_quote="to 3"))
    pa = await _proposed(*ask)
    _obj(cluster, "ReplicaSet", "standalone")["spec"]["replicas"] = 2
    with pytest.raises(StepRefused, match="replica count this change sets|fields this change sets"):
        await _apply(pa)
    _obj(cluster, "ReplicaSet", "standalone")["spec"]["replicas"] = 1
    pa = await _proposed(*ask)
    rs = _obj(cluster, "ReplicaSet", "standalone")
    rs["metadata"]["generation"] = 2
    rs["spec"]["minReadySeconds"] = 5
    original = cluster.patch_clean

    async def patch_clean(kind, name, namespace, body, *args, **kwargs):
        answer = await original(kind, name, namespace, body, *args, **kwargs)
        rs["status"]["replicas"] = rs["spec"]["replicas"]
        return answer

    cluster.patch_clean = patch_clean
    done = await _apply(pa)
    assert done["operations"][0]["outcome"] == "done" and _obj(cluster, "ReplicaSet", "standalone")["spec"]["replicas"] == 3



@pytest.mark.asyncio
async def test_a_label_env_or_taint_value_the_request_gives_another_key_is_refused(cluster):
    result, _ = await _propose("label pod checkout-1 in namespace shop team=a tier=b",
                               _answer("label", kind="pod", namespace="shop", name="checkout-1", labels=[{"key": "team", "value": "b"}, {"key": "tier", "value": "a"}]))
    _refused(result, "does not state the label team=b")
    result, _ = await _propose("set env FOO=1 BAR=2 on deployment checkout in namespace shop",
                               _answer("set_env", kind="deployment", name="checkout", namespace="shop", env=[{"name": "FOO", "value": "2"}, {"name": "BAR", "value": "1"}]))
    _refused(result, "does not state the value of FOO")
    result, _ = await _propose("taint node node-a dedicated=gpu:NoSchedule zone=east:NoSchedule",
                               _answer("taint", kind="node", name="node-a", taints=[{"key": "dedicated", "value": "east", "effect": "NoSchedule"}]))
    _refused(result, "does not state the taint dedicated=east")
    assert not [p for p in cluster.patches if not p["dry_run"]]



@pytest.mark.asyncio
async def test_autoscale_values_quoted_from_another_field_are_refused(cluster):
    prompt = "autoscale deployment checkout in namespace shop max 10 cpu 80%"
    result, _ = await _propose(prompt, _answer("autoscale", kind="deployment", name="checkout", namespace="shop", max=80, max_quote="cpu 80%"))
    _refused(result, "maximum")
    result, _ = await _propose(prompt, _answer("autoscale", kind="deployment", name="checkout", namespace="shop", max=10, max_quote="max 10",
                                               cpu_percent=10, cpu_percent_quote="max 10"))
    _refused(result, "CPU target")



@pytest.mark.asyncio
async def test_a_subject_or_port_the_request_gives_another_field_is_refused(cluster):
    _bindings(cluster)
    result, _ = await _propose("kubectl set subject rolebinding viewers -n shop --user=alice",
                               _answer("set_subject", kind="rolebinding", namespace="shop", name="viewers", subjects=[{"kind": "Group", "name": "alice"}]))
    _refused(result, "names alice as a User")
    result, _ = await _propose("kubectl expose deployment checkout -n shop --port=80 --target-port=8080",
                               _answer("expose", kind="deployment", name="checkout", namespace="shop", ports=[{"port": 8080, "target_port": 80}]))
    _refused(result, "as the target port")



@pytest.mark.asyncio
async def test_set_env_from_a_source_the_request_names_as_another_kind_or_an_unasked_copy_is_refused(cluster):
    result, _ = await _propose("set env PW from secret db key pw on deployment checkout in namespace shop",
                               _answer("set_env", kind="deployment", name="checkout", namespace="shop", env=[{"name": "PW", "configmap": "db", "key": "pw"}]))
    _refused(result, "names db as a secret")
    result, _ = await _propose("set env PW from secret db key pw on deployment checkout in namespace shop",
                               _answer("set_env", kind="deployment", name="checkout", namespace="shop", env=[{"name": "PW", "secret": "db", "key": "pw", "copy": True}]))
    _refused(result, "does not ask for the value of Secret db to be copied")



@pytest.mark.asyncio
async def test_an_empty_value_and_a_kind_written_as_its_short_name_are_accepted(cluster):
    pa = await _proposed("kubectl label deploy/checkout -n shop tier=",
                         _answer("label", kind="deployment", name="checkout", namespace="shop", labels=[{"key": "tier", "value": ""}]))
    assert pa["categories"] == ["patch:Deployment"] and pa["after"] == {"labels": {"tier": ""}}
    pa = await _proposed("kubectl set env deploy/checkout -n shop FOO=",
                         _answer("set_env", kind="deployment", name="checkout", namespace="shop", env=[{"name": "FOO", "value": ""}]))
    assert pa["action"] == "set_env"



@pytest.mark.asyncio
async def test_set_subjects_rbac_reason_is_shown_once(cluster):
    _bindings(cluster)
    pa = await _proposed("add group devs to clusterrolebinding admins",
                         _answer("set_subject", kind="clusterrolebinding", name="admins", subjects=[{"kind": "Group", "name": "devs"}]))
    assert pa["risk_tier"] == "critical" and sum("It binds cluster-admin" in r["message"] for r in pa["risks"]) == 1, pa["risks"]



# ---------------------------------------------------------------- scale and autoscale under another controller


@pytest.mark.parametrize("scaler", ["hpa", "keda"])
@pytest.mark.asyncio
async def test_a_sealed_scale_under_an_autoscaler_is_refused_naming_it(cluster, scaler):
    # The autoscaler would set its own count back within seconds: the change would be silently undone.
    cluster.objects["ReplicaSet"].append(_kinded("ReplicaSet", {"metadata": {"name": "standalone", "namespace": "shop", "uid": "uid-rs-standalone"},
                                                                "spec": {"replicas": 1, "selector": {"matchLabels": {"app": "s"}}}, "status": {"replicas": 1}}, "apps/v1"))
    ref = {"apiVersion": "apps/v1", "kind": "ReplicaSet", "name": "standalone"}
    if scaler == "hpa":
        cluster.objects["HorizontalPodAutoscaler"] = [_kinded("HorizontalPodAutoscaler", {
            "metadata": {"name": "standalone-hpa", "namespace": "shop", "uid": "uid-hpa"},
            "spec": {"scaleTargetRef": ref, "minReplicas": 1, "maxReplicas": 2}}, "autoscaling/v2")]
        expected = {"kind": "HorizontalPodAutoscaler", "name": "standalone-hpa", "min": 1, "max": 2}
    else:
        cluster.objects["ScaledObject"] = [_kinded("ScaledObject", {
            "metadata": {"name": "standalone-so", "namespace": "shop", "uid": "uid-so"},
            "spec": {"scaleTargetRef": ref, "maxReplicaCount": 4}}, "keda.sh/v1alpha1")]
        expected = {"kind": "ScaledObject", "name": "standalone-so", "min": 0, "max": 4}
    result, _ = await _propose("scale replicaset standalone to 3 in namespace shop",
                               _answer("scale", kind="replicaset", namespace="shop", name="standalone", replicas=3, replicas_quote="to 3"))
    _refused(result, "overwritten by the autoscaler", "min and/or max")
    assert result["refusal"]["autoscaler"] == expected
    assert not cluster.patches


@pytest.mark.asyncio
async def test_a_sealed_scale_is_not_refused_for_an_autoscaler_of_another_object(cluster):
    cluster.objects["ReplicaSet"].append(_kinded("ReplicaSet", {"metadata": {"name": "standalone", "namespace": "shop", "uid": "uid-rs-standalone"},
                                                                "spec": {"replicas": 1, "selector": {"matchLabels": {"app": "s"}}}, "status": {"replicas": 1}}, "apps/v1"))
    cluster.objects["HorizontalPodAutoscaler"] = [_kinded("HorizontalPodAutoscaler", {
        "metadata": {"name": "other", "namespace": "shop", "uid": "uid-hpa"},
        # The same kind and name in another API group is another object.
        "spec": {"scaleTargetRef": {"apiVersion": "example.io/v1", "kind": "ReplicaSet", "name": "standalone"}, "maxReplicas": 2}}, "autoscaling/v2")]
    pa = await _proposed("scale replicaset standalone to 3 in namespace shop",
                         _answer("scale", kind="replicaset", namespace="shop", name="standalone", replicas=3, replicas_quote="to 3"))
    assert pa["after"] == {"replicas": 3}


@pytest.mark.asyncio
async def test_autoscale_of_an_object_its_controller_scales_is_refused(cluster):
    # An HPA on a Deployment's ReplicaSet and the Deployment controller would undo each other's replica count.
    rs = _obj(cluster, "ReplicaSet", RS)
    for container in rs["spec"]["template"]["spec"]["containers"]:
        container.setdefault("resources", {}).setdefault("requests", {})["cpu"] = "100m"
    result, _ = await _propose(f"kubectl autoscale replicaset {RS} -n shop --max=5",
                               _answer("autoscale", kind="replicaset", namespace="shop", name=RS, max=5, max_quote="--max=5"))
    _refused(result, "Deployment checkout controls", "autoscale the Deployment instead")
    assert not cluster.creates


# ---------------------------------------------------------------- set_env switching between a literal and a reference


@pytest.mark.asyncio
async def test_set_env_from_a_secret_over_a_literal_removes_the_literal(cluster):
    # Env items merge by name: the literal is set to null in the patch, or the item would hold both forms (invalid).
    pa = await _proposed("set env DB_PASSWORD from secret db-creds key password on deployment checkout",
                         _flat("set_env", env=[{"name": "DB_PASSWORD", "secret": "db-creds", "key": "password"}]), results=CHECKOUT)
    # Shown under a key that reads as a credential, the text is redacted; the patch below is what runs.
    assert list(pa["after"]["env"]) == ["app.DB_PASSWORD"]
    _no_canary(pa)
    done = await _apply(pa)
    assert done["status"] == "succeeded"
    sent = [p for p in cluster.patches if not p["dry_run"]][-1]
    [entry] = sent["body"]["spec"]["template"]["spec"]["containers"][0]["env"]
    assert entry == {"name": "DB_PASSWORD", "valueFrom": {"secretKeyRef": {"name": "db-creds", "key": "password"}}, "value": None}
    assert _env(cluster)["DB_PASSWORD"].get("value") is None
    _no_canary(done)


@pytest.mark.asyncio
async def test_set_env_literal_over_a_reference_removes_the_reference(cluster):
    dep = next(o for o in cluster.objects["Deployment"] if o["metadata"]["name"] == "checkout")
    dep["spec"]["template"]["spec"]["containers"][0]["env"].append({"name": "DB_HOST", "valueFrom": {"configMapKeyRef": {"name": "db", "key": "host"}}})
    pa = await _proposed("set env DB_HOST=db.shop on deployment checkout", _flat("set_env", env=[{"name": "DB_HOST", "value": "db.shop"}]), results=CHECKOUT)
    assert pa["before"] == {"env": {"app.DB_HOST": "from ConfigMap db key host"}} and pa["after"] == {"env": {"app.DB_HOST": "db.shop"}}
    assert (await _apply(pa))["status"] == "succeeded"
    sent = [p for p in cluster.patches if not p["dry_run"]][-1]
    assert sent["body"]["spec"]["template"]["spec"]["containers"][0]["env"] == [{"name": "DB_HOST", "value": "db.shop", "valueFrom": None}]
    assert _env(cluster)["DB_HOST"].get("valueFrom") is None


# ---------------------------------------------------------------- plain wording, and what must still not count


@pytest.mark.parametrize("action, prompt", [
    ("label", "Add the team=payments label to deployment checkout"),
    ("label", "Give deployment checkout in namespace shop the label team=payments"),
    ("label", "Remove the team label from deployment checkout"),
    ("label", "Make sure deployment checkout has the label team=payments"),
    ("label", "Can you label the pod checkout-1 with tier=web?"),
    ("annotate", "Could you annotate service checkout with owner=team-a?"),
    ("annotate", "Set the owner annotation to team-a on deployment checkout"),
    ("annotate", "Remove the owner annotation from service checkout"),
    ("set_env", "Add the environment variable LOG_LEVEL with value debug to deployment checkout"),
    ("set_env", "Set the LOG_LEVEL environment variable to debug on deployment checkout"),
    ("set_env", "Remove the LOG_LEVEL environment variable from deployment checkout"),
    ("set_env", "Give deployment checkout the environment variable LOG_LEVEL=debug"),
    ("set_service_account", "Switch deployment checkout to the service account builder"),
    ("set_service_account", "Have deployment checkout in namespace shop use the service account builder"),
    ("set_service_account", "Change deployment checkout to run as the service account builder"),
    ("autoscale", "Give deployment checkout an autoscaler with min 2 and max 6 replicas"),
    ("autoscale", "Scale deployment checkout automatically between 2 and 6 replicas"),
    ("expose", "Create a ClusterIP service on port 80 for deployment checkout in namespace shop"),
    ("expose", "Add a service named web-svc in front of the checkout deployment"),
    ("set_selector", "Change the label selector of service checkout to app=web"),
])
def test_a_change_asked_in_plain_words_passes_its_gate(action, prompt):
    assert actions.REGISTRY[action].accepts(prompt)


@pytest.mark.parametrize("action, prompt", [
    ("label", "Delete the pods with label app=x in namespace shop"),
    ("label", "Give me the pods with the label app=x"),
    ("label", "Do not add the team=payments label to deployment checkout"),
    ("label", "Why did someone remove the team label from deployment checkout?"),
    ("label", "Change the label selector of service checkout to app=web"),
    ("label", "Deployment checkout has the label team=payments"),
    ("annotate", "Never set the owner annotation on deployment checkout"),
    ("annotate", "Does it set the owner annotation?"),
    ("set_env", "Set the env of deployment checkout"),
    ("set_env", "Give me the environment variable LOG_LEVEL of deployment checkout"),
    ("set_env", "Don't remove the LOG_LEVEL environment variable from deployment checkout"),
    ("set_env", "Update the staging env to version 2"),
    ("set_service_account", "Change the role binding ops to the service account ci"),
    ("set_service_account", "Don't switch deployment checkout to the service account builder"),
    ("set_service_account", "Which deployments use the service account builder?"),
    ("autoscale", "Give me the autoscaler of deployment checkout"),
    ("autoscale", "Do not give deployment checkout an autoscaler"),
    ("autoscale", "Scale deployment checkout to 6 replicas"),
    ("expose", "Create a service account for deployment checkout"),
    ("expose", "Don't create a ClusterIP service for deployment checkout"),
    ("expose", "Why did we create a service on port 80 for deployment checkout?"),
])
def test_plain_words_that_do_not_ask_for_the_change_stay_out(action, prompt):
    assert not actions.REGISTRY[action].accepts(prompt)


@pytest.mark.asyncio
async def test_a_kind_in_separate_words_is_the_object_named(cluster):
    cluster.objects["ConfigMap"] = [_kinded("ConfigMap", {"metadata": {"name": "app-config", "namespace": "shop", "uid": "uid-cm"}, "data": {}})]
    for kind in ("config map", "configmap", "ConfigMap"):
        pa = await _proposed("Label the config map app-config in namespace shop with team=a", _answer("label", kind=kind, namespace="shop", name="app-config", labels=[{"key": "team", "value": "a"}]))
        assert pa["target"] == {"kind": "ConfigMap", "namespace": "shop", "name": "app-config"}
    cluster.objects["RoleBinding"] = [_kinded("RoleBinding", {
        "metadata": {"name": "read-pods", "namespace": "shop", "uid": "uid-rb"}, "subjects": [],
        "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": "reader"}}, "rbac.authorization.k8s.io/v1")]
    pa = await _proposed("Add user jane to the role binding read-pods in namespace shop",
                         _answer("set_subject", kind="role binding", namespace="shop", name="read-pods", subjects=[{"kind": "User", "name": "jane"}]))
    assert pa["action"] == "set_subject" and pa["target"]["kind"] == "RoleBinding"
    # A kind the request does not write is still not the object.
    result, _ = await _propose("Label the config map app-config in namespace shop with team=a", _answer("label", kind="Secret", namespace="shop", name="app-config", labels=[{"key": "team", "value": "a"}]))
    assert "refusal" in result


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt, value, ok", [
    ("Set the owner annotation to alice on deployment checkout in namespace shop", "alice", True),
    ("Add an annotation with key owner and value alice to deployment checkout in namespace shop", "alice", True),
    ("Set the owner annotation to alice and the team annotation to bob on deployment checkout in namespace shop", "bob", False),
    ("Set the owner annotation to 25% on deployment checkout in namespace shop", "25", False),
])
async def test_a_value_is_the_one_beside_its_own_key(cluster, prompt, value, ok):
    result, _ = await _propose(prompt, _answer("annotate", kind="deployment", namespace="shop", name="checkout", annotations=[{"key": "owner", "value": value}]))
    assert ("pending_action" in result) is ok, result


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", [
    "Change the selector of service checkout in namespace shop to app: web-v2",
    "Set the selector of service checkout in namespace shop to label app with value web-v2",
])
async def test_a_selector_pair_said_in_words(cluster, prompt):
    pa = await _proposed(prompt, _answer("set_selector", kind="service", namespace="shop", name="checkout", selector=[{"key": "app", "value": "web-v2"}]))
    assert pa["after"]["selector"] == {"app": "web-v2"}
    result, _ = await _propose(prompt, _answer("set_selector", kind="service", namespace="shop", name="checkout", selector=[{"key": "app", "value": "web"}]))
    _refused(result, "does not state the selector pair app=web")


# ---------------------------------------------------------------- a part of a stated value that was not read


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt, taint, words", [
    ("Taint node node-a with dedicated=gpu:NoSchedule", {"key": "dedicated", "value": None, "effect": "NoSchedule"}, "the value gpu"),
    ("Taint node node-a with key dedicated, value gpu and effect NoSchedule", {"key": "dedicated", "value": None, "effect": "NoSchedule"}, "the value gpu"),
    ("Remove the dedicated=gpu:NoSchedule taint from node node-a", {"key": "dedicated", "effect": None, "remove": True}, "the effect NoSchedule"),
    ("Change the taint dedicated on node node-a from NoSchedule to NoExecute", {"key": "dedicated", "effect": "NoExecute"}, "the effect NoSchedule"),
])
async def test_a_taint_value_or_effect_left_out_is_refused(cluster, prompt, taint, words):
    _obj(cluster, "Node", "node-a")["spec"]["taints"] = [{"key": "dedicated", "value": "gpu", "effect": e} for e in ("NoSchedule", "NoExecute")]
    result, _ = await _propose(prompt, _answer("taint", kind="node", name="node-a", taints=[taint]))
    _refused(result, words)


@pytest.mark.asyncio
async def test_a_taint_removed_by_its_effect_leaves_the_others(cluster):
    _obj(cluster, "Node", "node-a")["spec"]["taints"] = [{"key": "dedicated", "value": "gpu", "effect": e} for e in ("NoSchedule", "NoExecute")]
    pa = await _proposed("Remove the dedicated=gpu:NoSchedule taint from node node-a",
                         _answer("taint", kind="node", name="node-a", taints=[{"key": "dedicated", "effect": "NoSchedule", "remove": True}]))
    assert pa["after"]["taints"] == ["dedicated=gpu:NoExecute"]


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt, port, service_type, words", [
    ("Expose deployment checkout in namespace shop on UDP port 53 as web-dns", {"port": 53}, None, "the protocol UDP"),
    ("Expose deployment checkout in namespace shop on port 80 as a LoadBalancer service named web-lb", {"port": 80}, None, "the Service type LoadBalancer"),
    ("Expose deployment checkout in namespace shop on port 80 as a node port service named web-lb", {"port": 80}, None, "the Service type NodePort"),
])
async def test_a_protocol_or_service_type_left_out_is_refused(cluster, prompt, port, service_type, words):
    name = prompt.rsplit(" ", 1)[-1]
    result, _ = await _propose(prompt, _answer("expose", kind="deployment", namespace="shop", name="checkout", ports=[port], service_name=name, service_type=service_type))
    _refused(result, words)


@pytest.mark.asyncio
async def test_a_load_balancer_written_as_two_words_is_one(cluster):
    pa = await _proposed("Expose deployment checkout in namespace shop on UDP port 53 as a load balancer service named web-lb",
                         _answer("expose", kind="deployment", namespace="shop", name="checkout", ports=[{"port": 53, "protocol": "UDP"}], service_name="web-lb", service_type="LoadBalancer"))
    assert pa["after"]["type"] == "LoadBalancer" and pa["after"]["ports"][0]["protocol"] == "UDP"


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt, action, params", [
    ("Expose deployment checkout in namespace shop on port 80 as a NodePort service named web-np with node port 30080", "expose",
     {"ports": [{"port": 80}], "service_name": "web-np", "service_type": "NodePort"}),
    ("Autoscale deployment checkout in namespace shop between 2 and 6 replicas at 100 requests per second", "autoscale", {"min": 2, "min_quote": "between 2", "max": 6, "max_quote": "6 replicas"}),
    ("Autoscale deployment checkout in namespace shop between 2 and 6 replicas at 500Mi of memory", "autoscale", {"min": 2, "min_quote": "between 2", "max": 6, "max_quote": "6 replicas"}),
])
async def test_what_an_action_has_no_field_for_goes_the_generic_way(cluster, prompt, action, params):
    none = 'OPERATIONS_JSON: {"none": true}'
    result, llm = await _propose(prompt, _answer(action, kind="deployment", namespace="shop", name="checkout", **params), none)
    assert len(llm.prompts) == 2 and "exact Kubernetes operations" in result["refusal"]["reason"]
    result, llm = await _propose(prompt, _flat(action, **params), none, results=CHECKOUT)
    assert len(llm.prompts) == 2 and "exact Kubernetes operations" in result["refusal"]["reason"]


# ---------------------------------------------------------------- an autoscaler's targets and bounds


async def _autoscaled(words, **params):
    result, _ = await _propose(f"Autoscale deployment checkout in namespace shop {words}", _answer("autoscale", kind="deployment", namespace="shop", name="checkout", **params))
    return result


def _metrics(pa):
    return {m["resource"]["name"]: m["resource"]["target"]["averageUtilization"] for m in pa["operations_display"][0]["body"]["spec"].get("metrics") or []}


@pytest.mark.asyncio
@pytest.mark.parametrize("words, quotes", [
    ("from 2 to 6 replicas", {"min_quote": "from 2", "max_quote": "to 6 replicas"}),
    ("from 2 to 6 replicas", {"min_quote": "from 2 to 6 replicas", "max_quote": "from 2 to 6 replicas"}),
    ("with 2 to 6 replicas", {"min_quote": "2 to 6 replicas", "max_quote": "2 to 6 replicas"}),
    ("between 2 and 6 replicas", {"min_quote": "between 2", "max_quote": "6 replicas"}),
])
async def test_a_range_gives_a_new_autoscaler_both_bounds(cluster, words, quotes):
    pa = (await _autoscaled(words, min=2, max=6, **quotes))["pending_action"]
    assert (pa["after"]["min"], pa["after"]["max"]) == (2, 6)
    assert "refusal" in await _autoscaled(words, min=6, max=2, min_quote=quotes["max_quote"], max_quote=quotes["min_quote"])
    _refused(await _autoscaled(words, max=6, max_quote=quotes["max_quote"]), "a minimum for the autoscaler")


@pytest.mark.asyncio
async def test_an_autoscaler_takes_a_memory_target(cluster):
    pa = (await _autoscaled("between 2 and 6 replicas at 70% memory", min=2, min_quote="between 2", max=6, max_quote="6 replicas", memory_percent=70))["pending_action"]
    assert _metrics(pa) == {"memory": 70} and "memory 70%" in pa["action_name"] and "CPU" not in pa["action_name"]
    assert pa["after"]["cpu_percent"] is None and pa["after"]["memory_percent"] == 70 and not any("No CPU target" in n for n in pa["notes"])
    words = "with max 6, cpu at 70% and memory at 80%"
    pa = (await _autoscaled(words, max=6, max_quote="max 6", cpu_percent=70, cpu_percent_quote="cpu at 70%", memory_percent=80))["pending_action"]
    assert _metrics(pa) == {"cpu": 70, "memory": 80}
    # Swapped, or one of them left out.
    _refused(await _autoscaled(words, max=6, max_quote="max 6", cpu_percent=80, cpu_percent_quote="80%", memory_percent=70), "memory target")
    _refused(await _autoscaled(words, max=6, max_quote="max 6", cpu_percent=70, cpu_percent_quote="cpu at 70%"), "80%")
    _refused(await _autoscaled("with max 6 at 70% memory", max=6, max_quote="max 6"), "70%")
    _refused(await _autoscaled("with max 6 at 70% memory", max=6, max_quote="max 6", cpu_percent=70, cpu_percent_quote="70%"), "as the CPU target")


@pytest.mark.asyncio
async def test_a_limit_or_a_limit_range_gives_the_pods_a_request(cluster):
    container = _obj(cluster, "Deployment", "checkout")["spec"]["template"]["spec"]["containers"][0]
    container["resources"] = {"limits": {"cpu": "500m"}}
    assert "pending_action" in await _autoscaled("with max 6", max=6, max_quote="max 6")
    _refused(await _autoscaled("with max 6 at 70% memory", max=6, max_quote="max 6", memory_percent=70), "no memory request")
    container["resources"] = {}
    _refused(await _autoscaled("with max 6", max=6, max_quote="max 6"), "no CPU request")
    cluster.objects["LimitRange"] = [_kinded("LimitRange", {"metadata": {"name": "defaults", "namespace": "shop"}, "spec": {"limits": [{"type": "Pod", "max": {"cpu": "2"}}]}})]
    _refused(await _autoscaled("with max 6", max=6, max_quote="max 6"), "no CPU request")
    cluster.objects["LimitRange"][0]["spec"]["limits"].append({"type": "Container", "defaultRequest": {"cpu": "100m"}})
    assert "pending_action" in await _autoscaled("with max 6", max=6, max_quote="max 6")


# ---------------------------------------------------------------- init containers, probes, node affinity


@pytest.mark.asyncio
async def test_set_env_reaches_init_containers(cluster):
    spec = _obj(cluster, "Deployment", "checkout")["spec"]["template"]["spec"]
    spec["initContainers"] = [{"name": "migrate", "image": "migrate:1"}]
    env = [{"name": "LOG_LEVEL", "value": "debug"}]
    pa = await _proposed("set env LOG_LEVEL=debug on container migrate of deployment checkout in namespace shop",
                         _answer("set_env", kind="deployment", namespace="shop", name="checkout", container="migrate", env=env))
    assert list(pa["after"]["env"]) == ["migrate.LOG_LEVEL"]
    patched = pa["operations_display"][0]["body"]["spec"]["template"]["spec"]
    assert [c["name"] for c in patched["initContainers"]] == ["migrate"] and "containers" not in patched
    pa = await _proposed("set env LOG_LEVEL=debug on deployment checkout in namespace shop", _answer("set_env", kind="deployment", namespace="shop", name="checkout", env=env))
    assert "migrate.LOG_LEVEL" in pa["after"]["env"] and len(pa["after"]["env"]) == 1 + len(spec["containers"])


@pytest.mark.asyncio
async def test_a_debug_copy_leaves_the_probes_out(cluster):
    container = _obj(cluster, "Pod", "checkout-1")["spec"]["containers"][0]
    container["env"] = []
    container["livenessProbe"] = container["readinessProbe"] = container["startupProbe"] = {"httpGet": {"path": "/healthz", "port": 8080}}
    ask = ("make a copy of pod checkout-1 in namespace shop for debugging", _answer("debug", kind="pod", namespace="shop", name="checkout-1", mode="copy"))
    pa = await _proposed(*ask)
    copied = pa["operations_display"][0]["body"]["spec"]["containers"][0]
    assert copied["name"] == container["name"] and not any(key.endswith("Probe") for key in copied)
    assert any("probes of container(s) " + container["name"] in n for n in pa["notes"])
    for probe in ("livenessProbe", "readinessProbe", "startupProbe"):
        del container[probe]
    assert not any("probes" in n for n in (await _proposed(*ask))["notes"])


def _affinity(*terms):
    return {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": list(terms)}}}


@pytest.mark.parametrize("pod_spec, labels, selected", [
    ({}, {}, True),
    ({"nodeSelector": {"gpu": "true"}}, {"gpu": "true"}, True),
    ({"nodeSelector": {"gpu": "true"}}, {}, False),
    ({"affinity": _affinity({"matchExpressions": [{"key": "gpu", "operator": "In", "values": ["true"]}]})}, {"gpu": "true"}, True),
    ({"affinity": _affinity({"matchExpressions": [{"key": "gpu", "operator": "In", "values": ["true"]}]})}, {}, False),
    # Terms are alternatives; the requirements of one term all hold.
    ({"affinity": _affinity({"matchExpressions": [{"key": "a", "operator": "Exists"}, {"key": "b", "operator": "Exists"}]}, {"matchExpressions": [{"key": "c", "operator": "Exists"}]})}, {"a": "1"}, False),
    ({"affinity": _affinity({"matchExpressions": [{"key": "a", "operator": "Exists"}]}, {"matchExpressions": [{"key": "c", "operator": "Exists"}]})}, {"c": "1"}, True),
    ({"affinity": _affinity({"matchExpressions": [{"key": "a", "operator": "NotIn", "values": ["1"]}, {"key": "b", "operator": "DoesNotExist"}]})}, {}, True),
    ({"affinity": _affinity({"matchExpressions": [{"key": "cores", "operator": "Gt", "values": ["8"]}]})}, {"cores": "16"}, True),
    ({"affinity": _affinity({"matchExpressions": [{"key": "cores", "operator": "Lt", "values": ["8"]}]})}, {"cores": "16"}, False),
    ({"affinity": _affinity({"matchFields": [{"key": "metadata.name", "operator": "In", "values": ["node-b"]}]})}, {}, False),
    ({"affinity": _affinity({})}, {}, False),
    ({"nodeSelector": {"gpu": "true"}, "affinity": _affinity({"matchExpressions": [{"key": "a", "operator": "Exists"}]})}, {"gpu": "true"}, False),
])
def test_where_a_pod_spec_may_be_placed(pod_spec, labels, selected):
    from k8s_agent.actions.label import _selects_node

    assert _selects_node(pod_spec, "node-a", labels) is selected


@pytest.mark.asyncio
async def test_a_node_label_a_daemonsets_affinity_needs_says_its_pod_goes(cluster):
    _obj(cluster, "Node", "node-a")["metadata"]["labels"]["gpu"] = "true"
    spec = _obj(cluster, "DaemonSet", "gpu-agent")["spec"]["template"]["spec"]
    del spec["nodeSelector"]
    spec["affinity"] = _affinity({"matchExpressions": [{"key": "gpu", "operator": "In", "values": ["true"]}]})
    pa = await _proposed("remove label gpu from node node-a", _answer("label", kind="node", name="node-a", labels=[{"key": "gpu", "value": None}]))
    assert any("DaemonSet kube-system/gpu-agent" in r["message"] and "is removed" in r["message"] and r["level"] == "high" for r in pa["risks"]), pa["risks"]
    assert any("except those of a DaemonSet" in n for n in pa["notes"])
    pa = await _proposed("label node node-a tier=web", _answer("label", kind="node", name="node-a", labels=[{"key": "tier", "value": "web"}]))
    assert not any("DaemonSet" in r["message"] for r in pa["risks"])
