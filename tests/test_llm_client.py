import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import anthropic
import httpx
import openai
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from common import planner  # noqa: E402
from common.llm import client as llm_client  # noqa: E402


@pytest.mark.asyncio
async def test_openai_complete_uses_responses_api_and_returns_output_text():
    fake_response = SimpleNamespace(output_text="the plan")
    fake_client = SimpleNamespace(responses=SimpleNamespace(create=AsyncMock(return_value=fake_response)))

    with patch.object(llm_client, "AsyncOpenAI", return_value=fake_client) as ctor:
        result = await llm_client.complete(
            {"provider": "openai", "api_key": "sk-test", "model": "gpt-5"},
            "system prompt",
            "user prompt",
        )

    ctor.assert_called_once_with(
        api_key="sk-test", base_url=None, timeout=llm_client._TIMEOUT_SECONDS, max_retries=llm_client._MAX_RETRIES
    )
    fake_client.responses.create.assert_awaited_once_with(
        model="gpt-5", instructions="system prompt", input="user prompt"
    )
    assert result == "the plan"


@pytest.mark.asyncio
async def test_anthropic_complete_uses_messages_api_and_concatenates_text_blocks():
    blocks = [
        SimpleNamespace(type="text", text="hello "),
        SimpleNamespace(type="tool_use", text=None),
        SimpleNamespace(type="text", text="world"),
    ]
    fake_response = SimpleNamespace(content=blocks)
    fake_client = SimpleNamespace(messages=SimpleNamespace(create=AsyncMock(return_value=fake_response)))

    with patch.object(llm_client, "AsyncAnthropic", return_value=fake_client) as ctor:
        result = await llm_client.complete(
            {"provider": "anthropic", "api_key": "sk-ant-test", "model": "claude-opus-5"},
            "system prompt",
            "user prompt",
        )

    ctor.assert_called_once_with(
        api_key="sk-ant-test", base_url=None, timeout=llm_client._TIMEOUT_SECONDS, max_retries=llm_client._MAX_RETRIES
    )
    fake_client.messages.create.assert_awaited_once_with(
        model="claude-opus-5",
        max_tokens=16000,
        system="system prompt",
        messages=[{"role": "user", "content": "user prompt"}],
    )
    assert result == "hello world"


def _chat_completion(content, usage=None):
    message = SimpleNamespace(content=content)
    return SimpleNamespace(choices=[SimpleNamespace(message=message)], model="kimi-k3.1-pro", usage=usage)


def _fake_moonshot(response):
    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(return_value=response))))


@pytest.mark.asyncio
async def test_moonshot_complete_uses_chat_completions_on_the_international_endpoint():
    fake_client = _fake_moonshot(_chat_completion("the plan"))

    with patch.object(llm_client, "AsyncOpenAI", return_value=fake_client) as ctor:
        result = await llm_client.complete(
            {"provider": "moonshotai", "api_key": "sk-kimi", "model": "kimi-k3.1-pro"},
            "system prompt",
            "user prompt",
        )

    ctor.assert_called_once_with(
        api_key="sk-kimi",
        base_url="https://api.moonshot.ai/v1",
        timeout=llm_client._TIMEOUT_SECONDS,
        max_retries=llm_client._MAX_RETRIES,
    )
    fake_client.chat.completions.create.assert_awaited_once_with(
        model="kimi-k3.1-pro",
        max_tokens=4096,
        messages=[
            {"role": "system", "content": "system prompt"},
            {"role": "user", "content": "user prompt"},
        ],
    )
    assert result == "the plan"


@pytest.mark.asyncio
async def test_moonshot_honours_a_base_url_override_and_a_mixed_case_provider():
    fake_client = _fake_moonshot(_chat_completion("ok"))

    with patch.object(llm_client, "AsyncOpenAI", return_value=fake_client) as ctor:
        await llm_client.complete(
            {"provider": "MoonshotAI", "api_key": "k", "model": "kimi-k3.1-pro", "base_url": "https://llm-proxy.test/v1"},
            "s",
            "u",
        )

    assert ctor.call_args.kwargs["base_url"] == "https://llm-proxy.test/v1"


