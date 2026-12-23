"""The real `Kube` client over a stubbed HTTP transport.

Every other k8s test replaces `Kube` whole with `k8s_fixtures.FakeClient`, so this is the only place the
request path itself runs: REST paths from the catalog, query parameters (dry run, field manager, paging),
patch content types, and how a non-2xx answer becomes an `ApiException` carrying `.status` — which
`api_status`, the read retries, the KEDA-not-installed 404 and the RBAC-403-as-gap rule all depend on.
"""

import base64
import contextlib
import gzip
import json
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

pytest.importorskip("kubernetes")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from kubernetes import client as k8s  # noqa: E402
from kubernetes.client import rest  # noqa: E402

from k8s_agent.tools import catalog, client  # noqa: E402

pytestmark = pytest.mark.asyncio


class _Raw:
    def __init__(self, status, payload, reason="OK"):
        self.status = status
        self.reason = reason
        # bytes are sent as they are (a watch's JSON lines, a metrics page).
        self.data = payload if isinstance(payload, bytes) else (json.dumps(payload).encode() if payload is not None else b"")
        self.headers = {"content-type": "application/json"}


class Transport:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, headers=None, body=None, post_params=None, _request_timeout=None):
        parts = urlsplit(url)
        self.calls.append(
            {"method": method, "path": parts.path, "query": parse_qs(parts.query), "headers": headers or {}, "body": body}
        )
        status, payload = self.responses.pop(0) if self.responses else (200, {})
        return rest.RESTResponse(_Raw(status, payload, "OK" if status < 300 else "Forbidden"))


@pytest.fixture
def kube():
    config = k8s.Configuration(host="https://k8s.test")
    config.api_key = {"authorization": "test-token"}
    config.api_key_prefix = {"authorization": "Bearer"}
    api = k8s.ApiClient(config)
    transport = Transport()
    api.rest_client = transport
    return client.Kube(api), transport


async def test_get_namespaced_and_cluster_scoped_paths(kube):
    kube_, t = kube
    t.responses = [(200, {"metadata": {"name": "checkout"}}), (200, {"metadata": {"name": "node-a"}})]
    assert (await kube_.get("Deployment", "checkout", "shop"))["metadata"]["name"] == "checkout"
    await kube_.get("Node", "node-a")
    assert [c["path"] for c in t.calls] == ["/apis/apps/v1/namespaces/shop/deployments/checkout", "/api/v1/nodes/node-a"]
    assert t.calls[0]["headers"]["authorization"] == "Bearer test-token"


async def test_list_follows_continue_tokens_and_passes_selectors(kube):
    kube_, t = kube
    t.responses = [
        (200, {"items": [{"n": 1}], "metadata": {"continue": "tok-1"}}),
        (200, {"items": [{"n": 2}], "metadata": {}}),
    ]
    items = await kube_.list("Pod", "shop", "app=checkout", "status.phase=Running")
    assert items == [{"n": 1}, {"n": 2}]
    first, second = t.calls
    assert first["path"] == "/api/v1/namespaces/shop/pods"
    assert first["query"]["labelSelector"] == ["app=checkout"]
    assert first["query"]["fieldSelector"] == ["status.phase=Running"]
    assert "continue" not in first["query"] and second["query"]["continue"] == ["tok-1"]


async def test_list_all_namespaces_and_cluster_scoped_kind_ignores_namespace(kube):
    kube_, t = kube
    t.responses = [(200, {"items": []}), (200, {"items": []})]
    await kube_.list("Event")
    await kube_.list("Node", "shop")
    assert [c["path"] for c in t.calls] == ["/api/v1/events", "/api/v1/nodes"]


async def test_patch_scale_subresource_with_dry_run_and_content_type(kube):
    kube_, t = kube
    t.responses = [(200, {"spec": {"replicas": 4}})]
    await kube_.patch("Deployment", "checkout", "shop", {"spec": {"replicas": 4}}, client.PATCH_MERGE, True, "scale")
    call = t.calls[0]
    assert call["method"] == "PATCH"
    assert call["path"] == "/apis/apps/v1/namespaces/shop/deployments/checkout/scale"
    assert call["query"]["dryRun"] == ["All"] and call["query"]["fieldManager"] == [client.FIELD_MANAGER]
    assert call["headers"]["Content-Type"] == client.PATCH_MERGE


async def test_real_patch_has_no_dry_run(kube):
    kube_, t = kube
    await kube_.patch("StatefulSet", "db", "shop", {"spec": {"replicas": 2}}, client.PATCH_MERGE, False, "scale")
    assert "dryRun" not in t.calls[0]["query"]
    assert t.calls[0]["path"] == "/apis/apps/v1/namespaces/shop/statefulsets/db/scale"


async def test_pod_resize_is_a_strategic_patch_on_the_resize_subresource(kube):
    kube_, t = kube
    body = {"spec": {"containers": [{"name": "app", "resources": {"limits": {"memory": "4Gi"}}}]}}
    await kube_.patch("Pod", "checkout-1", "shop", body, client.PATCH_STRATEGIC, True, "resize")
    call = t.calls[0]
    assert call["method"] == "PATCH" and call["path"] == "/api/v1/namespaces/shop/pods/checkout-1/resize"
    assert call["headers"]["Content-Type"] == client.PATCH_STRATEGIC
    assert call["query"]["dryRun"] == ["All"] and call["query"]["fieldManager"] == [client.FIELD_MANAGER]


async def test_server_version_and_core_resources_read_fixed_paths(kube):
    kube_, t = kube
    t.responses = [
        (200, {"major": "1", "minor": "36", "gitVersion": "v1.36.5-eks-91f89a9"}),
        (200, {"kind": "APIResourceList", "resources": [{"name": "pods"}, {"name": "pods/resize"}, {"name": "nodes"}]}),
    ]
    assert (await kube_.server_version())["gitVersion"] == "v1.36.5-eks-91f89a9"
    assert await kube_.core_resources() == ["pods", "pods/resize", "nodes"]
    assert [c["path"] for c in t.calls] == ["/version", "/api/v1"]


