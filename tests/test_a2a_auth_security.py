"""Request authentication beyond the plain x-api-key check: each control off (today's behaviour)
and on. tests/test_a2a_auth.py keeps pinning the default path."""

import os
import time

import pytest
import structlog

from tests.a2a_security_fakes import (  # noqa: I001 - sets sys.path
    API_KEY,
    KEY_HEADERS,
    headers,
    logged,
    make_client,
    reset_caches,
)

import common.a2a_server.auth as auth_module
from a2a.server.routes.common import DefaultServerCallContextBuilder
from common.a2a_server.agent_card import build_agent_card
from common.a2a_server.auth import ApiKeys, ClientAddress, FailureLimiter
from common.a2a_server.watched_file import KeyConfigError
from common.settings import Settings
from starlette.datastructures import Headers

TASK = "/tasks/some-task"


@pytest.fixture(autouse=True)
def _fresh_settings():
    yield
    reset_caches()  # after monkeypatch has put the environment back


def reached_the_sdk(response) -> bool:
    return response.status_code == 404  # the SDK's TaskNotFound: authentication let it through


# --- defaults ---------------------------------------------------------------------------------


def test_every_new_control_is_off_by_default(monkeypatch):
    for name in list(Settings.model_fields):
        monkeypatch.delenv(name.upper(), raising=False)
    settings = Settings(_env_file=None)

    assert settings.agent_api_keys_file == "" and settings.agent_api_key_ids is False
    assert settings.trusted_proxy_cidrs == [] and settings.agent_auth_max_failures == 0
    assert settings.agent_writes_enabled is True and settings.agent_writes_switch_file == ""
    assert settings.agent_audit_log is False


# --- API keys ---------------------------------------------------------------------------------


def test_a_bearer_token_is_not_a_credential(monkeypatch):
    client = make_client(monkeypatch)

    response = client.get(TASK, headers=headers(Authorization="Bearer some.signed.token"))

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid or missing x-api-key"}
    assert "www-authenticate" not in response.headers


def test_a_key_is_compared_with_every_accepted_key_in_constant_time(monkeypatch):
    client = make_client(monkeypatch, AGENT_API_KEYS="first-key,second-key,third-key")
    compared = []
    real = auth_module.hmac.compare_digest

    def counting(a, b):
        compared.append((len(a), len(b)))
        return real(a, b)

    monkeypatch.setattr(auth_module.hmac, "compare_digest", counting)

    assert reached_the_sdk(client.get(TASK, headers=headers(**{"x-api-key": "first-key"})))
    # No early exit on a match, and equal-length digests rather than the keys themselves.
    assert compared == [(32, 32)] * 3

    compared.clear()
    assert client.get(TASK, headers=headers(**{"x-api-key": "x"})).status_code == 401
    assert compared == [(32, 32)] * 3


def test_without_key_ids_a_key_holding_a_colon_is_the_whole_key(monkeypatch):
    client = make_client(monkeypatch, AGENT_API_KEYS="team:secret")

    assert reached_the_sdk(client.get(TASK, headers=headers(**{"x-api-key": "team:secret"})))
    assert client.get(TASK, headers=headers(**{"x-api-key": "secret"})).status_code == 401


def test_with_key_ids_the_id_is_not_part_of_the_key(monkeypatch):
    client = make_client(monkeypatch, AGENT_API_KEY_IDS="true", AGENT_API_KEYS="mcp:secret-one, ops:secret-two")

    assert reached_the_sdk(client.get(TASK, headers=headers(**{"x-api-key": "secret-two"})))
    assert client.get(TASK, headers=headers(**{"x-api-key": "ops:secret-two"})).status_code == 401
    assert client.get(TASK, headers=headers(**{"x-api-key": "ops"})).status_code == 401


def test_key_ids_name_the_caller_and_keys_without_one_are_numbered():
    keys = ApiKeys(Settings(agent_api_key_ids=True, agent_api_keys="mcp:secret-one,bare-key"))

    assert keys.match("secret-one") == "mcp"
    assert keys.match("bare-key") == "api-key-2"
    assert keys.match("") is None and keys.match(None) is None


