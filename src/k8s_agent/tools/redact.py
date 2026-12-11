"""The last line of defence against leaking credentials.

The first line is structural: every read in `views.py` keeps only
whitelisted fields, so container `env`/`args`/`command`, annotations such
as `kubectl.kubernetes.io/last-applied-configuration`, and HelmRelease
inline values are never even carried into a result. What is left that can
still hold a secret is free text the cluster hands back verbatim — a
container's log tail, an event message, an API error body, a source URL —
and that is what this module scrubs.

Every capability's return value passes through `redact_obj` before it
becomes a step result, so the shared `respond` step, the published A2A
artifacts and Temporal's history only ever see the scrubbed form.

The patterns are deliberately greedy: a false positive costs a reader one
"[REDACTED]" in a log line, a false negative leaks a credential to a chat
transcript, an LLM provider and a workflow history at once.

Every pattern runs in time linear in the length of the text. Python's `re` retries a pattern from every start
position, so a pattern that opens with a repeated class (a key name of any length, then "password") rescans the
same run from each of its characters: quadratic, minutes on a 500 KB log line or blob. Here a run is entered
only at its first character (a negative lookbehind for the run's own class), repeats that need no backtracking
are possessive, and the two private-key rules that would otherwise walk the same lines again from each line
are plain loops.
"""

import math
import re
from collections import Counter
from typing import Any
from urllib.parse import urlsplit, urlunsplit

REDACTED = "[REDACTED]"

_SECRET_WORD = (
    r"(?:password|passwd|pwd|secret|token|api[_-]?key|apikey|access[_-]?key|private[_-]?key|"
    r"credentials?|authorization|cookie|session[_-]?id|client[_-]?secret|"
    # A kubeconfig's `client-key-data`, an Azure storage `AccountKey`, a Secret's `.dockerconfigjson`, a key's
    # passphrase, a database connection string or DSN (`SENTRY_DSN`, `ConnectionString=`).
    r"client[_-]?key|account[_-]?key|dockerconfigjson|dockercfg|passphrase|connection[_-]?string|dsn)"
)