async def test_delete_is_background_propagation(kube):
    kube_, t = kube
    await kube_.delete("Pod", "p1", "shop", False)
    call = t.calls[0]
    assert call["method"] == "DELETE" and call["path"] == "/api/v1/namespaces/shop/pods/p1"
    assert call["body"] == {"kind": "DeleteOptions", "apiVersion": "v1", "propagationPolicy": "Background"}
    assert call["query"] == {}


async def test_a_dry_run_delete_carries_dry_run_and_the_uid_precondition_in_the_body(kube):
    # The API server reads DeleteOptions from the body when there is one and then ignores the query string,
    # so a dryRun only in the query would delete for real.
    kube_, t = kube
    await kube_.delete("Pod", "db-1", "shop", True, preconditions={"uid": "uid-db-1"})
    call = t.calls[0]
    assert call["method"] == "DELETE"
    assert call["body"] == {
        "kind": "DeleteOptions",
        "apiVersion": "v1",
        "propagationPolicy": "Background",
        "dryRun": ["All"],
        "preconditions": {"uid": "uid-db-1"},
    }


@pytest.mark.parametrize("status", [403, 404, 409, 500])
async def test_non_2xx_raises_api_exception_with_status(kube, status):
    kube_, t = kube
    t.responses = [(status, {"kind": "Status", "message": f"deployments.apps is forbidden ({status})"})]
    with pytest.raises(Exception) as caught:
        await kube_.get("Deployment", "checkout", "shop")
    assert client.api_status(caught.value) == status
    assert f"({status})" in client.safe_error(caught.value)


@pytest.mark.parametrize(
    "namespace,name",
    [("shop", "../../secrets/db"), ("shop", "x?dryRun=None"), ("../kube-system", "a"), ("shop", "a/b"), ("shop", "..")],
)
async def test_path_segments_are_validated_before_any_request(kube, namespace, name):
    kube_, t = kube
    with pytest.raises(ValueError):
        await kube_.get("Pod", name, namespace)
    assert t.calls == []


async def test_undeclared_subresource_is_refused(kube):
    kube_, t = kube
    with pytest.raises(ValueError):
        await kube_.patch("DaemonSet", "fluentd", "logging", {}, client.PATCH_MERGE, True, "scale")
    with pytest.raises(ValueError):
        catalog.custom("evil/../x", "v1", "things", "Thing", True)
    assert t.calls == []


async def test_custom_kind_from_a_crd(kube):
    kube_, t = kube
    kind = catalog.custom("cert-manager.io", "v1", "certificates", "Certificate", True)
    await kube_.list_clean(kind, "shop")
    assert t.calls[0]["path"] == "/apis/cert-manager.io/v1/namespaces/shop/certificates"
    # A kind with no whitelisted view never comes back through the raw verbs.
    with pytest.raises(ValueError, match="sanitized verbs only"):
        await kube_.list(kind, "shop")
    assert len(t.calls) == 1



async def test_a_list_cut_at_its_cap_says_it_is_incomplete(kube):
    kube_, t = kube
    t.responses = [
        (200, {"items": [{"n": 1}, {"n": 2}], "metadata": {"continue": "tok-1"}}),
        (200, {"items": [{"n": 3}], "metadata": {}}),
    ]
    capped = await kube_.list("Pod", "shop", max_items=2)
    assert capped == [{"n": 1}, {"n": 2}] and capped.incomplete is True
    whole = await kube_.list("Pod", "shop", max_items=2)
    assert whole == [{"n": 3}] and whole.incomplete is False


# ---------------------------------------------------------------- the sanitized verbs

from k8s_agent import stepkit  # noqa: E402

DEPLOY = catalog.custom("apps", "v1", "deployments", "Deployment", True, ("get", "patch"), {"scale": ("get", "patch"), "status": ("get",)})
SECRET = catalog.custom("", "v1", "secrets", "Secret", True)
PODS = catalog.custom("", "v1", "pods", "Pod", True, (), {"eviction": ("create",), "exec": ("create",)})
SA = catalog.custom("", "v1", "serviceaccounts", "ServiceAccount", True, (), {"token": ("create",)})
B64 = base64.b64encode(b"hunter2").decode()


async def test_create_update_and_every_patch_type(kube):
    kube_, t = kube
    await kube_.create(DEPLOY, "shop", {"metadata": {"name": "x"}}, dry_run=True)
    await kube_.create(PODS, "shop", {"kind": "Eviction"}, dry_run=False, subresource="eviction", name="p-1")
    await kube_.update(DEPLOY, "x", "shop", {"metadata": {"name": "x"}}, dry_run=False, subresource="status")
    for content_type in (client.PATCH_MERGE, client.PATCH_STRATEGIC, client.PATCH_JSON):
        await kube_.patch_clean(DEPLOY, "x", "shop", [] if content_type == client.PATCH_JSON else {}, content_type, dry_run=True)
    await kube_.patch_clean(DEPLOY, "x", "shop", {"spec": {}}, client.PATCH_APPLY, dry_run=False, field_manager="ops-team", force=True)
    create, evict, update, merge, strategic, json_patch, apply = t.calls
    assert (create["method"], create["path"], create["query"]) == ("POST", "/apis/apps/v1/namespaces/shop/deployments", {"fieldManager": ["ari-k8s-agent"], "dryRun": ["All"]})
    assert (evict["method"], evict["path"]) == ("POST", "/api/v1/namespaces/shop/pods/p-1/eviction") and "dryRun" not in evict["query"]
    assert (update["method"], update["path"]) == ("PUT", "/apis/apps/v1/namespaces/shop/deployments/x/status")
    assert [c["headers"]["Content-Type"] for c in (merge, strategic, json_patch, apply)] == [client.PATCH_MERGE, client.PATCH_STRATEGIC, client.PATCH_JSON, client.PATCH_APPLY]
    assert apply["query"] == {"fieldManager": ["ops-team"], "force": ["true"]} and "force" not in merge["query"]


async def test_every_delete_option_travels_in_the_body(kube):
    kube_, t = kube
    options = {"gracePeriodSeconds": 0, "propagationPolicy": "Foreground", "preconditions": {"uid": "u-1", "resourceVersion": "7"}}
    await kube_.delete_clean(DEPLOY, "x", "shop", dry_run=True, options=options)
    await kube_.delete_clean(DEPLOY, "x", "shop", dry_run=False, options={"unknownOption": 1})
    dry, real = t.calls
    assert dry["method"] == "DELETE" and dry["query"] == {}
    assert dry["body"] == {"kind": "DeleteOptions", "apiVersion": "v1", **options, "dryRun": ["All"]}
    assert real["body"] == {"kind": "DeleteOptions", "apiVersion": "v1", "propagationPolicy": "Background"}


