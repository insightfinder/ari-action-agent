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

import functools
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
# A key and its separator, up to where its value starts: `password=`, `"apiKey": `, `DB_PASSWORD: `, `\"token\": ` (JSON inside a JSON
# string), `secret := `. Entered at the first character of the key's run only (after a `\n` written out, at the letter after
# it), and only for a run that can name a secret; `names_secret` decides.
_KEY_AND_SEPARATOR = re.compile(
    rf"(?i)(?<![\w.-])(?:(?<=\\)[nrt])?(?P<key>(?=[\w.-]*?(?:{_SECRET_WORD}|pass|pw|auth|key))[\w.-]++)(?:\\*+[\"'])?+\s*+(?::=|=>|==|[:=])\s*+"
)
# The same for a name and its value written as siblings: `- name: DB_PASSWORD` with `value: ...` on the next line, or
# `{"name": "DB_PASSWORD", "value": ...}` (a container's env, a Helm or Argo CD parameter) inside a text.
_NAME_AND_VALUE = re.compile(
    r"(?i)(?<![\w.-])(?:(?<=\\)[nrt])?(?:name|key)(?:\\*+[\"'])?+\s*+[:=]\s*+(?:\\*+[\"'])?+(?P<key>[\w.-]++)(?:\\*+[\"'])?+"
    r"(?P<gap>(?:[\s,]|\\[nrt])++)(?:\\*+[\"'])?+(?:string)?value(?:\\*+[\"'])?+\s*+[:=]\s*+"
)
# A flag and the argument after it: `--password hunter2`, `['--password', 'hunter2']`, and one list item per line in YAML.
_FLAG_AND_ARGUMENT = re.compile(
    r"(?<![\w-])--?(?P<key>[A-Za-z][\w.-]*+)(?:\\*+[\"'])?+(?P<gap>\s*+,\s*+|[ \t]*+\r?\n\s*+-[ \t]++|[ \t]++)"
)
# What follows a flag in a sentence about it ("--token is required") rather than in a command line.
_PROSE_AFTER_FLAG = frozenset(
    "is are was were has have must can cannot should may will to and or in for of on with from when if not flag flags option options argument".split()
)
_NEXT_FLAG = re.compile(r"--?[a-z][a-z-]*+(?![\w.+/$!@#%^&*])")
_QUOTE = re.compile(r"(\\*+)([\"'])")
# A value up to the next blank, quote or separator, a marker in it included.
_RUN = re.compile(r"(?:\[REDACTED\]|[^\s\"',;&}\]])++")
_LINE = re.compile(r"[^\n]++")
# An object, a list or a template starts here, not a value.
_STRUCTURE = re.compile(r"\{\{[^{}\n]{0,200}\}\}|[{\[](?=[\s\"'}\]\\]|$)")
# A YAML key or list item on the next line: the key before it holds a mapping or a list, not a value.
_NESTED = re.compile(r"-[ \t]|[\"']?[\w./-]++[\"']?[ \t]*+:(?=\s|$)")
_NEXT_ENTRY = re.compile(r"(?:export[ \t]++)?[\w.-]++[ \t]*+(?:=|:(?=\s|$))|\[[\w. -]++\]|#")  # the next line of an env or ini file
_BLOCK_SCALAR = re.compile(r"[|>][-+0-9]{0,2}[ \t]*+\n")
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

# ---------------------------------------------------------------- names that name a secret

