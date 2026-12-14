"""Seals the exact operations of a generic proposal so they survive the trip to the approver and back
unchanged, and so nobody on that trip can read them.

A `pending_action` is published as an A2A artifact, shown to a model (the response step, a coordinator), stored
in Temporal history and returned in the confirmation. Everything on that path is scrubbed (`stepkit.finish`),
which is right for what people read and wrong for what gets executed: a body with a password-like field would
come back as "[REDACTED]" and be applied that way, and a body that holds a real value would be shown. So the
operations travel twice: once sanitized, for people (`operations_display`), and once sealed, for the worker.

- AES-256-GCM. The key is derived (HKDF-SHA256) from `K8S_AGENT_SEALING_KEY`, which only the worker holds (a
  Secret mounted as an environment variable). The proposal id is bound as associated data, so a sealed blob
  cannot be moved to another proposal.
- The blob is `v1.` followed by lower-case hex (nonce, ciphertext, tag): no scrubbing pattern matches hex, so
  redaction leaves it byte for byte.
- `operations_digest` is the SHA-256 of the canonical plaintext. The plaintext carries a random salt, so the
  digest says nothing about a low-entropy body; it is what a signature over the published artifact covers,
  and what `unseal` re-checks.

Without the key, proposals of sealed operations (generic, kubectl convenience and request-level actions) are refused
with a message that says so (`SealingUnavailable`); a directly applied typed action is proposed without a seal.
"""

import hashlib
import json
import os
import re
import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

KEY_ENV = "K8S_AGENT_SEALING_KEY"
MIN_KEY_CHARS = 32
# What one proposal's operations may weigh, sealed: it rides in an A2A artifact and in Temporal history.
MAX_PLAINTEXT_BYTES = 256 * 1024
_VERSION = "v1"
_DIGEST = re.compile(r"[0-9a-f]{64}")
_INFO = b"ari-k8s-agent/sealed-operations/v1"


class SealingUnavailable(RuntimeError):
    """The worker has no usable sealing key."""


class SealBroken(ValueError):
    """The sealed operations are not what this worker sealed for this proposal."""


def _key() -> bytes:
    raw = (os.getenv(KEY_ENV) or "").strip()
    if len(raw) < MIN_KEY_CHARS:
        raise SealingUnavailable(
            f"{KEY_ENV} is {'not set' if not raw else f'shorter than {MIN_KEY_CHARS} characters'} on the worker, so the "
            "exact operations of a proposal cannot be sealed for approval"
        )
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_INFO).derive(raw.encode("utf-8"))


_FINGERPRINT_INFO = b"ari-k8s-agent/mask-fingerprint/v1"
# Without a sealing key: a key that lives as long as the process, so fingerprints still compare within one
# worker process (a before and an after in one proposal) and say nothing to anyone outside it.
_PROCESS_KEY = secrets.token_bytes(32)
_fingerprint_keys: dict[str, bytes] = {}


def fingerprint_key() -> bytes:
    """The key of the short fingerprints that stand in for values a read masks (`client.mask`) and for an
    object's content in a proposal's snapshot. It is a subkey of its own, derived (HKDF-SHA256) from
    `K8S_AGENT_SEALING_KEY`: a reader who sees a fingerprint cannot test guesses of the value against it, and
    fingerprints stay comparable across the workers of one deployment and across restarts. With no sealing key
    it is random per process, and fingerprints then only compare within that process."""
    raw = (os.getenv(KEY_ENV) or "").strip()
    if len(raw) < MIN_KEY_CHARS:
        return _PROCESS_KEY
    if raw not in _fingerprint_keys:
        _fingerprint_keys.clear()
        _fingerprint_keys[raw] = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_FINGERPRINT_INFO).derive(raw.encode("utf-8"))
    return _fingerprint_keys[raw]


def available() -> bool:
    try:
        _key()
    except SealingUnavailable:
        return False
    return True


def canonical(payload) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def seal(payload: dict, proposal_id: str) -> tuple[str, str]:
    """`(sealed, digest)` for `payload` (JSON-able). Raises `SealingUnavailable` without a key and `ValueError`
    when the payload is too large to travel."""
    key = _key()
    plaintext = canonical({**payload, "salt": secrets.token_hex(16)})
    if len(plaintext) > MAX_PLAINTEXT_BYTES:
        raise ValueError(f"the operations are {len(plaintext)} bytes, more than the {MAX_PLAINTEXT_BYTES} one proposal can carry")
    nonce = os.urandom(12)
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, str(proposal_id).encode("utf-8"))
    return f"{_VERSION}.{(nonce + ciphertext).hex()}", hashlib.sha256(plaintext).hexdigest()


def unseal(sealed, proposal_id: str, digest) -> dict:
    """The payload sealed for `proposal_id`, or `SealBroken`: another key, another proposal, an altered blob or
    a digest that is not this plaintext's."""
    key = _key()
    version, _, body = str(sealed or "").partition(".")
    try:
        raw = bytes.fromhex(body)
    except ValueError:
        raw = b""
    if version != _VERSION or len(raw) < 12 + 16:
        raise SealBroken("the sealed operations are missing or not in a form this worker wrote")
    try:
        plaintext = AESGCM(key).decrypt(raw[:12], raw[12:], str(proposal_id).encode("utf-8"))
    except InvalidTag:
        raise SealBroken("the sealed operations were not sealed by this worker for this proposal (or were altered)") from None
    # Compared as bytes: a digest that is not 64 lower-case hex digits (any text a confirmation carries) is a mismatch.
    given = str(digest or "")
    if not _DIGEST.fullmatch(given) or not secrets.compare_digest(hashlib.sha256(plaintext).hexdigest().encode("ascii"), given.encode("ascii")):
        raise SealBroken("the operations digest of the proposal does not match its sealed operations")
    payload = json.loads(plaintext)
    payload.pop("salt", None)
    return payload