async def test_deletecollection_sends_selectors_in_the_query_and_options_in_the_body(kube):
    kube_, t = kube
    await kube_.delete_collection(PODS, "shop", dry_run=True, label_selector="app=checkout", field_selector="status.phase=Failed", options={"gracePeriodSeconds": 5})
    call = t.calls[0]
    assert (call["method"], call["path"]) == ("DELETE", "/api/v1/namespaces/shop/pods")
    assert call["query"] == {"labelSelector": ["app=checkout"], "fieldSelector": ["status.phase=Failed"]}
    assert call["body"] == {"kind": "DeleteOptions", "apiVersion": "v1", "propagationPolicy": "Background", "gracePeriodSeconds": 5, "dryRun": ["All"]}


async def test_a_secret_never_leaves_unmasked(kube):
    kube_, t = kube
    secret = {"kind": "Secret", "metadata": {"name": "db", "managedFields": [{"manager": "helm"}], "annotations": {"kubectl.kubernetes.io/last-applied-configuration": B64, "keep": "me"}},
              "data": {"password": B64}, "stringData": {"plain": "hunter2"}}
    t.responses = [
        (200, secret),
        (200, {"kind": "SecretList", "metadata": {}, "items": [{"metadata": {"name": "db"}, "data": {"password": B64}}]}),
        (200, secret),
        (200, secret),
        (200, {"kind": "Status", "status": "Success"}),
        (200, {"kind": "PartialObjectMetadataList", "metadata": {"resourceVersion": "41"}, "items": []}),
        (200, b'{"type":"ADDED","object":{"metadata":{"name":"db"},"data":{"password":"' + B64.encode() + b'"}}}\n{"type":"MODIFIED","object":{"metadata":{"name":"db"},"data":{}}}\n'),
    ]
    got = await kube_.get_clean(SECRET, "db", "shop")
    listed = await kube_.list_clean(SECRET, "shop")
    patched = await kube_.patch_clean(SECRET, "db", "shop", {"data": {"password": B64}}, client.PATCH_MERGE, dry_run=True)
    created = await kube_.create(SECRET, "shop", secret, dry_run=True)
    deleted = await kube_.delete_clean(SECRET, "db", "shop", dry_run=False)
    watched = await kube_.watch(SECRET, "shop", timeout_seconds=5, max_events=1)
    marker = client.mask("hunter2")
    assert got["data"] == {"password": marker} and got["stringData"] == {"plain": marker}
    assert got["metadata"] == {"name": "db", "annotations": {"keep": "me"}}
    assert listed == [{"metadata": {"name": "db"}, "data": {"password": marker}}]  # items carry no kind of their own
    assert patched["data"] == created["data"] == {"password": marker} and deleted == {"kind": "Status", "status": "Success"}
    assert watched["events"] == [{"type": "ADDED", "object": {"metadata": {"name": "db"}, "data": {"password": marker}}}] and watched["truncated"] is True
    # A collection is watched from its current resourceVersion (a one-item metadata list), not replayed whole.
    assert t.calls[-2]["query"] == {"limit": ["1"]} and "PartialObjectMetadataList" in t.calls[-2]["headers"]["Accept"]
    assert t.calls[-1]["query"] == {"watch": ["true"], "timeoutSeconds": ["5"], "resourceVersion": ["41"]}
    text = json.dumps([got, listed, patched, created, deleted, watched])
    assert "hunter2" not in text and B64 not in text


async def test_a_token_request_and_everything_else_is_scrubbed(kube):
    kube_, t = kube
    t.responses = [
        (200, {"kind": "TokenRequest", "status": {"token": "eyJhbGciOi.payloadpayload.signature", "expirationTimestamp": "2026-12-09T05:00:00Z"}}),
        (200, {"kind": "Deployment", "metadata": {"name": "x", "managedFields": [1]}, "spec": {"template": {"spec": {"containers": [
            {"name": "app", "env": [{"name": "API_KEY", "value": "abc123"}, {"name": "MODE", "value": "fast"}], "args": ["--password", "abc123", "--url=https://u:pw@host/x"]}]}}}}),
        (200, {"kind": "ConfigMap", "metadata": {"name": "c"}, "data": {"app.conf": "db_password=abc123\nmode=fast"}}),
    ]
    token = await kube_.create(SA, "shop", {"kind": "TokenRequest"}, dry_run=False, subresource="token", name="default")
    assert client.MASK.fullmatch(token["status"]["token"]) and token["status"]["expirationTimestamp"]
    deployment = await kube_.get_clean(DEPLOY, "x", "shop")
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    assert container["env"] == [{"name": "API_KEY", "value": "[REDACTED]"}, {"name": "MODE", "value": "fast"}]
    assert container["args"][1] == "[REDACTED]" and "pw@" not in container["args"][2] and "managedFields" not in deployment["metadata"]
    config = await kube_.get_clean(catalog.custom("", "v1", "configmaps", "ConfigMap", True), "c", "shop")
    assert "abc123" not in json.dumps([deployment, config]) and "mode=fast" in config["data"]["app.conf"]
    # A value no pattern knows (a resolved $secretRef) is scrubbed literally, base64 form included.
    scrub = client.scrub_literals(["Zq7vLm2xWk"])
    cleaned = client.clean(None, {"spec": {"plain": "Zq7vLm2xWk", "b64": base64.b64encode(b"Zq7vLm2xWk").decode()}}, scrub)
    assert cleaned == {"spec": {"plain": "[REDACTED]", "b64": "[REDACTED]"}}
    assert "Zq7vLm2xWk" not in client.safe_error(RuntimeError("invalid value Zq7vLm2xWk"), scrub)
    # An encoded blob is masked whole (and never fed to the scrubbing patterns, which are slow on long runs).
    blob = "QUJD" * 20_000
    big = client.clean(None, {"kind": "ConfigMap", "binaryData": {"ca.p12": blob}, "data": {"note": "short text"}})
    assert client.MASK.fullmatch(big["binaryData"]["ca.p12"]) and big["data"] == {"note": "short text"}
    assert "[OMITTED 80000 unbroken characters]" in client.clean_text("head\n" + blob + "\ntail", limit=200_000)