@pytest.mark.asyncio
async def test_moonshot_with_no_content_returns_empty_text_instead_of_none():
    with patch.object(llm_client, "AsyncOpenAI", return_value=_fake_moonshot(_chat_completion(None))):
        assert await llm_client.complete({"provider": "moonshotai", "api_key": "k", "model": "m"}, "s", "u") == ""
    with patch.object(llm_client, "AsyncOpenAI", return_value=_fake_moonshot(SimpleNamespace(choices=[]))):
        assert await llm_client.complete({"provider": "moonshotai", "api_key": "k", "model": "m"}, "s", "u") == ""


def test_chat_completions_usage_maps_prompt_and_completion_tokens():
    usage = SimpleNamespace(prompt_tokens=120, completion_tokens=30, prompt_tokens_details=None, cached_tokens=100)
    assert llm_client._chat_completions_usage(_chat_completion("x", usage)) == {
        "model": "kimi-k3.1-pro",
        "input_tokens": 120,
        "output_tokens": 30,
        "cache_read": 100,
        "cache_write": 0,
    }


@pytest.mark.asyncio
async def test_a_rejected_moonshot_key_names_the_provider_and_no_key():
    exc = _status_error(openai.AuthenticationError, 401, "Invalid Authentication: sk-kimi-abcdefgh")
    fake = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(side_effect=exc))))
    with patch.object(llm_client, "AsyncOpenAI", return_value=fake):
        with pytest.raises(llm_client.LLMProviderError) as raised:
            await llm_client.complete({"provider": "moonshotai", "api_key": "sk-kimi", "model": "m"}, "s", "u")

    assert str(raised.value) == "moonshotai rejected the API key (HTTP 401)"


def test_every_agent_kinds_llm_schema_accepts_moonshotai():
    from ari_oncall_agent.schemas import LLMConfig as OncallLLMConfig
    from k8s_agent.schemas import LLMConfig as K8sLLMConfig

    for schema in (OncallLLMConfig, K8sLLMConfig):
        assert schema(provider="moonshotai", api_key="k", model="kimi-k3.1-pro").provider == "moonshotai"


@pytest.mark.asyncio
async def test_a_request_can_set_its_own_anthropic_output_limit():
    create = AsyncMock(return_value=SimpleNamespace(content=[], stop_reason="end_turn"))
    with patch.object(llm_client, "AsyncAnthropic", return_value=SimpleNamespace(messages=SimpleNamespace(create=create))):
        await llm_client.complete({"provider": "anthropic", "api_key": "k", "model": "m", "max_tokens": 2000}, "s", "u")
    assert create.await_args.kwargs["max_tokens"] == 2000


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [[], [SimpleNamespace(type="text", text='{"steps": [')]])
async def test_an_anthropic_answer_cut_off_at_the_limit_is_an_error_not_an_answer(content):
    create = AsyncMock(return_value=SimpleNamespace(content=content, stop_reason="max_tokens"))
    with patch.object(llm_client, "AsyncAnthropic", return_value=SimpleNamespace(messages=SimpleNamespace(create=create))):
        with pytest.raises(llm_client.LLMOutputTruncated, match="m was cut off at its output limit of 16000 tokens"):
            await llm_client.complete({"provider": "anthropic", "api_key": "k", "model": "m"}, "s", "u")


@pytest.mark.asyncio
async def test_an_openai_answer_cut_off_at_the_limit_is_an_error_not_an_answer():
    response = SimpleNamespace(output_text="half", incomplete_details=SimpleNamespace(reason="max_output_tokens"))
    fake = SimpleNamespace(responses=SimpleNamespace(create=AsyncMock(return_value=response)))
    with patch.object(llm_client, "AsyncOpenAI", return_value=fake):
        with pytest.raises(llm_client.LLMOutputTruncated, match="cut off at its output limit"):
            await llm_client.complete({"provider": "openai", "api_key": "k", "model": "m"}, "s", "u")


