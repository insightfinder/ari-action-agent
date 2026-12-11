"""The generic operation path end to end with signed approvals on (jwt configuration): the (fake) model answers that
no typed action is the change ("other", also to the request-level question that "create configmap ..." and "delete ..."
raise) and writes the request out as Kubernetes operations, which are checked, dry-run, sealed, approved and run on the
kind cluster. Each test reads the result back with kubectl. The same create and delete answered with the typed action
are in test_request_level_actions.py."""

import time
import uuid

import pytest

from .conftest import NS, SCALE_ACTIONS
from .helpers import artifact, status_text

pytestmark = pytest.mark.fullstack


def propose_and_approve(flows, kube, prompt: str, operations: list[dict], verbs: list[str]) -> tuple[dict, dict]:
    task, pending, config = flows.propose_operations(prompt, operations)
    assert task["status"]["state"] == "TASK_STATE_INPUT_REQUIRED" and pending, status_text(task)
    assert pending["action"] == "kube_operations" and pending["verbs"] == verbs
    assert pending["touches_agent_itself"] is False
    assert pending["sealed_operations"] and pending["operations_digest"]
    done = flows.approve(task, pending, config)
    assert done["status"]["state"] == "TASK_STATE_COMPLETED", status_text(done)
    result = artifact(done, "action_result")
    assert result["approval"]["approver"] == flows.approvals.approver
    assert result["applied"]["done"] == len(operations) and result["applied"]["failed"] == 0, result["applied"]
    return pending, result


def test_a_configmap_is_created_patched_and_deleted(jwt_flows, kube):
    name = f"fs-generic-{uuid.uuid4().hex[:6]}"
    body = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": name, "namespace": NS}, "data": {"mode": "one"}}
    create = {"verb": "create", "apiVersion": "v1", "kind": "ConfigMap", "namespace": NS, "name": name, "body": body}
    pending, _ = propose_and_approve(jwt_flows, kube, f"create configmap {name} in namespace {NS} with mode=one", [create], ["create"])
    assert pending["targets"][0]["name"] == name and pending["reversible"] is True
    assert (kube.obj("configmap", name) or {}).get("data") == {"mode": "one"}

    patch = {"verb": "patch", "apiVersion": "v1", "kind": "ConfigMap", "namespace": NS, "name": name,
             "patch_type": "merge", "body": {"data": {"mode": "two", "added": "yes"}}}
    propose_and_approve(jwt_flows, kube, f"set mode=two and added=yes in configmap {name} in namespace {NS}", [patch], ["patch"])
    assert (kube.obj("configmap", name) or {}).get("data") == {"mode": "two", "added": "yes"}

    delete = {"verb": "delete", "apiVersion": "v1", "kind": "ConfigMap", "namespace": NS, "name": name}
    propose_and_approve(jwt_flows, kube, f"delete configmap {name} in namespace {NS}", [delete], ["delete"])
    assert kube.wait(lambda: kube.obj("configmap", name) is None, 30)


def test_a_proposal_changes_nothing_until_it_is_approved(jwt_flows, kube):
    name = f"fs-pending-{uuid.uuid4().hex[:6]}"
    body = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": name, "namespace": NS}, "data": {"a": "b"}}
    task, pending, _ = jwt_flows.propose_operations(f"create configmap {name} in namespace {NS}",
                                                    [{"verb": "create", "apiVersion": "v1", "kind": "ConfigMap", "namespace": NS, "name": name, "body": body}])
    assert pending and pending["dry_run"][0]["status"] == "ok", status_text(task)
    jwt_flows.client.cancel(task["id"])
    time.sleep(2)
    assert kube.obj("configmap", name) is None


def test_a_command_runs_in_a_container(jwt_flows, kube):
    pod = kube.pods()[0]["metadata"]["name"]
    marker = f"fs-exec-{uuid.uuid4().hex[:8]}"
    command = ["sh", "-c", f"echo {marker} > /tmp/fs-exec-marker"]
    op = {"verb": "exec", "apiVersion": "v1", "kind": "Pod", "namespace": NS, "name": pod, "container": "app", "command": command}
    pending, result = propose_and_approve(jwt_flows, kube, f"run 'echo {marker} > /tmp/fs-exec-marker' in pod {pod} in namespace {NS}", [op], ["exec"])
    # What runs is shown to the approver as it is.
    assert marker in str(pending["operations_display"])
    assert kube.run("-n", NS, "exec", pod, "-c", "app", "--", "cat", "/tmp/fs-exec-marker").strip() == marker


def test_deletecollection_by_label_deletes_only_what_matches(jwt_flows, kube):
    run = uuid.uuid4().hex[:6]
    names = [f"fs-bulk-{run}-{i}" for i in range(3)]
    keep = f"fs-bulk-{run}-keep"
    kube.apply([{"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": n, "namespace": NS, "labels": {"fs-bulk": run}}, "data": {"i": n}} for n in names]
               + [{"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": keep, "namespace": NS, "labels": {"fs-bulk": "other"}}}])
    op = {"verb": "deletecollection", "apiVersion": "v1", "kind": "ConfigMap", "namespace": NS, "options": {"labelSelector": f"fs-bulk={run}"}}
    pending, _ = propose_and_approve(jwt_flows, kube, f"delete every configmap labelled fs-bulk={run} in namespace {NS}", [op], ["deletecollection"])
    shown = str(pending)
    assert all(n in shown for n in names) and keep not in shown, "the proposal must list exactly what the selector matched"
    assert kube.wait(lambda: all(kube.obj("configmap", n) is None for n in names), 30)
    assert kube.obj("configmap", keep) is not None


def test_a_typed_action_scales_a_deployment(jwt_flows, kube):
    kube.set_replicas(1)
    task, pending, config = jwt_flows.propose_scale(2)
    assert pending and pending["action"] in SCALE_ACTIONS, status_text(task)
    done = jwt_flows.approve(task, pending, config)
    assert done["status"]["state"] == "TASK_STATE_COMPLETED", status_text(done)
    assert artifact(done, "action_result")["verification"]["status"] == "succeeded"
    assert kube.replicas() == 2 and kube.wait(lambda: len(kube.pods()) == 2, 60)
    kube.set_replicas(1)
