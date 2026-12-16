"""Per-request LLM client factory: ARI's own model calls — the planner
(`common/planner.py`), the shared `respond` step, and every capability that
calls the `llm_complete` tool (configs/<kind>/tools.yaml). There is
deliberately no global/shared LLM key anywhere in this service — every call
is made with the provider, model, and API key carried in *that request's*
own `config.llm`, so a fresh SDK client is constructed per call rather than
cached.

Uses the official SDKs (openai>=3.14, anthropic>=1.6) rather than raw HTTP,
so we get their retry/timeout machinery and stay compatible as the APIs
evolve. Their *defaults*, however, are wrong for us and are overridden
below. Measured in the deployed image (openai 3.19.2, anthropic 1.8.0):
both ship `Timeout(connect=5, read=600, write=600, pool=600)` with
`max_retries=2`, so a hung planner call could occupy 600s x 3 = 30
minutes — longer than the 1200s `start_to_close_timeout` the activity
running it is given, meaning Temporal would kill the activity while the
SDK was still patiently waiting. Those defaults are tuned for a batch
script with no deadline of its own; this call has one.

This is unrelated to opencode's own LLM calls (opencode manages those
itself via the `provider.apiKey` written into its per-request
opencode.json — see tools/opencode_cli.py); this client exists solely for
ARI's own calls.
"""

import os

import anthropic
import openai
from anthropic import AsyncAnthropic
from openai import AsyncOpenAI
from opentelemetry.trace import SpanKind

from common import tracing
from common.redaction import redact_secrets

# One attempt, and how many times the SDK repeats one that failed. The
# Temporal step a call runs in has a time limit of its own, and the shorter
# one counts. Planning and the final reply get 120 s for the whole step
# (orchestration/workflow.py), so there an attempt that hangs uses up the
# step: the step's retry asks again, not the SDK's. The SDK's repeats help
# there only with calls that fail fast (429, 5xx, a dropped connection).
# Steps with more time (configs/<kind>/capabilities.yaml, 1200 s by
# default) can wait out a hung attempt and repeat it: 120 s x 3 = 6 minutes
# at worst. An answer that takes longer than 120 s to write never arrives:
# it is not streamed, so it times out however often it is asked for.
_TIMEOUT_SECONDS = float(os.getenv("LLM_TIMEOUT_SECONDS", "120"))
_MAX_RETRIES = int(os.getenv("LLM_MAX_RETRIES", "2"))

# Kimi (Moonshot AI, international platform). The id matches opencode's
# provider id, so the same `llm` block drives both this client and opencode.
MOONSHOT_PROVIDER = "moonshotai"
MOONSHOT_BASE_URL = "https://api.moonshot.ai/v1"

# The output cap of an Anthropic call when the request's `llm` names none. On models that think by default the
# thinking counts toward it, so it leaves room for both. Only tokens actually written are billed. It is an upper
# bound, not a promise: an answer must also be written within _TIMEOUT_SECONDS, so a much larger cap needs streaming
# and a longer timeout.
_MAX_OUTPUT_TOKENS = 16000


class LLMProviderError(RuntimeError):
    """A provider's error response, worded so that it carries no part of the API key."""


class LLMIncompleteAnswer(RuntimeError):
    """The model ended without a complete answer. What came back, if anything, is part of one and never used as one."""


class LLMOutputTruncated(LLMIncompleteAnswer):
    """The answer was cut off at a limit: the output cap, or the model's context window."""


class LLMRefused(LLMIncompleteAnswer):
    """The model, or the provider's content filter, declined to answer."""


def _provider_error(provider: str, exc: openai.APIStatusError | anthropic.APIStatusError) -> LLMProviderError:
    status = exc.status_code
    if status == 401:
        # The body of a rejected-key response is about the key, and nothing else in it helps.
        return LLMProviderError(f"{provider} rejected the API key (HTTP 401)")
    # The error text can quote the key it was sent; it reaches the reply and Temporal history.
    detail = redact_secrets(str(exc.message))
    return LLMProviderError(f"{provider} returned HTTP {status}: {detail[:1000]}")


async def complete(llm: dict, system_prompt: str, user_prompt: str) -> str:
    provider = llm["provider"].lower()
    if provider == "openai":
        call = _openai_complete
    elif provider == "anthropic":
        call = _anthropic_complete
    elif provider == MOONSHOT_PROVIDER:
        call = _moonshot_complete
    else:
        raise ValueError(f"Unsupported llm.provider: {provider!r}")

    if not tracing.active():
        text, _ = await _call(provider, call, llm, system_prompt, user_prompt)
        return text

    # One model call, so the span gets the token attributes. Keys follow the
    # traceloop spans mcp-service's own LLM calls produce. A provider error is
    # reworded inside the span, so the span records the key-free message.
    with tracing.span(
        f"llm:{provider}/{llm['model']}",
        kind=SpanKind.CLIENT,
        attributes={
            "gen_ai.operation.name": "chat",
            "gen_ai.system": provider,
            "gen_ai.request.model": llm["model"],
            "gen_ai.prompt.0.role": "system",
            "gen_ai.prompt.0.content": tracing.truncate(system_prompt),
            "gen_ai.prompt.1.role": "user",
            "gen_ai.prompt.1.content": tracing.truncate(user_prompt),
        },
    ) as span:
        text, usage = await _call(provider, call, llm, system_prompt, user_prompt)
        tracing.set_attributes(span, {
            "gen_ai.response.model": usage.get("model"),
            "gen_ai.completion.0.role": "assistant",
            "gen_ai.completion.0.content": tracing.truncate(text),
        })
        tracing.set_token_attributes(
            span, usage.get("input_tokens"), usage.get("output_tokens"),
            usage.get("cache_read"), usage.get("cache_write"), llm["model"],
        )
        return text


