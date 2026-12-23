"""The kubectl coverage additions against a real API server (a local kind cluster; see conftest.py).

What the fakes cannot show: the real server-side dry run of a diff (and that it changes nothing), a TokenReview's and
a SubjectAccessReview's dry run answering for real (why they are never dry-run before approval), a real websocket
port-forward and exec (cp), real OpenAPI v3 documents for explain, real events and owner chains for describe, real
watches for wait, ReplicaSet revisions for rollout history, a cluster without metrics-server for top, and the self
reviews. Proposals go through `propose_change` with a scripted model and are applied through `apply_approved_change`,
so the dry run, the execution and the verification are the agent's real code over the real API.

Image: busybox:1.36, which must be on the node or pullable by it (`kind load docker-image busybox:1.36` avoids the pull).
"""

import asyncio
import base64
import json
import time

import pytest
import pytest_asyncio

import k8s_fixtures as fx
from test_k8s_capabilities import ScriptedLLM, _change, _ctx

from common.capabilities_base import StepRefused
from k8s_agent import stepkit
from k8s_agent.actions import request_level
from k8s_agent.capabilities import apply_approved_change, propose_change
from k8s_agent.tools import client, discovery, kube_read, operations, sealing

pytestmark = [pytest.mark.kind, pytest.mark.asyncio]

BUSYBOX = "busybox:1.36"
SECRET_VALUE = "Kd8rQw2zXn"  # shape-neutral: only literal scrubbing keeps it out
NOTHING = {"find_workload": {"resolution": None, "candidates": []}}
SERVER = 'while true; do printf "HTTP/1.0 200 OK\r\n\r\nhello-from-pod pw=%s\n" "$PW" | nc -l -p 8080; done'


@pytest.fixture
def agent(agent_kube, monkeypatch):
    monkeypatch.setenv(sealing.KEY_ENV, "kind-sealing-key-0123456789-abcdefghij")  # gitleaks:allow
    monkeypatch.setenv(operations.SELF_NAMESPACE_ENV, "ari")
    monkeypatch.setenv(operations.SELF_NAMES_ENV, "ari-k8s-agent")
    return agent_kube


def _leaks(*things) -> list:
    text = json.dumps(things, default=str)
    return [c for c in (fx.CANARY, SECRET_VALUE, base64.b64encode(SECRET_VALUE.encode()).decode()) if c in text]


async def _create(kube, kind, namespace, body):
    return await kube.create(await discovery.resolve(kube, kind), namespace, body, False)


async def _get(kube, kind, name, namespace=None):
    return await kube.get_clean(await discovery.resolve(kube, kind), name, namespace)


async def _until(check, timeout=120, every=1.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = await check()
        if found:
            return found
        await asyncio.sleep(every)
    raise AssertionError("condition not reached in time")


async def _pod_ready(kube, namespace, name):
    async def ready():
        pod = await _get(kube, "Pod", name, namespace)
        return pod if any(c.get("type") == "Ready" and c.get("status") == "True" for c in (pod.get("status") or {}).get("conditions") or []) else None

    return await _until(ready)


@pytest_asyncio.fixture
async def server(agent, namespace):
    """A pod answering on 8080 with the value of a Secret it mounts in its env (to see it scrubbed from the answer)."""
    kube = agent
    secret = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "pw", "namespace": namespace}, "stringData": {"pw": SECRET_VALUE}}
    await _create(kube, "Secret", namespace, secret)
    pod = {
        "apiVersion": "v1", "kind": "Pod", "metadata": {"name": "web", "namespace": namespace, "labels": {"app": "web"}},
        "spec": {"terminationGracePeriodSeconds": 1, "containers": [{
            "name": "web", "image": BUSYBOX, "imagePullPolicy": "IfNotPresent", "command": ["sh", "-c", SERVER],
            "env": [{"name": "PW", "valueFrom": {"secretKeyRef": {"name": "pw", "key": "pw"}}}],
        }]},
    }
    await _create(kube, "Pod", namespace, pod)
    await _pod_ready(kube, namespace, "web")
    return namespace


