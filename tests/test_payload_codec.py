import base64
import json
import lzma
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from temporalio.api.common.v1 import Payload  # noqa: E402

from common.orchestration import payload_codec  # noqa: E402
from common.orchestration.payload_codec import EncryptionCodec  # noqa: E402
from common.orchestration.temporal_client import _data_converter  # noqa: E402


def _key() -> bytes:
    return b"0" * 32


def _json_payload(obj) -> Payload:
    return Payload(metadata={"encoding": b"json/plain"}, data=json.dumps(obj).encode())


@pytest.mark.asyncio
async def test_round_trip_recovers_the_original_payload_exactly():
    codec = EncryptionCodec(_key())
    original = _json_payload({"config": {"llm": {"api_key": "sk-ant-secret", "model": "claude-sonnet-5"}}})

    [encoded] = await codec.encode([original])
    [decoded] = await codec.decode([encoded])

    assert json.loads(decoded.data.decode()) == json.loads(original.data.decode())


@pytest.mark.asyncio
async def test_only_sensitive_field_values_are_masked_everything_else_stays_plain():
    codec = EncryptionCodec(_key())
    original = _json_payload(
        {
            "capability": "generate_change",
            "prompt": "remove zone and subvenue fields",
            "config": {
                "llm": {"api_key": "sk-ant-secret", "provider": "anthropic", "model": "claude-sonnet-5"},
                "repo": {"pat": "ghp_supersecret", "url": "https://github.com/x/y"},
            },
            "results": {"generate_change": {"diff": "some diff text, not a secret"}},
        }
    )

    [encoded] = await codec.encode([original])

    # Still ordinary JSON — a viewer with no codec (e.g. the Temporal Web
    # UI) can read it directly, not just an opaque blob.
    assert encoded.metadata["encoding"] == b"json/plain"
    obj = json.loads(encoded.data.decode())

    # Non-sensitive fields untouched and fully readable.
    assert obj["capability"] == "generate_change"
    assert obj["prompt"] == "remove zone and subvenue fields"
    assert obj["config"]["llm"]["provider"] == "anthropic"
    assert obj["config"]["llm"]["model"] == "claude-sonnet-5"
    assert obj["config"]["repo"]["url"] == "https://github.com/x/y"
    assert obj["results"]["generate_change"]["diff"] == "some diff text, not a secret"

    # Only the sensitive values are masked, and the raw secret is nowhere
    # in the encoded bytes at all.
    assert obj["config"]["llm"]["api_key"] != "sk-ant-secret"
    assert obj["config"]["llm"]["api_key"].startswith("enc:v1:")
    assert obj["config"]["repo"]["pat"] != "ghp_supersecret"
    assert obj["config"]["repo"]["pat"].startswith("enc:v1:")
    assert b"sk-ant-secret" not in encoded.data
    assert b"ghp_supersecret" not in encoded.data


@pytest.mark.asyncio
async def test_decode_recovers_the_real_secret_values():
    codec = EncryptionCodec(_key())
    original = _json_payload({"config": {"llm": {"api_key": "sk-ant-secret"}, "repo": {"pat": "ghp_supersecret"}}})

    [encoded] = await codec.encode([original])
    [decoded] = await codec.decode([encoded])

    obj = json.loads(decoded.data.decode())
    assert obj["config"]["llm"]["api_key"] == "sk-ant-secret"
    assert obj["config"]["repo"]["pat"] == "ghp_supersecret"


@pytest.mark.asyncio
async def test_decode_passes_through_values_not_tagged_as_encrypted():
    # History written before this codec was enabled (or a field that was
    # never set) has plain values mixed in — decode must not choke on those.
    codec = EncryptionCodec(_key())
    plain = _json_payload({"config": {"llm": {"api_key": "sk-plain-not-encrypted"}}})

    [decoded] = await codec.decode([plain])

    assert json.loads(decoded.data.decode())["config"]["llm"]["api_key"] == "sk-plain-not-encrypted"


@pytest.mark.asyncio
async def test_non_json_payloads_are_left_untouched():
    codec = EncryptionCodec(_key())
    binary = Payload(metadata={"encoding": b"binary/null"}, data=b"\x00\x01\x02")

    encoded = await codec.encode([binary])
    decoded = await codec.decode([binary])

    assert encoded == [binary]
    assert decoded == [binary]