def test_keys_from_a_file_are_accepted_and_re_read_when_it_changes(monkeypatch, tmp_path):
    path = tmp_path / "keys"
    path.write_text("# mounted from a Secret\nfile-key-one\nfile-key-two, file-key-three\n")
    client = make_client(monkeypatch, AGENT_API_KEYS_FILE=str(path))

    for key in ("file-key-one", "file-key-three", API_KEY):  # the env keys still count
        assert reached_the_sdk(client.get(TASK, headers=headers(**{"x-api-key": key})))

    path.write_text("rotated-key-with-a-longer-name\n")  # no restart
    assert reached_the_sdk(client.get(TASK, headers=headers(**{"x-api-key": "rotated-key-with-a-longer-name"})))
    assert client.get(TASK, headers=headers(**{"x-api-key": "file-key-one"})).status_code == 401

    path.unlink()  # unreadable: its keys stop working, the env keys do not
    assert client.get(TASK, headers=headers(**{"x-api-key": "rotated-key-with-a-longer-name"})).status_code == 401
    assert reached_the_sdk(client.get(TASK, headers=KEY_HEADERS))


def test_a_key_file_swapped_the_way_a_secret_mount_is_takes_effect(monkeypatch, tmp_path):
    # The kubelet replaces a mounted Secret by renaming a symlink; the path stays, and a rotated
    # key is as long as the one before it.
    (tmp_path / "v1").write_text("key-aaaaaaaaaaaaaaaa\n")
    (tmp_path / "v2").write_text("key-bbbbbbbbbbbbbbbb\n")
    mounted = tmp_path / "keys"
    mounted.symlink_to(tmp_path / "v1")
    client = make_client(monkeypatch, AGENT_API_KEYS_FILE=str(mounted))
    assert reached_the_sdk(client.get(TASK, headers=headers(**{"x-api-key": "key-aaaaaaaaaaaaaaaa"})))

    (tmp_path / "next").symlink_to(tmp_path / "v2")
    os.replace(tmp_path / "next", mounted)

    assert reached_the_sdk(client.get(TASK, headers=headers(**{"x-api-key": "key-bbbbbbbbbbbbbbbb"})))
    assert client.get(TASK, headers=headers(**{"x-api-key": "key-aaaaaaaaaaaaaaaa"})).status_code == 401


def test_with_a_key_file_the_built_in_development_key_is_not_accepted(monkeypatch, tmp_path):
    path = tmp_path / "keys"
    path.write_text("file-key\n")
    client = make_client(monkeypatch, AGENT_API_KEYS="change-me-dev-key", AGENT_API_KEYS_FILE=str(path))

    assert client.get(TASK, headers=headers(**{"x-api-key": "change-me-dev-key"})).status_code == 401
    assert reached_the_sdk(client.get(TASK, headers=headers(**{"x-api-key": "file-key"})))


# --- failed-auth lockout ------------------------------------------------------------------------


def test_without_a_limit_failures_never_lock_anyone_out(monkeypatch):
    client = make_client(monkeypatch)

    for _ in range(20):
        assert client.get(TASK, headers=headers(**{"x-api-key": "wrong"})).status_code == 401
    assert reached_the_sdk(client.get(TASK, headers=KEY_HEADERS))


def test_repeated_failures_lock_the_address_out_until_the_lockout_ends(monkeypatch):
    client = make_client(
        monkeypatch, AGENT_AUTH_MAX_FAILURES="3", AGENT_AUTH_FAILURE_WINDOW_SECONDS="60", AGENT_AUTH_LOCKOUT_SECONDS="120"
    )
    now = [1_800_000_000.0]
    monkeypatch.setattr(auth_module.time, "time", lambda: now[0])

    for _ in range(3):
        assert client.get(TASK, headers=headers(**{"x-api-key": "wrong"})).status_code == 401
    locked = client.get(TASK, headers=headers(**{"x-api-key": "wrong"}))
    assert locked.status_code == 429
    assert locked.headers["retry-after"] == "120"
    assert locked.json() == {"detail": "Too many failed authentication attempts; try again later"}
    # A valid key is not evaluated either while the address is locked out.
    assert client.get(TASK, headers=KEY_HEADERS).status_code == 429

    now[0] += 121
    assert reached_the_sdk(client.get(TASK, headers=KEY_HEADERS))


def test_failures_outside_the_window_do_not_add_up():
    limiter = FailureLimiter(max_failures=3, window_seconds=60, lockout_seconds=300)

    assert not limiter.record_failure("198.51.100.1", 0)
    assert not limiter.record_failure("198.51.100.1", 10)
    assert not limiter.record_failure("198.51.100.1", 100)  # the first two have aged out
    assert limiter.retry_after("198.51.100.1", 100) == 0
    assert limiter.record_failure("198.51.100.1", 110) is False
    assert limiter.record_failure("198.51.100.1", 120)
    assert limiter.retry_after("198.51.100.1", 121) == 299
    assert limiter.retry_after("198.51.100.2", 121) == 0  # another address is untouched