async def _propose(prompt, *ops):
    # A request a request-level typed action's gate passes is offered to those actions first; these tests are about
    # the generic path, so the model declines them.
    first = (_change(action="other"),) if request_level.offered(prompt) else ()
    llm = ScriptedLLM(*first, "OPERATIONS_JSON: " + json.dumps({"operations": list(ops)}))
    result = await propose_change.run(_ctx("propose_change", prompt, results=NOTHING, llm=llm))
    assert "pending_action" in result, result
    assert _leaks(result, llm.prompts) == []
    return fx.a2a_round_trip(result["pending_action"])


async def _apply(pa, attempt=1):
    result = (await apply_approved_change.run(_ctx("apply_approved_change", "ok", params=pa, confirmed=True, attempt=attempt)))["action_result"]
    assert _leaks(result) == []
    return result


async def read_(**request):
    out = await kube_read.kube_read(request)
    assert _leaks(out) == []
    return out


# ---------------------------------------------------------------- reads


async def test_describe_explain_raw_and_self_reviews(agent, server):
    namespace = server
    pod = await read_(verb="describe", kind="pod", namespace=namespace, name="web")
    assert pod["object"]["metadata"]["name"] == "web" and pod["owners"] == []
    assert {"Scheduled", "Started"} <= {e["reason"] for e in pod["events"]}, pod["events"]
    assert pod["containers"][0]["name"] == "web" and "running" in pod["containers"][0]["state"]
    assert pod["object"]["spec"]["containers"][0]["env"][0]["valueFrom"]["secretKeyRef"]["name"] == "pw"

    replicas = await read_(verb="explain", kind="deployments", field="spec.replicas")
    assert replicas["type"] == "integer" and "desired pods" in replicas["description"]
    containers = await read_(verb="explain", kind="Pod", field="spec.containers")
    assert containers["type"] == "[]Object" and {"field": "name", "type": "string", "required": True} in containers["fields"]
    assert "has no field" in (await read_(verb="explain", kind="Pod", field="spec.nothing"))["error"]

    assert (await read_(verb="raw", path="/version"))["json"]["gitVersion"].startswith("v1.")
    assert "ok" in (await read_(verb="raw", path="/livez/ping"))["text"]
    assert "ok" in (await read_(verb="raw", path="/readyz"))["text"]
    assert "keys" in (await read_(verb="raw", path="/openid/v1/jwks"))["json"]
    assert "resource path" in (await read_(verb="raw", path=f"/api/v1/namespaces/{namespace}/secrets"))["error"]

    me = await read_(verb="whoami")
    assert me["userInfo"]["username"] == "kubernetes-admin"
    # The API server adds the credential id to userInfo.extra only from 1.32 on; where present it is masked.
    credential_ids = (me["userInfo"].get("extra") or {}).get("authentication.kubernetes.io/credential-id", [])
    assert all(v.startswith(client.MASK_PREFIX) for v in credential_ids)
    can = await read_(verb="can-i", resourceVerb="delete", kind="pods", namespace=namespace)
    assert can["allowed"] is True and "RBAC" in (can["reason"] or "")
    assert (await read_(verb="can-i", resourceVerb="get", path="/healthz"))["allowed"] is True
    rules = await read_(verb="can-i-list", namespace=namespace)
    assert rules["resourceRules"] and rules["incomplete"] is False
    assert "SubjectAccessReview" in (await read_(verb="can-i", resourceVerb="get", kind="pods", **{"as": "bob"}))["error"]

    top = await read_(verb="top", kind="pods", namespace=namespace)
    assert top["metrics_api"] is False and "metrics-server" in top["error"]