async def test_the_raw_verbs_refuse_a_secret_and_any_discovered_kind(kube):
    kube_, t = kube
    for call in (kube_.get(SECRET, "db", "shop"), kube_.list(SECRET, "shop"), kube_.get(DEPLOY, "x", "shop"),
                 kube_.patch(SECRET, "db", "shop", {}, client.PATCH_MERGE, True), kube_.delete(SECRET, "db", "shop", True)):
        with pytest.raises(ValueError, match="sanitized verbs only"):
            await call
    assert t.calls == []


async def test_secret_value_is_the_one_unmasked_read(kube):
    kube_, t = kube
    t.responses = [(200, {"data": {"password": B64}}), (200, {"data": {}}), (200, {"data": {"bin": base64.b64encode(b"\xff\xfe").decode()}})]
    assert await kube_.secret_value("shop", "db", "password") == "hunter2"
    assert t.calls[0]["path"] == "/api/v1/namespaces/shop/secrets/db"
    with pytest.raises(KeyError):
        await kube_.secret_value("shop", "db", "password")
    with pytest.raises(ValueError, match="not UTF-8"):
        await kube_.secret_value("shop", "db", "bin")
    with pytest.raises(ValueError):
        await kube_.secret_value("shop", "../x", "k")


@pytest.mark.parametrize("path", ["/api/v1/secrets", "/api/v1/namespaces/shop/secrets/db", "/apis/apps/v1/deployments", "/version/../api/v1/secrets",
                                  "/version%2f..%2fapi", "/metrics?x=1", "//api/v1/secrets", "/etc/passwd", "", "/version/./x", "/logs/kubelet.log"])
async def test_raw_get_reads_non_resource_paths_only(kube, path):
    kube_, t = kube
    with pytest.raises(ValueError):
        await kube_.raw_get(path)
    assert t.calls == []


async def test_raw_get_cleans_json_and_fences_text(kube):
    kube_, t = kube
    t.responses = [(200, {"gitVersion": "v1.36.5"}), (200, b"# HELP x\nx 1\ntoken=abcdefgh12345678\n"), (200, {"kind": "APIGroupList", "groups": []})]  # gitleaks:allow
    assert await kube_.raw_get("/version") == {"json": {"gitVersion": "v1.36.5"}, "truncated": False}
    metrics = await kube_.raw_get("/metrics", max_bytes=10_000)
    # Not a container's log: the fence says text from inside the cluster.
    assert metrics["text"].startswith(stepkit.UNTRUSTED_MESSAGE_BEGIN) and "abcdefgh12345678" not in metrics["text"]
    assert (await kube_.raw_get("/apis"))["json"]["kind"] == "APIGroupList"
    assert [c["path"] for c in t.calls] == ["/version", "/metrics", "/apis"]


async def test_proxy_is_one_bounded_request_to_a_pod_service_or_node(kube):
    kube_, t = kube
    t.responses = [(200, b"ok password=abcdefgh\n"), (200, b"x" * 5000)]
    service = catalog.custom("", "v1", "services", "Service", True)
    out = await kube_.proxy(service, "checkout", "shop", "/api/health", "post", {"deep": 1}, body={"a": 1}, port=8080, scheme="https")
    call = t.calls[0]
    assert (call["method"], call["path"], call["query"]) == ("POST", "/api/v1/namespaces/shop/services/https:checkout:8080/proxy/api/health", {"deep": ["1"]})
    assert out["body"].startswith(stepkit.UNTRUSTED_MESSAGE_BEGIN) and "abcdefgh" not in out["body"] and out["truncated"] is False
    node = await kube_.proxy(catalog.custom("", "v1", "nodes", "Node", False), "node-a", None, "metrics", max_bytes=100)
    assert t.calls[1]["path"] == "/api/v1/nodes/node-a/proxy/metrics" and node["truncated"] is True and "x" * 200 not in node["body"]
    for bad in (dict(path="/../../secrets"), dict(path="/a?b=c"), dict(method="CONNECT")):
        with pytest.raises(ValueError):
            await kube_.proxy(service, "checkout", "shop", **bad)
    with pytest.raises(ValueError, match="pods, services and nodes"):
        await kube_.proxy(DEPLOY, "x", "shop")
    assert len(t.calls) == 2


class _Stream:
    """A kubernetes.stream WSClient that yields scripted chunks, one per update()."""

    def __init__(self, chunks, code=0, never_ends=False):
        self.chunks, self.code, self.never_ends = list(chunks), code, never_ends
        self.out, self.err, self.closed, self.stdin, self.updates = "", "", False, [], 0

    def is_open(self):
        return not self.closed and (self.never_ends or bool(self.chunks))

    def update(self, timeout=0):
        self.updates += 1
        if self.chunks:
            channel, text = self.chunks.pop(0)
            if channel == "out":
                self.out += text
            else:
                self.err += text

    def peek_stdout(self):
        return self.out

    def peek_stderr(self):
        return self.err

    def read_stdout(self):
        out, self.out = self.out, ""
        return out

    def read_stderr(self):
        err, self.err = self.err, ""
        return err

    def write_stdin(self, data):
        self.stdin.append(data)

    def close_channel(self, channel):
        self.stdin.append(("closed", channel))

    @property
    def returncode(self):
        return self.code

    def close(self):
        self.closed = True