_HOLDS_SECRET_WORD = re.compile(rf"(?i)(?=[\w.-]*?{_SECRET_WORD})")
_NAME = re.compile(r"[\w.-]++")
_NAME_WORDS = re.compile(r"[A-Z]++(?![a-z])|[A-Z]?[a-z]++|[A-Z]+(?=[A-Z][a-z])|[0-9]++")
_MAX_NAME_CHARS = 256
# Words that name a secret only as a whole word of a name (`DB_PASS`, `smtpPass`, `ROOT_PW`; not bypass, compass), and what
# makes them something else next to them (nginx's `proxy_pass`, `pass-through`, `pass_count`).
_PASS_WORDS = frozenset({"pass", "pw"})
_NOT_SECRET_BEFORE_PASS = frozenset({"proxy", "fastcgi", "uwsgi", "scgi", "grpc", "memcached", "low", "high", "band"})
_NOT_SECRET_AFTER_PASS = frozenset({"through", "thru", "count", "rate", "ratio", "percent", "threshold"})
# The word before "key" that makes it a secret one, in any spelling (`ENCRYPTION_KEY`, `signing-key`, `masterKey`, `jwtkey`),
# and the last word of a name that is about a key and does not hold it (`SIGNING_KEY_ID`, `encryptionKeySize`).
_SECRET_KEY_QUALIFIERS = frozenset(
    "api private access client account secret encryption encrypt decryption decrypt signing sign signature master jwt jwk app application "
    "hmac aes rsa dsa ecdsa ed25519 ssh gpg pgp tls ssl auth session cookie license licence admin root server shared preshared deploy "
    "webhook security cipher crypto fernet unseal recovery bearer csrf".split()
)
_ABOUT_A_KEY = frozenset(
    "id ids name names path file dir size length bits type types kind alias algorithm usage usages count url uri arn prefix rotation ref "
    "selector format field column version store".split()
)
# The word before "key" that makes it an ordinary one. Judged for a table's column header ("Key", "SSH Key", "Signing Key")
# and for an environment variable's spelling (`STRIPE_KEY`), where any other key is a secret. In any other spelling `key` is
# everywhere in Kubernetes (tolerations, `topologyKey`, `secretKeyRef.key`) and names a secret only with a word of the list above.
# The cost of the trade-off: a column such as "Label Key" outside this list is masked too.
_NOT_SECRET_KEY_QUALIFIERS = frozenset(
    "public publishable site label selector taint toleration annotation sort partition range routing cache lookup index primary foreign "
    "composite unique object config configmap field map group idempotency dedup deduplication shard tenant topic message metric queue lock "
    "header param query context trace translation metadata".split()
)
_ENV_STYLE = re.compile(r"[A-Z][A-Z0-9]*+(?:_[A-Z0-9]++)++")


@functools.lru_cache(maxsize=4096)
def _words(name: str) -> tuple:
    """The words of a name, lower case, whatever separates them (`DB_PASS`, `db-pass`, `dbPass`); a number at its end is left out."""
    words = [w.lower() for w in _NAME_WORDS.findall(name)]
    while words and words[-1].isdigit():
        words.pop()
    return tuple(words)


def names_secret(name) -> bool:
    """Whether a key, an environment variable or a flag called `name` holds a secret."""
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        return False
    if _HOLDS_SECRET_WORD.match(name):
        return True
    if len(name) > _MAX_NAME_CHARS:
        return False
    words = _words(name)
    if words and words[-1] == "auth":  # a Docker config's `auth`, `REDIS_AUTH`; not `AUTH_URL` or `authMode`
        return True
    for i, word in enumerate(words):
        before, after = words[i - 1] if i else "", words[i + 1] if i + 1 < len(words) else ""
        if word in _PASS_WORDS and before not in _NOT_SECRET_BEFORE_PASS and after not in _NOT_SECRET_AFTER_PASS:
            return True
        if not word.endswith("key") or (after and words[-1] in _ABOUT_A_KEY):
            continue
        if (word[:-3] or before) in _SECRET_KEY_QUALIFIERS:
            return True
        if word == "key" and before and not after and before not in _NOT_SECRET_KEY_QUALIFIERS and _ENV_STYLE.fullmatch(name):
            return True
    return False


# Values that say nothing secret whatever the name they stand under.
_FLAG_VALUES = frozenset({"true", "false", "null", "none", "~", "yes", "no", "on", "off", "enabled", "disabled"})
_AUTH_METHODS = frozenset(
    "basic digest plain login ldap oidc oauth oauth2 saml iam jwt token kerberos md5 cram-md5 scram-sha-256 trust password anonymous".split()
)
# The last word of a name that measures something (`tokenExpirationSeconds`, `PASSWORD_MIN_LENGTH`, `TOKEN_TTL`), and the amounts.
_MEASURES = frozenset(
    "seconds minutes hours days millis ms ttl expiration expiry lifetime duration timeout interval age period count size length limit max "
    "min maximum minimum bytes retries version".split()
)
_AMOUNT = re.compile(r"(?i)\d{1,10}(?:\.\d{1,6})?(?:[kmgt]i?b?)?|(?:\d{1,10}(?:\.\d{1,6})?(?:ms|us|ns|s|m|h|d|w))+")
_COUNT = re.compile(r"\d{1,6}")
_FILE_PATH = re.compile(r"/(?:etc|var|run|opt|usr|home|root|tmp|mnt|srv|app|data|secrets?|certs?)(?:/[A-Za-z0-9._-]+)+")
_OBJECT_NAME = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?")