async def test_diff_is_a_real_dry_run_that_changes_nothing(agent, namespace):
    kube = agent
    await _create(kube, "ConfigMap", namespace, {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "cfg", "namespace": namespace}, "data": {"mode": "a"}})
    before = await _get(kube, "ConfigMap", "cfg", namespace)
    out = await read_(verb="diff", operation={"verb": "patch", "kind": "ConfigMap", "namespace": namespace, "name": "cfg", "body": {"data": {"mode": "b"}}})
    assert out["dry_run"] is True and out["diff"]["changes"] == [{"path": "data.mode", "before": "a", "after": "b"}]
    applied = await read_(verb="diff", operation={"verb": "apply", "kind": "ConfigMap", "namespace": namespace, "name": "new", "body": {"data": {"x": "1"}}})
    assert applied["exists"] is False and {"path": "data.x", "after": "1"} in applied["diff"]["changes"]
    after = await _get(kube, "ConfigMap", "cfg", namespace)
    assert after["metadata"]["resourceVersion"] == before["metadata"]["resourceVersion"] and after["data"] == {"mode": "a"}
    with pytest.raises(Exception) as missing:
        await _get(kube, "ConfigMap", "new", namespace)
    assert client.api_status(missing.value) == 404

    await _create(kube, "Secret", namespace, {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "s", "namespace": namespace}, "stringData": {"pw": SECRET_VALUE}})
    right = await read_(verb="diff", operation={"verb": "patch", "kind": "Secret", "namespace": namespace, "name": "s", "body": {"stringData": {"pw": SECRET_VALUE}}})
    wrong = await read_(verb="diff", operation={"verb": "patch", "kind": "Secret", "namespace": namespace, "name": "s", "body": {"stringData": {"pw": "not-the-value"}}})
    # Right or wrong, the same refusal: a dry run of a Secret's data could answer a guess, so none is sent.
    assert right == wrong and "guess" in right["error"]
    refused = await read_(verb="diff", operation={"verb": "create", "kind": "TokenReview", "body": {"spec": {"token": "x" * 40}}})
    assert "propose it as a change instead" in refused["error"]


async def test_wait_and_rollout_history_follow_the_real_cluster(agent, namespace):
    kube = agent

    async def create_later():
        await asyncio.sleep(2)
        await _create(kube, "ConfigMap", namespace, {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "later", "namespace": namespace}, "data": {"k": "v"}})

    task = asyncio.create_task(create_later())
    created = await read_(verb="wait", kind="ConfigMap", namespace=namespace, name="later", timeoutSeconds=30, **{"for": "create"})
    await task
    assert created["satisfied"] is True and created["waited_seconds"] >= 1
    value = await read_(verb="wait", kind="cm", namespace=namespace, name="later", timeoutSeconds=10, **{"for": "jsonpath={.data.k}=v"})
    assert value["satisfied"] is True

    async def delete_later():
        await asyncio.sleep(2)
        await kube.delete_clean(await discovery.resolve(kube, "ConfigMap"), "later", namespace, False)

    task = asyncio.create_task(delete_later())
    gone = await read_(verb="wait", kind="ConfigMap", namespace=namespace, name="later", timeoutSeconds=30, **{"for": "delete"})
    await task
    assert gone["satisfied"] is True
    short = await read_(verb="wait", kind="ConfigMap", namespace=namespace, name="never", timeoutSeconds=2, **{"for": "create"})
    assert short["satisfied"] is False and short["timed_out"] is True

    deployment = {
        "apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "hist", "namespace": namespace},
        "spec": {"replicas": 1, "selector": {"matchLabels": {"app": "hist"}}, "template": {"metadata": {"labels": {"app": "hist"}}, "spec": {
            "terminationGracePeriodSeconds": 1,
            "containers": [{"name": "c", "image": BUSYBOX, "imagePullPolicy": "IfNotPresent", "command": ["sleep", "3600"], "env": [{"name": "TOKEN", "value": fx.CANARY}]}]}}},
    }
    await _create(kube, "Deployment", namespace, deployment)
    status = await read_(verb="rollout-status", kind="deploy", namespace=namespace, name="hist", timeoutSeconds=120)
    assert status["satisfied"] is True, status
    patch = {"metadata": {"annotations": {"kubernetes.io/change-cause": "set MODE=2"}},
             "spec": {"template": {"metadata": {"annotations": {"kubernetes.io/change-cause": "set MODE=2"}}, "spec": {"containers": [{"name": "c", "env": [{"name": "MODE", "value": "2"}]}]}}}}
    await kube.patch_clean(await discovery.resolve(kube, "Deployment"), "hist", namespace, patch, client.PATCH_STRATEGIC, False)
    assert (await read_(verb="rollout-status", kind="Deployment", namespace=namespace, name="hist", timeoutSeconds=120))["satisfied"] is True
    history = await read_(verb="rollout-history", kind="Deployment", namespace=namespace, name="hist", revision=1)
    assert [r["revision"] for r in history["revisions"]] == [1, 2] and history["current_revision"] == 2
    assert history["revisions"][1]["change_cause"] == "set MODE=2" and history["revisions"][1]["current"] is True
    assert history["detail"]["template"]["spec"]["containers"][0]["env"] == [{"name": "TOKEN", "value": "[REDACTED]"}]
    owners = await read_(verb="describe", kind="Pod", namespace=namespace, name=(await kube.list_clean(await discovery.resolve(kube, "Pod"), namespace, "app=hist"))[0]["metadata"]["name"])
    assert [o["kind"] for o in owners["owners"]] == ["ReplicaSet", "Deployment"] and all(o["exists"] for o in owners["owners"])


