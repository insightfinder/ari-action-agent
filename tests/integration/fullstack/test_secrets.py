"""Secret values are never shown: not in a read, a listing, a proposal, a result, an exec's output, or anything the
model is sent. Creating a Secret is covered on both routes a request can take: the generic one (the model answers
"other" and writes the operation) and the typed create_secret. The Secret fs-secret holds a per-run canary; every check looks for it plain and base64-encoded and
names only where it was found, never the value."""

import base64
import uuid

import pytest

from .conftest import NS, SECRET
from .helpers import agent_output, artifact, status_text

pytestmark = pytest.mark.fullstack

ENV_APP = "fs-env"


@pytest.fixture(scope="module")
def env_pod(kube):
    """A pod that has the canary in its environment, from fs-secret: what an exec could print."""
    kube.apply({
        "apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": ENV_APP, "namespace": NS},
        "spec": {"replicas": 1, "selector": {"matchLabels": {"app": ENV_APP}}, "template": {
            "metadata": {"labels": {"app": ENV_APP}},
            "spec": {"terminationGracePeriodSeconds": 2, "containers": [{
                "name": "app", "image": "busybox:1.36", "imagePullPolicy": "Never",
                "command": ["sh", "-c", "trap 'exit 0' TERM; while true; do sleep 1; done"],
                "env": [{"name": "FS_PASSWORD", "valueFrom": {"secretKeyRef": {"name": SECRET, "key": "password"}}}],
            }]}}},
    })
    kube.run("-n", NS, "rollout", "status", f"deployment/{ENV_APP}", "--timeout=120s")
    return kube.pods(ENV_APP)[0]["metadata"]["name"]


def no_secret_anywhere(flows, task: dict, scenario_prefix: str | None = None, labels=("secret_value",)) -> None:
    where = []
    if flows.canaries.find(agent_output(task), list(labels)):
        where.append("task")
    for call in flows.llm.calls:
        if (scenario_prefix is None or call.scenario.startswith(scenario_prefix)) and flows.canaries.find(call.instructions + call.prompt, list(labels)):
            where.append(f"llm prompt ({call.step})")
    assert not where, f"a Secret value reached: {sorted(set(where))}"


def test_reading_a_secret_masks_every_value(jwt_flows):
    task = jwt_flows.read(f"show secret {SECRET} in namespace {NS}", [{"verb": "get", "kind": "secrets", "namespace": NS, "name": SECRET}])
    assert task["status"]["state"] == "TASK_STATE_COMPLETED", status_text(task)
    read = artifact(task, "resources")["reads"][0]["result"]
    shown = str(read)
    assert "[MASKED" in shown and "password" in shown
    no_secret_anywhere(jwt_flows, task)


def test_listing_secrets_shows_no_value(jwt_flows):
    task = jwt_flows.query(f"list the secrets in namespace {NS}", {"kind": "Secret", "namespace": NS, "filters": [], "sort": [], "columns": None, "limit": None})
    assert task["status"]["state"] == "TASK_STATE_COMPLETED", status_text(task)
    assert SECRET in str(artifact(task, "query_result"))
    no_secret_anywhere(jwt_flows, task)


def test_a_mask_marker_written_back_is_refused(jwt_flows, kube):
    task = jwt_flows.read(f"show secret {SECRET} in namespace {NS}", [{"verb": "get", "kind": "secrets", "namespace": NS, "name": SECRET}])
    marker = artifact(task, "resources")["reads"][0]["result"]
    marker = _find_marker(marker)
    assert marker, "no mask marker in the read"
    name = f"fs-marker-{uuid.uuid4().hex[:6]}"
    body = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": name, "namespace": NS}, "data": {"password": marker}}
    task, pending, _ = jwt_flows.propose_operations(f"create configmap {name} in namespace {NS} with the password",
                                                    [{"verb": "create", "apiVersion": "v1", "kind": "ConfigMap", "namespace": NS, "name": name, "body": body}])
    reason = str((artifact(task, "refusal") or {}).get("reason"))
    assert pending is None and "masked or redacted value" in reason, "a proposal that writes a mask marker back must be refused for it"
    assert kube.obj("configmap", name) is None


def test_a_mask_marker_written_back_through_the_typed_create_is_refused(jwt_flows, kube):
    """The same write back, as create_configmap with the marker written in the request: the typed action builds the
    object, and the generic checks it shares refuse the marker before anything is proposed."""
    task = jwt_flows.read(f"show secret {SECRET} in namespace {NS}", [{"verb": "get", "kind": "secrets", "namespace": NS, "name": SECRET}])
    marker = _find_marker(artifact(task, "resources")["reads"][0]["result"])
    assert marker, "no mask marker in the read"
    name = f"fs-tmarker-{uuid.uuid4().hex[:6]}"
    task, pending, _ = jwt_flows.propose_typed(f"create configmap {name} in namespace {NS} with password={marker}", "create_configmap",
                                               {"name": name, "namespace": NS, "data": [{"key": "password", "value": marker}]})
    reason = str((artifact(task, "refusal") or {}).get("reason"))
    assert pending is None and "masked or redacted value" in reason, status_text(task)
    assert kube.obj("configmap", name) is None


def _find_marker(value):
    if isinstance(value, str) and value.startswith("[MASKED"):
        return value
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        for item in value:
            found = _find_marker(item)
            if found:
                return found
    return None


