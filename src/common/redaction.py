"""Masks credentials in free text that leaves this agent: a provider's error
message, a failed command's stderr, a step's failure reason on a trace span.

Every pattern runs in time linear in the length of the text (`tracing.truncate` scrubs whole prompts before it
cuts them): a run is entered only at its first character, and repeats that need no backtracking are possessive.
"""

import re

# A provider's error text can quote the key it was sent: OpenAI's 401 says "Incorrect API key
# provided: sk-proj-****abcd", first and last characters intact. Masked or not, it has no business in
# a failure reason, which reaches the `respond` step's prompt, the caller's reply and Temporal's history.
# "api key provided: X" / "api_key=X", where X looks like a key (has a digit or a mask), not a word. The look
# for the digit stops after 256 characters, so a long run of "api_key=api_key=..." is not rescanned from each
# occurrence to its end; a longer value with its first digit further in is taken by `_KEY_ECHO_LONG`.
_KEY_ECHO = re.compile(r"(?i)(api[ _-]?key\b[^:=\n]{0,30}[:=]\s*+['\"]?)(?=[^\s'\",0-9*]{0,256}+[0-9*])[^\s'\",]{6,}+")
_KEY_ECHO_LONG = re.compile(r"(?i)(api[ _-]?key\b[^:=\n]{0,30}[:=]\s*+['\"]?)([^\s'\",]{257,}+)")
_KEY_LIKE = re.compile(
    r"\b(?:sk|pk|rk)-[A-Za-z0-9_*.\-]{4,}"  # OpenAI, Anthropic and look-alikes
    r"|\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{10,}"  # Stripe
    r"|\bAIza[A-Za-z0-9_*\-]{8,}"  # Google
    r"|\bgsk_[A-Za-z0-9_*]{8,}"  # Groq
    r"|\bgh[pousr]_[A-Za-z0-9]{20,}|\bgithub_pat_[A-Za-z0-9_]{20,}"  # GitHub tokens
    r"|\bgl(?:pat|dt|rt)-[A-Za-z0-9_\-]{20,}"  # GitLab
    r"|\bxox[abprs]-[A-Za-z0-9-]{10,}"  # Slack
    r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"  # AWS access key id
    r"|\bdckr_pat_[A-Za-z0-9_\-]{10,}|\bnpm_[A-Za-z0-9]{36}|\bhv[sbr]\.[A-Za-z0-9_\-]{20,}"  # Docker Hub, npm, Vault
    r"|\beyJ[A-Za-z0-9_-]{5,}+\.[A-Za-z0-9_-]{5,}+\.[A-Za-z0-9_-]*+"  # JWT
    r"|(?i:\bbearer\s++)[A-Za-z0-9._~+/=*\-]{8,}"
    r"|\b[0-9a-fA-F]{32,}+\b"  # Azure OpenAI and other bare hex keys
)
# Credentials in a URL, as in a failed `git clone https://x-access-token:<pat>@github.com/...`. The first pass takes
# the userinfo to the first "@", with the scheme starting where `\b[a-z]` first holds in its run: the run is entered
# once, at its first character, and the atomic group settles on the first such letter, so a run that does not end
# in "://" is scanned once, not once per "." or "-" in it. After the key patterns, the second pass takes the
# userinfo on to the last "@" before the host, the rest of a password that holds one (`u:p@ss@host`).
_URL_USERINFO = re.compile(
    r"(?i)(?<![a-z0-9+.\-])((?:(?<!\w)(?=[a-z])|(?>[a-z0-9+.\-]*?[+.\-](?=[a-z])))[a-z][a-z0-9+.\-]*+://)[^/\s@]++@"
)
_URL_USERINFO_TO_LAST_AT = re.compile(r"(?i)(?<![a-z0-9+.\-])([0-9+.\-]*+[a-z][a-z0-9+.\-]*+://)(?:[^/\s@]*+@){2,}+")
# A Slack webhook URL is its own credential.
_WEBHOOK_PATH = re.compile(r"(?i)(\bhooks\.slack\.com/(?:services|workflows|triggers)/)[A-Za-z0-9/_-]++")
_PEM_BEGIN = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----")
_PEM_END = re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----")
# The credentials after an HTTP authentication scheme other than bearer. A digit, "=" or, right after the header's name, a
# capital inside a word tells them from prose ("basic authentication failed").
_AUTH_CREDENTIALS = re.compile(
    r"((?i:\bauthorization[\"']?\s*+[:=]\s*+[\"']?(?:basic|token|negotiate|ntlm|apikey)\s++))"
    r"(?=[A-Za-z0-9._~+/\-]*?(?:[0-9=]|[a-z][A-Z]))[A-Za-z0-9._~+/=\-]{8,}+"
    r"|((?i:\bbasic\s++))(?=[A-Za-z+/]*+[0-9=])[A-Za-z0-9+/=]{8,}+"
)
# `password=X`, `"client_secret": "X"`, `DB_TOKEN: X`, `token := X` where X is at least 8 characters. Masked, but for what
# `_readable` knows to be something else.
_SECRET_WORD = r"(?:password|passwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|authorization)"
_KEY_VALUE = re.compile(
    rf"(?i)(?P<head>(?<![\w.-])[\"']?(?P<name>(?=[\w.-]*?{_SECRET_WORD})[\w.-]++)[\"']?\s*+"
    r"(?::=(?=\s)|=>(?=\s)|[:=])\s*+(?P<quote>[\"']?+))"
    r"(?!\[REDACTED\])(?P<value>[^\s\"',;&}\]]{8,}+)"
)
# `secretName`, `secretKeyRef`, `token_file`, `TOKEN_URL`: the value says where a credential is. It is shown when it is written
# as such: an object name, a path or a URL in lower case. What follows "?" or "#" stays masked.
_REFERENCE_NAME = re.compile(
    rf"(?i).*{_SECRET_WORD}[_-]?(?:key[_-]?)?(?:(?P<object>name|ref)|(?P<path>file|path)|(?P<url>url|uri|endpoint))"
)
_PATH = r"(?:/[a-z0-9._-]+)+/?"
_REFERENCE_VALUE = {
    "object": re.compile(r"(?P<shown>(?:[a-z]+|[a-z0-9]+(?:[.-][a-z0-9]+)+)[.:)]?)(?P<rest>)"),
    "path": re.compile(rf"(?P<shown>[.~]?{_PATH}[:)]?)(?P<rest>[?#].*)?"),
    "url": re.compile(rf"(?P<shown>https?://[a-z0-9.-]+(?::\d+)?(?:{_PATH}|/)?[:)]?)(?P<rest>[?#].*)?"),
}
# Letters and digits mixed at this length are a key or an id, also inside a path.
_RANDOM = re.compile(r"(?=[a-z]*\d)(?=\d*[a-z])[a-z0-9]{12,}")
# `tests/test_token.py::TestRefresh::test_expired[param]`, without the parameter.
_TEST_FILE = re.compile(r"(?:test_[\w-]*|[\w-]*_test)\.py")
_TEST_ID = re.compile(r"(?P<shown>:[Tt]est\w*(?:::[Tt]est\w*)*[.:)]?)(?P<rest>\[.*)?")
# Source code: `getToken(request.headers)`, `base64.b64encode(raw)`, `os.environ[`, `settings.db_password`, `Optional[str`.
# Only with a function, an object or a type that code has and a password does not, and never with a digit in what is passed.
_CODE_OBJECT = r"(?:self|this|config|settings|request|req|ctx|os|process\.env|base64|jwt|json|hashlib|crypto)"
_CODE = re.compile(
    rf"(?:(?:get|read|load|fetch|create|generate|parse|decode|encode|decrypt)[A-Za-z_]*(?i:{_SECRET_WORD})[A-Za-z_]*"
    rf"|{_CODE_OBJECT}\.[a-z][A-Za-z0-9_]*)\([A-Za-z_.()]*:?"
    r"|os\.environ(?:\[|\.get\()"
    r"|process\.env\.[A-Z_]+[.:)]?"
    rf"|{_CODE_OBJECT}\.[A-Za-z_]*(?i:{_SECRET_WORD})[A-Za-z_]*[.:)]?"
    r"|(?:Optional\[|Option<|Vec<)(?:str|bytes|String|SecretStr)[\[<>]*"
)
# What is said about an object, a field or a test in place of a value: `db-token: CrashLoopBackOff`, `password: required`.
_STATUS = frozenset(
    "crashloopbackoff imagepullbackoff errimagepull errimageneverpull invalidimagename createcontainerconfigerror"
    " createcontainererror runcontainererror containercreating podinitializing containersnotready oomkilled completed succeeded"
    " terminating terminated unschedulable failedscheduling failedmount unhealthy evicted progressing progressdeadlineexceeded"
    " deadlineexceeded backofflimitexceeded minimumreplicasunavailable newreplicasetavailable"
    " required missing expired invalid incorrect undefined expected unexpected disabled enabled forbidden unauthorized"
    " unavailable not_found assertionerror keyerror valueerror typeerror attributeerror".split()
)
_LONGEST_READABLE = 200
_REDACTED = "[REDACTED]"