def test_the_failure_table_stays_bounded():
    limiter = FailureLimiter(max_failures=5, window_seconds=60, lockout_seconds=300, max_clients=100)

    for index in range(1000):
        limiter.record_failure(f"10.0.{index // 250}.{index % 250}", float(index) / 1000)

    assert len(limiter._failures) <= 100


def test_active_lockouts_and_counts_stay_under_the_cap_without_rescanning():
    # Every address here is still locked out, so nothing ever expires: only the cap bounds the table.
    cap = 20_000
    limiter = FailureLimiter(max_failures=1, window_seconds=60, lockout_seconds=3600, max_clients=cap)
    counting = FailureLimiter(max_failures=3, window_seconds=3600, lockout_seconds=3600, max_clients=cap)

    started = time.perf_counter()
    for index in range(3 * cap):
        address = f"10.{index >> 16 & 255}.{index >> 8 & 255}.{index & 255}"
        assert limiter.record_failure(address, index / 1000)
        counting.record_failure(address, index / 1000)
        assert len(limiter._locked) <= cap and len(counting._failures) <= cap
    elapsed = time.perf_counter() - started

    assert len(limiter._locked) == cap and len(counting._failures) == cap
    # 40,000 of those calls ran with a full table. Scanning it each time (what this replaced)
    # is 800 million steps; popping from the front is a fraction of a second.
    assert elapsed < 5


def test_past_the_cap_the_oldest_lockout_goes_first_and_expired_ones_go_at_once():
    limiter = FailureLimiter(max_failures=1, window_seconds=60, lockout_seconds=100, max_clients=2)

    for second, address in enumerate(["198.51.100.1", "198.51.100.2", "198.51.100.3"]):
        limiter.record_failure(address, second)
    assert list(limiter._locked) == ["198.51.100.2", "198.51.100.3"]
    assert limiter.retry_after("198.51.100.1", 3) == 0 and limiter.retry_after("198.51.100.3", 3) == 99

    limiter.record_failure("198.51.100.4", 101.5)  # .2 (until 101) has run out, .3 (until 102) has not
    assert list(limiter._locked) == ["198.51.100.3", "198.51.100.4"]

    counts = FailureLimiter(max_failures=5, window_seconds=60, lockout_seconds=100, max_clients=1000)
    counts.record_failure("198.51.100.1", 0)
    counts.record_failure("198.51.100.2", 30)
    counts.record_failure("198.51.100.1", 50)  # its latest failure is now the newest
    counts.record_failure("198.51.100.3", 100)  # .2's only failure has aged out; .1's latest has not
    assert list(counts._failures) == ["198.51.100.1", "198.51.100.3"]


def _address(trusted: list[str], peer: str, forwarded: str | None) -> str:
    scope = {"client": (peer, 1234)}
    return ClientAddress(trusted).of(scope, Headers({"x-forwarded-for": forwarded} if forwarded else {}))


def test_forwarded_for_is_ignored_unless_the_peer_is_a_configured_proxy():
    assert _address([], "203.0.113.9", "1.2.3.4") == "203.0.113.9"
    assert _address(["10.0.0.0/8"], "203.0.113.9", "1.2.3.4") == "203.0.113.9"


def test_behind_a_trusted_proxy_the_client_is_the_last_address_a_trusted_hop_saw():
    trusted = ["10.0.0.0/8", "fd00::/8"]

    assert _address(trusted, "10.1.2.3", "198.51.100.7") == "198.51.100.7"
    # Entries left of the first untrusted one are the client's own claim.
    assert _address(trusted, "10.1.2.3", "6.6.6.6, 198.51.100.7, 10.9.9.9") == "198.51.100.7"
    assert _address(trusted, "10.1.2.3", None) == "10.1.2.3"
    assert _address(trusted, "10.1.2.3", "not-an-address") == "10.1.2.3"
    assert _address(trusted, "::ffff:10.1.2.3", "198.51.100.7:4711") == "198.51.100.7"
    assert _address(trusted, "fd00::1", "[2001:db8::5]:443") == "2001:db8::5"


