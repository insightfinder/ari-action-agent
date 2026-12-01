"""Single Temporal client connection to the externally hosted cluster,
reused by both the API process (to start/execute workflows) and the worker
process (indirectly, via the same settings)."""

import base64

from temporalio.client import Client, TLSConfig
from temporalio.converter import DataConverter, DefaultFailureConverterWithEncodedAttributes

from common.settings import get_settings
from .payload_codec import EncryptionCodec

_client: Client | None = None


def _data_converter(payload_encryption_key: str | None, allow_plaintext: bool = False) -> DataConverter:
    """Fails closed: without a key every request's LLM key, PAT and license
    would sit in plaintext in Temporal's history, so that is only allowed
    with the explicit local-dev opt-out.

    Failure messages and stack traces are moved into an encoded payload
    (`DefaultFailureConverterWithEncodedAttributes`) so the codec sees them
    too: an exception's text can quote a key or a credentialed git URL, and
    Temporal otherwise stores it as a plain string. The client (API) and the
    worker both build their converter here, so both sides agree."""
    if not payload_encryption_key:
        if allow_plaintext:
            return DataConverter.default
        raise RuntimeError(
            "TEMPORAL_PAYLOAD_ENCRYPTION_KEY is not set, so request secrets would be stored "
            "unencrypted in Temporal's history. Set it to a base64-encoded 32-byte key "
            "(see .env.example), or for local development only set "
            "ALLOW_PLAINTEXT_TEMPORAL_PAYLOADS=true."
        )
    key = base64.b64decode(payload_encryption_key)
    return DataConverter(
        payload_codec=EncryptionCodec(key),
        failure_converter_class=DefaultFailureConverterWithEncodedAttributes,
    )


def data_converter_from_settings(settings) -> DataConverter:
    return _data_converter(settings.temporal_payload_encryption_key, settings.allow_plaintext_temporal_payloads)


async def get_temporal_client() -> Client:
    global _client
    if _client is not None:
        return _client

    settings = get_settings()
    _client = await Client.connect(
        settings.temporal_host,
        namespace=settings.temporal_namespace,
        tls=TLSConfig() if settings.temporal_tls_enabled else False,
        api_key=settings.temporal_api_key or None,
        data_converter=data_converter_from_settings(settings),
    )
    return _client