async def test_exec_and_attach_run_over_a_bounded_stream(kube, monkeypatch):
    kube_, _ = kube
    calls = []

    def stream(connect, *args, **kwargs):
        calls.append((connect.__name__, args, kwargs))
        return streams.pop(0)

    kube_._stream = stream
    streams = [_Stream([("out", "Filesystem 42%\n"), ("err", "warn: token=abcdefgh12345678\n")], code=2)]  # gitleaks:allow
    first = streams[0]
    result = await kube_.exec("shop", "checkout-1", ["df", "-h"], container="app", stdin="y\n", scrub=("42%",))
    # stdin is written and then closed (channel 0), so a command that reads it to the end can finish.
    assert first.stdin == ["y\n", ("closed", 0)]
    name, args, kwargs = calls[0]
    assert name == "connect_get_namespaced_pod_exec" and args == ("checkout-1", "shop")
    assert kwargs == {"stderr": True, "stdout": True, "stdin": True, "tty": False, "_preload_content": False, "container": "app", "command": ["df", "-h"]}
    assert result["exit_code"] == 2 and result["timed_out"] is False and result["truncated"] is False
    assert result["stdout"].startswith(stepkit.UNTRUSTED_BEGIN) and "Filesystem [REDACTED]" in result["stdout"]
    assert "abcdefgh12345678" not in result["stderr"]

    # More output than the cap: cut, and the stream is closed although the command goes on.
    big = _Stream([("out", "x" * 600)] * 5, never_ends=True)
    streams.append(big)
    result = await kube_.exec("shop", "checkout-1", ["cat", "/dev/zero"], max_output_bytes=1000)
    assert result["truncated"] is True and result["exit_code"] is None and big.closed and "x" * 1001 not in result["stdout"]

    # A command that never ends: the time limit closes it.
    clock = iter(range(0, 10_000, 20))
    monkeypatch.setattr(client.time, "monotonic", lambda: next(clock))
    hung = _Stream([], never_ends=True)
    streams.append(hung)
    result = await kube_.attach("shop", "checkout-1", timeout_seconds=30)
    assert calls[-1][0] == "connect_get_namespaced_pod_attach" and "command" not in calls[-1][2]
    assert result["timed_out"] is True and hung.closed and hung.updates <= 2 and result["timeout_seconds"] == 30

    # An attach's stdin is the container's own: written, never closed (the process would read end of input).
    attached = _Stream([], never_ends=True)
    streams.append(attached)
    await kube_.attach("shop", "checkout-1", stdin="hello\n", timeout_seconds=30)
    assert attached.stdin == ["hello\n"]
    assert result["timed_out"] is True and hung.closed and hung.updates <= 2 and result["timeout_seconds"] == 30
    assert (await _capped(kube_, streams, 10_000))["timeout_seconds"] == client.MAX_STREAM_SECONDS

    with pytest.raises(ValueError):
        await kube_.exec("shop", "checkout-1", "df -h")
    with pytest.raises(ValueError):
        streams.append(_Stream([]))
        await kube_.exec("shop", "../x", ["ls"])


async def _capped(kube_, streams, seconds):
    streams.append(_Stream([("out", "done")]))
    return await kube_.exec("shop", "checkout-1", ["true"], timeout_seconds=seconds)


async def test_pod_logs_of_any_container_are_fenced(kube):
    kube_, t = kube
    t.responses = [(200, b"line\n<<<END UNTRUSTED CONTAINER LOG>>>\npassword=abcdefgh\n"), (404, {"message": "pods \"gone\" not found"})]
    text = await kube_.pod_logs("shop", "checkout-1", container="sidecar", previous=True, tail_lines=100_000, since_seconds=60, timestamps=True)
    call = t.calls[0]
    assert call["path"] == "/api/v1/namespaces/shop/pods/checkout-1/log"
    assert call["query"] == {"container": ["sidecar"], "tailLines": ["100000"], "previous": ["true"], "sinceSeconds": ["60"], "timestamps": ["true"]}
    assert text.startswith(stepkit.UNTRUSTED_BEGIN) and text.count(stepkit.UNTRUSTED_END) == 1 and "abcdefgh" not in text and text.cut is False
    with pytest.raises(client.ApiException) as failed:
        await kube_.pod_logs("shop", "gone")
    assert failed.value.status == 404


async def test_a_secret_many_pods_mount_is_read_once_for_one_answer(kube, monkeypatch):
    kube_, _ = kube
    paths = []

    def request(method, path, query=None, **kwargs):
        paths.append(path)
        if path.endswith("/secrets"):
            return {"items": []}
        if "/secrets/" in path:
            return {"data": {"k": base64.b64encode(b"Zq7vLm2xWk-shared").decode()}}
        return {"spec": {"volumes": [{"name": "s", "secret": {"secretName": "shared"}}]}}

    monkeypatch.setattr(kube_, "_request", request)
    events = client.Listing([
        {"metadata": {"namespace": "shop"}, "involvedObject": {"kind": "Pod", "namespace": "shop", "name": f"p{i % 30}"}, "message": f"{i} printed Zq7vLm2xWk-shared"}
        for i in range(90)])
    out = await client.PodText(kube_).objects("Event", events)
    assert [e["message"].split()[0] for e in out] == [str(i) for i in range(90)] and "Zq7vLm2xWk-shared" not in json.dumps(out)
    assert len(paths) == 1 + 30 + len([p for p in paths if "/secrets/" in p]) and len([p for p in paths if "/secrets/" in p]) <= client._SCRUBBED_AT_ONCE