async def _call(provider: str, call, llm: dict, system_prompt: str, user_prompt: str) -> tuple[str, dict]:
    try:
        return await call(llm, system_prompt, user_prompt)
    except (openai.APIStatusError, anthropic.APIStatusError) as exc:
        # `from None`: the SDK exception, message and all, must not ride along as the cause.
        raise _provider_error(provider, exc) from None


async def _openai_complete(llm: dict, system_prompt: str, user_prompt: str) -> tuple[str, dict]:
    client = AsyncOpenAI(
        api_key=llm["api_key"],
        base_url=llm.get("base_url"),
        timeout=_TIMEOUT_SECONDS,
        max_retries=_MAX_RETRIES,
    )
    response = await client.responses.create(
        model=llm["model"],
        instructions=system_prompt,
        input=user_prompt,
    )
    _check_openai_answer(llm["model"], response)
    return response.output_text, _openai_usage(response)


async def _anthropic_complete(llm: dict, system_prompt: str, user_prompt: str) -> tuple[str, dict]:
    client = AsyncAnthropic(
        api_key=llm["api_key"],
        base_url=llm.get("base_url"),
        timeout=_TIMEOUT_SECONDS,
        max_retries=_MAX_RETRIES,
    )
    max_tokens = llm.get("max_tokens", _MAX_OUTPUT_TOKENS)
    response = await client.messages.create(
        model=llm["model"],
        max_tokens=max_tokens,
        system=system_prompt,
        messages=[{"role": "user", "content": user_prompt}],
    )
    stop_reason = getattr(response, "stop_reason", None)
    if stop_reason == "max_tokens":
        raise LLMOutputTruncated(f"the answer of {llm['model']} was cut off at its output limit of {max_tokens} tokens")
    if stop_reason == "model_context_window_exceeded":
        raise LLMOutputTruncated(f"the answer of {llm['model']} was cut off: the request and the answer do not fit its context window")
    if stop_reason == "refusal":
        raise LLMRefused(f"{llm['model']} declined to answer this request (stop reason: refusal)")
    text = "".join(block.text for block in response.content if block.type == "text")
    return text, _anthropic_usage(response)


async def _moonshot_complete(llm: dict, system_prompt: str, user_prompt: str) -> tuple[str, dict]:
    """Chat Completions, the interface opencode's own Kimi provider
    (`@ai-sdk/openai-compatible`) uses too, so ARI's calls and opencode's
    reach Moonshot the same way."""
    client = AsyncOpenAI(
        api_key=llm["api_key"],
        base_url=llm.get("base_url") or MOONSHOT_BASE_URL,
        timeout=_TIMEOUT_SECONDS,
        max_retries=_MAX_RETRIES,
    )
    response = await client.chat.completions.create(
        model=llm["model"],
        max_tokens=llm.get("max_tokens", 4096),
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    )
    text = (response.choices[0].message.content or "") if response.choices else ""
    return text, _chat_completions_usage(response)


def _check_openai_answer(model: str, response) -> None:
    """Raises unless the response is a whole answer."""
    reason = getattr(getattr(response, "incomplete_details", None), "reason", None)
    if reason == "max_output_tokens":
        raise LLMOutputTruncated(f"the answer of {model} was cut off at its output limit")
    if reason == "content_filter":
        raise LLMRefused(f"the answer of {model} was stopped by the provider's content filter")
    parts = [part for item in getattr(response, "output", None) or [] for part in getattr(item, "content", None) or []]
    if any(getattr(part, "type", None) == "refusal" for part in parts):
        raise LLMRefused(f"{model} declined to answer this request")
    status = getattr(response, "status", None)
    if reason or status in ("failed", "incomplete", "cancelled"):
        # The error's code is a fixed word; its message is the provider's own text and can quote the request.
        detail = reason or getattr(getattr(response, "error", None), "code", None)
        raise LLMIncompleteAnswer(f"{model} gave no complete answer ({status or 'incomplete'}{f': {detail}' if detail else ''})")


def _openai_usage(response) -> dict:
    """OpenAI's input_tokens already include cached ones."""
    usage = getattr(response, "usage", None)
    details = getattr(usage, "input_tokens_details", None)
    return {
        "model": getattr(response, "model", None),
        "input_tokens": getattr(usage, "input_tokens", 0) or 0,
        "output_tokens": getattr(usage, "output_tokens", 0) or 0,
        "cache_read": getattr(details, "cached_tokens", 0) or 0,
        "cache_write": 0,
    }


def _chat_completions_usage(response) -> dict:
    """Chat Completions' prompt_tokens already include cached ones."""
    usage = getattr(response, "usage", None)
    details = getattr(usage, "prompt_tokens_details", None)
    cache_read = getattr(details, "cached_tokens", None) or getattr(usage, "cached_tokens", 0) or 0
    return {
        "model": getattr(response, "model", None),
        "input_tokens": getattr(usage, "prompt_tokens", 0) or 0,
        "output_tokens": getattr(usage, "completion_tokens", 0) or 0,
        "cache_read": cache_read,
        "cache_write": 0,
    }


def _anthropic_usage(response) -> dict:
    """Anthropic's input_tokens exclude the cache, so the raw input total is
    the sum of all three — the same convention mcp-service records."""
    usage = getattr(response, "usage", None)
    cache_read = getattr(usage, "cache_read_input_tokens", 0) or 0
    cache_write = getattr(usage, "cache_creation_input_tokens", 0) or 0
    return {
        "model": getattr(response, "model", None),
        "input_tokens": (getattr(usage, "input_tokens", 0) or 0) + cache_read + cache_write,
        "output_tokens": getattr(usage, "output_tokens", 0) or 0,
        "cache_read": cache_read,
        "cache_write": cache_write,
    }
