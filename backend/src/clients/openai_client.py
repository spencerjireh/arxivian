"""OpenAI chat client, on the vendor SDK.

Replaces the LiteLLM path (ARX-75). Messages already arrive in the OpenAI shape, so this is
the thin half of the two providers: no conversion, and structured output is native via
`chat.completions.parse`, which validates into the Pydantic model for us instead of us
parsing JSON out of a text field.

Timeout handling lives on `BaseLLMClient._timeout`, so a slow call raises `LLMTimeoutError`
here exactly as it does for Anthropic.

Every successful call reports its token usage through `clients/llm_usage.py`. A client built
with `service_tier="flex"` (triage) sends its calls on OpenAI's Flex tier, half the standard
price, slower, and refused with a 429 when OpenAI lacks capacity. A refused or timed-out flex
call is sent again at once on the standard tier, and flex is then paused for
`_FLEX_PAUSE_SECONDS`, so a run on a bad day finishes on the standard tier instead of paying
a flex timeout per batch.
"""

import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, TypeVar

import openai
from openai import AsyncOpenAI
from openai.types.chat import ChatCompletionMessageParam
from pydantic import BaseModel

from src.clients.base_llm_client import OPENAI, BaseLLMClient, model_without_prefix
from src.clients.llm_usage import as_int, record_flex_fallback, record_usage
from src.exceptions import LLMTimeoutError
from src.utils.logger import get_logger, truncate

log = get_logger(__name__)

T = TypeVar("T", bound=BaseModel)

# Models that reject a non-default `temperature`, learned at runtime. The reasoning models do:
# `gpt-5-nano` answers `temperature=0.3` with a 400 ("Only the default (1) value is
# supported"). LiteLLM hid this behind `drop_params = True`, so production has in fact never
# applied a temperature to OpenAI; dropping it here keeps that behaviour rather than starting
# to fail every call. Learned rather than hardcoded so a model list cannot go stale.
_NO_TEMPERATURE: set[str] = set()

FLEX = "flex"
# How long flex stays off after a refused or timed-out flex call. One hour covers the rest
# of a triage run, which is the point: a capacity shortage rarely clears within minutes, and
# each further flex attempt would cost a full flex timeout before falling back.
_FLEX_PAUSE_SECONDS = 3600.0


def _rejects_temperature(exc: openai.BadRequestError) -> bool:
    """True when a 400 is specifically about the `temperature` parameter."""
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict) and error.get("param") == "temperature":
            return True
    return "temperature" in str(exc) and "does not support" in str(exc)


