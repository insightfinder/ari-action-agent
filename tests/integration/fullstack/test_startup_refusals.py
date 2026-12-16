"""A control that is turned on but cannot work stops the API at start-up instead of running open (DEVELOPER_GUIDE
section 11): the real process is started with each such configuration and must exit without ever serving."""

import httpx
import pytest

pytestmark = pytest.mark.fullstack


CASES = {
    # The public development key beside any entry-security setting.
    "dev_key_with_audit_on": (lambda f, c: {"AGENT_AUDIT_LOG": "true"}, "development API key"),
    "dev_key_with_writes_switch": (lambda f, c: {"AGENT_WRITES_SWITCH_FILE": str(f / "switch")}, "development API key"),
    "dev_key_with_lockout": (lambda f, c: {"AGENT_AUTH_MAX_FAILURES": "5"}, "development API key"),
    "dev_key_with_trusted_proxies": (lambda f, c: {"AGENT_TRUSTED_PROXY_CIDRS": "10.0.0.0/8"}, "development API key"),
    # Half-configured or self-defeating controls.
    "lockout_without_a_window": (lambda f, c: {"AGENT_API_KEYS": c, "AGENT_AUTH_MAX_FAILURES": "3", "AGENT_AUTH_FAILURE_WINDOW_SECONDS": "0"}, "AGENT_AUTH_FAILURE_WINDOW_SECONDS"),
    "payload_encryption_key_missing": (lambda f, c: {"AGENT_API_KEYS": c, "TEMPORAL_PAYLOAD_ENCRYPTION_KEY": ""}, "TEMPORAL_PAYLOAD_ENCRYPTION_KEY"),
    # The k8s kind has no unconfigured mode.
    "k8s_dev_key_with_nothing_else_set": (lambda f, c: {}, "does not start with the built-in development API key"),
    "k8s_dev_key_named_among_real_ones": (lambda f, c: {"AGENT_API_KEYS": f"{c},change-me-dev-key"}, "does not start with the built-in development API key"),
    "k8s_no_api_key": (lambda f, c: {"AGENT_API_KEYS": ""}, "does not start without an API key"),
}


@pytest.mark.parametrize("case", sorted(CASES))
def test_a_control_that_cannot_work_stops_the_api(case, apis, tmp_path, canaries):
    make, message = CASES[case]
    api = apis.make(f"refuse-{case}", make(tmp_path, canaries.values["api_key"]))
    code, log = api.start_expecting_refusal()
    assert code is not None, f"{case}: the API served /healthz instead of refusing to start"
    assert code != 0
    assert message in log, f"{case}: the start-up error does not say why (looked for {message!r} in {api.log_path})"
    assert not canaries.find(log), f"{case}: start-up log holds {canaries.find(log)}"


def test_the_k8s_kind_starts_with_real_api_keys_and_no_approval_setting(apis, canaries):
    api = apis.make("start-with-keys-only", {"AGENT_API_KEYS": canaries.values["api_key"]}).start()
    try:
        assert httpx.get(f"{api.url}/healthz", timeout=10).status_code == 200
    finally:
        api.stop()