def _anthropic_answer(**fields):
    create = AsyncMock(return_value=SimpleNamespace(**fields))
    return patch.object(llm_client, "AsyncAnthropic", return_value=SimpleNamespace(messages=SimpleNamespace(create=create)))


def _openai_answer(**fields):
    create = AsyncMock(return_value=SimpleNamespace(**fields))
    return patch.object(llm_client, "AsyncOpenAI", return_value=SimpleNamespace(responses=SimpleNamespace(create=create)))


def _text(text):
    return [SimpleNamespace(type="text", text=text)]


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [[], _text("All pods are")])
@pytest.mark.parametrize(
    "stop_reason, error, says",
    [
        ("refusal", llm_client.LLMRefused, "m declined to answer this request"),
        ("model_context_window_exceeded", llm_client.LLMOutputTruncated, "do not fit its context window"),
    ],
)
async def test_an_anthropic_refusal_or_full_context_window_is_an_error_that_says_so(content, stop_reason, error, says):
    with _anthropic_answer(content=content, stop_reason=stop_reason):
        with pytest.raises(error, match=says):
            await llm_client.complete({"provider": "anthropic", "api_key": "k", "model": "m"}, "s", "u")


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_reason", ["end_turn", "stop_sequence", None])
async def test_a_whole_anthropic_answer_is_returned(stop_reason):
    with _anthropic_answer(content=_text("All pods are healthy"), stop_reason=stop_reason):
        assert await llm_client.complete({"provider": "anthropic", "api_key": "k", "model": "m"}, "s", "u") == "All pods are healthy"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields, error, says",
    [
        ({"status": "incomplete", "incomplete_details": SimpleNamespace(reason="content_filter")}, llm_client.LLMRefused, "content filter"),
        ({"status": "incomplete", "incomplete_details": SimpleNamespace(reason="max_messages")}, llm_client.LLMIncompleteAnswer, "max_messages"),
        ({"status": "failed", "error": SimpleNamespace(code="server_error", message="boom")}, llm_client.LLMIncompleteAnswer, "failed: server_error"),
        ({"status": "cancelled"}, llm_client.LLMIncompleteAnswer, "cancelled"),
        (
            {"status": "completed", "output": [
                SimpleNamespace(type="reasoning", content=None),
                SimpleNamespace(type="message", content=[SimpleNamespace(type="refusal", refusal="I can't help with that.")]),
            ]},
            llm_client.LLMRefused,
            "m declined to answer",
        ),
    ],
)
async def test_an_openai_answer_that_is_not_whole_is_an_error(fields, error, says):
    with _openai_answer(output_text="All pods are", **fields):
        with pytest.raises(error, match=says):
            await llm_client.complete({"provider": "openai", "api_key": "k", "model": "m"}, "s", "u")


@pytest.mark.asyncio
async def test_a_whole_openai_answer_is_returned():
    output = [SimpleNamespace(type="message", content=[SimpleNamespace(type="output_text", text="All pods are healthy")])]
    with _openai_answer(output_text="All pods are healthy", status="completed", incomplete_details=None, error=None, output=output):
        assert await llm_client.complete({"provider": "openai", "api_key": "k", "model": "m"}, "s", "u") == "All pods are healthy"


@pytest.mark.asyncio
async def test_unsupported_provider_raises():
    with pytest.raises(ValueError, match="Unsupported llm.provider"):
        await llm_client.complete({"provider": "cohere", "api_key": "x", "model": "y"}, "s", "u")


def test_the_sdk_deadline_fits_inside_the_activity_that_runs_it():
    """Both SDKs default to a 600s read timeout with max_retries=2 —
    measured in the deployed image (openai 3.19.2, anthropic 1.8.0) — so
    an unconfigured planner call could occupy 30 minutes, outliving the
    1200s `start_to_close_timeout` of the activity running it. Whatever
    these are tuned to, the worst case has to stay inside that budget.
    """
    worst_case = llm_client._TIMEOUT_SECONDS * (llm_client._MAX_RETRIES + 1)
    assert worst_case < 1200, f"worst-case planner call is {worst_case}s, past the activity's 1200s timeout"


