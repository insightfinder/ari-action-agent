"""A control that is turned on but cannot work stops the API at start-up instead of running open (DEVELOPER_GUIDE
section 11): the real process is started with each such configuration and must exit without ever serving."""

import pytest

from .conftest import JWT_AUDIENCE, JWT_ISSUER
from .helpers import KeyPair

pytestmark = pytest.mark.fullstack


@pytest.fixture
def key_files(tmp_path, request_key, approval_key):
    request_key.write_public(tmp_path / "request.pem")
    approval_key.write_public(tmp_path / "approval.pem")
    (tmp_path / "empty.pem").write_text("")
    return tmp_path


def _jwt(key_files, **extra) -> dict:
    return {"AGENT_AUTH_MODE": "jwt", "AGENT_JWT_PUBLIC_KEYS_FILE": str(key_files / "request.pem"), "AGENT_JWT_ISSUERS": JWT_ISSUER,
            "AGENT_JWT_AUDIENCE": JWT_AUDIENCE, **extra}


CASES = {
    # The public development key beside any entry-security setting.
    "dev_key_with_audit_on": (lambda f, c: {"AGENT_AUDIT_LOG": "true"}, "development API key"),
    "dev_key_named_with_approvals_on": (lambda f, c: {"AGENT_API_KEYS": "change-me-dev-key", "AGENT_APPROVAL_PUBLIC_KEYS_FILE": str(f / "approval.pem")}, "development API key"),
    "dev_key_with_writes_switch": (lambda f, c: {"AGENT_WRITES_SWITCH_FILE": str(f / "switch")}, "development API key"),
    "dev_key_with_lockout": (lambda f, c: {"AGENT_AUTH_MAX_FAILURES": "5"}, "development API key"),
    "dev_key_in_api_key_or_jwt_mode": (lambda f, c: {**_jwt(f), "AGENT_AUTH_MODE": "api_key_or_jwt"}, "development API key"),
    # Half-configured or self-defeating controls.
    "same_key_for_requests_and_approvals": (
        lambda f, c: _jwt(f, AGENT_APPROVAL_PUBLIC_KEYS_FILE=str(f / "request.pem")), "share a key"),
    "jwt_mode_without_issuers": (lambda f, c: _jwt(f, AGENT_JWT_ISSUERS=""), "AGENT_JWT_ISSUERS is empty"),
    "jwt_mode_with_the_default_audience": (lambda f, c: _jwt(f, AGENT_JWT_AUDIENCE=""), "built-in default"),
    "jwt_mode_without_keys": (lambda f, c: _jwt(f, AGENT_JWT_PUBLIC_KEYS_FILE=str(f / "empty.pem")), "AGENT_JWT_PUBLIC_KEYS"),
    "unknown_auth_mode": (lambda f, c: {"AGENT_API_KEYS": c, "AGENT_ALLOW_UNSIGNED_APPROVALS": "true", "AGENT_AUTH_MODE": "open"}, "AGENT_AUTH_MODE must be"),
    "approval_keys_file_with_no_key": (lambda f, c: {"AGENT_API_KEYS": c, "AGENT_APPROVAL_PUBLIC_KEYS_FILE": str(f / "empty.pem")}, "holds no public key"),
    "approval_keys_file_missing": (lambda f, c: {"AGENT_API_KEYS": c, "AGENT_APPROVAL_PUBLIC_KEYS_FILE": str(f / "absent.pem")}, "AGENT_APPROVAL_PUBLIC_KEYS"),
    "payload_encryption_key_missing": (lambda f, c: {"AGENT_API_KEYS": c, "AGENT_ALLOW_UNSIGNED_APPROVALS": "true", "TEMPORAL_PAYLOAD_ENCRYPTION_KEY": ""}, "TEMPORAL_PAYLOAD_ENCRYPTION_KEY"),
    # The k8s kind has no unconfigured mode.
    "k8s_dev_key_with_nothing_else_set": (lambda f, c: {"AGENT_ALLOW_UNSIGNED_APPROVALS": "true"}, "does not start with the built-in development API key"),
    "k8s_no_api_key": (lambda f, c: {"AGENT_API_KEYS": "", "AGENT_ALLOW_UNSIGNED_APPROVALS": "true"}, "does not start without an API key"),
    "k8s_no_approval_keys_and_no_opt_out": (lambda f, c: {"AGENT_API_KEYS": c}, "does not start without signed approvals"),
}


@pytest.mark.parametrize("case", sorted(CASES))
def test_a_control_that_cannot_work_stops_the_api(case, apis, key_files, canaries):
    make, message = CASES[case]
    api = apis.make(f"refuse-{case}", make(key_files, canaries.values["api_key"]))
    code, log = api.start_expecting_refusal()
    assert code is not None, f"{case}: the API served /healthz instead of refusing to start"
    assert code != 0
    assert message in log, f"{case}: the start-up error does not say why (looked for {message!r} in {api.log_path})"
    assert not canaries.find(log), f"{case}: start-up log holds {canaries.find(log)}"


def test_a_private_key_where_a_public_one_belongs_is_refused_without_echoing_it(apis, tmp_path, canaries):
    from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

    private = KeyPair.generate().private.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode()
    (tmp_path / "approval.pem").write_text(private)
    api = apis.make("refuse-private-key", {"AGENT_API_KEYS": canaries.values["api_key"], "AGENT_APPROVAL_PUBLIC_KEYS_FILE": str(tmp_path / "approval.pem")})
    code, log = api.start_expecting_refusal()
    assert code not in (None, 0)
    body = "".join(private.strip().splitlines()[1:-1])
    assert body[:40] not in log.replace("\n", ""), "the start-up error repeats the private key"