def _key_echo(m: re.Match) -> str:
    return f"{m.group(1)}{_REDACTED}" if any(c.isdigit() or c == "*" for c in m.group(2)) else m.group(0)


def _readable(name: str, value: str, quoted: bool) -> str | None:
    """What to show of a value written after a name that holds a secret word, or None when it may be a credential: a value
    that could be either is masked."""
    if value.isdigit():  # `max_tokens=16000000`
        return value
    if len(value) > _LONGEST_READABLE:
        return None
    if value.lower().removesuffix(".").removesuffix(":").removesuffix(")") in _STATUS:
        return value
    if not quoted and _CODE.fullmatch(value):
        return value
    written = None
    if _TEST_FILE.fullmatch(name):
        written = _TEST_ID.fullmatch(value)
    elif reference := _REFERENCE_NAME.fullmatch(name):
        written = _REFERENCE_VALUE[reference.lastgroup].fullmatch(value)
        if written and _RANDOM.search(written["shown"]):
            return None
    if written is None:
        return None
    rest = written["rest"] or ""
    # A rest that is masked already keeps its mask.
    return written["shown"] + (rest if rest[1:].startswith(_REDACTED[:-1]) or not rest else rest[0] + _REDACTED)


def _key_value(m: re.Match) -> str:
    shown = _readable(m["name"], m["value"], bool(m["quote"]))
    return f"{m['head']}{_REDACTED if shown is None else shown}"


