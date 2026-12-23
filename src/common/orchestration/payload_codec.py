"""Masks only the handful of genuinely sensitive fields in a Temporal
payload (a request's LLM `api_key`, repo `pat`/`ssh_key`, and the
InsightFinder `trace_admin_user_license` of its `trace` block) before it's
sent to the Temporal server for persistence — everything else in the payload
(prompt, capability, params, step results, diffs, PR links, ...) stays
fully readable plain JSON in Temporal's Web UI / `temporal workflow show`.

Earlier version of this codec encrypted the *entire* payload as one opaque
blob. Confirmed live that this was the wrong trade-off: it also hid every
non-sensitive field, making the Temporal UI useless for actually observing
what a request is doing — exactly the kind of visibility this UI exists
for. Field-level masking (this version) keeps that visibility while still
closing the real gap: request secrets no longer sit in plaintext in
Temporal's event history (see docs/MEMORY.md for the original finding —
`temporal workflow show --output json` showed a real GitHub PAT and
Anthropic API key in cleartext).

How it works: the default Temporal payload converter serializes a Python
dict/dataclass as JSON (`encoding: json/plain`). This codec parses that
JSON, walks it recursively, and replaces the *value* of any dict key named
`api_key`, `pat`, `ssh_key`, `trace_admin_user_license` or `token`, or
ending in `_api_key` (wherever it appears, at any nesting depth — robust to
whichever capability's payload shape carries it) with an AES-256-GCM-
encrypted, base64-armored string tagged with a fixed prefix. A failure's
encoded message/stack trace (see temporal_client.py) is masked the same way.
The payload's `encoding` metadata is left as `json/plain` — unchanged — so
it still renders as ordinary JSON to any viewer; only those specific field
values are unreadable. `decode()` reverses exactly that transformation,
so activities/workflows see the real plaintext secret when they actually
need it (e.g. `git clone` with the PAT, calling the LLM with the API key).

A payload over `COMPRESS_FROM_BYTES` after masking is also compressed (`binary/xz`), because Temporal refuses one over
2 MB and a step's result is carried several times (a run's final payload holds a published result twice). Only such a
payload is unreadable in Temporal's UI.
"""

import asyncio
import base64
import json
import lzma
import os
from collections.abc import Sequence
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from temporalio.api.common.v1 import Payload
from temporalio.converter import PayloadCodec

_JSON_ENCODING = b"json/plain"
# `trace_admin_user_license` is the caller's InsightFinder license, carried in
# a request's `trace` block (common/tracing.py) — the same name mcp-service's
# own codec masks. `token` is the Jenkins kind's `auth.token`
# (jenkins_agent/schemas.py).
_SENSITIVE_KEYS = {"api_key", "pat", "ssh_key", "trace_admin_user_license", "token"}
# Any key ending in one of these is masked too (e.g. `openai_api_key`), the
# same rule mcp-service's twin codec applies.
_SENSITIVE_SUFFIXES = ("_agent_api_key", "_api_key")
# The payload temporalio's failure converter builds when encode_common_attributes is on
# (`DefaultFailureConverterWithEncodedAttributes`, see temporal_client.py):
# {"message": ..., "stack_trace": ...}. Masked only in a payload that is exactly this shape.
_FAILURE_ATTRIBUTE_KEYS = frozenset({"message", "stack_trace"})
_ENCRYPTED_PREFIX = "enc:v1:"
_NONCE_SIZE = 12  # standard for AES-GCM
_COMPRESSED_ENCODING = b"binary/xz"
COMPRESS_FROM_BYTES = 256 * 1024
# What a compressed payload may unpack to. A few KB can be made to unpack to gigabytes, which would end the process; the
# largest result (8,000,000 characters, held twice) stays below this.
MAX_UNPACKED_BYTES = 128 * 1024 * 1024
# The fast preset, with a window wide enough that a result held twice in one payload costs little more than once.
_FILTERS = [{"id": lzma.FILTER_LZMA2, "preset": 1, "dict_size": 32 * 1024 * 1024}]


def compress(data: bytes) -> bytes:
    return lzma.compress(data, filters=_FILTERS)


