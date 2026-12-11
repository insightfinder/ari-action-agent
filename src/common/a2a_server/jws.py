"""Compact JWS verification on `cryptography`, and the public keys it verifies against.

Used for two different tokens, each with its own key set: the per-request JWT (request_token.py)
and the approval token (approval_token.py). Written here rather than taken from a JOSE library
because the API image carries none (PyJWT is only in the `teams` extra) and what is needed is
small: two signature algorithms, no encryption, no key discovery.

What keeps it safe is that the key decides the algorithm, never the token: a key is loaded with
the one algorithm its type implies (Ed25519 -> EdDSA, P-256 -> ES256), and a token whose header
names anything else for that key is refused. `alg: none`, HMAC algorithms and `crit` headers
have no path through. Only public keys are ever loaded; a private key in the configuration is a
configuration error, not something to sign with.
"""

import base64
import binascii
import hashlib
import json
import os
import threading
from dataclasses import dataclass

import structlog
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

logger = structlog.get_logger()

# A request or approval token is a few hundred bytes; anything near this is not one.
MAX_TOKEN_BYTES = 8192
EDDSA = "EdDSA"
ES256 = "ES256"
SUPPORTED_ALGORITHMS = frozenset({EDDSA, ES256})

_PEM_BEGIN = "-----BEGIN "
_PEM_END = "-----END "