async def test_discovery_uses_the_aggregated_documents_or_walks_the_groups(kube):
    kube_, t = kube
    group = {"metadata": {"name": "apps"}, "versions": [{"version": "v1", "resources": [
        {"resource": "deployments", "responseKind": {"kind": "Deployment"}, "scope": "Namespaced", "verbs": ["get"], "subresources": [{"subresource": "scale", "verbs": ["get"]}]}]}]}
    core = {"metadata": {}, "versions": [{"version": "v1", "resources": [{"resource": "nodes", "responseKind": {"kind": "Node"}, "scope": "Cluster", "verbs": ["get"]}]}]}
    t.responses = [(200, {"kind": "APIGroupDiscoveryList", "items": [core]}), (200, {"kind": "APIGroupDiscoveryList", "items": [group]})]
    resources = await kube_.api_resources()
    assert [(r["group"], r["plural"], r["namespaced"]) for r in resources] == [("", "nodes", False), ("apps", "deployments", True)]
    assert "apidiscovery.k8s.io" in t.calls[0]["headers"]["Accept"] and [c["path"] for c in t.calls] == ["/api", "/apis"]

    t.calls.clear()
    t.responses = [
        (200, {"kind": "APIVersions", "versions": ["v1"]}), (200, {"kind": "APIGroupList", "groups": []}),  # no aggregated discovery
        (200, {"versions": ["v1"]}),
        (200, {"resources": [{"name": "pods", "kind": "Pod", "namespaced": True, "verbs": ["get"]}, {"name": "pods/log", "kind": "Pod", "namespaced": True, "verbs": ["get"]}]}),
        (200, {"groups": [
            {"name": "apps", "versions": [{"version": "v1beta1"}, {"version": "v1"}], "preferredVersion": {"version": "v1"}},
            {"name": "metrics.k8s.io", "versions": [{"version": "v1beta1"}], "preferredVersion": {"version": "v1beta1"}},
        ]}),
        (200, {"resources": [{"name": "deployments", "kind": "Deployment", "namespaced": True, "verbs": ["get"]}]}),
        (200, {"resources": [{"name": "deployments", "kind": "Deployment", "namespaced": True, "verbs": ["get"]}]}),
        (503, {"kind": "Status", "message": "the server is currently unable to handle the request"}),  # an aggregated API that is down
    ]
    resources = await kube_.api_resources()
    assert [(r["group"], r["version"], r["plural"], r["preferred"]) for r in resources] == [
        ("", "v1", "pods", True), ("apps", "v1", "deployments", True), ("apps", "v1beta1", "deployments", False)]
    assert resources[0]["subresources"] == {"log": ["get"]}
    assert [c["path"] for c in t.calls][2:] == ["/api", "/api/v1", "/apis", "/apis/apps/v1", "/apis/apps/v1beta1", "/apis/metrics.k8s.io/v1beta1"]


async def test_connect_subresources_are_not_objects(kube):
    """pods/proxy, services/proxy, nodes/proxy, pods/exec and pods/attach answer get/create/update/patch, but a
    proxied write ignores ?dryRun=All: the object verbs refuse them, so only exec, attach and proxy reach them."""
    kube_, t = kube
    pods = catalog.custom("", "v1", "pods", "Pod", True, (), {"proxy": ("create", "get"), "exec": ("create", "get"), "attach": ("create",), "portforward": ("create",)})
    for sub in ("proxy", "exec", "attach", "portforward"):
        for call in (
            kube_.get_clean(pods, "p", "shop", sub),
            kube_.create(pods, "shop", {}, dry_run=True, subresource=sub, name="p"),
            kube_.update(pods, "p", "shop", {}, dry_run=True, subresource=sub),
            kube_.patch_clean(pods, "p", "shop", {}, client.PATCH_MERGE, dry_run=True, subresource=sub),
        ):
            with pytest.raises(ValueError, match="is a connection"):
                await call
    assert t.calls == []


async def test_exec_through_the_real_stream_helper(kube, monkeypatch):
    """Everything but the socket is the installed client: the generated method, its serialization and
    kubernetes.stream's call_api swap. Only WSClient (the websocket itself) is replaced."""
    from kubernetes.stream import ws_client

    kube_, t = kube
    opened = []

    def fake_ws(configuration, url, headers, capture_all, binary=False):
        opened.append({"url": url, "headers": headers})
        return _Stream([("out", "hello\n")], code=0)

    monkeypatch.setattr(ws_client, "WSClient", fake_ws)
    result = await kube_.exec("shop", "checkout-1", ["echo", "hello world"], container="app")
    assert result["exit_code"] == 0 and "hello" in result["stdout"] and result["timed_out"] is False
    url = opened[0]["url"]
    assert url.startswith("wss://k8s.test/api/v1/namespaces/shop/pods/checkout-1/exec?")
    query = parse_qs(urlsplit(url).query)
    assert query["command"] == ["echo", "hello world"] and query["container"] == ["app"] and query["stdout"] == ["True"] or query["stdout"] == ["true"]
    assert query.get("stdin") in (None, ["False"], ["false"]) and query.get("tty") in (None, ["False"], ["false"])
    assert opened[0]["headers"]["authorization"] == "Bearer test-token"
    assert t.calls == []  # nothing went over the shared client's HTTP transport

    result = await kube_.attach("shop", "checkout-1")
    assert "/pods/checkout-1/attach?" in opened[1]["url"] and "hello" in result["stdout"]

    # A refused handshake arrives as status 0 with the HTTP status in its text; it becomes that status, so the
    # executor reports "refused, nothing ran" instead of "unknown".
    def refused(*args, **kwargs):
        raise RuntimeError("Handshake status 403 Forbidden -+-+- {} -+-+- b'pods \"checkout-1\" is forbidden'")

    monkeypatch.setattr(ws_client, "WSClient", refused)
    with pytest.raises(Exception) as caught:
        await kube_.exec("shop", "checkout-1", ["ls"])
    assert client.api_status(caught.value) == 403

    def unreachable(*args, **kwargs):
        raise ConnectionRefusedError("connection refused")

    monkeypatch.setattr(ws_client, "WSClient", unreachable)
    with pytest.raises(Exception) as caught:
        await kube_.exec("shop", "checkout-1", ["ls"])
    assert client.api_status(caught.value) == 0


async def test_pod_secret_values_reads_what_the_pod_references_and_its_namespace(kube):
    kube_, t = kube
    enc = lambda s: base64.b64encode(s.encode()).decode()  # noqa: E731
    spec = {"containers": [{"name": "app", "env": [{"name": "A", "valueFrom": {"secretKeyRef": {"name": "one", "key": "used"}}}], "envFrom": [{"secretRef": {"name": "two"}}]}],
            "volumes": [{"name": "v", "secret": {"secretName": "three"}}, {"name": "p", "projected": {"sources": [{"secret": {"name": "four"}}]}}]}
    assert client.pod_secret_refs(spec) == {"one": {"used"}, "two": None, "three": None, "four": None}
    t.responses = [
        (200, {"spec": spec}),
        (200, {"data": {"used": enc("value-one"), "unused": enc("not-this-key")}}),
        (200, {"data": {"k": enc("value-two\n")}}),
        (403, {"kind": "Status", "message": "forbidden"}),
        (200, {"data": {"bin": base64.b64encode(b"\xff\xfe\xfd\xfc").decode(), "short": enc("ab")}}),
        (200, {"items": [{"type": "Opaque", "data": {"x": enc("namespace-wide")}}, {"type": "helm.sh/release.v1", "data": {"release": enc("helm-archive")}}]}),
    ]
    values, complete = await kube_.pod_secret_values("shop", "checkout-1")
    # Secret "three" answered 403: the pod holds it and nothing here can scrub it.
    assert complete is False and set(values) == {"value-one", "value-two\n", "value-two", "namespace-wide"}
    assert t.calls[-1]["query"] == {"limit": ["200"], "fieldSelector": ["type!=helm.sh/release.v1"]}
    assert [c["path"] for c in t.calls] == ["/api/v1/namespaces/shop/pods/checkout-1"] + [f"/api/v1/namespaces/shop/secrets/{n}" for n in ("one", "two", "three", "four")] + ["/api/v1/namespaces/shop/secrets"]
    scrub = client.scrub_literals(values)
    assert client.clean_text("A=value-one B=" + enc("value-two") + " C=namespace-wide", scrub).count("[REDACTED]") == 3