def test_a_spoofed_forwarded_for_cannot_dodge_or_shift_a_lockout(monkeypatch):
    client = make_client(monkeypatch, AGENT_AUTH_MAX_FAILURES="2")

    for spoofed in ("1.1.1.1", "2.2.2.2"):
        wrong = headers(**{"x-api-key": "wrong", "x-forwarded-for": spoofed})
        assert client.get(TASK, headers=wrong).status_code == 401
    # Counted under the real peer, whatever the header said.
    assert client.get(TASK, headers=KEY_HEADERS).status_code == 429


def test_behind_a_trusted_proxy_each_client_is_counted_on_its_own(monkeypatch):
    client = make_client(monkeypatch, peer=("10.1.2.3", 4000), AGENT_AUTH_MAX_FAILURES="2", AGENT_TRUSTED_PROXY_CIDRS="10.0.0.0/8")

    for _ in range(2):
        wrong = headers(**{"x-api-key": "wrong", "x-forwarded-for": "198.51.100.7"})
        assert client.get(TASK, headers=wrong).status_code == 401
    assert client.get(TASK, headers={**KEY_HEADERS, "x-forwarded-for": "198.51.100.7"}).status_code == 429
    assert reached_the_sdk(client.get(TASK, headers={**KEY_HEADERS, "x-forwarded-for": "198.51.100.8"}))


# --- the built-in development key ---------------------------------------------------------------------

DEV_KEY = "change-me-dev-key"


def test_an_unconfigured_process_still_answers_to_the_development_key(monkeypatch):
    client = make_client(monkeypatch, AGENT_API_KEYS=DEV_KEY)

    assert reached_the_sdk(client.get(TASK, headers=headers(**{"x-api-key": DEV_KEY})))


@pytest.mark.parametrize(
    "env",
    [
        {"AGENT_AUDIT_LOG": "true"},
        {"AGENT_AUTH_MAX_FAILURES": "5"},
        {"AGENT_WRITES_ENABLED": "false"},
        {"AGENT_API_KEY_IDS": "true", "AGENT_API_KEYS": f"dev:{DEV_KEY}"},
        {"AGENT_TRUSTED_PROXY_CIDRS": "10.0.0.0/8"},
        {"AGENT_API_KEYS": f"real-key-1,{DEV_KEY}", "AGENT_AUDIT_LOG": "true"},
    ],
)
def test_the_development_key_beside_any_entry_security_setting_stops_the_app_from_starting(monkeypatch, env):
    env.setdefault("AGENT_API_KEYS", DEV_KEY)

    with pytest.raises(KeyConfigError, match="development API key is still accepted"):
        make_client(monkeypatch, **env)


# --- agent card -------------------------------------------------------------------------------


def test_the_agent_card_advertises_only_the_api_key_scheme():
    card = build_agent_card(Settings())

    assert set(card.security_schemes) == {"apiKeyAuth"}
    assert [set(requirement.schemes) for requirement in card.security_requirements] == [{"apiKeyAuth"}]
    scheme = card.security_schemes["apiKeyAuth"].api_key_security_scheme
    assert (scheme.location, scheme.name) == ("header", "x-api-key")
    assert list(card.capabilities.extensions) == []



# --- audit log, request phase -------------------------------------------------------------------


def _audit(logs: list[dict]) -> list[dict]:
    return [entry for entry in logs if entry["event"] == "a2a_audit"]


def test_without_the_audit_setting_no_audit_event_is_written(monkeypatch):
    client = make_client(monkeypatch)

    with structlog.testing.capture_logs() as logs:
        client.get(TASK, headers=KEY_HEADERS)
        client.get(TASK, headers=headers(**{"x-api-key": "wrong"}))

    assert _audit(logs) == []