class TokenError(Exception):
    """Why a token was refused. `reason` is a fixed code, safe to log and never token content."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class KeyConfigError(Exception):
    """Configured key material that cannot be used. The message never includes the material."""


def _b64url_decode(segment: str) -> bytes:
    try:
        return base64.b64decode(segment + "=" * (-len(segment) % 4), altchars=b"-_", validate=True)
    except (binascii.Error, ValueError) as exc:
        raise TokenError("malformed") from exc


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _refuse_constant(_: str):
    raise ValueError("NaN and Infinity are not JSON")


def _json_object(raw: bytes) -> dict:
    try:
        # Python's parser accepts NaN and Infinity; a claim holding one would compare false both
        # ways and could slip past a range check written the wrong way round.
        value = json.loads(raw.decode("utf-8"), parse_constant=_refuse_constant)
    except (ValueError, RecursionError) as exc:
        raise TokenError("malformed") from exc
    if not isinstance(value, dict):
        raise TokenError("malformed")
    return value


@dataclass(frozen=True)
class PublicKey:
    kid: str  # the configured `kid` (JWKS), else the RFC 7638 thumbprint
    algorithm: str
    key: object
    thumbprint: str  # RFC 7638, what "the same key" means across key sets

    def verify(self, signature: bytes, signed: bytes) -> bool:
        try:
            if self.algorithm == EDDSA:
                self.key.verify(signature, signed)
            else:
                if len(signature) != 64:
                    return False
                r = int.from_bytes(signature[:32], "big")
                s = int.from_bytes(signature[32:], "big")
                self.key.verify(encode_dss_signature(r, s), signed, ec.ECDSA(hashes.SHA256()))
        except (InvalidSignature, ValueError):
            return False
        return True


def _thumbprint(jwk: dict) -> str:
    canonical = json.dumps(jwk, sort_keys=True, separators=(",", ":")).encode()
    return _b64url_encode(hashlib.sha256(canonical).digest())


def _public_key(key: object, kid: str | None = None) -> PublicKey:
    if isinstance(key, ed25519.Ed25519PublicKey):
        raw = key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        thumbprint = _thumbprint({"crv": "Ed25519", "kty": "OKP", "x": _b64url_encode(raw)})
        return PublicKey(kid or thumbprint, EDDSA, key, thumbprint)
    if isinstance(key, ec.EllipticCurvePublicKey) and isinstance(key.curve, ec.SECP256R1):
        numbers = key.public_numbers()
        thumbprint = _thumbprint(
            {
                "crv": "P-256",
                "kty": "EC",
                "x": _b64url_encode(numbers.x.to_bytes(32, "big")),
                "y": _b64url_encode(numbers.y.to_bytes(32, "big")),
            }
        )
        return PublicKey(kid or thumbprint, ES256, key, thumbprint)
    raise KeyConfigError("unsupported public key type: only Ed25519 and P-256 keys are accepted")


def _from_jwk(jwk: dict) -> PublicKey:
    if not isinstance(jwk, dict):
        raise KeyConfigError("a JWKS entry is not an object")
    if "d" in jwk:
        raise KeyConfigError("a JWKS entry holds a private key; configure public keys only")
    kid = jwk.get("kid") if isinstance(jwk.get("kid"), str) and jwk.get("kid") else None
    try:
        if jwk.get("kty") == "OKP" and jwk.get("crv") == "Ed25519":
            key = ed25519.Ed25519PublicKey.from_public_bytes(_b64url_decode(jwk["x"]))
        elif jwk.get("kty") == "EC" and jwk.get("crv") == "P-256":
            key = ec.EllipticCurvePublicNumbers(
                int.from_bytes(_b64url_decode(jwk["x"]), "big"),
                int.from_bytes(_b64url_decode(jwk["y"]), "big"),
                ec.SECP256R1(),
            ).public_key()
        else:
            raise KeyConfigError("unsupported JWK: only OKP/Ed25519 and EC/P-256 keys are accepted")
    except KeyConfigError:
        raise
    except Exception as exc:  # noqa: BLE001 - a bad coordinate, a missing member, a wrong type
        raise KeyConfigError(f"a JWKS entry could not be read ({type(exc).__name__})") from exc
    return _public_key(key, kid)


def parse_public_keys(text: str) -> list[PublicKey]:
    """Public keys from a JWKS document (`{"keys": [...]}` or one JWK) or from one or more PEM
    blocks. A PEM value pasted into an environment variable may carry its newlines as the two
    characters `\\n`. Raises KeyConfigError for anything else, a private key included."""
    text = (text or "").strip()
    if not text:
        return []
    if text.startswith("{"):
        try:
            document = json.loads(text)
        except ValueError as exc:
            raise KeyConfigError("the key document is not valid JSON") from exc
        entries = document.get("keys") if "keys" in document else [document]
        if not isinstance(entries, list):
            raise KeyConfigError("the JWKS `keys` member is not a list")
        keys = [_from_jwk(entry) for entry in entries]
    else:
        text = text.replace("\\n", "\n")
        keys = []
        position = 0
        while True:
            start = text.find(_PEM_BEGIN, position)
            if start < 0:
                break
            end_marker = text.find(_PEM_END, start)
            end = text.find("-----", end_marker + len(_PEM_END)) if end_marker >= 0 else -1
            if end < 0:
                raise KeyConfigError("an unterminated PEM block")
            block = text[start : end + 5]
            position = end + 5
            if "PRIVATE KEY" in block.split("\n", 1)[0]:
                raise KeyConfigError("a private key was configured; configure public keys only")
            try:
                keys.append(_public_key(serialization.load_pem_public_key(block.encode())))
            except KeyConfigError:
                raise
            except Exception as exc:  # noqa: BLE001 - cryptography raises several types here
                raise KeyConfigError(f"a PEM block is not a readable public key ({type(exc).__name__})") from exc
        if not keys:
            raise KeyConfigError("no PEM public key or JWKS found in the configured value")
    if len({key.thumbprint for key in keys}) != len(keys):
        raise KeyConfigError("the same public key is configured twice")
    return keys


class WatchedFile:
    """A small file that may be replaced while the process runs (a mounted Secret or ConfigMap
    key, which the kubelet swaps by symlink). `read()` returns its text, re-reading only when the
    file's identity changes, and `None` when it cannot be read."""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._signature: tuple | None = None
        self._text: str | None = None

    def read(self) -> str | None:
        try:
            stat = os.stat(self.path)
            signature = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
        except OSError:
            signature = None
        with self._lock:
            if signature is None:
                self._signature, self._text = None, None
            elif signature != self._signature:
                try:
                    with open(self.path, encoding="utf-8") as handle:
                        self._text = handle.read()
                    self._signature = signature
                except (OSError, UnicodeDecodeError):
                    self._signature, self._text = None, None
            return self._text


class KeySet:
    """The public keys one kind of token is verified against: those in a setting plus those in a
    file, the file re-read when it changes so a key is rotated without a restart.

    The inline keys are parsed once and a mistake there raises (the process should not start). A
    file that turns unreadable or invalid while running keeps nothing from it: the tokens only it
    could verify are refused until it is fixed, and a warning says so without quoting the file."""

    def __init__(self, name: str, inline: str = "", path: str = ""):
        self.name = name
        self._inline = parse_public_keys(inline)
        self._file = WatchedFile(path) if path else None
        self._file_text: str | None = None
        self._file_keys: list[PublicKey] = []
        self._lock = threading.Lock()
        if self._file is not None:
            text = self._file.read()
            if text is None:
                raise KeyConfigError(f"{name}: the key file cannot be read")
            self._file_keys = parse_public_keys(text)
            self._file_text = text
        if len({key.thumbprint for key in self.keys()}) != len(self.keys()):
            raise KeyConfigError(f"{name}: the same public key is configured twice")

    def keys(self) -> list[PublicKey]:
        if self._file is None:
            return list(self._inline)
        text = self._file.read()
        with self._lock:
            if text != self._file_text:
                self._file_text = text
                try:
                    self._file_keys = parse_public_keys(text or "")
                    logger.info("key_file_reloaded", key_set=self.name, keys=len(self._file_keys))
                except KeyConfigError as exc:
                    self._file_keys = []
                    logger.warning("key_file_invalid", key_set=self.name, error=str(exc))
                if text is None:
                    logger.warning("key_file_unreadable", key_set=self.name)
            known = {key.thumbprint for key in self._inline}
            return list(self._inline) + [key for key in self._file_keys if key.thumbprint not in known]

    def thumbprints(self) -> set[str]:
        return {key.thumbprint for key in self.keys()}