# ---------------------------------------------------------------- connect verbs and reviews, proposed and applied


async def test_portforward_round_trip_and_a_closed_port(agent, server):
    namespace = server
    op = {"verb": "portforward", "namespace": namespace, "name": "web", "port": 8080, "payload": "GET / HTTP/1.0\r\n\r\n", "options": {"timeoutSeconds": 10}}
    pa = await _propose("send GET / to port 8080 of pod web", op)
    assert pa["dry_run"][0]["status"] == "not_dry_runnable" and pa["risk_tier"] == "high" and pa["operations_display"][0]["payload"] == op["payload"]
    done = await _apply(pa)
    result = done["operations"][0]["result"]
    assert done["status"] == "succeeded", done
    assert "hello-from-pod" in result["output"] and "pw=[REDACTED]" in result["output"] and result["ended"] in ("closed", "idle")

    closed = await _propose("probe port 9", {**op, "port": 9})
    done = await _apply(closed)
    entry = done["operations"][0]
    assert entry["outcome"] == "failed" and "connection refused" in entry["error"], done


async def test_cp_into_and_out_of_a_container(agent, server):
    namespace = server
    content = "beta: on\nmode: 2\n"
    pa = await _propose("write the flags file", {"verb": "cp", "namespace": namespace, "name": "web", "direction": "to", "path": "/tmp/flags.yaml", "content": content})
    assert pa["operations_display"][0]["command"][-1] == content and "stdin" not in pa["operations_display"][0]
    assert (await _apply(pa))["status"] == "succeeded"
    pa = await _propose("read the flags file", {"verb": "cp", "namespace": namespace, "name": "web", "direction": "from", "path": "/tmp/flags.yaml"})
    done = await _apply(pa)
    out = done["operations"][0]["result"]["stdout"]
    assert done["status"] == "succeeded" and "beta: on\nmode: 2" in out
    pa = await _propose("read the binary", {"verb": "cp", "namespace": namespace, "name": "web", "direction": "from", "path": "/bin/busybox", "options": {"maxOutputBytes": 4000}})
    result = (await _apply(pa))["operations"][0]["result"]
    assert result["binary"] is True and result["stdout"] is None
    pa = await _propose("read a missing file", {"verb": "cp", "namespace": namespace, "name": "web", "direction": "from", "path": "/no/such/file"})
    done = await _apply(pa)
    assert done["operations"][0]["outcome"] == "failed" and "exited with code 1" in done["operations"][0]["error"]


async def test_reviews_answer_for_real_in_a_dry_run_so_they_wait_for_approval(agent, namespace):
    kube = agent
    await _create(kube, "ServiceAccount", namespace, {"apiVersion": "v1", "kind": "ServiceAccount", "metadata": {"name": "app", "namespace": namespace}})
    raw = kube._request("POST", f"/api/v1/namespaces/{namespace}/serviceaccounts/app/token", [], {"apiVersion": "authentication.k8s.io/v1", "kind": "TokenRequest", "spec": {"expirationSeconds": 600}})
    token = raw["status"]["token"]
    await _create(kube, "Secret", namespace, {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "app-token", "namespace": namespace}, "stringData": {"token": token}})
    # The behaviour this rests on: a TokenReview sent as a dry run authenticates the token for real.
    answer = kube._request("POST", "/apis/authentication.k8s.io/v1/tokenreviews", [("dryRun", "All")], {"apiVersion": "authentication.k8s.io/v1", "kind": "TokenReview", "spec": {"token": token}})
    assert answer["status"]["authenticated"] is True

    # The base64 form a model may ask for is not what the API server reads: the token is sent as it is either way.
    for encoding in ({"encoding": "base64"}, {}):
        pa = await _propose("does the token in secret app-token work", {"verb": "create", "kind": "TokenReview",
                            "body": {"spec": {"token": {"$secretRef": {"namespace": namespace, "name": "app-token", "key": "token", **encoding}}}}})
        assert pa["dry_run"][0]["status"] == "not_dry_runnable" and token not in json.dumps(pa)
        done = await _apply(pa)
        status = done["operations"][0]["result"]["status"]
        assert done["status"] == "succeeded" and status["authenticated"] is True and status["user"]["username"] == f"system:serviceaccount:{namespace}:app"
    assert token not in json.dumps(done)
    assert all(v.startswith(client.MASK_PREFIX) for v in status["user"]["extra"]["authentication.kubernetes.io/credential-id"])

    pa = await _propose("may app list secrets", {"verb": "create", "kind": "SubjectAccessReview", "body": {"spec": {
        "user": f"system:serviceaccount:{namespace}:app", "resourceAttributes": {"verb": "list", "resource": "secrets", "namespace": namespace}}}})
    assert pa["dry_run"][0]["status"] == "not_dry_runnable"
    done = await _apply(pa)
    assert done["operations"][0]["result"]["status"]["allowed"] is False