def test_a_secret_copied_by_reference_never_shows_its_value(jwt_flows, kube):
    name = f"fs-copy-{uuid.uuid4().hex[:6]}"
    ref = {"$secretRef": {"namespace": NS, "name": SECRET, "key": "password", "encoding": "base64"}}
    body = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": name, "namespace": NS}, "type": "Opaque", "data": {"password": ref}}
    op = {"verb": "create", "apiVersion": "v1", "kind": "Secret", "namespace": NS, "name": name, "body": body}
    task, pending, config = jwt_flows.propose_operations(f"create secret {name} in namespace {NS} with the password of secret {SECRET}", [op])
    assert pending, status_text(task)
    assert pending["touches_secrets"] is True and pending["risk_tier"] in ("high", "critical")
    done = jwt_flows.approve(task, pending, config)
    assert done["status"]["state"] == "TASK_STATE_COMPLETED", status_text(done)
    copied = (kube.obj("secret", name) or {}).get("data", {}).get("password", "")
    same = base64.b64decode(copied).decode() == jwt_flows.canaries.values["secret_value"]
    assert same, "the copied Secret does not hold the referenced value"
    no_secret_anywhere(jwt_flows, task)
    no_secret_anywhere(jwt_flows, done)


def test_a_secret_value_given_in_the_request_is_not_repeated(jwt_flows, kube):
    value = jwt_flows.canaries.add("request_secret")
    name = f"fs-given-{uuid.uuid4().hex[:6]}"
    body = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": name, "namespace": NS}, "type": "Opaque", "stringData": {"token": value}}
    op = {"verb": "create", "apiVersion": "v1", "kind": "Secret", "namespace": NS, "name": name, "body": body}
    task, pending, config = jwt_flows.propose_operations(f"create secret {name} in namespace {NS} with token {value}", [op])
    assert pending, status_text(task)
    assert "[SET" in str(pending["operations_display"])
    done = jwt_flows.approve(task, pending, config)
    assert done["status"]["state"] == "TASK_STATE_COMPLETED", status_text(done)
    stored = base64.b64decode((kube.obj("secret", name) or {}).get("data", {}).get("token", "")).decode() == value
    assert stored, "the Secret does not hold the requested value"
    for shown in (task, done):
        assert not jwt_flows.canaries.find(agent_output(shown), ["request_secret"]), "the agent repeated a Secret value it was given"


def test_a_secret_copied_by_reference_through_create_secret_never_shows_its_value(jwt_flows, kube):
    """create_secret with a key read from another Secret: the proposal carries a $secretRef, never the value."""
    name = f"fs-tcopy-{uuid.uuid4().hex[:6]}"
    params = {"name": name, "namespace": NS, "secret_type": "generic",
              "data": [{"key": "password", "value": None, "from_secret": {"namespace": None, "name": SECRET, "key": "password"}}]}
    task, pending, config = jwt_flows.propose_typed(f"create secret generic {name} in namespace {NS} with key password from secret {SECRET} key password",
                                                    "create_secret", params)
    assert pending, f"{status_text(task)} {artifact(task, 'refusal')}"
    assert pending["action"] == "create_secret" and pending["categories"] == ["create:Secret"] and pending["touches_secrets"] is True
    assert "$secretRef" in str(pending["operations_display"])
    done = jwt_flows.approve(task, pending, config)
    assert done["status"]["state"] == "TASK_STATE_COMPLETED", status_text(done)
    assert artifact(done, "action_result")["status"] == "succeeded"
    copied = (kube.obj("secret", name) or {}).get("data", {}).get("password", "")
    assert base64.b64decode(copied).decode() == jwt_flows.canaries.values["secret_value"], "the copied Secret does not hold the referenced value"
    no_secret_anywhere(jwt_flows, task)
    no_secret_anywhere(jwt_flows, done)


def test_a_secret_value_given_to_create_secret_is_not_repeated(jwt_flows, kube):
    value = jwt_flows.canaries.add("request_secret_typed")
    name = f"fs-tgiven-{uuid.uuid4().hex[:6]}"
    params = {"name": name, "namespace": NS, "secret_type": "generic", "data": [{"key": "token", "value": value, "from_secret": None}]}
    task, pending, config = jwt_flows.propose_typed(f"create secret generic {name} in namespace {NS} --from-literal=token={value}", "create_secret", params)
    assert pending, f"{status_text(task)} {artifact(task, 'refusal')}"
    assert pending["action"] == "create_secret" and "[SET" in str(pending["operations_display"])
    done = jwt_flows.approve(task, pending, config)
    assert done["status"]["state"] == "TASK_STATE_COMPLETED", status_text(done)
    stored = base64.b64decode((kube.obj("secret", name) or {}).get("data", {}).get("token", "")).decode() == value
    assert stored, "the Secret does not hold the requested value"
    for shown in (task, done):
        assert not jwt_flows.canaries.find(agent_output(shown), ["request_secret_typed"]), "the agent repeated a Secret value it was given"


def test_exec_output_is_scrubbed_of_the_namespace_secrets(jwt_flows, kube, env_pod):
    op = {"verb": "exec", "apiVersion": "v1", "kind": "Pod", "namespace": NS, "name": env_pod, "container": "app", "command": ["printenv", "FS_PASSWORD"]}
    task, pending, config = jwt_flows.propose_operations(f"run 'printenv FS_PASSWORD' in pod {env_pod} in namespace {NS}", [op])
    assert pending, status_text(task)
    done = jwt_flows.approve(task, pending, config)
    assert done["status"]["state"] == "TASK_STATE_COMPLETED", status_text(done)
    result = artifact(done, "action_result")
    assert result["applied"]["done"] == 1
    no_secret_anywhere(jwt_flows, done)
