"""Unit tests for LLM usage accounting (`clients/llm_usage.py`)."""

import asyncio

import pytest

from src.clients.llm_usage import (
    as_int,
    estimate_cost_usd,
    record_flex_fallback,
    record_usage,
    usage_scope,
)


def _record(model: str = "gpt-6-luna", tier: str = "flex", **overrides):
    fields = {
        "provider": "openai",
        "model": model,
        "operation": "structured",
        "service_tier": tier,
        "prompt_tokens": 1_000_000,
        "cached_tokens": 0,
        "completion_tokens": 1_000_000,
        "reasoning_tokens": 400_000,
        "latency_seconds": 2.0,
    }
    fields.update(overrides)
    record_usage(**fields)


@pytest.mark.unit
class TestEstimateCost:
    def test_flex_is_half_the_standard_price(self):
        standard = estimate_cost_usd("gpt-6-luna", "default", 1_000_000, 0, 1_000_000)
        flex = estimate_cost_usd("gpt-6-luna", "flex", 1_000_000, 0, 1_000_000)
        assert standard == pytest.approx(0.60)
        assert flex == pytest.approx(0.30)

    def test_cached_tokens_are_billed_at_the_cached_rate(self):
        # 1M prompt tokens of which 1M cached: only the cached rate applies.
        cost = estimate_cost_usd("gpt-6-luna", "default", 1_000_000, 1_000_000, 0)
        assert cost == pytest.approx(0.01)

    def test_an_unlisted_model_has_no_estimate(self):
        """A wrong figure is worse than none: a model switch must not inherit a price."""
        assert estimate_cost_usd("glm-4.7-flashx", "default", 10, 0, 10) is None


@pytest.mark.unit
class TestUsageScope:
    def test_totals_add_up_across_calls_and_tiers(self):
        with usage_scope() as totals:
            _record(tier="flex")
            _record(tier="default", cached_tokens=500_000)
            record_flex_fallback()
        assert totals.calls == 2
        assert totals.prompt_tokens == 2_000_000
        assert totals.cached_tokens == 500_000
        assert totals.reasoning_tokens == 800_000
        assert totals.tiers == {"flex": 1, "default": 1}
        assert totals.flex_fallbacks == 1
        # flex 0.30 + standard (0.5M*0.10 + 0.5M*0.01 + 1M*0.50)/1M = 0.555
        assert totals.cost_usd == pytest.approx(0.855)
        assert totals.as_log()["llm_cost_usd"] == pytest.approx(0.855)

    def test_an_unpriced_call_is_counted_not_guessed(self):
        with usage_scope() as totals:
            _record(model="some-new-model")
        assert totals.calls == 1
        assert totals.unpriced_calls == 1
        assert totals.cost_usd == 0

    async def test_calls_from_gathered_tasks_reach_the_scope(self):
        """Triage classifies batches under asyncio.gather; each task copies the context."""

        async def call() -> None:
            await asyncio.sleep(0)
            _record()

        with usage_scope() as totals:
            await asyncio.gather(*(call() for _ in range(5)))
        assert totals.calls == 5

    def test_outside_a_scope_nothing_is_collected(self):
        _record()  # must not raise
        with usage_scope() as totals:
            pass
        assert totals.calls == 0


@pytest.mark.unit
def test_as_int_ignores_missing_and_mock_values():
    assert as_int(7) == 7
    assert as_int(None) == 0
    assert as_int(object()) == 0
    assert as_int(True) == 0