async def test_categories_and_controller_owned_targets(agent, namespace):
    kube = agent
    deployment = {
        "apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "owned", "namespace": namespace},
        "spec": {"replicas": 1, "selector": {"matchLabels": {"app": "owned"}}, "template": {"metadata": {"labels": {"app": "owned"}}, "spec": {
            "terminationGracePeriodSeconds": 1, "containers": [{"name": "c", "image": BUSYBOX, "imagePullPolicy": "IfNotPresent", "command": ["sleep", "3600"]}]}}},
    }
    await _create(kube, "Deployment", namespace, deployment)
    replicaset_kind = await discovery.resolve(kube, "ReplicaSet", "apps/v1")
    replicasets = await _until(lambda: kube.list_clean(replicaset_kind, namespace, "app=owned"), timeout=60)
    rs = replicasets[0]["metadata"]["name"]
    pa = await _propose("scale the replicaset and the deployment", {"verb": "patch", "kind": "ReplicaSet", "namespace": namespace, "name": rs,
                        "body": {"spec": {"replicas": 2}}},
                        {"verb": "patch", "kind": "Deployment", "namespace": namespace, "name": "owned", "subresource": "scale", "body": {"spec": {"replicas": 1}}})
    assert pa["categories"] == ["patch:Deployment/scale", "patch:ReplicaSet"] and pa["risk_tier"] == "high"
    assert any("controller Deployment/owned will overwrite this; change Deployment/owned to make it last" in r["message"] for r in pa["risks"])
    # A label is not something the Deployment writes on its ReplicaSet: no controller risk.
    pa = await _propose("label the replicaset", {"verb": "patch", "kind": "ReplicaSet", "namespace": namespace, "name": rs, "body": {"metadata": {"labels": {"debug": "true"}}}})
    assert not any("will overwrite this" in r["message"] for r in pa["risks"]), pa["risks"]
    hpa = {"apiVersion": "autoscaling/v2", "kind": "HorizontalPodAutoscaler", "metadata": {"name": "keda-hpa-owned", "namespace": namespace},
           "spec": {"scaleTargetRef": {"apiVersion": "apps/v1", "kind": "Deployment", "name": "owned"}, "minReplicas": 1, "maxReplicas": 3}}
    await _create(kube, "HorizontalPodAutoscaler", namespace, hpa)
    llm = ScriptedLLM("OPERATIONS_JSON: " + json.dumps({"operations": [{"verb": "patch", "kind": "hpa", "namespace": namespace, "name": "keda-hpa-owned", "body": {"spec": {"maxReplicas": 5}}}]}))
    refused = await propose_change.run(_ctx("propose_change", "raise the hpa max", results=NOTHING, llm=llm))
    assert f"ScaledObject {namespace}/owned" in refused["refusal"]["reason"]
    assert (await _get(kube, "HorizontalPodAutoscaler", "keda-hpa-owned", namespace))["spec"]["maxReplicas"] == 3


async def test_every_create_only_resource_the_server_serves_is_never_dry_run(agent, namespace):
    kube = agent
    discovery.forget(kube)
    index = await discovery.index(kube)
    create_only = sorted((r["group"], r["plural"], r["kind"], r["namespaced"]) for r in index.resources if r["preferred"] and set(r["verbs"]) == {"create"})
    assert {k for _, _, k, _ in create_only} >= {"Binding", "TokenReview", "SubjectAccessReview", "LocalSubjectAccessReview",
                                                 "SelfSubjectAccessReview", "SelfSubjectRulesReview", "SelfSubjectReview"}, create_only
    for group, plural, kind, namespaced in create_only:
        raw = {"verb": "create", "kind": f"{plural}.{group}" if group else plural, "body": {"spec": {}}}
        if namespaced:
            raw.update(namespace=namespace, name="x")
        op = await operations.normalize(kube, raw, 0, [])
        assert operations.not_dry_runnable(op), f"{kind} would be dry-run before approval"


