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
# `password=X`, `"client_secret": "X"`, `DB_TOKEN: X` where X is at least 8 characters and not only digits, so
# `max_tokens=4096` stays readable in a failure reason.
_SECRET_WORD = r"(?:password|passwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|authorization)"
_KEY_VALUE = re.compile(
    rf"(?i)((?<![\w.-])[\"']?(?=[\w.-]*?{_SECRET_WORD})[\w.-]++[\"']?\s*+[:=]\s*+[\"']?+)(?!\[REDACTED\])([^\s\"',;&}}\]]{{8,}}+)"
)
_REDACTED = "[REDACTED]"


def _key_echo(m: re.Match) -> str:
    return f"{m.group(1)}{_REDACTED}" if any(c.isdigit() or c == "*" for c in m.group(2)) else m.group(0)


def _key_value(m: re.Match) -> str:
    return m.group(0) if m.group(2).isdigit() else f"{m.group(1)}{_REDACTED}"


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
    text = _URL_USERINFO_TO_LAST_AT.sub(lambda m: f"{m.group(1)}{_REDACTED}@", text)
    return _KEY_VALUE.sub(_key_value, text)
