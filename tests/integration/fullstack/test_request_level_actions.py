"""Request-level typed actions end to end with signed approvals on (jwt configuration): the (fake) model names the
action and copies its values out of the request, the agent checks every value against the request's words, builds the
operations itself, dry-runs and seals them, and after approval runs them on the kind cluster. No OPERATIONS_JSON step is
scripted, so a request that fell through to the generic path fails the test (the scenario fixture rejects unscripted
steps). Each test reads the result back with kubectl. The same prompts answered "other" go the generic way: see
test_generic_operations.py and test_secrets.py."""

import uuid

import pytest

from .conftest import NS
from .helpers import artifact, status_text

pytestmark = pytest.mark.fullstack


def propose_and_approve_typed(flows, prompt: str, action: str, params: dict, verbs: list[str], categories: list[str],
                              status: str = "succeeded") -> tuple[dict, dict]:
    task, pending, config = flows.propose_typed(prompt, action, params)
    assert task["status"]["state"] == "TASK_STATE_INPUT_REQUIRED" and pending, f"{status_text(task)} {artifact(task, 'refusal')}"
    assert pending["action"] == action and pending["verbs"] == verbs and pending["categories"] == categories
    assert pending["touches_agent_itself"] is False
    assert pending["sealed_operations"] and pending["operations_digest"]
    done = flows.approve(task, pending, config)
    assert done["status"]["state"] == "TASK_STATE_COMPLETED", status_text(done)
    result = artifact(done, "action_result")
    assert result["action"] == action and result["status"] == status, result.get("verification")
    assert result["approval"]["approver"] == flows.approvals.approver
    counts = result["applied"]
    assert counts["done"] == len(pending["targets"]) and counts["failed"] == 0, counts
    return pending, result


def test_a_configmap_is_created_refused_when_it_exists_and_deleted_by_the_typed_actions(jwt_flows, kube):
    name = f"fs-typed-{uuid.uuid4().hex[:6]}"
    prompt = f"create configmap {name} in namespace {NS} with mode=one"
    params = {"name": name, "namespace": NS, "data": [{"key": "mode", "value": "one"}]}
    pending, _ = propose_and_approve_typed(jwt_flows, prompt, "create_configmap", params, ["create"], ["create:ConfigMap"])
    assert pending["targets"][0]["name"] == name and pending["reversible"] is True
    assert (kube.obj("configmap", name) or {}).get("data") == {"mode": "one"}

    task, pending, _ = jwt_flows.propose_typed(prompt, "create_configmap", params)
    refusal = artifact(task, "refusal") or {}
    assert pending is None and "already exists" in str(refusal.get("reason")), status_text(task)

    delete = {"kind": "configmap", "names": [name], "namespace": NS}
    pending, _ = propose_and_approve_typed(jwt_flows, f"delete configmap {name} in namespace {NS}", "delete", delete, ["delete"], ["delete:ConfigMap"])
    assert pending["reversible"] is False
    assert kube.wait(lambda: kube.obj("configmap", name) is None, 30)


def test_a_value_the_request_does_not_state_is_refused_not_proposed(jwt_flows, kube):
    name = f"fs-unstated-{uuid.uuid4().hex[:6]}"
    params = {"name": name, "namespace": NS, "data": [{"key": "mode", "value": "two"}]}
    task, pending, _ = jwt_flows.propose_typed(f"create configmap {name} in namespace {NS} with mode=one", "create_configmap", params)
    assert pending is None and "not written in the request" in str((artifact(task, "refusal") or {}).get("reason")), status_text(task)
    assert kube.obj("configmap", name) is None


def test_a_selector_delete_of_a_few_objects_is_one_delete_per_object(jwt_flows, kube):
    run = uuid.uuid4().hex[:6]
    names = [f"fs-tbulk-{run}-{i}" for i in range(3)]
    keep = f"fs-tbulk-{run}-keep"
    kube.apply([{"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": n, "namespace": NS, "labels": {"fs-tbulk": run}}} for n in names]
               + [{"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": keep, "namespace": NS, "labels": {"fs-tbulk": "other"}}}])
    params = {"kind": "configmap", "label_selector": f"fs-tbulk={run}", "namespace": NS}
    pending, _ = propose_and_approve_typed(jwt_flows, f"delete every configmap labelled fs-tbulk={run} in namespace {NS}", "delete", params,
                                           ["delete"], ["delete:ConfigMap"])
    assert sorted(t["name"] for t in pending["targets"]) == names, "the proposal must name exactly what the selector matched"
    assert kube.wait(lambda: all(kube.obj("configmap", n) is None for n in names), 30)
    assert kube.obj("configmap", keep) is not None
    kube.run("-n", NS, "delete", "configmap", keep, "--ignore-not-found")