async def _serves_flagz(kube) -> bool:
    try:
        await kube.raw_get_any("/flagz")
    except Exception as exc:  # noqa: BLE001
        if client.api_status(exc) == 404:
            return False
        raise
    return True


async def test_flagz_and_pprof_are_read_only_through_an_approved_get(agent, namespace):
    for path in ("/flagz", "/statusz", "/debug/pprof/heap"):
        assert "Propose it as a change" in (await read_(verb="raw", path=path))["error"]
    pa = await _propose("show the API server's flags", {"verb": "get", "path": "/flagz"})
    assert pa["categories"] == ["get:nonresource/flagz"] and pa["dry_run"][0]["status"] == "not_dry_runnable" and pa["risk_tier"] == "high"
    if await _serves_flagz(agent):
        done = await _apply(pa)
        text = done["operations"][0]["result"]["text"]
        assert done["status"] == "succeeded" and "watch-cache" in text and text.startswith(stepkit.UNTRUSTED_MESSAGE_BEGIN)
    else:
        # The API server serves /flagz only where its ComponentFlagz gate is on: the approved get is refused as it is.
        with pytest.raises(StepRefused, match="404"):
            await _apply(pa)
    pa = await _propose("heap profile", {"verb": "get", "path": "/debug/pprof/heap"})
    result = (await _apply(pa))["operations"][0]["result"]
    assert result["binary"] is True and result["bytes"] > 0 and "text" not in result


async def test_generic_create_patch_delete_dry_run_then_execute_and_verify(agent, namespace):
    kube = agent
    cm = {"verb": "create", "kind": "ConfigMap", "namespace": namespace, "name": "flags", "body": {"data": {"beta": "on"}}}
    label = {"verb": "patch", "kind": "Namespace", "name": namespace, "body": {"metadata": {"labels": {"team": "a"}}}}
    pa = await _propose("create cm flags and label the namespace", cm, label)
    assert [r["status"] for r in pa["dry_run"]] == ["ok", "ok"]
    with pytest.raises(Exception) as missing:
        await _get(kube, "ConfigMap", "flags", namespace)
    assert client.api_status(missing.value) == 404
    assert "team" not in ((await _get(kube, "Namespace", namespace)).get("metadata") or {}).get("labels", {})
    done = await _apply(pa)
    assert done["status"] == "succeeded" and [o["verification"]["state"] for o in done["operations"]] == ["present", "present"], done
    assert (await _get(kube, "ConfigMap", "flags", namespace))["data"] == {"beta": "on"}
    pa = await _propose("delete it", {"verb": "delete", "kind": "ConfigMap", "namespace": namespace, "name": "flags"})
    assert (await _get(kube, "ConfigMap", "flags", namespace))["data"] == {"beta": "on"}
    done = await _apply(pa)
    assert done["status"] == "succeeded" and done["operations"][0]["verification"]["state"] in ("gone", "terminating")


# ---------------------------------------------------------------- redirects, and streams that flood, fail or never start


def _pod(name, namespace, image, command=None):
    container = {"name": "app", "image": image, "imagePullPolicy": "IfNotPresent", **({"command": command} if command else {})}
    return {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "namespace": namespace}, "spec": {"terminationGracePeriodSeconds": 1, "containers": [container]}}