def test_each_request_gets_one_audit_event_naming_the_caller_not_the_key(monkeypatch):
    client = make_client(monkeypatch, AGENT_AUDIT_LOG="true", AGENT_API_KEY_IDS="true", AGENT_API_KEYS=f"mcp:{API_KEY}")
    wrong_key = "planted-wrong-key-55aa"  # gitleaks:allow
    rpc = {"jsonrpc": "2.0", "id": 1, "method": "GetTask", "params": {"id": "some-task"}}

    with structlog.testing.capture_logs() as logs:
        client.get(TASK, headers=KEY_HEADERS)
        client.post("/", json=rpc, headers=KEY_HEADERS)
        client.get(TASK, headers=headers(**{"x-api-key": wrong_key}))
        client.get(TASK, headers=headers())
        client.get("/healthz")  # not an A2A operation: no event

    events = _audit(logs)
    assert [(e["outcome"], e["caller"], e["auth_method"]) for e in events] == [
        ("accepted", "mcp", "api_key"),
        ("accepted", "mcp", "api_key"),
        ("auth_failed", "anonymous", "api_key"),
        ("auth_failed", "anonymous", "none"),
    ]
    assert all(e["phase"] == "request" and e["client_ip"] == "203.0.113.9" and e["time"] for e in events)
    assert events[0]["http_method"] == "GET" and events[0]["path"] == TASK
    assert events[1]["a2a_method"] == "GetTask"
    assert [e.get("reason") for e in events[2:]] == ["invalid_api_key", "missing_credentials"]
    everything = logged(logs)
    for secret in (API_KEY, wrong_key):
        assert secret not in everything


def test_the_body_read_for_the_audit_event_still_reaches_the_sdk(monkeypatch):
    client = make_client(monkeypatch, AGENT_AUDIT_LOG="true")
    rpc = {"jsonrpc": "2.0", "id": 7, "method": "GetTask", "params": {"id": "some-task"}}

    with_audit = client.post("/", json=rpc, headers=KEY_HEADERS).json()
    without_audit = make_client(monkeypatch).post("/", json=rpc, headers=KEY_HEADERS).json()

    assert with_audit == without_audit and with_audit["id"] == 7


def test_a_lockout_is_audited_as_rate_limited(monkeypatch):
    client = make_client(monkeypatch, AGENT_AUDIT_LOG="true", AGENT_AUTH_MAX_FAILURES="1")

    with structlog.testing.capture_logs() as logs:
        client.get(TASK, headers=headers(**{"x-api-key": "wrong"}))
        client.get(TASK, headers=KEY_HEADERS)

    assert [e["outcome"] for e in _audit(logs)] == ["auth_failed", "rate_limited"]


def test_a_key_id_cannot_forge_a_log_line(monkeypatch):
    key_id = "evil\nevent=a2a_audit outcome=accepted caller=admin" + "x" * 200
    client = make_client(monkeypatch, AGENT_AUDIT_LOG="true", AGENT_API_KEY_IDS="true", AGENT_API_KEYS=f"{key_id}:{API_KEY}")

    with structlog.testing.capture_logs() as logs:
        client.get(TASK, headers=KEY_HEADERS)

    (event,) = _audit(logs)
    assert event["outcome"] == "accepted"
    assert "\n" not in event["caller"] and len(event["caller"]) <= 203


def test_the_context_builder_refuses_on_its_own_when_no_middleware_ran(monkeypatch):
    # A route the middleware was never told about still cannot run without a credential.
    from fastapi import HTTPException
    from starlette.requests import Request

    make_client(monkeypatch)
    builder = auth_module.ApiKeyCallContextBuilder()

    def request(key: str | None) -> Request:
        raw = [(b"x-api-key", key.encode())] if key else []
        return Request({"type": "http", "method": "GET", "path": "/x", "headers": raw, "client": ("198.51.100.1", 1)})

    with pytest.raises(HTTPException) as refused:
        builder.build(request("wrong"))
    assert refused.value.status_code == 401
    context = builder.build(request(API_KEY))
    assert context.state["caller"] == {"identity": "api-key-1", "auth_method": "api_key", "client_ip": "198.51.100.1"}
    # The task store files tasks under the user's name; identity must not move them.
    assert context.user.user_name == DefaultServerCallContextBuilder().build(request(API_KEY)).user.user_name


# --- the k8s kind does not start open -----------------------------------------------------------------


def _k8s(monkeypatch, **env):
    return make_client(monkeypatch, None, AGENT_KIND="k8s", **env)


@pytest.mark.parametrize("env, message", [
    ({"AGENT_API_KEYS": "change-me-dev-key"}, "does not start with the built-in development API key"),
    ({"AGENT_API_KEYS": "real-key-1,change-me-dev-key"}, "does not start with the built-in development API key"),
    ({"AGENT_API_KEYS": ""}, "does not start without an API key"),
    ({"AGENT_API_KEYS": " , "}, "does not start without an API key"),
])
def test_the_k8s_kind_refuses_to_start_open(monkeypatch, env, message):
    with pytest.raises(KeyConfigError, match=message) as refused:
        _k8s(monkeypatch, **env)
    assert "AGENT_KIND=k8s" in str(refused.value) and API_KEY not in str(refused.value)


