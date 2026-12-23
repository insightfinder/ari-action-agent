import pytest

from common.redaction import redact_secrets


def test_keys_tokens_and_url_credentials_are_masked():
    text = ("Incorrect API key provided: sk-proj-****abcd. "
            "token ghp_abcdefghijklmnopqrstuvwxyz0123 and github_pat_11ABCDEFG0123456789_abcdefghij "
            "cloning https://x-access-token:secret-pat@github.com/acme/app.git")
    redacted = redact_secrets(text)
    for secret in ("sk-proj", "ghp_", "github_pat_", "secret-pat", "x-access-token"):
        assert secret not in redacted
    assert "https://[REDACTED]@github.com/acme/app.git" in redacted


def test_plain_text_is_left_alone():
    text = "exit 1: tests failed in https://github.com/acme/app (3 of 120)"
    assert redact_secrets(text) == text


# Where a value could be a credential or something else, it is masked: `password: correcthorsebattery`, `tokenizer: claude-haiku`.
@pytest.mark.parametrize("text", [
    "password=hunter2pwd", "password: hunter2pwd", "password: correcthorsebattery", "password: correct.horse.battery",
    "password=P4ss(word1", "password=Abc(123xyz", "password: Hunter-Two-Three",
    "DB_PASSWORD_PROD=correcthorsebattery", "password1=correcthorse", "passwordValue: correcthorse",
    "SECRET_KEY=django-insecure-abc", "SECRET_KEY_BASE: abcdefghij", '"client_secret": "abCdefGhij"',
    "db.password=Zq7vLm2x", "spring.datasource.password=Zq7vLm2xWk", "x-api-key: abcdefghijkl",
    "token := x9Kd72ncks", "token => x9Kd72ncks",
    # The name of an object that holds a secret word, with anything but a status.
    "db-token: x9Kd72ncks", "external-secrets: x9Kd72ncks", "tokens=x9Kd72ncks", "imagePullSecrets: horse-production not found",
    "external-secrets: horse-7d9f5c6b8-x2x4z restarted 3 times", "external-secrets: v0.10.4-horse is not installed",  # gitleaks:allow
    "tokenizer: horse-haiku", "password: $" + "{HORSE_PASSWORD}", "Token::horse(input) failed", "PASSWORD=$UPERHORSE",
    # Almost a status, a call or a reference.
    "password=horseexpired", "password=Expired!horse", "password=Horse(2026)", "password=getHorse(quick)", "password=horse(battery)",
    'password = "getHorseToken(request)"', "password=config.horses", "passwordRef: x9Kd72ncks", "secret_name=x9kd72ncks",
    "token_file=horse/battery", "token_file: /run/x9kd72ncks4a", "TOKEN_URL=https://h.example.com/x9kd72ncks4a",
    "TOKEN_URL=https://auth.example.com/oauth/token?client_secret=x9Kd72ncks", "PASSWORD_URL=https://h/x?password=x9Kd72ncks",
    "SECRET_PATH=/v1/kv?token=x9Kd72ncks", "tests/test_token.py::test_login[x9Kd72ncks] failed", "token.py::x9Kd72ncks",
    # HTTP credentials of any scheme.
    "curl: Authorization: Basic dXNlcjpwYXNzd29yZDEyMw==", '{"Authorization": "Basic Zq7vLmxWkCanary"}',
    "proxy-authorization: Basic YWRtaW46YWRtaW4=", "Authorization: Token abcdef123456", "sent basic dXNlcjpwYXNz1A== to the proxy",
])
def test_values_that_may_be_credentials_are_masked(text):
    redacted = redact_secrets(text)
    assert "[REDACTED]" in redacted
    for secret in ("hunter2", "horse", "P4ss", "123xyz", "Hunter", "django", "cdef", "Zq7", "x9kd", "dXNl", "YWRt"):
        assert secret.lower() not in redacted.lower()


# A name that holds a secret word, however it goes on, in every notation, with every kind of value a credential has.
_SECRET_NAMES = (
    "password DB_PASSWORD passwords token tokens TOKEN_PROD token.prod secret client_secret secretkey secret-key SECRET_KEY_BASE apikeys"
    " api_key API-KEY-PROD x-api-key password2 PASSWORD_1 tokenValue secret_id db.password-prod AWS_SECRET_ACCESS_KEY private_key"
    " external-secrets tokenizer Authorization").split()