# -----BEGIN RSA PRIVATE KEY----- and the others, PGP's "PRIVATE KEY BLOCK" too.
_PEM_BEGIN = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----")
_PEM_END = re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----")
# One base64 line of a key body, as the line's whole content.
_PEM_BODY_LINE = re.compile(r"[ \t]*+[A-Za-z0-9+/=]{16,}+[ \t]*+\r?")
_AUTH_HEADER = re.compile(r"(?i)\b(bearer|basic|token)\s++[A-Za-z0-9._~+/=-]{8,}")
# `scheme://user:pass@host`: the scheme is entered at the first character of its run (`1http://` starts at the
# "1", kept as it is). The first pass takes the userinfo to the first "@"; the last pass, after the key patterns
# (which must still see a `password=` behind an earlier "@"), takes it on to the last "@" before the host, so a
# password holding "@" (`postgres://u:p@ss@db`) goes whole.
_URL_USERINFO = re.compile(r"(?<![a-zA-Z0-9+.-])([0-9+.-]*+[a-zA-Z][a-zA-Z0-9+.-]*+://)[^/\s@]++@")
_URL_USERINFO_TO_LAST_AT = re.compile(r"(?<![a-zA-Z0-9+.-])([0-9+.-]*+[a-zA-Z][a-zA-Z0-9+.-]*+://)(?:[^/\s@]*+@){2,}+")
_URL_SECRET_PARAM = re.compile(
    r"(?i)([?&](?:token|access_token|id_token|api[_-]?key|key|sig|signature|password|secret|"
    r"x-amz-signature|x-amz-credential|x-amz-security-token)=)[^&\s\"']+"
)
# A webhook URL is its own credential: whoever has the path can post. The host stays, so a reader sees what it was.
_WEBHOOK_PATH = re.compile(
    r"(?i)(\bhooks\.slack\.com/(?:services|workflows|triggers)/|\bdiscord(?:app)?\.com/api/webhooks/)[A-Za-z0-9/_-]++"
)
_PREFIXED_TOKENS = [
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),  # GitHub
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{10,}"),  # Anthropic
    re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_\-]{16,}"),  # OpenAI and look-alikes
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),  # Slack
    re.compile(r"\bxapp-[A-Za-z0-9-]{10,}"),
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),  # AWS access key id
    re.compile(r"\bAIza[0-9A-Za-z_\-]{35}"),  # Google API key
    re.compile(r"\bya29\.[A-Za-z0-9_\-]{20,}"),  # Google OAuth access token
    re.compile(r"\bdckr_pat_[A-Za-z0-9_\-]{10,}"),  # Docker Hub
    re.compile(r"\bgl(?:pat|dt|rt|ptt|cbt|oas)-[A-Za-z0-9_\-]{20,}"),  # GitLab
    re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{10,}"),  # Stripe secret and restricted keys
    re.compile(r"\bwhsec_[A-Za-z0-9]{20,}"),  # Stripe webhook signing secret
    re.compile(r"\bnpm_[A-Za-z0-9]{36}"),  # npm
    re.compile(r"\bpypi-AgE[A-Za-z0-9_\-]{20,}"),  # PyPI
    re.compile(r"\bhv[sbr]\.[A-Za-z0-9_\-]{20,}"),  # HashiCorp Vault
    re.compile(r"\bSG\.[A-Za-z0-9_\-]{16,}+\.[A-Za-z0-9_\-]{16,}"),  # SendGrid
    re.compile(r"\bSK[0-9a-f]{32}\b"),  # Twilio API key
    # A Docker config JSON, base64-encoded from its start: `{"auths":` as kubectl writes it, and indented by 2 or 4.
    re.compile(r"\b(?:eyJhdXRocyI6|ewogICJhdXRocyI6|ewogICAgImF1dGhz)[A-Za-z0-9+/=]*+"),
]
# Header and payload of a JWT (or a JWE) and its signature; an unsigned token (alg "none") ends at the dot.
_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{5,}+\.[A-Za-z0-9_-]{5,}+\.[A-Za-z0-9_-]*+")
# A key name that holds a secret word, entered at its first character only.
_SECRET_KEY = rf"(?<![\w.-])[\"']?(?=[\w.-]*?{_SECRET_WORD})[\w.-]++[\"']?"
# `password=x`, `"apiKey": "x"`, `DB_PASSWORD: x`, `aws_secret_access_key = x`
_KEY_VALUE = re.compile(rf"(?i)({_SECRET_KEY}\s*+[:=]\s*+[\"']?+)(?!\[REDACTED\])([^\s\"',;&}}\]]++)")
# A value that held a marker (a token shape taken out of its middle) stops at the marker's "]", and `_KEY_VALUE`
# leaves `password=[REDACTED]]-rest-of-the-value`: the rest goes too.
_VALUE_TAIL = r"\[REDACTED\]\]((?:\[REDACTED\]|[^\s\"',;&}\]])++)"
_KEY_VALUE_TAIL = re.compile(rf"(?i)({_SECRET_KEY}\s*+[:=]\s*+[\"']?+){_VALUE_TAIL}")
# A value up to the next blank, quote or separator, a marker in it included; not one that is only the marker.
_VALUE = r"(?!\[REDACTED\](?:[\s\"',;&}\]]|$))((?:\[REDACTED\]|[^\s\"',;&}\]])++)"
# `"password": "correct horse battery"` — a quoted value is taken whole, spaces included.
_KEY_QUOTED_VALUE = re.compile(rf"(?i)({_SECRET_KEY}\s*+[:=]\s*+)([\"'])(?!\[REDACTED\])([^\"'\n]*+)\2")
# A Docker config's `"auth": "dXNlcjpwYXNz"` (base64 of user:password). Only the exact key: "auth" inside
# another word (author, oauth, authMode) names no secret.
_AUTH_KEY_VALUE = re.compile(rf"(?i)((?<![\w.-])[\"']?auth[\"']?\s*+[:=]\s*+[\"']?+){_VALUE}")
# The 40-character secret of an AWS key pair near its name, also where the name and the value are siblings
# (`name: AWS_SECRET_ACCESS_KEY` with `value: ...` on the next line of a manifest, or in the same JSON object).
_AWS_SECRET_NEAR_NAME = re.compile(
    r"(?i)(secret[_-]?access[_-]?key[\s\S]{0,64}?)(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{40}(?![A-Za-z0-9+/=])"
)
# A secret word, up to 24 characters of anything on the same line ("password is", "token for bot:"), then a run
# that is shaped like a credential rather than a word or an object name; `_credential_shaped` decides.
_NEAR_SECRET_WORD = re.compile(
    rf"(?i)({_SECRET_WORD}[^\n]{{0,24}}?)(?<![A-Za-z0-9+/=_-])((?=[A-Za-z+/=_-]*+[0-9])(?=[0-9+/=_-]*+[A-Za-z])[A-Za-z0-9+/=_-]{{16,}}+)"
)
_LOWER_HEX = re.compile(r"[0-9a-f-]++")
_SECRET_KEY_NAME = re.compile(rf"(?i)(?=[\w.-]*?{_SECRET_WORD})[\w.-]*+$")
# Keys that name a secret although they hold no secret word (a Docker config's `auth`).
_SECRET_KEY_NAMES = frozenset({"auth"})