class OpenAIClient(BaseLLMClient):
    """Chat, streaming and structured output against the OpenAI API."""

    def __init__(
        self,
        api_key: str,
        model: str = "openai/gpt-6-luna",
        timeout: float = 60.0,
        structured_output_model: str | None = None,
        service_tier: str | None = None,
        flex_timeout: float = 180.0,
    ):
        self._model = model
        self.default_timeout = timeout
        self._structured_output_model = structured_output_model
        # None sends no tier (the account default). Only "flex" changes behaviour here.
        self._service_tier = service_tier
        self._flex_timeout = flex_timeout
        self._flex_paused_until = 0.0
        # `max_retries=0`: retries are the caller's business. The scoring and triage tasks
        # own their own retry and timeout budgets, and a silent SDK retry inside a bounded
        # task burns that budget without telling anyone.
        self._client = AsyncOpenAI(api_key=api_key, max_retries=0)

    async def _create(self, *, model: str, temperature: float, **kwargs: object):
        """Create a completion, dropping `temperature` for models that reject it.

        The first rejection per model is remembered, so this costs one extra round trip once
        per process per model rather than on every call.
        """
        if model not in _NO_TEMPERATURE:
            try:
                return await self._client.chat.completions.create(
                    model=model, temperature=temperature, **kwargs
                )
            except openai.BadRequestError as exc:
                if not _rejects_temperature(exc):
                    raise
                log.info("openai dropping unsupported temperature", model=model)
                _NO_TEMPERATURE.add(model)
        return await self._client.chat.completions.create(model=model, **kwargs)

    def _flex_active(self) -> bool:
        return self._service_tier == FLEX and time.monotonic() >= self._flex_paused_until

    async def _call_on_tier(
        self,
        call: Callable[[dict[str, Any]], Awaitable[Any]],
        *,
        model: str,
        operation: str,
        timeout: float,
    ) -> Any:
        """Run `call` on the flex tier when configured, else (or on refusal) the standard one.

        `call` receives the extra request kwargs for the tier. A flex attempt has its own,
        longer timeout because Flex is slower by design; a 429 there means "no capacity",
        and OpenAI does not charge for it.
        """
        if self._flex_active():
            try:
                async with self._timeout(self._flex_timeout):
                    return await call({"service_tier": FLEX})
            except (openai.RateLimitError, LLMTimeoutError) as exc:
                self._flex_paused_until = time.monotonic() + _FLEX_PAUSE_SECONDS
                record_flex_fallback()
                log.warning(
                    "openai_flex_fallback",
                    model=model,
                    operation=operation,
                    error=f"{type(exc).__name__}: {exc}",
                    flex_paused_seconds=_FLEX_PAUSE_SECONDS,
                )
        async with self._timeout(timeout):
            return await call({})

    def _record(self, response: Any, *, model: str, operation: str, started: float) -> None:
        """Report one response's token usage (`llm_usage`)."""
        usage = getattr(response, "usage", None)
        prompt_details = getattr(usage, "prompt_tokens_details", None)
        completion_details = getattr(usage, "completion_tokens_details", None)
        tier = getattr(response, "service_tier", None)
        choices = getattr(response, "choices", None) or []
        finish = getattr(choices[0], "finish_reason", None) if choices else None
        record_usage(
            provider=OPENAI,
            model=model,
            operation=operation,
            # The tier OpenAI actually served, which is what it bills.
            service_tier=tier if isinstance(tier, str) else "default",
            prompt_tokens=as_int(getattr(usage, "prompt_tokens", None)),
            cached_tokens=as_int(getattr(prompt_details, "cached_tokens", None)),
            completion_tokens=as_int(getattr(usage, "completion_tokens", None)),
            reasoning_tokens=as_int(getattr(completion_details, "reasoning_tokens", None)),
            latency_seconds=time.monotonic() - started,
            finish_reason=finish if isinstance(finish, str) else None,
        )

    @property
    def provider_name(self) -> str:
        return OPENAI

    @property
    def model(self) -> str:
        return self._model

    async def generate_completion(
        self,
        messages: list[ChatCompletionMessageParam],
        model: str | None = None,
        temperature: float = 0.3,
        max_tokens: int = 1000,
        timeout: float | None = None,
    ) -> str:
        model_to_use = model_without_prefix(model or self._model)
        effective_timeout = timeout if timeout is not None else self.default_timeout

        log.debug(
            "openai request",
            model=model_to_use,
            messages=len(messages),
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=effective_timeout,
        )

        started = time.monotonic()
        response = await self._call_on_tier(
            lambda tier: self._create(
                model=model_to_use,
                messages=messages,
                temperature=temperature,
                max_completion_tokens=max_tokens,
                **tier,
            ),
            model=model_to_use,
            operation="completion",
            timeout=effective_timeout,
        )
        self._record(response, model=model_to_use, operation="completion", started=started)

        content = response.choices[0].message.content or ""
        log.debug("openai response", model=model_to_use, content=truncate(content, 2000))
        return content

    async def generate_stream(
        self,
        messages: list[ChatCompletionMessageParam],
        model: str | None = None,
        temperature: float = 0.3,
        max_tokens: int = 1000,
        timeout: float | None = None,
    ) -> AsyncIterator[str]:
        model_to_use = model_without_prefix(model or self._model)
        effective_timeout = timeout if timeout is not None else self.default_timeout

        log.debug(
            "openai stream request",
            model=model_to_use,
            messages=len(messages),
            timeout=effective_timeout,
        )

        # The timeout spans the whole stream, not just the first token: a stalled generation
        # halfway through is the failure that strands a chat turn.
        # Chat stays on the standard tier: a user is waiting on it. `include_usage` makes
        # the last chunk carry the token counts, which a stream otherwise never reports.
        started = time.monotonic()
        usage_chunk: Any = None
        async with self._timeout(effective_timeout):
            stream = await self._create(
                model=model_to_use,
                messages=messages,
                temperature=temperature,
                max_completion_tokens=max_tokens,
                stream=True,
                stream_options={"include_usage": True},
            )
            async for chunk in stream:
                if getattr(chunk, "usage", None) is not None:
                    usage_chunk = chunk
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                if delta and delta.content:
                    yield delta.content
        if usage_chunk is not None:
            self._record(usage_chunk, model=model_to_use, operation="stream", started=started)

    async def generate_structured(
        self,
        messages: list[ChatCompletionMessageParam],
        response_format: type[T],
        model: str | None = None,
        timeout: float | None = None,
        max_tokens: int | None = None,
    ) -> T:
        model_to_use = model_without_prefix(model or self._structured_output_model or self._model)
        effective_timeout = timeout if timeout is not None else self.default_timeout

        log.debug(
            "openai structured request",
            model=model_to_use,
            response_format=response_format.__name__,
            max_tokens=max_tokens,
            timeout=effective_timeout,
        )

        # Only sent when the caller asked for a bound. A fixed cap here truncated every
        # batched triage call: the 20-abstract schema needs far more than one result's
        # worth of output, and on a reasoning model the hidden reasoning tokens are drawn
        # from the same budget, so the visible JSON never completed (ARX-77).
        extra: dict[str, Any] = {}
        if max_tokens is not None:
            extra["max_completion_tokens"] = max_tokens

        started = time.monotonic()
        completion = await self._call_on_tier(
            lambda tier: self._client.chat.completions.parse(
                model=model_to_use,
                messages=messages,
                response_format=response_format,
                **extra,
                **tier,
            ),
            model=model_to_use,
            operation="structured",
            timeout=effective_timeout,
        )
        self._record(completion, model=model_to_use, operation="structured", started=started)

        parsed = completion.choices[0].message.parsed
        if parsed is None:
            # A refusal and a length-truncated response both land here, and they need
            # different fixes, so name which one it was. Callers treat this as a failed
            # batch rather than as empty data, which matters for triage: a silently empty
            # verdict set would read as "nothing qualified".
            choice = completion.choices[0]
            raise ValueError(
                "Structured output returned no parsed object "
                f"(finish_reason={choice.finish_reason}, refusal={choice.message.refusal})"
            )

        log.debug(
            "openai structured response", model=model_to_use, parsed=truncate(str(parsed), 500)
        )
        return parsed