@pytest.mark.parametrize("status, method, location, untouched", [
    ("302 Found", "GET", "../../../secrets", None), ("307 Temporary Redirect", "DELETE", "../../../configmaps/victim", "victim"),
])
async def test_a_pods_redirect_never_leads_the_agent_to_the_api(agent, namespace, status, method, location, untouched):
    kube = agent
    await _create(kube, "ConfigMap", namespace, {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "victim", "namespace": namespace}, "data": {"a": "1"}})
    answer = f"HTTP/1.1 {status}\\r\\nLocation: {location}\\r\\nContent-Length: 0\\r\\nConnection: close\\r\\n\\r\\n"
    await _create(kube, "Pod", namespace, _pod("redirects", namespace, BUSYBOX, ["sh", "-c", f'while true; do printf "{answer}" | nc -l -p 8080; done']))
    await _pod_ready(kube, namespace, "redirects")
    pa = await _propose(f"send a {method} to the pod redirects in {namespace}",
                        {"verb": "proxy", "kind": "Pod", "namespace": namespace, "name": "redirects", "port": 8080, "path": "/x", "method": method})
    done = await _apply(pa)
    [entry] = done["operations"]
    assert entry["outcome"] == "done" and entry["result"]["http_status"] == int(status.split()[0]), entry
    assert "SecretList" not in json.dumps(done) and entry["result"]["location"]
    if untouched:
        assert (await _get(kube, "ConfigMap", untouched, namespace))["data"] == {"a": "1"}


async def test_an_exec_that_prints_without_end_stops_at_its_cap_and_its_deadline(agent, server):
    kube, namespace = agent, server
    started = time.monotonic()
    cut = await kube.exec(namespace, "web", ["yes"], timeout_seconds=30, max_output_bytes=100_000)
    assert cut["truncated"] is True and cut["exit_code"] is None and len(cut["stdout"]) < 101_000 and time.monotonic() - started < 15
    started = time.monotonic()
    late = await kube.exec(namespace, "web", ["yes"], timeout_seconds=1)
    assert (late["timed_out"] or late["truncated"]) and time.monotonic() - started < 25
    quiet = await kube.exec(namespace, "web", ["sleep", "30"], timeout_seconds=2)
    assert quiet["timed_out"] is True and quiet["exit_code"] is None


async def test_an_exec_in_an_image_without_the_command_fails_and_stops_the_list(agent, namespace):
    kube = agent
    await _create(kube, "ConfigMap", namespace, {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "kept", "namespace": namespace}, "data": {"a": "1"}})
    await _create(kube, "Pod", namespace, _pod("bare", namespace, "registry.k8s.io/pause:3.10"))
    await _pod_ready(kube, namespace, "bare")
    pa = await _propose(f"run true in pod bare in {namespace}, then delete the configmap kept",
                        {"verb": "exec", "namespace": namespace, "name": "bare", "command": ["sh", "-c", "true"]},
                        {"verb": "delete", "kind": "ConfigMap", "namespace": namespace, "name": "kept"})
    done = await _apply(pa)
    first, second = done["operations"]
    # A runtime may answer with an exit code (126, 127) or with an error in its place: either way it failed, and says why.
    assert first["outcome"] == "failed" and first["error"] and second["outcome"] == "not_run", done
    assert first["result"]["exit_code"] not in (0,) and (first["result"]["exit_code"] is not None or "sh" in first["error"])
    assert (await _get(kube, "ConfigMap", "kept", namespace))["data"] == {"a": "1"}


async def test_output_with_wide_characters_is_whole_whatever_frames_it_comes_in(agent, server):
    kube, namespace = agent, server
    line = "x naïve café – ü"
    out = await kube.exec(namespace, "web", ["sh", "-c", f"yes '{line}' | head -n 20000"], timeout_seconds=60)
    assert out["exit_code"] == 0 and out["stdout"].count(line) == 20000 and "\N{REPLACEMENT CHARACTER}" not in out["stdout"]
    # The input ends, so a command that reads it to its end finishes.
    echoed = await kube.exec(namespace, "web", ["cat"], stdin=line * 1000, timeout_seconds=30)
    assert echoed["exit_code"] == 0 and echoed["timed_out"] is False and echoed["stdout"].count(line) == 1000


async def test_a_pod_deleted_and_made_again_in_one_proposal(agent, server):
    kube, namespace = agent, server
    old = (await _get(kube, "Pod", "web", namespace))["metadata"]["uid"]
    pa = await _propose(f"recreate the pod web in {namespace}", {"verb": "delete", "kind": "Pod", "namespace": namespace, "name": "web"},
                        {"verb": "create", "kind": "Pod", "namespace": namespace, "name": "web", "body": {"spec": _pod("web", namespace, BUSYBOX, ["sleep", "3600"])["spec"]}})
    done = await _apply(pa)
    assert [o["outcome"] for o in done["operations"]] == ["done", "done"], done
    assert (await _get(kube, "Pod", "web", namespace))["metadata"]["uid"] != old
