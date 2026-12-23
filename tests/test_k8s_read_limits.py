"""Bounds and leak control of the reads: answers read as they arrive and cut at their byte, event and time caps;
collection watches that start from now; values of a pod's Secrets cut by a size limit; pod text in every state a
wait judges; the scrub list's cap; a namespace's Secrets read once per answer; counts without content; the sealed
digest's form; the feature cache's bound.

The streaming tests run the real client against a local HTTP server (127.0.0.1), so the urllib3 response is the real
one; the other tests use the fakes of k8s_fixtures and k8s_coverage_fakes.
"""

import base64
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import k8s_coverage_fakes as cf  # noqa: E402
from kubernetes import client as k8s  # noqa: E402
from kubernetes.client import rest  # noqa: E402
from kubernetes.client.exceptions import ApiException  # noqa: E402
import test_k8s_kubectl_reads as _kubectl_reads  # noqa: E402

from k8s_agent.capabilities import read_resources  # noqa: E402
from k8s_agent.tools import catalog, client, features, kube_read, sealing, typed_objects  # noqa: E402

# The kubectl reads' fixtures: a coverage fake cluster, and a clock only the waits move.
cluster, clock = _kubectl_reads.cluster, _kubectl_reads.clock
CONFIGMAPS = catalog.custom("", "v1", "configmaps", "ConfigMap", True, ("get", "list", "watch"))
PODS = catalog.custom("", "v1", "pods", "Pod", True, ("get", "list", "watch"), {"proxy": ["get"]})
NODES = catalog.custom("", "v1", "nodes", "Node", False, ("get", "list"), {"proxy": ["get"]})


# ---------------------------------------------------------------- a local API server