def test_rejects_a_key_that_is_not_32_bytes():
    with pytest.raises(ValueError, match="32 bytes"):
        EncryptionCodec(b"too-short")


def test_data_converter_refuses_to_run_without_a_key():
    # Fail closed: no key would mean every request's LLM key, PAT and license
    # sit in plaintext in Temporal's history.
    for missing in (None, ""):
        with pytest.raises(RuntimeError, match="TEMPORAL_PAYLOAD_ENCRYPTION_KEY"):
            _data_converter(missing)


def test_data_converter_allows_plaintext_only_with_the_explicit_opt_out():
    from temporalio.converter import DataConverter

    assert _data_converter(None, allow_plaintext=True) is DataConverter.default
    assert _data_converter("", allow_plaintext=True) is DataConverter.default


def test_the_opt_out_comes_from_its_env_var(monkeypatch):
    from common.orchestration.temporal_client import data_converter_from_settings
    from common.settings import Settings

    monkeypatch.delenv("TEMPORAL_PAYLOAD_ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("ALLOW_PLAINTEXT_TEMPORAL_PAYLOADS", raising=False)
    with pytest.raises(RuntimeError):
        data_converter_from_settings(Settings(_env_file=None))
    monkeypatch.setenv("ALLOW_PLAINTEXT_TEMPORAL_PAYLOADS", "true")
    assert data_converter_from_settings(Settings(_env_file=None)) is not None


def test_a_key_wins_over_the_opt_out():
    converter = _data_converter(base64.b64encode(_key()).decode(), allow_plaintext=True)
    assert isinstance(converter.payload_codec, EncryptionCodec)


def test_data_converter_encodes_failure_attributes_when_key_configured():
    from temporalio.converter import DefaultFailureConverterWithEncodedAttributes

    converter = _data_converter(base64.b64encode(_key()).decode())
    assert isinstance(converter.failure_converter, DefaultFailureConverterWithEncodedAttributes)


@pytest.mark.asyncio
async def test_a_real_failure_round_trips_with_no_plaintext_secret_in_it():
    from temporalio.api.failure.v1 import Failure
    from temporalio.exceptions import ApplicationError

    pat = "ghp_" + "B" * 36
    converter = _data_converter(base64.b64encode(_key()).decode())
    try:
        raise RuntimeError(f"git push failed: unable to access 'https://x-access-token:{pat}@github.com/x/y'")
    except RuntimeError as exc:
        error = exc

    failure = Failure()
    await converter.encode_failure(error, failure)

    # What Temporal would store: neither the message nor the stack trace
    # carries the secret anywhere.
    assert pat.encode() not in failure.SerializeToString()
    assert failure.message == "Encoded failure"
    attributes = json.loads(failure.encoded_attributes.data.decode())
    assert attributes["message"].startswith("enc:v1:")
    assert attributes["stack_trace"].startswith("enc:v1:")

    decoded = await converter.decode_failure(failure)
    assert isinstance(decoded, ApplicationError)
    assert pat in decoded.message


@pytest.mark.asyncio
async def test_a_payload_merely_containing_message_is_not_masked():
    codec = EncryptionCodec(_key())
    original = _json_payload({"message": "hello", "stack_trace": "t", "other": 1})

    [encoded] = await codec.encode([original])

    assert json.loads(encoded.data.decode()) == {"message": "hello", "stack_trace": "t", "other": 1}


@pytest.mark.asyncio
async def test_old_plaintext_failure_attributes_still_decode():
    codec = EncryptionCodec(_key())
    plain = _json_payload({"message": "old failure", "stack_trace": ""})

    [decoded] = await codec.decode([plain])

    assert json.loads(decoded.data.decode()) == {"message": "old failure", "stack_trace": ""}


@pytest.mark.asyncio
async def test_jenkins_token_and_any_suffixed_api_key_are_masked():
    codec = EncryptionCodec(_key())
    original = _json_payload(
        {
            "config": {
                "jenkins": {"auth": {"user": "ari", "token": "jenkins-secret-token"}},
                "llm": {"openai_api_key": "sk-openai-secret", "max_tokens": 100},
                "ari_agent_api_key": "agent-secret",
            }
        }
    )

    [encoded] = await codec.encode([original])
    obj = json.loads(encoded.data.decode())

    assert obj["config"]["jenkins"]["auth"]["token"].startswith("enc:v1:")
    assert obj["config"]["llm"]["openai_api_key"].startswith("enc:v1:")
    assert obj["config"]["ari_agent_api_key"].startswith("enc:v1:")
    assert obj["config"]["jenkins"]["auth"]["user"] == "ari"
    assert obj["config"]["llm"]["max_tokens"] == 100
    for secret in (b"jenkins-secret-token", b"sk-openai-secret", b"agent-secret"):
        assert secret not in encoded.data

    [decoded] = await codec.decode([encoded])
    assert json.loads(decoded.data.decode()) == json.loads(original.data.decode())


def test_data_converter_builds_a_codec_when_key_configured():
    converter = _data_converter(base64.b64encode(_key()).decode())

    assert converter.payload_codec is not None
    assert isinstance(converter.payload_codec, EncryptionCodec)


@pytest.mark.asyncio
async def test_the_trace_license_is_masked_and_the_rest_of_the_trace_block_is_not():
    # The caller's InsightFinder license rides in the request's `trace`
    # block, which travels in the workflow input like the LLM key does.
    codec = EncryptionCodec(_key())
    original = _json_payload(
        {
            "config": {
                "trace": {
                    "trace_project": "acme-MCP-Anthropic-x-x-LLM",
                    "trace_admin_user": "acme-admin",
                    "trace_admin_user_license": "if-license-secret",
                }
            }
        }
    )

    [encoded] = await codec.encode([original])
    trace = json.loads(encoded.data.decode())["config"]["trace"]

    assert "if-license-secret" not in encoded.data.decode()
    assert trace["trace_admin_user_license"].startswith("enc:v1:")
    assert trace["trace_project"] == "acme-MCP-Anthropic-x-x-LLM"
    assert trace["trace_admin_user"] == "acme-admin"


@pytest.mark.asyncio
async def test_a_large_payload_is_masked_then_compressed_and_comes_back_whole():
    codec = EncryptionCodec(_key())
    rows = [[f"pod-{i}", i, "Running"] for i in range(40_000)]
    original = _json_payload({"config": {"llm": {"api_key": "sk-ant-secret"}}, "table": rows, "data": {"table": rows}})

    [encoded] = await codec.encode([original])
    [decoded] = await codec.decode([encoded])

    assert encoded.metadata["encoding"] == b"binary/xz" and len(encoded.data) < len(original.data) / 8
    inner = Payload.FromString(lzma.decompress(encoded.data))
    assert inner.metadata["encoding"] == b"json/plain" and b"sk-ant-secret" not in inner.data
    assert json.loads(decoded.data) == json.loads(original.data)


@pytest.mark.asyncio
async def test_a_payload_that_unpacks_to_too_much_or_is_cut_short_is_refused(monkeypatch):
    codec = EncryptionCodec(_key())
    [encoded] = await codec.encode([_json_payload({"log": "x" * 1_000_000})])
    cut = Payload(metadata=encoded.metadata, data=encoded.data[:-20])
    with pytest.raises(ValueError, match="incomplete"):
        await codec.decode([cut])

    monkeypatch.setattr(payload_codec, "MAX_UNPACKED_BYTES", 500_000)
    with pytest.raises(ValueError, match="unpacks to more than"):
        await codec.decode([encoded])
    with pytest.raises(ValueError, match="can be read back"):
        await codec.encode([_json_payload({"log": "x" * 1_000_000})])


@pytest.mark.asyncio
async def test_a_payload_with_nothing_masked_is_returned_without_being_parsed(monkeypatch):
    codec = EncryptionCodec(_key())
    plain = _json_payload({"message": "ok", "rows": [[i, "Running"] for i in range(60_000)]})
    masked = _json_payload({"api_key": "sk-ant-secret"})
    [large, secret] = await codec.encode([plain, masked])

    walked = []
    walk = payload_codec._walk
    monkeypatch.setattr(payload_codec, "_walk", lambda obj, fn: walked.append(obj) or walk(obj, fn))
    [whole, opened] = await codec.decode([large, secret])

    assert large.metadata["encoding"] == b"binary/xz" and json.loads(whole.data) == json.loads(plain.data)
    assert json.loads(opened.data) == {"api_key": "sk-ant-secret"}
    assert all("rows" not in obj for obj in walked if isinstance(obj, dict)) and walked