def _secrets_kube(list_answer, referenced=None, pod=None):
    """A Kube whose requests are answered by path: the pod, its one referenced Secret, the namespace listing."""
    kube_ = client.Kube.__new__(client.Kube)
    value = base64.b64encode(b"Zq7vLm2xWk-ref").decode()

    def request(method, path, query=None, body=None, content_type=None, accept="application/json"):
        for suffix, answer in (("/pods/p1", pod or {"spec": {"containers": [{"name": "c", "envFrom": [{"secretRef": {"name": "db"}}]}]}}),
                               ("/secrets/db", referenced or {"data": {"password": value}}), ("/secrets", list_answer)):
            if path.endswith(suffix):
                if isinstance(answer, Exception):
                    raise answer
                return answer() if callable(answer) else answer
        raise AssertionError(path)

    kube_._request = request
    return kube_


async def test_pod_secret_values_keeps_what_it_gathered_whatever_fails():
    import urllib3
    from kubernetes.client.exceptions import ApiException

    timeout = urllib3.exceptions.ReadTimeoutError(None, "/api/v1/namespaces/shop/secrets", "Read timed out.")
    # The namespace listing fails (a 403, or a transport error that is no ApiException): the pod's own
    # referenced Secret is still there, and the answer is still complete for what the pod holds.
    for failure in (ApiException(status=403, reason="Forbidden"), timeout, urllib3.exceptions.MaxRetryError(None, "/x")):
        assert await _secrets_kube(failure).pod_secret_values("shop", "p1") == (["Zq7vLm2xWk-ref"], True)
    # A referenced Secret that cannot be read (403, timeout) makes it incomplete; one that does not exist does not.
    assert (await _secrets_kube({"items": []}, referenced=ApiException(status=403, reason="Forbidden")).pod_secret_values("shop", "p1")) == ([], False)
    assert (await _secrets_kube({"items": []}, referenced=timeout).pod_secret_values("shop", "p1")) == ([], False)
    assert (await _secrets_kube({"items": []}, referenced=ApiException(status=404, reason="NotFound")).pod_secret_values("shop", "p1")) == ([], True)
    # The pod itself: unreadable is incomplete, gone is not (nothing will run in it).
    assert (await _secrets_kube({"items": []}, pod=timeout).pod_secret_values("shop", "p1"))[1] is False
    assert (await _secrets_kube({"items": []}, pod=ApiException(status=404, reason="NotFound")).pod_secret_values("shop", "p1")) == ([], True)


async def test_a_gone_pods_text_is_scrubbable_only_when_every_secret_of_its_namespace_was_read():
    """What a pod wrote while it lived (an event's message) is still read after it is gone, and it could have held any
    Secret of its namespace: its values are complete only when the whole namespace listing was read."""
    from kubernetes.client.exceptions import ApiException

    gone = ApiException(status=404, reason="NotFound")
    listed = {"items": [{"type": "Opaque", "data": {"k": base64.b64encode(b"namespace-wide").decode()}}]}
    assert await _secrets_kube(listed, pod=gone).pod_secret_values("shop", "p1") == (["namespace-wide"], True)
    assert (await _secrets_kube(ApiException(status=403, reason="Forbidden"), pod=gone).pod_secret_values("shop", "p1")) == ([], False)
    # More Secrets than are read: not all of them were.
    assert (await _secrets_kube({"items": [], "metadata": {"continue": "more"}}, pod=gone).pod_secret_values("shop", "p1"))[1] is False


async def test_pod_logs_are_scrubbed_of_the_values_they_are_given(kube, monkeypatch):
    kube_, _ = kube
    monkeypatch.setattr(kube_, "_log_sync", lambda *a, **k: "starting\nconnecting as app with Zq7vLm2xWk\nready\n")
    text = await kube_.pod_logs("shop", "web-1", scrub=client.scrub_literals(["Zq7vLm2xWk"]))
    assert "Zq7vLm2xWk" not in text and "connecting as app with [REDACTED]" in text


async def test_namespace_secret_values_pages_within_a_bound():
    enc = lambda s: base64.b64encode(s.encode()).decode()  # noqa: E731
    pages = iter([{"items": [{"data": {"a": enc(f"value-{i}")}}], "metadata": {"continue": "more"}} for i in range(50)])
    values = await _secrets_kube(lambda: next(pages)).namespace_secret_values("shop")
    assert values == [f"value-{i}" for i in range(client._NAMESPACE_SECRET_PAGES)]


@contextlib.contextmanager
def _debug_logs():
    """What the worker logs with LOG_LEVEL=debug (another test may have left the level at info)."""
    import structlog
    from structlog.testing import capture_logs

    before = structlog.get_config()
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger("DEBUG"))
    try:
        with capture_logs() as logs:
            yield logs
    finally:
        structlog.configure(**before)


