"""Failed-authentication lockout (AGENT_AUTH_MAX_FAILURES) and which client address it counts, through the real
process. uvicorn runs with --no-proxy-headers as a pod behind an ingress effectively does (its peer is never
loopback there); the last tests pin the images' own uvicorn flags against a loopback peer."""

import time
import uuid

import httpx
import pytest

from .helpers import REPO, audit_events

pytestmark = pytest.mark.fullstack

MAX_FAILURES = 3
LOCKOUT_SECONDS = 4


def _lockout_env(canaries, trusted: str) -> dict:
    return {
        "AGENT_API_KEYS": canaries.values["api_key"],
        "AGENT_AUTH_MAX_FAILURES": str(MAX_FAILURES),
        "AGENT_AUTH_FAILURE_WINDOW_SECONDS": "30",
        "AGENT_AUTH_LOCKOUT_SECONDS": str(LOCKOUT_SECONDS),
        "AGENT_TRUSTED_PROXY_CIDRS": trusted,
        "AGENT_AUDIT_LOG": "true",
        "AGENT_ALLOW_UNSIGNED_APPROVALS": "true",
    }


def call(api, key: str | None, forwarded_for: str | None = None) -> httpx.Response:
    headers = {"A2A-Version": "1.0"}
    if key is not None:
        headers["x-api-key"] = key
    if forwarded_for:
        headers["X-Forwarded-For"] = forwarded_for
    return httpx.get(f"{api.url}/tasks/{uuid.uuid4()}", headers=headers, timeout=10)


@pytest.fixture
def behind_proxy(apis, canaries):
    """The ingress (here: loopback) is a trusted proxy, so X-Forwarded-For names the client."""
    api = apis.make(f"lockout-proxy-{uuid.uuid4().hex[:6]}", _lockout_env(canaries, "127.0.0.1/32")).start()
    yield api
    api.stop()


@pytest.fixture
def no_proxy(apis, canaries):
    api = apis.make(f"lockout-direct-{uuid.uuid4().hex[:6]}", _lockout_env(canaries, "")).start()
    yield api
    api.stop()


def test_a_client_is_locked_out_after_n_failures_and_let_in_after_the_window(behind_proxy, canaries):
    good, bad = canaries.values["api_key"], "wrong-" + uuid.uuid4().hex
    attacker, bystander = "203.0.113.10", "203.0.113.20"
    assert [call(behind_proxy, bad, attacker).status_code for _ in range(MAX_FAILURES)] == [401] * MAX_FAILURES
    locked = call(behind_proxy, good, attacker)
    assert locked.status_code == 429, "a valid key from a locked-out address must still be refused"
    assert 1 <= int(locked.headers["retry-after"]) <= LOCKOUT_SECONDS
    # A client-written entry further left is not believed: the address is the right-most untrusted hop.
    assert call(behind_proxy, good, f"198.51.100.7, {attacker}").status_code == 429
    assert call(behind_proxy, good, bystander).status_code == 404, "another client must not be locked out"
    time.sleep(LOCKOUT_SECONDS + 1)
    assert call(behind_proxy, good, attacker).status_code == 404
    events = [e for e in audit_events(behind_proxy.log()) if e.get("phase") == "request"]
    limited = [e for e in events if e.get("outcome") == "rate_limited"]
    assert limited and {e["client_ip"] for e in limited} == {attacker}
    assert not canaries.find(behind_proxy.log())


def test_rotating_x_forwarded_for_does_not_evade_the_lockout_without_trusted_proxies(no_proxy, canaries):
    good = canaries.values["api_key"]
    for i in range(MAX_FAILURES):
        assert call(no_proxy, "wrong", f"192.0.2.{i + 1}").status_code == 401
    assert call(no_proxy, good, "192.0.2.200").status_code == 429


def _image_uses_proxy_headers() -> bool:
    """Whether the API image's start command leaves uvicorn's proxy-header handling on (its default)."""
    cmd = next(line for line in (REPO / "Dockerfile.api").read_text().splitlines() if line.startswith("CMD"))
    return "--no-proxy-headers" not in cmd and "--forwarded-allow-ips" not in cmd


def test_a_loopback_peer_rotating_x_forwarded_for_is_locked_out_with_the_images_flags(apis, canaries):
    """The API started as the image starts it: rotating X-Forwarded-For from a loopback peer does not evade the
    lockout."""
    api = apis.make("lockout-image-flags", _lockout_env(canaries, ""), proxy_headers=_image_uses_proxy_headers()).start()
    try:
        for i in range(MAX_FAILURES):
            assert call(api, "wrong", f"192.0.2.{i + 1}").status_code == 401
        assert call(api, canaries.values["api_key"], "192.0.2.200").status_code == 429
    finally:
        api.stop()