def _object_name(value) -> bool:
    """Whether `value` is the name of an object and not a credential that happens to be spelled like one: no part of it
    is a run of 16 or more characters with a letter and a digit (a hex key, a bootstrap token)."""
    if not isinstance(value, str) or not _OBJECT_NAME.fullmatch(value):
        return False
    return not any(len(p) >= 16 and p.isalnum() and not p.isalpha() and not p.isdigit() for p in re.split(r"[.-]", value))


def _says_nothing_secret(name: str, value) -> bool:
    """Whether `value`, under a name that names a secret, is plainly not it: a flag, a count or a duration where the name
    measures something, a ResourceQuota's number of Secrets, the name of a Secret under a name that says so (`credentialName`,
    `existingSecret`), a file's path."""
    text = str(value).strip()
    if text.lower() in _FLAG_VALUES or (len(text) <= 253 and _FILE_PATH.fullmatch(text) and _object_name(re.sub(r"[/_]", "-", text.strip("/")).lower())):
        return True
    words = _words(name)
    last, before = words[-1] if words else "", words[-2] if len(words) > 1 else ""
    if last in _MEASURES:
        return bool(_AMOUNT.fullmatch(text))
    if last in ("secrets", "tokens"):
        return bool(_COUNT.fullmatch(text))
    if last == "auth":
        return text.lower() in _AUTH_METHODS
    reference = (last == "name" and before in ("secret", "credential", "credentials")) or (last == "secret" and before in ("existing", "pull"))
    return reference and _object_name(text)


def is_secret_value(name, value) -> bool:
    """Whether `value` (a scalar) is the secret its `name` names: a key and its value, an env entry, a flag and its argument."""
    return isinstance(value, (str, int, float)) and not isinstance(value, bool) and names_secret(name) and not _says_nothing_secret(name, value)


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


@functools.lru_cache(maxsize=64)
def _closing(escapes: int, quote: str) -> re.Pattern:
    """The end of a value opened by `quote` behind `escapes` backslashes: the same again, on the same line."""
    return re.compile(rf"(?<!\\)\\{{{escapes}}}{quote}|\n")


def _value_at(text: str, pos: int, whole_line: bool = False) -> tuple | None:
    """`(start, end)` of the value that starts at `pos`, without its quotes; None when there is none, or only a marker. A
    quoted value is taken whole, blanks included; another one to the next blank, quote or separator, or (`whole_line`) to
    the end of its line, as YAML reads it."""
    quote = _QUOTE.match(text, pos)
    if quote and len(quote.group(1)) <= 16:
        end = _closing(len(quote.group(1)), quote.group(2)).search(text, quote.end())
        if end is not None and end.group() != "\n":
            span = (quote.end(), end.start())
            return None if text[span[0] : span[1]] == REDACTED else span
        pos = quote.end()
    if _STRUCTURE.match(text, pos):
        return None
    run = (_LINE if whole_line else _RUN).match(text, pos)
    return run.span() if run and run.group().strip() != REDACTED else None


def _block_at(text: str, pos: int, key_at: int) -> tuple | None:
    """`(start, end)` of the lines of a YAML block scalar (`password: |`) whose indicator stands at `pos` and whose key at
    `key_at`: the lines after it that are indented more than the key. None when there is none, or only a marker."""
    opening = _BLOCK_SCALAR.match(text, pos)
    if opening is None:
        return None
    column = key_at - (text.rfind("\n", 0, key_at) + 1)
    start = end = at = opening.end()
    while at < len(text):
        stop = text.find("\n", at)
        stop = len(text) if stop == -1 else stop
        line = text[at:stop]
        if line.strip():
            if len(line) - len(line.lstrip(" ")) <= column:
                break
            end = stop
        at = stop + 1
    start += len(text[start:end]) - len(text[start:end].lstrip())
    return (start, end) if start < end and text[start:end].strip() != REDACTED else None