def _status_error(cls, status, message):
    response = httpx.Response(status, request=httpx.Request("POST", "https://llm.example.com/v1"))
    return cls(message, response=response, body=None)


def _failing_openai(exc):
    return SimpleNamespace(responses=SimpleNamespace(create=AsyncMock(side_effect=exc)))


@pytest.mark.asyncio
async def test_a_rejected_key_error_carries_no_part_of_the_key():
    # The shape OpenAI really answers a wrong key with: first and last characters of the key intact.
    exc = _status_error(
        openai.AuthenticationError,
        401,
        "Error code: 401 - {'error': {'message': 'Incorrect API key provided: sk-proj-****************abcd. "
        "You can find your API key at https://platform.openai.com/account/api-keys.'}}",
    )
    with patch.object(llm_client, "AsyncOpenAI", return_value=_failing_openai(exc)):
        with pytest.raises(llm_client.LLMProviderError) as raised:
            await llm_client.complete({"provider": "openai", "api_key": "sk-x", "model": "m"}, "s", "u")

    assert str(raised.value) == "openai rejected the API key (HTTP 401)"
    assert raised.value.__cause__ is None and raised.value.__suppress_context__


@pytest.mark.asyncio
async def test_other_provider_errors_keep_their_detail_with_keys_masked():
    exc = _status_error(
        anthropic.BadRequestError,
        400,
        "model claude-nope not found; api key used: sk-ant-api03-abcdefgh, also sk-proj-****wxyz",
    )
    fake = SimpleNamespace(messages=SimpleNamespace(create=AsyncMock(side_effect=exc)))
    with patch.object(llm_client, "AsyncAnthropic", return_value=fake):
        with pytest.raises(llm_client.LLMProviderError) as raised:
            await llm_client.complete({"provider": "anthropic", "api_key": "k", "model": "m"}, "s", "u")

    text = str(raised.value)
    assert text.startswith("anthropic returned HTTP 400: model claude-nope not found")
    assert "abcdefgh" not in text and "wxyz" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message, secret",
    [
        ("api_key=abc123def456 is not valid", "abc123def456"),  # gitleaks:allow
        ("upstream said: Authorization: Bearer eyJhbGciOi.payload.sig failed", "eyJhbGciOi"),
        ("key 0123456789abcdef0123456789abcdef rejected", "0123456789abcdef0123456789abcdef"),
        ("gsk_abcdefghijk is invalid", "gsk_abcdefghijk"),
    ],
)
async def test_key_shapes_in_other_errors_are_masked(message, secret):
    exc = _status_error(openai.BadRequestError, 400, message)
    with patch.object(llm_client, "AsyncOpenAI", return_value=_failing_openai(exc)):
        with pytest.raises(llm_client.LLMProviderError) as raised:
            await llm_client.complete({"provider": "openai", "api_key": "k", "model": "m"}, "s", "u")
    assert secret not in str(raised.value)


@pytest.mark.asyncio
async def test_an_api_key_mention_without_a_key_is_left_readable():
    exc = _status_error(openai.RateLimitError, 429, "The api key for model gpt-4o: rate limit exceeded")
    with patch.object(llm_client, "AsyncOpenAI", return_value=_failing_openai(exc)):
        with pytest.raises(llm_client.LLMProviderError) as raised:
            await llm_client.complete({"provider": "openai", "api_key": "k", "model": "m"}, "s", "u")
    assert str(raised.value).endswith("The api key for model gpt-4o: rate limit exceeded")


@pytest.mark.asyncio
async def test_a_planning_failure_from_a_rejected_key_names_no_key():
    exc = _status_error(openai.AuthenticationError, 401, "Incorrect API key provided: sk-proj-****abcd.")
    config = {"llm": {"provider": "openai", "api_key": "sk-x", "model": "m"}}
    with patch.object(llm_client, "AsyncOpenAI", return_value=_failing_openai(exc)):
        with pytest.raises(llm_client.LLMProviderError) as raised:
            await planner.create_plan("check the pods", config)

    assert "abcd" not in str(raised.value)