# Next to a secret word, a run counts as a credential when it is at least 16 characters (enforced by the
# pattern), holds a letter and a digit (pattern), and either has an upper-case letter or one of + / = _ (base64,
# base64url, most API keys) or is lower-case hex (a hex key, a hash or a UUID: next to "token" that is the token),
# and its characters carry at least this many bits of Shannon entropy each, which drops repetitive runs such as
# "aaaaaaaa11111111". Object names never qualify (lower-case letters, digits, "-", "." only, so
# `secret "db-credentials-v2" not found` keeps the name), and nothing is redacted for its shape alone, away from
# a secret word: image digests, uids, Git SHAs, sealed operations and their digests must stay readable and
# comparable.
_MIN_BITS_PER_CHAR = 3.0


def _entropy(text: str) -> float:
    counts = Counter(text)
    return -sum(n / len(text) * math.log2(n / len(text)) for n in counts.values())


def _credential_shaped(run: str) -> bool:
    if not (any(c.isupper() for c in run) or any(c in "+/=_" for c in run) or _LOWER_HEX.fullmatch(run)):
        return False
    return _entropy(run) >= _MIN_BITS_PER_CHAR


def _near_secret_word(m: re.Match) -> str:
    return f"{m.group(1)}{REDACTED}" if _credential_shaped(m.group(2)) else m.group(0)


def _scrub_pem(text: str) -> str:
    """Private keys, whole or cut by a log tail.

    A whole block goes, from BEGIN to the first END after it. A BEGIN with no END after it (the rest of the
    text was cut off) takes everything after it. An END whose BEGIN was cut takes the base64 lines right before
    it, and the blanks before the marker on its own line."""
    if "PRIVATE KEY" not in text:
        return text
    out, pos = [], 0
    while (begin := _PEM_BEGIN.search(text, pos)) is not None:
        out += [text[pos : begin.start()], REDACTED]
        end = _PEM_END.search(text, begin.end())
        pos = end.end() if end else len(text)
    text = "".join(out) + text[pos:]

    out, pos = [], 0
    for end in _PEM_END.finditer(text):
        start = end.start()
        while start > pos and text[start - 1] in " \t":
            start -= 1
        # Whole lines before the marker, only when the marker starts its line (after the blanks).
        while start > pos and text[start - 1] == "\n":
            line_start = text.rfind("\n", 0, start - 1) + 1
            if line_start < pos or not _PEM_BODY_LINE.fullmatch(text, line_start, start - 1):
                break
            start = line_start
        out += [text[pos:start], REDACTED]
        pos = end.end()
    return "".join(out) + text[pos:]


def _redact_once(text: str) -> str:
    out = _scrub_pem(text)
    out = _AUTH_HEADER.sub(lambda m: f"{m.group(1)} {REDACTED}", out)
    out = _URL_USERINFO.sub(lambda m: f"{m.group(1)}{REDACTED}@", out)
    out = _URL_SECRET_PARAM.sub(lambda m: f"{m.group(1)}{REDACTED}", out)
    out = _WEBHOOK_PATH.sub(lambda m: f"{m.group(1)}{REDACTED}", out)
    for pattern in _PREFIXED_TOKENS:
        out = pattern.sub(REDACTED, out)
    out = _JWT.sub(REDACTED, out)
    out = _AWS_SECRET_NEAR_NAME.sub(lambda m: f"{m.group(1)}{REDACTED}", out)
    out = _KEY_QUOTED_VALUE.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}{m.group(2)}", out)
    out = _KEY_VALUE.sub(lambda m: f"{m.group(1)}{REDACTED}", out)
    out = _KEY_VALUE_TAIL.sub(lambda m: f"{m.group(1)}{REDACTED}", out)
    out = _AUTH_KEY_VALUE.sub(lambda m: f"{m.group(1)}{REDACTED}", out)
    out = _NEAR_SECRET_WORD.sub(_near_secret_word, out)
    return _URL_USERINFO_TO_LAST_AT.sub(lambda m: f"{m.group(1)}{REDACTED}@", out)


def redact_text(text: str) -> str:
    """Idempotent: scrubbing already-scrubbed text changes nothing (results
    are redacted where they are read and again on the way out). One pass can make the next find more: a run
    replaced by the shorter marker brings the next run into a secret word's window, or a "/" that stopped a
    URL's userinfo goes with the value it was in. So the passes repeat until nothing changes; text with nothing
    to scrub takes one."""
    if not text:
        return text
    out = text
    for _ in range(6):
        scrubbed = _redact_once(out)
        if scrubbed == out:
            break
        out = scrubbed
    return out


def _names_secret(key: str) -> bool:
    return bool(_SECRET_KEY_NAME.match(key)) or key.lower() in _SECRET_KEY_NAMES