def verify_compact(token: str, keys: list[PublicKey], algorithms: frozenset[str] | set[str]) -> tuple[dict, PublicKey]:
    """The claims of a compact JWS that one of `keys` signed, and that key. Raises TokenError.

    A `kid` naming a configured key selects it; without one, or with one nobody configured, every
    key whose algorithm the header names is tried, so keys given as bare PEM blocks work whether
    or not the signer sets a `kid`."""
    if not isinstance(token, str) or not token or len(token) > MAX_TOKEN_BYTES:
        raise TokenError("malformed")
    parts = token.split(".")
    if len(parts) != 3 or not all(parts):
        raise TokenError("malformed")
    header = _json_object(_b64url_decode(parts[0]))
    algorithm = header.get("alg")
    if not isinstance(algorithm, str) or algorithm not in SUPPORTED_ALGORITHMS or algorithm not in algorithms:
        raise TokenError("algorithm_not_allowed")
    if "crit" in header:
        raise TokenError("unsupported_header")
    signature = _b64url_decode(parts[2])
    signed = f"{parts[0]}.{parts[1]}".encode("ascii", "strict") if parts[0].isascii() and parts[1].isascii() else None
    if signed is None:
        raise TokenError("malformed")
    candidates = [key for key in keys if key.algorithm == algorithm]
    kid = header.get("kid")
    if isinstance(kid, str) and any(key.kid == kid for key in candidates):
        candidates = [key for key in candidates if key.kid == kid]
    for key in candidates:
        if key.verify(signature, signed):
            return _json_object(_b64url_decode(parts[1])), key
    raise TokenError("bad_signature")


def numeric_claim(claims: dict, name: str) -> float:
    """A required NumericDate claim. A bool is an int in Python and is not a date."""
    value = claims.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TokenError(f"missing_{name}")
    value = float(value)
    if not (0 < value < 1e12):  # also false for NaN and Infinity
        raise TokenError(f"missing_{name}")
    return value


def string_claim(claims: dict, name: str, max_length: int = 256) -> str:
    value = claims.get(name)
    if not isinstance(value, str) or not value or len(value) > max_length:
        raise TokenError(f"missing_{name}")
    return value


def check_lifetime(claims: dict, now: float, max_lifetime: float, skew: float) -> tuple[float, float]:
    """`iat` and `exp` of a token that is current and was never valid for longer than allowed.
    Each test accepts only what is inside its range."""
    issued_at = numeric_claim(claims, "iat")
    expires_at = numeric_claim(claims, "exp")
    if not (expires_at > issued_at):
        raise TokenError("bad_lifetime")
    if not (expires_at - issued_at <= max_lifetime):
        raise TokenError("lifetime_too_long")
    if not (issued_at <= now + skew):
        raise TokenError("issued_in_future")
    if not (now - skew < expires_at):
        raise TokenError("expired")
    if "nbf" in claims and not (numeric_claim(claims, "nbf") <= now + skew):
        raise TokenError("not_yet_valid")
    return issued_at, expires_at


class ReplayCache:
    """Token ids already used, each remembered until its token has expired. In memory, so per
    API replica: with several replicas a token could be used once on each (docs/DEVELOPER_GUIDE.md
    §11). When full of unexpired ids it refuses new ones rather than forget a used one."""

    def __init__(self, max_entries: int = 200_000):
        self._max = max_entries
        self._seen: dict[str, float] = {}
        self._lock = threading.Lock()

    def use(self, token_id: str, expires_at: float, now: float) -> None:
        with self._lock:
            if len(self._seen) >= self._max or len(self._seen) % 1024 == 1023:
                for stale in [key for key, until in self._seen.items() if until <= now]:
                    del self._seen[stale]
            if token_id in self._seen and self._seen[token_id] > now:
                raise TokenError("replayed")
            if len(self._seen) >= self._max:
                raise TokenError("replay_cache_full")
            self._seen[token_id] = expires_at