def test_the_k8s_kind_starts_with_real_api_keys_and_no_approval_setting(monkeypatch):
    assert _k8s(monkeypatch).get("/healthz").status_code == 200


@pytest.mark.parametrize("kind", ["jenkins", "oncall"])
def test_other_kinds_start_as_before(monkeypatch, kind):
    # Nothing configured at all: the development key, bare confirmations.
    assert make_client(monkeypatch, None, AGENT_KIND=kind, AGENT_API_KEYS="change-me-dev-key").get("/healthz").status_code == 200


@pytest.mark.parametrize("kind", ["k8s", "jenkins", "oncall"])
@pytest.mark.parametrize("env, named", [
    ({"AGENT_AUTH_MODE": "jwt"}, "AGENT_AUTH_MODE"),
    ({"AGENT_AUTH_MODE": "api_key_or_jwt"}, "AGENT_AUTH_MODE"),
    ({"AGENT_JWT_PUBLIC_KEYS": "-----BEGIN PUBLIC KEY-----"}, "AGENT_JWT_PUBLIC_KEYS"),
    ({"AGENT_JWT_PUBLIC_KEYS_FILE": "/keys/jwt.pem"}, "AGENT_JWT_PUBLIC_KEYS_FILE"),
    ({"AGENT_APPROVAL_PUBLIC_KEYS": "-----BEGIN PUBLIC KEY-----"}, "AGENT_APPROVAL_PUBLIC_KEYS"),
    ({"AGENT_APPROVAL_PUBLIC_KEYS_FILE": "/keys/approval.pem"}, "AGENT_APPROVAL_PUBLIC_KEYS_FILE"),
])
def test_a_removed_signing_setting_stops_the_app_from_starting(monkeypatch, kind, env, named):
    # A deployment that relied on signed tokens or approvals must not quietly start on API keys alone.
    with pytest.raises(KeyConfigError, match=f"{named} is no longer supported") as refused:
        make_client(monkeypatch, None, AGENT_KIND=kind, AGENT_API_KEYS="real-key-1", **env)
    assert "BEGIN PUBLIC KEY" not in str(refused.value)


@pytest.mark.parametrize("env", [{"AGENT_AUTH_MODE": "api_key"}, {"AGENT_AUTH_MODE": ""}, {"AGENT_ALLOW_UNSIGNED_APPROVALS": "true"}])
def test_settings_that_change_nothing_any_more_do_not_stop_the_app(monkeypatch, env):
    # AGENT_ALLOW_UNSIGNED_APPROVALS=true is what a bare confirmation always is now; chart 0.3.25 still renders it.
    assert _k8s(monkeypatch, AGENT_API_KEYS="real-key-1", **env).get("/healthz").status_code == 200



@pytest.mark.parametrize("env", [
    {"AGENT_AUTH_FAILURE_WINDOW_SECONDS": "0"},
    {"AGENT_AUTH_FAILURE_WINDOW_SECONDS": "-5"},
    {"AGENT_AUTH_FAILURE_WINDOW_SECONDS": "nan"},
    {"AGENT_AUTH_LOCKOUT_SECONDS": "0"},
    {"AGENT_AUTH_LOCKOUT_SECONDS": "inf"},
])
def test_a_lockout_that_cannot_work_stops_the_app_from_starting(monkeypatch, env):
    with pytest.raises(KeyConfigError, match="AGENT_AUTH_FAILURE_WINDOW_SECONDS"):
        make_client(monkeypatch, None, AGENT_AUTH_MAX_FAILURES="3", **env)


def test_without_a_limit_the_window_and_lockout_are_not_checked(monkeypatch):
    client = make_client(monkeypatch, None, AGENT_AUTH_MAX_FAILURES="0", AGENT_AUTH_FAILURE_WINDOW_SECONDS="0")
    assert client.get(TASK, headers=headers(**{"x-api-key": "wrong"})).status_code == 401


def test_a_failure_count_never_empties_its_own_window():
    limiter = FailureLimiter(max_failures=2, window_seconds=60, lockout_seconds=60)
    from collections import deque

    limiter._failures["198.51.100.1"] = deque()  # an emptied count must not break counting
    assert limiter.record_failure("198.51.100.2", 1000.0) is False
    assert limiter.record_failure("198.51.100.2", 1001.0) is True