# A column header ending in the word "Key" names a secret ("Key", "SSH Key", "Signing Key"), unless the word before
# it says what kind of non-secret key it is. Only for headers: as an object's key, `key` is everywhere in Kubernetes
# (tolerations, label selector expressions, `secretKeyRef.key`) and names no secret there, so `redact_obj` never
# treats it as one. The cost of the trade-off: a column such as "Label Key" outside this list is masked too.
_NOT_SECRET_KEY_QUALIFIERS = frozenset({
    "public", "label", "selector", "taint", "toleration", "annotation", "sort", "partition", "routing", "cache",
    "lookup", "index", "primary", "foreign", "object", "config", "configmap", "field", "map", "group", "idempotency",
})


def names_secret_column(header: str) -> bool:
    """Whether a table column's header (`Password`, `API Key`, `Connection String`, `Key`) names a secret, so
    that every cell under it is masked: a cell is positional, and nothing in it says what it is the value of."""
    words = [w for w in re.split(r"[^A-Za-z0-9]+", str(header or "").lower()) if w]
    if not words:
        return False
    if _names_secret("_".join(words)):
        return True
    return words[-1] == "key" and (len(words) == 1 or words[-2] not in _NOT_SECRET_KEY_QUALIFIERS)


# An image reference: [registry[:port]/]path[:tag][@algorithm:hex]. It names code, it cannot hold a credential
# (no userinfo, no query), and people who approve a change must see which image runs. The key patterns would
# otherwise read `token-service:1.3` as a key and its value.
_IMAGE_HOST = r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?(?::[0-9]{1,5})?"
_IMAGE_PART = r"[a-z0-9]+(?:(?:\.|__?|-+)[a-z0-9]+)*"
_IMAGE_REF = re.compile(
    rf"(?:(?P<host>{_IMAGE_HOST})/)?(?P<path>{_IMAGE_PART}(?:/{_IMAGE_PART})*)"
    r"(?::(?P<tag>[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}))?(?:@(?P<digest>[a-z0-9]+(?:[+._-][a-z0-9]+)*:[0-9a-fA-F]{32,128}))?"
)
_OBJECT_NAME = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?")


def is_image_reference(value) -> bool:
    """Whether `value` is an image reference and nothing else, with no part that is itself credential-shaped (a
    token written as a tag or as a path component stays redacted with the rest)."""
    if not isinstance(value, str) or not 0 < len(value) <= 512:
        return False
    match = _IMAGE_REF.fullmatch(value)
    if match is None:
        return False
    parts = [match.group("host"), *match.group("path").split("/"), match.group("tag")]
    return all(redact_text(part) == part for part in parts if part)


def _reference(key, value) -> bool:
    """A value that is a reference by its key and its shape, not text: the image of a container, the name of the
    Secret a volume mounts. Shown as it is; anything else under the same key is scrubbed like any other value."""
    if key == "image":
        return is_image_reference(value)
    if key == "secretName":
        return isinstance(value, str) and len(value) <= 253 and bool(_OBJECT_NAME.fullmatch(value)) and redact_text(value) == value
    return False


def redact_obj(obj: Any) -> Any:
    """`obj` with every string scrubbed, and the value of any dict key that
    itself names a secret replaced outright."""
    if isinstance(obj, str):
        return redact_text(obj)
    if isinstance(obj, dict):
        cleaned = {}
        for key, value in obj.items():
            if _reference(key, value):
                cleaned[key] = value
            elif key == "images" and isinstance(value, dict):
                # Container name -> image, as snapshots and results carry them.
                cleaned[key] = {name: (image if is_image_reference(image) else redact_obj(image)) for name, image in value.items()}
            elif isinstance(key, str) and _names_secret(key) and isinstance(value, (str, int, float)):
                cleaned[key] = REDACTED
            else:
                cleaned[key] = redact_obj(value)
        return cleaned
    if isinstance(obj, (list, tuple)):
        return [redact_obj(v) for v in obj]
    return obj


def strip_url_credentials(url: str | None) -> str | None:
    """A source URL with any userinfo, query string and fragment removed.
    Git URLs in Flux objects can carry a token (`https://x:TOKEN@host/...`);
    nothing a reader needs lives in the query or fragment."""
    if not url:
        return url
    try:
        parts = urlsplit(url)
    except ValueError:
        return redact_text(url)
    if not parts.scheme or not parts.netloc:
        return redact_text(url)
    host = parts.hostname or ""
    if parts.port:
        host = f"{host}:{parts.port}"
    if parts.username and parts.scheme == "ssh" and parts.password is None:
        # `ssh://git@github.com/...` — "git" is a fixed login name, not a secret.
        host = f"{parts.username}@{host}"
    return urlunsplit((parts.scheme, host, parts.path, "", ""))


def bounded(text: str | None, max_chars: int) -> str | None:
    if text is None or len(text) <= max_chars:
        return text
    return text[: max_chars - 15] + "...[truncated]"