_NAMES_OF_A_PLACE = "secretName secretKeyRef token_file SECRET_PATH TOKEN_URL test_token.py".split()
_CREDENTIALS_AS_A_PLACE = [
    "kJhGfDsAqWeRtYuIoPzX", "Zk3v9QpLm2xT8rB", "hunter2pwd", "9f86d081884c7d65", "aGVsbG8gd29ybGQ=", "/AbCdEf/GhIjKlMn+q", "Hunter-Two-Three",
    "3f2a9c1e-7b4d-4c2a-9e1f-0a2b3c4d5e6f", "Passw0rd(2026)", "Winter(is)coming", "$UPERSECRET", "$2b$12$abcdefghijkl", "Expired!Passw0rd",
    "s3cr3tV@lue", "admin:changeme", "dragon/monkey/tiger", "required_2026"]
_CREDENTIALS = _CREDENTIALS_AS_A_PLACE + [
    "correcthorsebatterystaple", "correct-horse-battery", "correct.horse.battery", "swordfishexpired", "notrequired", "config.production",
    "/abc/defghij", "https://h.example.com/correcthorse"]
_NOTATIONS = [
    "{}={}", "export {}={}", "  {}: {}", '{}: "{}"', '{{"{}": "{}"}}', "{} = {}", "{} = '{}'", "{} := {}", "{}:={}", "{} => {}", "> {}: {}\r\n",
    "run --{}={} --dry-run", "GET /login?{}={}&page=1", "ERROR auth: {}: {}: rejected", "{}::{}"]


@pytest.mark.parametrize("notation", _NOTATIONS)
def test_a_credential_is_masked_whatever_its_name_and_its_notation(notation):
    shapes = [(n, v) for n in _SECRET_NAMES for v in _CREDENTIALS] + [(n, v) for n in _NAMES_OF_A_PLACE for v in _CREDENTIALS_AS_A_PLACE]
    shown = [text for name, value in shapes if value in redact_secrets(text := notation.format(name, value))]
    assert shown == []


@pytest.mark.parametrize("text,redacted", [
    ("TOKEN_URL=https://auth.example.com/oauth/token?client_secret=x9Kd72ncks&scope=a",
     "TOKEN_URL=https://auth.example.com/oauth/token?[REDACTED]&scope=a"),
    ("SECRET_PATH=/v1/kv?token=x9Kd72ncks", "SECRET_PATH=/v1/kv?[REDACTED]"),
    ("FAILED tests/test_token.py::test_login[x9Kd72ncks] - KeyError", "FAILED tests/test_token.py::test_login[[REDACTED]] - KeyError"),
])
def test_a_place_is_shown_without_what_it_is_called_with(text, redacted):
    assert redact_secrets(text) == redacted
    assert redact_secrets(redacted) == redacted


# What a build, a test run or Kubernetes says about things that have a secret word in their name.
@pytest.mark.parametrize("text", [
    "FAILED tests/test_token.py::test_refresh_expired - AssertionError: 401 != 200",
    "FAILED tests/test_token.py::TestRefresh::test_2fa_code1 - KeyError",
    "src/auth/session.ts:14:9 - error TS2322\n14   const token = getToken(request.headers);",
    "[ERROR] AuthFilter.java:[17,32] cannot find symbol\n  String secret = config.getSecretName();",
    '  File "app/auth.py", line 12\n    password = settings.db_password', 'self.api_key = os.environ["LLM_API_KEY"]',
    "token = base64.b64encode(raw)", "token = jwt.encode(payload, key)", "{token: config.authToken}",
    "def login(user: str, password: Optional[str] = None):", "let secret: Vec<String> = vec![];",
    "token_file: /var/run/secrets/kubernetes.io/serviceaccount/token",
    "external-secrets/external-secrets-webhook: CrashLoopBackOff, 0 of 1 ready", "external-secrets: progressDeadlineExceeded",
    'User "x" cannot get resource "secrets": forbidden by RBAC', "db-token: ImagePullBackOff", "token-review: unavailable",
    "secretName: checkout-tls-v2cert does not exist in namespace shop", "secretKeyRef: checkout-db",
    "TOKEN_URL=https://auth.example.com/oauth/token",
    "password: required", "unexpected token: expected expression", "max_tokens: 16000000 > 4096",
    "basic authentication failed", "authorization: basic credentials rejected", "a basic livenessProbe",
])
def test_code_test_names_and_status_lines_stay_readable(text):
    assert redact_secrets(text) == text


def test_the_failure_a_verification_reports_still_names_the_test():
    failure = "FAILED tests/test_token.py::test_refresh - password=hunter2pwd rejected\nRESULT: FAIL"
    assert redact_secrets(failure) == "FAILED tests/test_token.py::test_refresh - password=[REDACTED] rejected\nRESULT: FAIL"