class _Server:
    """Answers by path: `routes[path](handler, query)` writes the response. Records every request and how many body
    bytes each answer managed to write before the client went away."""

    def __init__(self, routes: dict):
        self.routes, self.requests, self.written = routes, [], []
        self.stop = threading.Event()
        server = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *args):
                pass

            def do_GET(self):
                parts = urlsplit(self.path)
                server.requests.append({"path": parts.path, "query": parse_qs(parts.query), "accept": self.headers.get("Accept")})
                self.send_response(200)
                self.end_headers()
                sent = 0
                try:
                    for chunk in server.routes[parts.path](parse_qs(parts.query), server.stop):
                        self.wfile.write(chunk)
                        self.wfile.flush()
                        sent += len(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                server.written.append(sent)

            do_POST = do_GET

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        config = k8s.Configuration(host=f"http://127.0.0.1:{self.httpd.server_port}")
        self.kube = client.Kube(k8s.ApiClient(config))

    def close(self):
        self.stop.set()
        self.httpd.shutdown()


@pytest.fixture
def serve():
    servers = []

    def start(routes):
        servers.append(_Server(routes))
        return servers[-1]

    yield start
    for s in servers:
        s.close()


def _event(name: str, size: int = 10) -> bytes:
    return (json.dumps({"type": "ADDED", "object": {"kind": "ConfigMap", "metadata": {"name": name}, "data": {"k": "v" * size}}}) + "\n").encode()


def _endless(chunk_of, pause: float = 0.01, limit_seconds: float = 20):
    """An answer that keeps coming for `limit_seconds` (the client is expected to stop reading long before)."""

    def route(query, stop):
        started, i = time.monotonic(), 0
        while not stop.is_set() and time.monotonic() - started < limit_seconds:
            yield chunk_of(i)
            i += 1
            time.sleep(pause)

    return route


def test_a_watch_ends_at_its_event_cap_while_the_stream_goes_on(serve):
    server = serve({"/api/v1/namespaces/shop/configmaps": _endless(lambda i: _event(f"cm-{i}"))})
    started = time.monotonic()
    out = server.kube._watch_sync(CONFIGMAPS, "shop", None, None, None, "5", 30, 5)
    assert time.monotonic() - started < 5
    assert [e["object"]["metadata"]["name"] for e in out["events"]] == [f"cm-{i}" for i in range(5)] and out["truncated"] is True
    assert server.requests[-1]["query"]["resourceVersion"] == ["5"]


def test_a_watch_ends_at_its_byte_cap(serve, monkeypatch):
    monkeypatch.setattr(client, "MAX_WATCH_BYTES", 200_000)
    server = serve({"/api/v1/namespaces/shop/configmaps": _endless(lambda i: _event(f"cm-{i}", 50_000), pause=0)})
    started = time.monotonic()
    out = server.kube._watch_sync(CONFIGMAPS, "shop", None, None, None, "5", 30, 200)
    assert time.monotonic() - started < 5 and out["truncated"] is True and 0 < len(out["events"]) < 10


def test_a_watch_ends_a_little_after_its_timeout_whatever_the_server_does(serve, monkeypatch):
    monkeypatch.setattr(client, "_WATCH_GRACE_SECONDS", 0)
    server = serve({"/api/v1/namespaces/shop/configmaps": _endless(lambda i: b"\n", pause=0.2)})
    started = time.monotonic()
    out = server.kube._watch_sync(CONFIGMAPS, "shop", None, None, None, "5", 1, 50)
    assert time.monotonic() - started < 4 and out["events"] == []


def test_a_collection_watch_starts_from_now_and_a_named_one_from_the_object(serve):
    def listed(query, stop):
        yield json.dumps({"kind": "PartialObjectMetadataList", "metadata": {"resourceVersion": "77"}, "items": []}).encode()

    server = serve({"/api/v1/namespaces/shop/configmaps": lambda q, s: listed(q, s) if "watch" not in q else iter([_event("new")])})
    out = server.kube._watch_sync(CONFIGMAPS, "shop", None, None, None, None, 5, 50)
    first, second = server.requests
    assert first["query"] == {"limit": ["1"]} and "PartialObjectMetadataList" in first["accept"]
    assert second["query"]["resourceVersion"] == ["77"] and [e["object"]["metadata"]["name"] for e in out["events"]] == ["new"]
    server.requests.clear()
    server.kube._watch_sync(CONFIGMAPS, "shop", "app-config", None, None, None, 5, 50)
    assert len(server.requests) == 1 and server.requests[0]["query"]["fieldSelector"] == ["metadata.name=app-config"]
    assert "resourceVersion" not in server.requests[0]["query"]


def test_a_proxied_answer_is_read_up_to_its_cap_only(serve):
    total = 320 * 65536

    def big(query, stop):
        for _ in range(320):
            yield b"y" * 65536

    server = serve({"/api/v1/namespaces/shop/pods/p/proxy/big": big})
    out = server.kube._proxy_sync(PODS, "p", "shop", "big", "GET", None, None, 1000, None, None)
    assert len(out["body"]) == 1000 and out["truncated"] is True
    deadline = time.monotonic() + 5
    while not server.written and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.written and server.written[0] < total


def test_a_proxied_answer_that_never_ends_is_cut_at_its_deadline(serve, monkeypatch):
    monkeypatch.setattr(client, "_BODY_SECONDS", 1)
    server = serve({"/api/v1/namespaces/shop/pods/p/proxy/drip": _endless(lambda i: b"x", pause=0.2)})
    started = time.monotonic()
    out = server.kube._proxy_sync(PODS, "p", "shop", "drip", "GET", None, None, 64_000, None, None)
    assert time.monotonic() - started < 4 and out["truncated"] is True and 0 < len(out["body"]) < 20


def _numbered(count):
    def log(query, stop):
        for start in range(0, count, 1000):
            yield "".join(f"line {i} of the log\n" for i in range(start, min(start + 1000, count))).encode()

    return log


@pytest.mark.asyncio
async def test_a_log_is_read_whole(serve):
    server = serve({"/api/v1/namespaces/shop/pods/p/log": _numbered(20_000)})
    log = await server.kube.pod_logs("shop", "p")
    assert log.cut is False and "line 0 of" in log and "line 19999 of" in log and log.count(" of the log") == 20_000
    assert server.requests[-1]["query"] == {}  # no tailLines, no limitBytes
    await server.kube.pod_logs("shop", "p", container="app", previous=True, tail_lines=5000, since_seconds=60, timestamps=True)
    assert server.requests[-1]["query"] == {"container": ["app"], "previous": ["true"], "tailLines": ["5000"], "sinceSeconds": ["60"], "timestamps": ["true"]}


@pytest.mark.asyncio
async def test_a_log_larger_than_is_kept_loses_its_oldest_lines(serve):
    server = serve({"/api/v1/namespaces/shop/pods/p/log": _numbered(20_000)})
    log = await server.kube.pod_logs("shop", "p", max_bytes=100_000)
    lines = log.split("\n")[1:-2]
    assert log.cut is True and lines[-1] == "line 19999 of the log" and len("\n".join(lines)) <= 100_000
    # It starts at a line: a value cut in the middle of one could not be scrubbed.
    first = int(lines[0].split()[1])
    assert lines == [f"line {i} of the log" for i in range(first, 20_000)] and first > 10_000


@pytest.mark.asyncio
async def test_the_first_lines_of_a_log_are_read_from_its_start(serve):
    server = serve({"/api/v1/namespaces/shop/pods/p/log": _numbered(200_000)})
    log = await server.kube.pod_logs("shop", "p", max_bytes=100_000, head_lines=2)
    assert log.cut is False and log.split("\n")[1:-1] == ["line 0 of the log", "line 1 of the log"]
    # More of them than are kept: whole lines, from the first.
    log = await server.kube.pod_logs("shop", "p", max_bytes=100_000, head_lines=150_000)
    lines = log.split("\n")[1:-1]
    assert log.cut is True and lines == [f"line {i} of the log" for i in range(len(lines))] and 90_000 < len("\n".join(lines)) <= 100_000
    short = serve({"/api/v1/namespaces/shop/pods/p/log": _numbered(3)})
    log = await short.kube.pod_logs("shop", "p", head_lines=10)
    assert log.cut is False and log.count(" of the log") == 3


@pytest.mark.asyncio
async def test_a_read_of_the_first_lines_loses_its_last_ones_when_it_is_too_large(cluster):
    cluster.logs["checkout-1"] = "".join(f"line {i}\n" for i in range(5000))
    out = await kube_read.kube_read({"verb": "logs", "namespace": "shop", "name": "checkout-1", "headLines": 4000}, 5_000)
    lines = out["log"].split("\n")
    assert cluster.log_calls[-1]["head_lines"] == 4000 and out["truncated"] is True and out["part"] == "first" and len(json.dumps(out)) <= 5_000
    assert lines[1:4] == ["line 0", "line 1", "line 2"] and "later characters left out" in lines[-2] and lines[-1].startswith("<<<END")


def _dated(count, page=500, kind="Event", size=0):
    """A list served in pages by name, each object newer than the one before."""
    def pages(query, stop):
        at = int(query.get("continue", ["0"])[0])
        items = [{"kind": kind, "metadata": {"name": f"o-{i:06d}", "namespace": "shop", "creationTimestamp": f"2026-05-{1 + i // 86400:02d}T{i // 3600 % 24:02d}:{i // 60 % 60:02d}:{i % 60:02d}Z"},
                  "message": "words " * (size // 6)} for i in range(at, min(at + page, count))]
        yield json.dumps({"items": items, "metadata": {"continue": str(at + page)} if at + page < count else {}}).encode()

    return pages


EVENTS = catalog.custom("", "v1", "events", "Event", True, ("get", "list", "watch"))


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [EVENTS, CONFIGMAPS])
async def test_the_newest_objects_are_found_on_every_page(serve, kind, monkeypatch):
    server = serve({f"/api/v1/namespaces/shop/{kind.plural}": _dated(3000, kind=kind.name, size=600)})
    # Far fewer characters than the list has: what is kept is bounded, not what is looked at.
    out = await kube_read._first_by_time(server.kube, kind, "shop", (None, None), {"limit": 3}, 20_000, "newest")
    assert [i["metadata"]["name"] for i in out["items"]] == ["o-002999", "o-002998", "o-002997"]
    assert out["of"] == 3000 and out["incomplete"] is False and "note" not in out and "truncated" not in out
    out = await kube_read._first_by_time(server.kube, kind, "shop", (None, None), {"limit": 1000}, 20_000, "newest")
    assert out["items"][0]["metadata"]["name"] == "o-002999" and out["truncated"] is True and 10 < out["returned"] == len(out["items"]) < 40
    monkeypatch.setattr(kube_read.read, "MAX_LISTED", 1000)
    out = await kube_read._first_by_time(server.kube, kind, "shop", (None, None), {"limit": 3}, 20_000, "newest")
    assert out["items"][0]["metadata"]["name"] == "o-000999" and out["incomplete"] is True and "may be newer" in out["note"]


@pytest.mark.asyncio
@pytest.mark.parametrize("order, times", [("newest", [9, 8, 7, 6, 5]), ("oldest", [1, 2, 3, 4, 5])])
async def test_an_object_left_out_for_its_size_is_not_replaced_by_one_that_comes_after_it(monkeypatch, order, times):
    def item(name, hour, size):
        return {"metadata": {"name": name, "creationTimestamp": f"2026-01-01T0{hour}:00:00Z"}, "data": {"x": "x" * size}}

    large = [item(f"large-{n}", hour, 3000) for n, hour in enumerate(times[:4])]

    async def paged(_page, start):
        take = start()
        for page in (large, [item("small", times[4], 10)]):
            await take(page)
        return False

    monkeypatch.setattr(kube_read.read, "paged", paged)
    out = await kube_read._first_by_time(None, CONFIGMAPS, "shop", (None, None), {"limit": 4}, 7000, order)
    assert [i["metadata"]["name"] for i in out["items"]] == ["large-0", "large-1"]
    assert out["truncated"] is True and out["returned"] == 2 and out["of"] == 5


@pytest.mark.asyncio
async def test_a_list_whose_continue_token_expired_starts_over_once(serve, monkeypatch):
    server = serve({"/api/v1/namespaces/shop/configmaps": _dated(1200, kind="ConfigMap"), "/apis/apps/v1/namespaces/shop/deployments": _dated(1200, kind="Deployment")})
    monkeypatch.setattr(kube_read.read, "get_client", lambda: server.kube)
    monkeypatch.setattr(kube_read, "get_client", lambda: server.kube)

    async def configmaps(*_args):
        return CONFIGMAPS

    monkeypatch.setattr(kube_read.discovery, "resolve", configmaps)
    real, expired = server.kube._request, []

    def expiring(times):
        left = [times]

        def request(method, path, query=None, *args, **kwargs):
            if dict(query or []).get("continue") == "1000" and left[0]:
                left[0] -= 1
                expired.append(path)
                raise ApiException(status=410, reason="Gone")
            return real(method, path, query, *args, **kwargs)

        server.kube._request = request

    listing = {"verb": "list", "kind": "ConfigMap", "namespace": "shop"}
    expiring(1)
    views = await kube_read.read.list_views("Deployment", "shop")
    assert len(views) == len({v["name"] for v in views}) == 1200 and views.incomplete is False
    expiring(1)
    assert (await kube_read.kube_read(listing))["count"] == 1200
    expiring(1)
    newest = await kube_read.kube_read({**listing, "limit": 2, "sortBy": "newest"})
    assert [i["metadata"]["name"] for i in newest["items"]] == ["o-001199", "o-001198"] and newest["of"] == 1200
    assert len(expired) == 3
    expiring(99)
    assert "410" in (await kube_read.kube_read(listing))["error"] and len(expired) == 5


@pytest.mark.asyncio
async def test_the_kept_part_of_a_log_without_a_line_end_is_not_shown(serve):
    server = serve({"/api/v1/namespaces/shop/pods/p/log": lambda q, s: iter([b"a b " * 50_000])})
    log = await server.kube.pod_logs("shop", "p", max_bytes=1000)
    assert log.cut is True and "a b" not in log


@pytest.mark.asyncio
async def test_a_list_is_read_page_by_page_until_its_size_limit(serve):
    def pages(query, stop):
        at = int(query.get("continue", ["0"])[0])
        items = [{"metadata": {"name": f"cm-{at + i}", "managedFields": [{"manager": "x" * 500}]}, "data": {"k": "v v " * 100}} for i in range(10)]
        yield json.dumps({"items": items, "metadata": {"continue": str(at + 10)} if at < 90 else {}}).encode()

    server = serve({"/api/v1/namespaces/shop/configmaps": pages})
    whole = await server.kube.list_clean(CONFIGMAPS, "shop", max_items=20_000, max_chars=10**6)
    assert len(whole) == 100 and whole.incomplete is False and "managedFields" not in json.dumps(whole)
    some = await server.kube.list_clean(CONFIGMAPS, "shop", max_items=20_000, max_chars=10_000)
    assert 10 < len(some) < 100 and some.incomplete is True


@pytest.mark.asyncio
async def test_a_non_resource_answer_is_read_up_to_its_cap(serve):
    def logs(query, stop):
        for _ in range(100):
            yield b"line of a control-plane log\n" * 2000

    server = serve({"/logs/kube-apiserver.log": logs})
    out = await server.kube.raw_get_any("/logs/kube-apiserver.log", max_bytes=10_000)
    assert out["truncated"] is True and "line of a control-plane log" in out["text"] and len(out["text"]) < 12_000


# ---------------------------------------------------------------- a value cut by a size limit


SECRET = "Zq7vLm2xWkQ9rT"


def test_a_value_cut_at_the_end_of_the_text_is_replaced_whole():
    literals = client.scrub_literals([SECRET])
    line = "connecting with " + SECRET + " to db\n"
    for cut in range(len("connecting with ") + 4, len("connecting with ") + len(SECRET)):
        out = client.clean_text(line[:cut], literals)
        assert SECRET[:4] not in out and "connecting with [REDACTED]" in out, cut
    # Shorter than four characters is too little to tell from ordinary text.
    assert "connecting with Zq7" in client.clean_text("connecting with Zq7", literals)
    # A text that merely ends the way no value starts is left as it is.
    assert client.clean_text("all done", literals).count("[REDACTED]") == 0


def test_a_value_spanning_lines_cut_where_a_log_tail_starts_is_replaced():
    value = "first-line-of-it\nsecond-line-ABCD9"
    out = client.clean_text("second-line-ABCD9 and more\n", client.scrub_literals([value]))
    assert "second-line" not in out and "[REDACTED] and more" in out


def test_the_patterns_run_before_the_text_is_bounded():
    token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1"
    text = "abcd abcd " + token + " " + "y" * 10
    out = client.clean_text(text, client.scrub_literals(["abcd"]), limit=len(text))
    assert "ghp_" not in out and "A1b2" not in out


# ---------------------------------------------------------------- the scrub list


class _Secrets(client.Kube):
    """A client whose API answers a gone pod (404), one pod with many referenced keys, and pages of Secrets."""

    def __init__(self, pages=4, keys=4, referenced_keys=0):
        self.pages, self.keys, self.referenced_keys = pages, keys, referenced_keys

    def _request(self, method, path, query=None, body=None, content_type=None, accept="application/json"):
        if path.endswith("/pods/gone"):
            raise ApiException(status=404, reason="Not Found")
        if path.endswith("/pods/big"):
            return {"spec": {"volumes": [{"name": "v", "secret": {"secretName": "huge"}}]}}
        if path.endswith("/secrets/huge"):
            return {"data": {f"k{i}": base64.b64encode(f"referenced-{i}".encode()).decode() for i in range(self.referenced_keys)}}
        if path.endswith("/secrets"):
            page = int(dict(query or []).get("continue") or 0)
            items = [{"type": "Opaque", "data": {f"k{j}": base64.b64encode(f"value-{page}-{i}-{j}".encode()).decode() for j in range(self.keys)}}
                     for i in range(200)]
            return {"items": items, "metadata": {"continue": str(page + 1)} if page < self.pages - 1 else {}}
        raise AssertionError(path)


def test_a_gone_pod_whose_namespace_holds_more_values_than_the_cap_is_not_complete(monkeypatch):
    monkeypatch.setattr(client, "MAX_SCRUBBED_VALUES", 3000)
    values, complete = _Secrets(pages=4, keys=4)._pod_secret_values_sync("shop", "gone")
    assert len(values) == client.MAX_SCRUBBED_VALUES and complete is False
    values, complete = _Secrets(pages=2, keys=4)._pod_secret_values_sync("shop", "gone")
    assert len(values) == 1600 and complete is True


def test_a_pod_whose_own_secrets_exceed_the_cap_is_not_complete():
    values, complete = _Secrets(pages=1, keys=1, referenced_keys=client.MAX_SCRUBBED_VALUES + 1)._pod_secret_values_sync("shop", "big")
    assert complete is False
    values, complete = _Secrets(pages=1, keys=1, referenced_keys=10)._pod_secret_values_sync("shop", "big")
    assert complete is True and values[:10] == [f"referenced-{i}" for i in range(10)]


@pytest.mark.asyncio
async def test_a_namespaces_secrets_are_read_once_for_all_its_pods_in_one_answer(cluster):
    template = cluster.objects["Pod"][0]
    for i in range(6):
        pod = json.loads(json.dumps(template))
        pod["metadata"].update(name=f"crash-{i}", uid=f"uid-crash-{i}")
        pod["status"]["containerStatuses"][0]["lastState"] = {"terminated": {"exitCode": 1, "message": f"failed with {cf.SECRET_VALUE}"}}
        cluster.objects["Pod"].append(pod)
    out = await kube_read.kube_read({"verb": "list", "kind": "Pod", "namespace": "shop"})
    assert cluster.namespace_secret_reads == 1 and cf.SECRET_VALUE not in json.dumps(out)


# ---------------------------------------------------------------- wait


@pytest.mark.asyncio
async def test_a_wait_scrubs_the_pod_states_its_watch_reports(cluster, clock):
    pod = cluster.objects["Pod"][0]
    pod["spec"]["volumes"] = [{"name": "creds", "secret": {"secretName": "db-creds"}}]
    pod["status"]["containerStatuses"][0]["lastState"] = {}
    path = "{.status.containerStatuses[0].lastState.terminated.message}"

    def crash(fake, call):
        fake.objects["Pod"][0]["status"]["containerStatuses"][0]["lastState"] = {
            "terminated": {"exitCode": 1, "reason": "Error", "message": f"connect failed with {cf.SECRET_VALUE}"}}

    cluster.watch_hook = crash
    out = await kube_read.kube_read({"verb": "wait", "kind": "Pod", "namespace": "shop", "name": "checkout-1", "timeoutSeconds": 30, "for": f"jsonpath={path}"})
    assert out["satisfied"] is True and cf.SECRET_VALUE not in json.dumps(out) and "[REDACTED]" in out["objects"][0]["observed"]


@pytest.mark.asyncio
async def test_a_wait_cannot_test_a_guess_of_pod_text(cluster, clock):
    pod = cluster.objects["Pod"][0]
    pod["spec"]["volumes"] = [{"name": "creds", "secret": {"secretName": "db-creds"}}]
    pod["status"]["containerStatuses"][0]["lastState"] = {"terminated": {"exitCode": 1, "message": f"pw {cf.SECRET_VALUE}"}}
    path = "{.status.containerStatuses[0].lastState.terminated.message}"
    for guess in (cf.SECRET_VALUE, "Zq7vLm2xWX"):
        out = await kube_read.kube_read({"verb": "wait", "kind": "Pod", "namespace": "shop", "name": "checkout-1", "timeoutSeconds": 5, "for": f"jsonpath={path}=pw {guess}"})
        assert out["satisfied"] is False, guess


@pytest.mark.asyncio
async def test_a_selector_wait_reads_the_objects_again_only_when_something_changed(cluster, clock, monkeypatch):
    lists, watches = [], []
    original = cluster.list_clean

    async def listed(kind, *args, **kwargs):
        out = await original(kind, *args, **kwargs)
        lists.append(1)
        out.resource_version = "9"
        return out

    async def quiet(kind, namespace=None, name=None, label_selector=None, field_selector=None, resource_version=None, timeout_seconds=10, max_events=50):
        watches.append((resource_version, max_events))
        return {"events": [], "truncated": False, "timeout_seconds": timeout_seconds}

    monkeypatch.setattr(cluster, "list_clean", listed)
    monkeypatch.setattr(cluster, "watch", quiet)
    out = await kube_read.kube_read({"verb": "wait", "kind": "Pod", "namespace": "shop", "labelSelector": "app=checkout", "timeoutSeconds": 20, "for": "condition=Ready"})
    assert out["timed_out"] is True and len(lists) == 1 and watches and set(watches) == {("9", 1)}


# ---------------------------------------------------------------- counts, the sealed digest, the feature cache, resourceVersion


class _Raw:
    def __init__(self, payload):
        self.status, self.reason, self.headers = 200, "OK", {"content-type": "application/json"}
        self.data = json.dumps(payload).encode()


class _Transport:
    def __init__(self, *pages):
        self.pages, self.calls = list(pages), []

    def request(self, method, url, headers=None, body=None, post_params=None, _request_timeout=None):
        parts = urlsplit(url)
        self.calls.append({"query": parse_qs(parts.query), "accept": (headers or {}).get("Accept")})
        return rest.RESTResponse(_Raw(self.pages.pop(0)))


def _counting(*pages):
    api = k8s.ApiClient(k8s.Configuration(host="https://k8s.test"))
    api.rest_client = _Transport(*pages)
    return client.Kube(api), api.rest_client


@pytest.mark.asyncio
async def test_a_count_reads_no_object_content():
    kube, t = _counting({"items": [{"metadata": {"name": "a"}}], "metadata": {"continue": "c", "remainingItemCount": 4321}})
    assert await kube.count(CONFIGMAPS, "shop") == (4322, True)
    assert t.calls[0]["query"] == {"limit": ["1"]} and "PartialObjectMetadataList" in t.calls[0]["accept"]
    kube, t = _counting({"items": [{"metadata": {"name": "a"}}], "metadata": {}})
    assert await kube.count(CONFIGMAPS, "shop") == (1, True)
    # A selector: no remainingItemCount, so metadata pages are counted up to the cap.
    kube, t = _counting({"items": [{}], "metadata": {"continue": "c1"}}, {"items": [{}] * 3, "metadata": {"continue": "c2"}}, {"items": [{}] * 2, "metadata": {}})
    assert await kube.count(PODS, None, None, "spec.nodeName=node-a", max_items=10) == (6, True)
    kube, t = _counting({"items": [{}], "metadata": {"continue": "c1"}}, {"items": [{}] * 4, "metadata": {"continue": "c2"}})
    assert await kube.count(PODS, None, None, "spec.nodeName=node-a", max_items=5) == (5, False)


@pytest.mark.asyncio
async def test_namespace_contents_counts_without_listing_objects(cluster, monkeypatch):
    async def no_list(*args, **kwargs):
        raise AssertionError("objects listed to count them")

    async def count(kind, namespace=None, label_selector=None, field_selector=None, max_items=5000):
        found = [o for o in cluster.objects.get(kind.name, []) if (o.get("metadata") or {}).get("namespace") == namespace]
        return len(found), True

    monkeypatch.setattr(cluster, "list_clean", no_list)
    monkeypatch.setattr(cluster, "count", count)
    counts = {c["kind"]: c["count"] for c in (await typed_objects.namespace_contents(cluster, "shop"))["contents"]}
    assert counts["Pod"] == 2 and counts["Secret"] == 1


def test_a_digest_that_is_not_hex_is_a_broken_seal(monkeypatch):
    monkeypatch.setenv(sealing.KEY_ENV, "test-sealing-key-0123456789-abcdefghij")
    sealed, digest = sealing.seal({"operations": []}, "p-1")
    assert sealing.unseal(sealed, "p-1", digest) == {"operations": []}
    for wrong in ("é" * 64, digest.upper(), digest[:-1], None, 42):
        with pytest.raises(sealing.SealBroken):
            sealing.unseal(sealed, "p-1", wrong)


@pytest.mark.asyncio
async def test_the_feature_cache_keeps_a_bounded_number_of_entries(monkeypatch):
    monkeypatch.setattr(features, "_MAX_CACHED", 5)

    class _Client:
        pass

    kube = _Client()

    async def load():
        return {"gates": {}}

    for i in range(50):
        await features._cached(kube, f"kubelet:node-{i}", load)
    assert len(features._cache[kube]) <= 5 and len(features._locks[kube]) <= 5
    assert "kubelet:node-49" in features._cache[kube]


@pytest.mark.asyncio
async def test_a_watch_read_passes_its_resource_version_through(cluster, monkeypatch):
    seen = []
    original = cluster.watch

    async def watch(*args, **kwargs):
        seen.append(args[5] if len(args) > 5 else kwargs.get("resource_version"))
        return await original(*args, **kwargs)

    monkeypatch.setattr(cluster, "watch", watch)
    assert "resourceVersion" in read_resources._KEYS
    await kube_read.kube_read({"verb": "watch", "kind": "ConfigMap", "namespace": "shop", "resourceVersion": "123"})
    assert seen == ["123"]


# ---------------------------------------------------------------- kubelet paths through a Node's proxy


def test_kubelet_paths_that_serve_one_pods_output_name_the_pod():
    assert client.kubelet_pod("/containerLogs/shop/vault-0/app") == ("shop", "vault-0")
    assert client.kubelet_pod("run/shop/vault-0/app") == ("shop", "vault-0")
    assert client.kubelet_pod("/logs/pods/shop_vault-0_0d1e2f/app/0.log") == ("shop", "vault-0")
    assert client.kubelet_pod("/logs/containers/vault-0_shop_app-0123abcd.log") == ("shop", "vault-0")
    assert client.kubelet_pod("/stats/summary") is None and client.kubelet_pod("/logs/syslog") is None
    assert client.kubelet_lists_pods("/pods") and client.kubelet_lists_pods("pods/") and not client.kubelet_lists_pods("/runningpods")


@pytest.mark.asyncio
async def test_the_kubelets_pods_are_cleaned_as_api_objects(serve):
    pods = {"kind": "PodList", "apiVersion": "v1", "metadata": {}, "items": [{"metadata": {"name": "a", "managedFields": [{"manager": "x"}]},
            "spec": {"containers": [{"name": "c", "env": [{"name": "DB_PASSWORD", "value": "opensesame-plain"}]}]}}]}
    server = serve({"/api/v1/nodes/node-a/proxy/pods": lambda q, s: iter([json.dumps(pods).encode()])})
    out = await server.kube.proxy(NODES, "node-a", None, "/pods")
    assert "opensesame-plain" not in out["body"] and "managedFields" not in out["body"] and "DB_PASSWORD" in out["body"]


def test_every_pod_on_a_node_is_read_for_the_scrub_list():
    class _Node(_Secrets):
        def _request(self, method, path, query=None, body=None, content_type=None, accept="application/json"):
            if path == "/api/v1/pods":
                assert dict(query)["fieldSelector"] == "spec.nodeName=node-a"
                return {"items": [{"metadata": {"namespace": "shop", "name": "big"}}, {"metadata": {"namespace": "shop", "name": "big"}}], "metadata": {}}
            return super()._request(method, path, query, body, content_type, accept)

    values, complete = _Node(pages=1, keys=1, referenced_keys=3)._node_pod_secret_values_sync("node-a")
    assert complete is True and {"referenced-0", "referenced-2", "value-0-0-0"} <= set(values)
    values, complete = _Node(pages=1, keys=1, referenced_keys=client.MAX_SCRUBBED_VALUES + 1)._node_pod_secret_values_sync("node-a")
    assert (values, complete) == ([], False)


# ---------------------------------------------------------------- verified follow-ups


@pytest.mark.asyncio
async def test_the_kubelets_pods_above_the_answer_cap_are_still_cleaned_as_pods(serve):
    filler = [{"metadata": {"name": f"p{i}", "namespace": "shop"}, "spec": {"containers": [{"name": "c", "image": "x", "args": ["a b"] * 200}]}} for i in range(80)]
    secret_pod = {"metadata": {"name": "a", "namespace": "shop"}, "spec": {"containers": [{"name": "c", "env": [{"name": "DB_PASSWORD", "value": "opensesame-plain"}]}]}}
    body = json.dumps({"kind": "PodList", "apiVersion": "v1", "metadata": {}, "items": [secret_pod] + filler}).encode()
    assert len(body) > client.MAX_TEXT_BYTES
    server = serve({"/api/v1/nodes/node-a/proxy/pods": lambda q, s: iter([body])})
    whole = await server.kube.proxy(NODES, "node-a", None, "/pods")
    assert whole["truncated"] is False and "opensesame-plain" not in whole["body"] and '"p79"' in whole["body"]
    out = await server.kube.proxy(NODES, "node-a", None, "/pods", max_bytes=client.MAX_TEXT_BYTES)
    assert out["truncated"] is True and "opensesame-plain" not in out["body"] and "DB_PASSWORD" in out["body"]
    assert len(out["body"]) < client.MAX_TEXT_BYTES + 500


@pytest.mark.asyncio
async def test_the_kubelets_pods_that_cannot_be_read_whole_or_parsed_are_withheld(serve, monkeypatch):
    server = serve({"/api/v1/nodes/node-a/proxy/pods": lambda q, s: iter([b'{"kind": "PodList", "items": [{"env": "DB_PASSWORD=opensesame-plain"'])})
    out = await server.kube.proxy(NODES, "node-a", None, "/pods")
    assert out["body"] == client.KUBELET_PODS_WITHHELD
    monkeypatch.setattr(client, "MAX_KUBELET_PODS_BYTES", 1000)
    big = json.dumps({"kind": "PodList", "metadata": {}, "items": [{"metadata": {"name": f"p{i}"}} for i in range(200)]}).encode()
    server = serve({"/api/v1/nodes/node-a/proxy/pods": lambda q, s: iter([big])})
    out = await server.kube.proxy(NODES, "node-a", None, "/pods")
    assert out == {"body": client.KUBELET_PODS_WITHHELD, "truncated": True}


def test_the_pods_of_a_node_are_not_read_again_for_their_secrets():
    class _Node(_Secrets):
        def _request(self, method, path, query=None, body=None, content_type=None, accept="application/json"):
            if path == "/api/v1/pods":
                spec = {"volumes": [{"name": "v", "secret": {"secretName": "huge"}}]}
                return {"items": [{"metadata": {"namespace": "shop", "name": "p1"}, "spec": spec}], "metadata": {}}
            if "/pods/" in path:
                raise AssertionError(f"pod read again: {path}")
            return super()._request(method, path, query, body, content_type, accept)

    values, complete = _Node(pages=1, keys=1, referenced_keys=2)._node_pod_secret_values_sync("node-a")
    assert complete is True and {"referenced-0", "referenced-1"} <= set(values)


@pytest.mark.asyncio
async def test_a_named_wait_never_watches_from_a_version(cluster, clock, monkeypatch):
    versions = []
    original = cluster.watch

    async def watch(kind, namespace=None, name=None, label_selector=None, field_selector=None, resource_version=None, timeout_seconds=10, max_events=50):
        versions.append(resource_version)
        if resource_version:
            return {"events": [{"type": "ERROR", "object": {"kind": "Status", "code": 410}}], "truncated": False, "timeout_seconds": timeout_seconds}
        return await original(kind, namespace, name, label_selector, field_selector, resource_version, timeout_seconds, max_events)

    monkeypatch.setattr(cluster, "watch", watch)
    cluster.objects["Pod"][0]["metadata"]["resourceVersion"] = "5"  # older than the server keeps: an ERROR (410) if watched from
    out = await kube_read.kube_read({"verb": "wait", "kind": "Pod", "namespace": "shop", "name": "checkout-1", "timeoutSeconds": 20, "for": "condition=Ready"})
    assert out["timed_out"] is True and versions and set(versions) == {None}


@pytest.mark.asyncio
async def test_a_selector_wait_never_watches_again_from_a_version_that_expired(cluster, clock, monkeypatch):
    versions = []
    original = cluster.list_clean

    async def listed(kind, *args, **kwargs):
        out = await original(kind, *args, **kwargs)
        out.resource_version = "9"  # the same version again: a list that answers from a stale cache
        return out

    async def watch(kind, namespace=None, name=None, label_selector=None, field_selector=None, resource_version=None, timeout_seconds=10, max_events=50):
        versions.append(resource_version)
        if resource_version == "9":
            raise ApiException(status=410, reason="Gone")
        return {"events": [], "truncated": False, "timeout_seconds": timeout_seconds}

    monkeypatch.setattr(cluster, "list_clean", listed)
    monkeypatch.setattr(cluster, "watch", watch)
    out = await kube_read.kube_read({"verb": "wait", "kind": "Pod", "namespace": "shop", "labelSelector": "app=checkout", "timeoutSeconds": 20, "for": "condition=Ready"})
    assert out["timed_out"] is True and versions[0] == "9"
    assert all(not (a == "9" and b == "9") for a, b in zip(versions, versions[1:])), versions


def test_the_response_prompt_compacts_only_what_the_cutting_kept_and_keeps_every_field():
    from k8s_agent import stepkit

    findings = [{"kind": "Pod", "namespace": "shop", "name": f"checkout-{i}", "reason": "CrashLoopBackOff", "container": "app",
                 "evidence": "x" * 1800, "killed_by": "liveness_probe", "suggested_fix": f"raise the memory limit of checkout-{i} to 512Mi"} for i in range(120)]
    results = {"check_health": {"report": {"findings": findings}}}
    uncompacted = stepkit._display_bounded(results)
    for items, chars in stepkit._PROMPT_ROUNDS:
        if len(json.dumps(uncompacted, default=str)) <= stepkit.PROMPT_TOTAL_CHARS:
            break
        uncompacted = stepkit._cut(uncompacted, items, chars)
    kept = [json.loads(f) for f in stepkit.prompt_view(results)["check_health"]["report"]["findings"]]
    assert kept == uncompacted["check_health"]["report"]["findings"]
    records = [f for f in kept if "name" in f]
    assert records and all(set(findings[0]) <= set(f) for f in records)
