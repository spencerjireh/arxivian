"""Token usage and cost accounting for LLM calls.

Every successful call logs one `llm_usage` line: model, operation, the service tier the
provider actually used, prompt / cached / completion / reasoning tokens, latency and an
estimated cost. A caller that wants a total for a unit of work (one triage run) opens a
`usage_scope()`; calls made inside it, including from tasks spawned by `asyncio.gather`, add
to the same `UsageTotals`. The scope lives in a context variable so the clients need no extra
parameter and the role-agnostic `BaseLLMClient` signature stays as it is.

The provider's own usage figures are what get logged. Cost is an estimate from the price
table below and is None for a model or tier the table does not list, so a model switch never
silently reports a wrong figure.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from src.utils.logger import get_logger

log = get_logger(__name__)

# USD per 1M tokens: (input, cached input, output), keyed by (bare model id, service tier).
# From the provider's pricing pages, read 2026-12-13. Reasoning tokens bill as output and are
# already inside the completion count. Add a row when a model goes into use.
PRICES_PER_MILLION: dict[tuple[str, str], tuple[float, float, float]] = {
    ("gpt-6-luna", "default"): (0.10, 0.01, 0.50),
    ("gpt-6-luna", "flex"): (0.05, 0.005, 0.25),
}


def as_int(value: Any) -> int:
    """A usage field as an int; SDK objects omit fields, and tests pass mocks."""
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def estimate_cost_usd(
    model: str, tier: str, prompt_tokens: int, cached_tokens: int, completion_tokens: int
) -> float | None:
    """Estimated cost of one call, or None when the price table has no row for it.

    Cached tokens are a subset of prompt tokens (OpenAI reports them that way), so they are
    billed at the cached rate and the remainder at the full input rate.
    """
    price = PRICES_PER_MILLION.get((model, tier))
    if price is None:
        return None
    full_in, cached_in, out = price
    uncached = max(0, prompt_tokens - cached_tokens)
    return (uncached * full_in + cached_tokens * cached_in + completion_tokens * out) / 1e6


@dataclass
class UsageTotals:
    """Running totals for one `usage_scope`."""

    calls: int = 0
    prompt_tokens: int = 0
    cached_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    latency_seconds: float = 0.0
    cost_usd: float = 0.0
    # Calls the price table could not price; a non-zero count means cost_usd is a floor.
    unpriced_calls: int = 0
    # Calls per service tier actually used, e.g. {"flex": 160, "default": 6}.
    tiers: dict[str, int] = field(default_factory=dict)
    # Flex attempts that failed and were sent again on the standard tier.
    flex_fallbacks: int = 0

    def as_log(self) -> dict[str, Any]:
        """Fields for a summary log line, prefixed so they read as LLM usage."""
        return {
            "llm_calls": self.calls,
            "llm_prompt_tokens": self.prompt_tokens,
            "llm_cached_tokens": self.cached_tokens,
            "llm_completion_tokens": self.completion_tokens,
            "llm_reasoning_tokens": self.reasoning_tokens,
            "llm_latency_seconds": round(self.latency_seconds, 1),
            "llm_cost_usd": round(self.cost_usd, 4),
            "llm_unpriced_calls": self.unpriced_calls,
            "llm_tiers": dict(self.tiers),
            "llm_flex_fallbacks": self.flex_fallbacks,
        }


_current: ContextVar[UsageTotals | None] = ContextVar("llm_usage_totals", default=None)


@contextmanager
def usage_scope() -> Iterator[UsageTotals]:
    """Collect the usage of every LLM call made inside the block."""
    totals = UsageTotals()
    token = _current.set(totals)
    try:
        yield totals
    finally:
        _current.reset(token)


def record_flex_fallback() -> None:
    """Count a flex attempt that was retried on the standard tier."""
    totals = _current.get()
    if totals is not None:
        totals.flex_fallbacks += 1


def record_usage(
    *,
    provider: str,
    model: str,
    operation: str,
    service_tier: str,
    prompt_tokens: int,
    cached_tokens: int,
    completion_tokens: int,
    reasoning_tokens: int,
    latency_seconds: float,
    finish_reason: str | None = None,
) -> None:
    """Log one call's usage and add it to the open scope, if any."""
    cost = estimate_cost_usd(model, service_tier, prompt_tokens, cached_tokens, completion_tokens)
    log.info(
        "llm_usage",
        provider=provider,
        model=model,
        operation=operation,
        service_tier=service_tier,
        prompt_tokens=prompt_tokens,
        cached_tokens=cached_tokens,
        completion_tokens=completion_tokens,
        reasoning_tokens=reasoning_tokens,
        latency_seconds=round(latency_seconds, 2),
        finish_reason=finish_reason,
        cost_usd=round(cost, 6) if cost is not None else None,
    )
    totals = _current.get()
    if totals is None:
        return
    totals.calls += 1
    totals.prompt_tokens += prompt_tokens
    totals.cached_tokens += cached_tokens
    totals.completion_tokens += completion_tokens
    totals.reasoning_tokens += reasoning_tokens
    totals.latency_seconds += latency_seconds
    totals.tiers[service_tier] = totals.tiers.get(service_tier, 0) + 1
    if cost is None:
        totals.unpriced_calls += 1
    else:
        totals.cost_usd += cost