def _replace_values(text: str, pattern: re.Pattern, find) -> str:
    """`text` with a marker in place of every value `find(text, match)` returns the span of. After a match whose value stays,
    the search goes on where the value starts: it can hold a key of its own (`args=password=x`)."""
    out, kept, pos = [], 0, 0
    while (m := pattern.search(text, pos)) is not None:
        span = find(text, m)
        if span is None:
            pos = m.end()
            continue
        out += [text[kept : span[0]], REDACTED]
        kept = pos = span[1]
    return "".join(out) + text[kept:] if out else text


def _secret_span(text: str, name: str, span: tuple | None) -> tuple | None:
    return span if span is not None and not _says_nothing_secret(name, text[span[0] : min(span[1], span[0] + 300)]) else None


def _value_of_key(text: str, m: re.Match) -> tuple | None:
    name, pos = m.group("key"), m.end()
    if not names_secret(name) and not (m.start() != m.start("key") and names_secret(text[m.start() : m.end("key")])):
        return None
    between = text[m.end("key") : pos]
    if "\n" in between and (_NEXT_ENTRY if "=" in between else _NESTED).match(text, pos):
        return None  # nothing after the separator, or a mapping or a list below the key
    block = _block_at(text, pos, m.start("key"))
    return block or _secret_span(text, name, _value_at(text, pos))


def _value_beside_name(text: str, m: re.Match) -> tuple | None:
    name, pos = m.group("key"), m.end()
    if not names_secret(name):
        return None
    block = _block_at(text, pos, m.end("gap"))
    return block or _secret_span(text, name, _value_at(text, pos, whole_line="\n" in m.group("gap")))


def _argument_of_flag(text: str, m: re.Match) -> tuple | None:
    name = m.group("key")
    span = _value_at(text, m.end()) if names_secret(name) else None
    if span is None or _NEXT_FLAG.match(text, span[0]):
        return None
    if not m.group("gap").strip() and text[span[0] : span[1]].strip(".:").lower() in _PROSE_AFTER_FLAG:
        return None
    return _secret_span(text, name, span)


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
    out = _replace_values(out, _NAME_AND_VALUE, _value_beside_name)
    out = _replace_values(out, _KEY_AND_SEPARATOR, _value_of_key)
    out = _replace_values(out, _FLAG_AND_ARGUMENT, _argument_of_flag)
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


def names_secret_column(header: str) -> bool:
    """Whether a table column's header (`Password`, `API Key`, `Connection String`, `Key`) names a secret, so
    that a cell under it is masked: a cell is positional, and nothing in it says what it is the value of."""
    words = _header_words(header)
    if not words:
        return False
    if names_secret("_".join(re.findall(r"[A-Za-z0-9]+", str(header)))):
        return True
    return words[-1] == "key" and (len(words) == 1 or words[-2] not in _NOT_SECRET_KEY_QUALIFIERS)


def _header_words(header) -> list:
    return [w for w in re.split(r"[^A-Za-z0-9]+", str(header or "").lower()) if w]


def shown_in_secret_column(header: str, cell) -> bool:
    """Whether a cell under a header that names a secret is shown as it is: empty, a flag, a count (a ServiceAccount's
    `Secrets`), or, under a plain `Secret`, the name of the Secret (a Certificate's)."""
    if cell is None or isinstance(cell, bool):
        return True
    words = _header_words(header)
    return (words == ["secret"] and _object_name(cell)) or _says_nothing_secret("_".join(words), cell)


# An image reference: [registry[:port]/]path[:tag][@algorithm:hex]. It names code, it cannot hold a credential
# (no userinfo, no query), and people who approve a change must see which image runs. The key patterns would
# otherwise read `token-service:1.3` as a key and its value.
_IMAGE_HOST = r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?(?::[0-9]{1,5})?"
_IMAGE_PART = r"[a-z0-9]+(?:(?:\.|__?|-+)[a-z0-9]+)*"
_IMAGE_REF = re.compile(
    rf"(?:(?P<host>{_IMAGE_HOST})/)?(?P<path>{_IMAGE_PART}(?:/{_IMAGE_PART})*)"
    r"(?::(?P<tag>[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}))?(?:@(?P<digest>[a-z0-9]+(?:[+._-][a-z0-9]+)*:[0-9a-fA-F]{32,128}))?"
)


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
    itself names a secret replaced outright (`is_secret_value`)."""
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
            elif is_secret_value(key, value):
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
