"""Unit tests for the OpenAI chat client (no network).

Replaces `test_litellm_client.py` (ARX-75). The SDK is stubbed at the client instance, which
is where the real boundary is -- patching `openai.AsyncOpenAI` globally would also hide the
`max_retries=0` choice, and that choice matters: the Celery tasks own their own retry budgets
and a silent SDK retry inside a bounded task spends that budget without saying so.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import BaseModel

from src.clients.base_llm_client import model_without_prefix, provider_from_model
from src.clients.openai_client import OpenAIClient
from src.exceptions import LLMTimeoutError


class SampleResponse(BaseModel):
    answer: str


@pytest.fixture
def messages():
    return [{"role": "user", "content": "hi"}]


@pytest.fixture
def client():
    return OpenAIClient(api_key="k", model="openai/gpt-5-nano", timeout=5.0)


def _completion(content: str = "hello", *, tokens: bool = True):
    r = MagicMock()
    r.choices = [MagicMock()]
    r.choices[0].message.content = content
    if tokens:
        r.usage = MagicMock(prompt_tokens=1, completion_tokens=2, total_tokens=3)
    else:
        r.usage = None
    return r


@pytest.mark.unit
class TestModelRouting:
    def test_provider_prefix_is_read(self):
        assert provider_from_model("openai/gpt-5-nano") == "openai"
        assert provider_from_model("anthropic/claude-haiku-4-5-20251001") == "anthropic"

    def test_bare_model_is_treated_as_openai(self):
        """Older config values carry no prefix and must keep working."""
        assert provider_from_model("gpt-5-nano") == "openai"

    def test_prefix_is_stripped_for_the_sdk(self):
        assert model_without_prefix("openai/gpt-5-nano") == "gpt-5-nano"
        assert model_without_prefix("gpt-5-nano") == "gpt-5-nano"

    def test_properties(self, client):
        assert client.provider_name == "openai"
        assert client.model == "openai/gpt-5-nano"


@pytest.mark.unit
class TestGenerateCompletion:
    async def test_returns_content_and_sends_the_bare_model_id(self, client, messages):
        client._client.chat.completions.create = AsyncMock(return_value=_completion("hello"))

        out = await client.generate_completion(messages)

        assert out == "hello"
        kwargs = client._client.chat.completions.create.await_args.kwargs
        # The SDK must not receive the routed `openai/` form.
        assert kwargs["model"] == "gpt-5-nano"

    async def test_missing_usage_does_not_raise(self, client, messages):
        """`usage` is absent when the provider omits it; logging must tolerate that."""
        client._client.chat.completions.create = AsyncMock(
            return_value=_completion("x", tokens=False)
        )
        assert await client.generate_completion(messages) == "x"

    async def test_none_content_becomes_empty_string(self, client, messages):
        client._client.chat.completions.create = AsyncMock(return_value=_completion(None))
        assert await client.generate_completion(messages) == ""

    async def test_model_override_wins(self, client, messages):
        client._client.chat.completions.create = AsyncMock(return_value=_completion())
        await client.generate_completion(messages, model="openai/gpt-4o-mini")
        assert client._client.chat.completions.create.await_args.kwargs["model"] == "gpt-4o-mini"

    async def test_timeout_raises_llm_timeout_error(self, messages):
        c = OpenAIClient(api_key="k", timeout=0.01)

        async def hang(**_):
            import asyncio

            await asyncio.sleep(1)

        c._client.chat.completions.create = hang
        with pytest.raises(LLMTimeoutError) as exc:
            await c.generate_completion(messages)
        # provider lands in `details`, not as an attribute (see exceptions.LLMTimeoutError).
        assert exc.value.details["provider"] == "openai"


@pytest.mark.unit
class TestGenerateStream:
    @staticmethod
    def _chunks(*texts, include_empty_choices: bool = False):
        out = []
        if include_empty_choices:
            # A real stream opens with a chunk carrying no choices; iterating it must not
            # raise an IndexError.
            empty = MagicMock()
            empty.choices = []
            out.append(empty)
        for t in texts:
            c = MagicMock()
            c.choices = [MagicMock()]
            c.choices[0].delta.content = t
            out.append(c)
        return out

    async def _stream_of(self, chunks):
        for c in chunks:
            yield c

    async def test_yields_token_text(self, client, messages):
        chunks = self._chunks("a", "b")
        client._client.chat.completions.create = AsyncMock(return_value=self._stream_of(chunks))
        assert [t async for t in client.generate_stream(messages)] == ["a", "b"]

    async def test_skips_empty_deltas_and_choiceless_chunks(self, client, messages):
        chunks = self._chunks("a", None, "", "b", include_empty_choices=True)
        client._client.chat.completions.create = AsyncMock(return_value=self._stream_of(chunks))
        assert [t async for t in client.generate_stream(messages)] == ["a", "b"]


@pytest.mark.unit
class TestGenerateStructured:
    async def test_returns_the_parsed_model(self, client, messages):
        parsed = SampleResponse(answer="yes")
        resp = MagicMock()
        resp.choices = [MagicMock()]
        resp.choices[0].message.parsed = parsed
        client._client.chat.completions.parse = AsyncMock(return_value=resp)

        out = await client.generate_structured(messages, SampleResponse)

        assert out is parsed
        assert client._client.chat.completions.parse.await_args.kwargs["response_format"] is (
            SampleResponse
        )

    async def test_structured_model_override_is_used(self, messages):
        c = OpenAIClient(api_key="k", model="openai/a", structured_output_model="openai/b")
        resp = MagicMock()
        resp.choices = [MagicMock()]
        resp.choices[0].message.parsed = SampleResponse(answer="y")
        c._client.chat.completions.parse = AsyncMock(return_value=resp)

        await c.generate_structured(messages, SampleResponse)

        assert c._client.chat.completions.parse.await_args.kwargs["model"] == "b"

    async def test_refusal_raises_rather_than_returning_nothing(self, client, messages):
        """A refusal or a length-truncated response must not read as empty data.

        Triage calls this per batch; a None slipping through would look like "no papers
        qualified" instead of "the call failed".
        """
        resp = MagicMock()
        resp.choices = [MagicMock()]
        resp.choices[0].message.parsed = None
        resp.choices[0].message.refusal = "nope"
        resp.choices[0].finish_reason = "stop"
        client._client.chat.completions.parse = AsyncMock(return_value=resp)

        with pytest.raises(ValueError, match="no parsed object"):
            await client.generate_structured(messages, SampleResponse)

    async def test_truncation_names_the_finish_reason(self, client, messages):
        """`length` and a refusal need different fixes, so the error has to tell them apart.

        A fixed output cap truncated every batched triage call and the message said only
        "refusal=None", which reads as a model refusal rather than as our own cap (ARX-77).
        """
        resp = MagicMock()
        resp.choices = [MagicMock()]
        resp.choices[0].message.parsed = None
        resp.choices[0].message.refusal = None
        resp.choices[0].finish_reason = "length"
        client._client.chat.completions.parse = AsyncMock(return_value=resp)

        with pytest.raises(ValueError, match="finish_reason=length"):
            await client.generate_structured(messages, SampleResponse)

    async def test_no_output_cap_is_sent_by_default(self, client, messages):
        """The batched callers have no fixed output size, so they must not inherit a cap.

        A 20-abstract triage batch needs many results' worth of output, and on a reasoning
        model the hidden reasoning tokens come out of the same budget: a cap sized for one
        answer truncated 1120 of 1613 candidates into parse failures (ARX-77).
        """
        resp = MagicMock()
        resp.choices = [MagicMock()]
        resp.choices[0].message.parsed = SampleResponse(answer="y")
        client._client.chat.completions.parse = AsyncMock(return_value=resp)

        await client.generate_structured(messages, SampleResponse)

        assert (
            "max_completion_tokens" not in client._client.chat.completions.parse.await_args.kwargs
        )

    async def test_an_explicit_cap_is_passed_through(self, client, messages):
        resp = MagicMock()
        resp.choices = [MagicMock()]
        resp.choices[0].message.parsed = SampleResponse(answer="y")
        client._client.chat.completions.parse = AsyncMock(return_value=resp)

        await client.generate_structured(messages, SampleResponse, max_tokens=256)

        kwargs = client._client.chat.completions.parse.await_args.kwargs
        assert kwargs["max_completion_tokens"] == 256


def _usage_response(*, tier: str = "flex"):
    """A structured response carrying real usage figures."""
    r = MagicMock()
    r.choices = [MagicMock()]
    r.choices[0].message.parsed = SampleResponse(answer="yes")
    r.choices[0].finish_reason = "stop"
    r.usage = MagicMock(prompt_tokens=1000, completion_tokens=300)
    r.usage.prompt_tokens_details = MagicMock(cached_tokens=200)
    r.usage.completion_tokens_details = MagicMock(reasoning_tokens=120)
    r.service_tier = tier
    return r


@pytest.mark.unit
class TestUsageReporting:
    async def test_structured_call_reports_tokens_and_tier(self, messages):
        from src.clients.llm_usage import usage_scope

        c = OpenAIClient(api_key="k", model="openai/gpt-6-luna")
        c._client.chat.completions.parse = AsyncMock(return_value=_usage_response(tier="default"))
        with usage_scope() as totals:
            await c.generate_structured(messages, SampleResponse)
        assert totals.calls == 1
        assert totals.prompt_tokens == 1000
        assert totals.cached_tokens == 200
        assert totals.completion_tokens == 300
        assert totals.reasoning_tokens == 120
        assert totals.tiers == {"default": 1}
        assert totals.unpriced_calls == 0

    async def test_stream_asks_for_usage(self, client, messages):
        async def empty():
            return
            yield

        client._client.chat.completions.create = AsyncMock(return_value=empty())
        _ = [t async for t in client.generate_stream(messages)]
        kwargs = client._client.chat.completions.create.call_args.kwargs
        assert kwargs["stream_options"] == {"include_usage": True}
        assert "service_tier" not in kwargs


@pytest.mark.unit
class TestFlexTier:
    @pytest.fixture
    def flex_client(self):
        return OpenAIClient(
            api_key="k", model="openai/gpt-6-luna", service_tier="flex", flex_timeout=5.0
        )

    async def test_flex_is_requested_when_configured(self, flex_client, messages):
        flex_client._client.chat.completions.parse = AsyncMock(return_value=_usage_response())
        await flex_client.generate_structured(messages, SampleResponse)
        kwargs = flex_client._client.chat.completions.parse.call_args.kwargs
        assert kwargs["service_tier"] == "flex"

    async def test_no_tier_is_sent_by_default(self, client, messages):
        client._client.chat.completions.parse = AsyncMock(return_value=_usage_response())
        await client.generate_structured(messages, SampleResponse)
        assert "service_tier" not in client._client.chat.completions.parse.call_args.kwargs

    async def test_a_refused_flex_call_falls_back_and_pauses_flex(self, flex_client, messages):
        import httpx
        import openai

        from src.clients.llm_usage import usage_scope

        refused = openai.RateLimitError(
            "Resource Unavailable",
            response=httpx.Response(429, request=httpx.Request("POST", "https://x")),
            body=None,
        )
        parse = AsyncMock(
            side_effect=[refused, _usage_response(tier="default"), _usage_response(tier="default")]
        )
        flex_client._client.chat.completions.parse = parse
        with usage_scope() as totals:
            await flex_client.generate_structured(messages, SampleResponse)
            await flex_client.generate_structured(messages, SampleResponse)

        tiers = [call.kwargs.get("service_tier") for call in parse.call_args_list]
        # Refused on flex, sent again on standard, and the next call skips flex entirely.
        assert tiers == ["flex", None, None]
        assert totals.flex_fallbacks == 1
        assert totals.tiers == {"default": 2}

    async def test_a_slow_flex_call_falls_back(self, messages):
        import asyncio

        c = OpenAIClient(api_key="k", service_tier="flex", flex_timeout=0.01, timeout=5.0)

        async def parse(**kwargs):
            if kwargs.get("service_tier") == "flex":
                await asyncio.sleep(1)
            return _usage_response(tier="default")

        c._client.chat.completions.parse = parse
        result = await c.generate_structured(messages, SampleResponse)
        assert result.answer == "yes"
        assert c._flex_active() is False

    async def test_other_errors_are_not_retried_on_standard(self, flex_client, messages):
        flex_client._client.chat.completions.parse = AsyncMock(side_effect=ValueError("bad"))
        with pytest.raises(ValueError):
            await flex_client.generate_structured(messages, SampleResponse)
        assert flex_client._client.chat.completions.parse.await_count == 1