def decompress(data: bytes) -> bytes:
    unpacker = lzma.LZMADecompressor(format=lzma.FORMAT_XZ)
    out = unpacker.decompress(data, max_length=MAX_UNPACKED_BYTES + 1)
    if len(out) > MAX_UNPACKED_BYTES:
        raise ValueError(f"a compressed payload unpacks to more than {MAX_UNPACKED_BYTES} bytes")
    if not unpacker.eof:
        raise ValueError("a compressed payload is incomplete")
    return out


class EncryptionCodec(PayloadCodec):
    def __init__(self, key: bytes) -> None:
        if len(key) != 32:
            raise ValueError(f"Payload encryption key must be 32 bytes (AES-256), got {len(key)}")
        self._aesgcm = AESGCM(key)

    async def encode(self, payloads: Sequence[Payload]) -> list[Payload]:
        return [await self._pack(self._transform(p, self._encrypt_value)) for p in payloads]

    async def decode(self, payloads: Sequence[Payload]) -> list[Payload]:
        return [self._unmask(await self._unpack(p)) for p in payloads]

    def _unmask(self, payload: Payload) -> Payload:
        # A masked value starts with the prefix, so without one there is nothing to walk. A result can be megabytes of
        # JSON, which would be parsed, copied and written out again for nothing.
        if _ENCRYPTED_PREFIX.encode() not in payload.data:
            return payload
        return self._transform(payload, self._decrypt_value)

    @staticmethod
    async def _pack(payload: Payload) -> Payload:
        if len(payload.data) <= COMPRESS_FROM_BYTES:
            return payload
        whole = payload.SerializeToString()
        if len(whole) > MAX_UNPACKED_BYTES:
            raise ValueError(f"a payload of {len(whole)} bytes is larger than the {MAX_UNPACKED_BYTES} that can be read back")
        # In a thread: a worker's heartbeats and an API's other requests run on this event loop.
        data = await asyncio.to_thread(compress, whole)
        return Payload(metadata={"encoding": _COMPRESSED_ENCODING}, data=data)

    @staticmethod
    async def _unpack(payload: Payload) -> Payload:
        if payload.metadata.get("encoding") != _COMPRESSED_ENCODING:
            return payload
        return Payload.FromString(await asyncio.to_thread(decompress, payload.data))

    def _transform(self, payload: Payload, value_fn) -> Payload:
        if payload.metadata.get("encoding") != _JSON_ENCODING:
            # Not JSON (e.g. a bare binary/null payload) — nothing to walk,
            # leave untouched rather than guessing at its shape.
            return payload
        try:
            obj = json.loads(payload.data.decode())
        except (UnicodeDecodeError, json.JSONDecodeError):
            return payload

        if isinstance(obj, dict) and obj.keys() == _FAILURE_ATTRIBUTE_KEYS:
            masked = {k: value_fn(v) if isinstance(v, str) else v for k, v in obj.items()}
        else:
            masked = _walk(obj, value_fn)
        new_payload = Payload()
        new_payload.CopyFrom(payload)
        new_payload.data = json.dumps(masked).encode()
        return new_payload

    def _encrypt_value(self, value: str) -> str:
        if value.startswith(_ENCRYPTED_PREFIX):
            return value  # already encrypted — never double-encrypt
        nonce = os.urandom(_NONCE_SIZE)
        ciphertext = self._aesgcm.encrypt(nonce, value.encode(), None)
        return _ENCRYPTED_PREFIX + base64.b64encode(nonce + ciphertext).decode()

    def _decrypt_value(self, value: str) -> str:
        if not value.startswith(_ENCRYPTED_PREFIX):
            # Not one of ours (e.g. history from before this codec, or a
            # field that was empty/never set) — pass through unchanged.
            return value
        raw = base64.b64decode(value[len(_ENCRYPTED_PREFIX) :])
        nonce, ciphertext = raw[:_NONCE_SIZE], raw[_NONCE_SIZE:]
        return self._aesgcm.decrypt(nonce, ciphertext, None).decode()


def _is_sensitive(key: str) -> bool:
    return key in _SENSITIVE_KEYS or key.endswith(_SENSITIVE_SUFFIXES)


def _walk(obj: Any, value_fn) -> Any:
    if isinstance(obj, dict):
        return {
            k: (value_fn(v) if _is_sensitive(k) and isinstance(v, str) else _walk(v, value_fn))
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_walk(v, value_fn) for v in obj]
    return obj