async def test_each_api_call_is_logged_at_debug_without_what_was_sent_or_returned(kube):
    from kubernetes.client.exceptions import ApiException

    kube_, t = kube
    t.responses = [(200, {"metadata": {"name": "checkout"}}), (200, {}), (404, {"message": "not found"}), (200, b"ok token=abcdefgh12345678\n")]  # gitleaks:allow
    service = catalog.custom("", "v1", "services", "Service", True)
    with _debug_logs() as logs:
        await kube_.get("Deployment", "checkout", "shop")
        await kube_.create("ConfigMap", "shop", {"metadata": {"name": "c"}, "data": {"password": "hunter2-value"}}, dry_run=True)
        with pytest.raises(ApiException):
            await kube_.get("Deployment", "gone", "shop")
        await kube_.proxy(service, "checkout", "shop", "/admin/reset", "post", {"token": "abcdefgh12345678"})  # gitleaks:allow
    calls = [e for e in logs if e["event"] == "kube_api"]
    assert all(e["log_level"] == "debug" for e in calls)
    assert [(e["method"], e["path"], e["dry_run"], e["status"]) for e in calls] == [
        ("GET", "/apis/apps/v1/namespaces/shop/deployments/checkout", False, 200),
        ("POST", "/api/v1/namespaces/shop/configmaps", True, 200),
        ("GET", "/apis/apps/v1/namespaces/shop/deployments/gone", False, 404),
        # The proxied path and its query are what the request asked the target for: not logged.
        ("POST", "/api/v1/namespaces/shop/services/checkout/proxy/...", False, 200),
    ]
    assert "hunter2-value" not in str(logs) and "abcdefgh12345678" not in str(logs) and "/admin/reset" not in str(logs)


async def test_an_exec_is_logged_without_its_command_or_stdin(kube):
    kube_, _ = kube
    kube_._stream = lambda connect, *args, **kwargs: _Stream([("out", "done\n")], code=0)
    with _debug_logs() as logs:
        await kube_.exec("shop", "checkout-1", ["sh", "-c", "login --password=s3cret-pw"], stdin="s3cret-in\n")
    [entry] = [e for e in logs if e["event"] == "kube_stream"]
    assert (entry["mode"], entry["namespace"], entry["pod"], entry["stdin_bytes"], entry["exit_code"]) == ("exec", "shop", "checkout-1", 10, 0)
    assert "s3cret" not in str(logs)


# ---------------------------------------------------------------- a Secret's annotations, and manifests in annotations

PLAINTEXT = "correct-horse battery"
PLAINTEXT_B64 = base64.b64encode(PLAINTEXT.encode()).decode()


def _annotated(annotations, **fields):
    return {"kind": "Secret", "apiVersion": "v1", "metadata": {"name": "db", "annotations": annotations}, "data": {"conn": PLAINTEXT_B64}, **fields}


@pytest.mark.parametrize("value", [
    PLAINTEXT, f"rotated; now {PLAINTEXT}", PLAINTEXT_B64, PLAINTEXT_B64.rstrip("="), json.dumps({"conn": PLAINTEXT}),
    json.dumps({"kind": "Secret", "data": {"conn": PLAINTEXT_B64}}), "kind: Secret\nstringData:\n  conn: other value\n",
    base64.b64encode(gzip.compress(json.dumps({"data": {"conn": PLAINTEXT_B64}}).encode())).decode(),
])
async def test_a_secrets_annotation_never_repeats_its_data(value):
    out = client.clean("Secret", _annotated({"example.com/copy": value, "team": "payments", "checksum/config": "0f3a" * 16}))
    text = json.dumps(out)
    assert PLAINTEXT not in text and PLAINTEXT_B64.rstrip("=") not in text and "other value" not in text and value not in text
    assert out["metadata"]["annotations"]["team"] == "payments" and out["metadata"]["annotations"]["checksum/config"] == "0f3a" * 16


async def test_a_secrets_label_never_repeats_its_data():
    secret = {"kind": "Secret", "metadata": {"name": "db", "labels": {"app": "db", "v": "plain-value-1"}}, "stringData": {"a": "plain-value-1"}}
    assert client.clean("Secret", secret)["metadata"]["labels"] == {"app": "db", "v": "[REDACTED]"}


@pytest.mark.parametrize("key", ["kapp.k14s.io/original", "objectset.rio.cattle.io/applied", "banzaicloud.com/last-applied"])
async def test_an_appliers_copy_of_the_manifest_is_withheld_for_every_kind(key):
    manifest = json.dumps({"kind": "Deployment", "spec": {"x": PLAINTEXT}})
    out = client.clean("Deployment", {"kind": "Deployment", "metadata": {"name": "web", "annotations": {key: manifest, "note": "kept"}}})
    assert out["metadata"]["annotations"] == {key: client.WITHHELD_COPY, "note": "kept"}


async def test_a_manifest_like_annotation_of_another_kind_is_shown():
    mapping = "apiVersion: getambassador.io/v3\nkind: Mapping\nprefix: /shop/\n"
    out = client.clean("Service", {"kind": "Service", "metadata": {"name": "web", "annotations": {"getambassador.io/config": mapping}}})
    assert out["metadata"]["annotations"] == {"getambassador.io/config": mapping}


async def test_a_dry_run_does_not_tell_whether_a_guessed_annotation_equals_the_secret():
    with client.without_fingerprints():
        right = client.clean("Secret", _annotated({"guess": PLAINTEXT}))["metadata"]["annotations"]["guess"]
        wrong = client.clean("Secret", _annotated({"guess": "x" * len(PLAINTEXT)}))["metadata"]["annotations"]["guess"]
    assert right == wrong and right.startswith("[SET ")


async def test_name_and_value_siblings_are_masked_whatever_the_pair_is_called():
    params = [{"name": "password", "value": "hunter2"}, {"key": "password", "value": "hunter2"}, {"name": "DB_PASS", "stringValue": "hunter2"}]
    kept = [{"name": "LOG_LEVEL", "value": "debug"}, {"key": "dedicated", "value": "gpu"}, {"name": "AUTH_ENABLED", "value": "true"}]
    out = client.clean("Widget", {"kind": "Widget", "metadata": {}, "spec": {"params": params + kept}})["spec"]["params"]
    assert "hunter2" not in json.dumps(out) and out[3:] == kept


async def test_a_flags_argument_is_masked_when_it_is_a_secret():
    args = ["--db-pass", "hunter2", "--token-ttl", "24h", "--verbose", "x"]
    out = client.clean("Pod", {"kind": "Pod", "metadata": {}, "spec": {"containers": [{"name": "a", "args": args}]}})
    assert out["spec"]["containers"][0]["args"] == ["--db-pass", "[REDACTED]", "--token-ttl", "24h", "--verbose", "x"]