def _scrub_pem(text: str) -> str:
    """A private key from BEGIN to the first END after it, or to the end of the text when it was cut."""
    if "PRIVATE KEY" not in text:
        return text
    out, pos = [], 0
    while (begin := _PEM_BEGIN.search(text, pos)) is not None:
        out += [text[pos : begin.start()], _REDACTED]
        end = _PEM_END.search(text, begin.end())
        pos = end.end() if end else len(text)
    return "".join(out) + text[pos:]


def redact_secrets(text: str) -> str:
    text = _scrub_pem(text)
    text = _URL_USERINFO.sub(lambda m: f"{m.group(1)}{_REDACTED}@", text)
    text = _WEBHOOK_PATH.sub(lambda m: f"{m.group(1)}{_REDACTED}", text)
    text = _KEY_ECHO_LONG.sub(_key_echo, _KEY_ECHO.sub(lambda m: f"{m.group(1)}{_REDACTED}", text))
    text = _KEY_LIKE.sub(_REDACTED, text)
    text = _AUTH_CREDENTIALS.sub(lambda m: f"{m.group(1) or m.group(2)}{_REDACTED}", text)
    text = _URL_USERINFO_TO_LAST_AT.sub(lambda m: f"{m.group(1)}{_REDACTED}@", text)
    return _KEY_VALUE.sub(_key_value, text)
