"""Unit tests for Settings defaults.

Init kwargs outrank env/.env in pydantic-settings, so these constructions are
deterministic regardless of the ambient env.
"""

from __future__ import annotations

import pytest

from src.config import Settings

_CLERK = "test.clerk.accounts.dev"  # the one required field with no default


@pytest.mark.unit
class TestSettings:
    def test_llm_defaults(self):
        settings = Settings(clerk_domain=_CLERK)
        assert settings.default_llm_model == "openai/gpt-5-nano"
        assert settings.structured_output_model == "openai/gpt-5-nano"
        # Removed in Phase 3: no allowlist, no NIM provider, no checkpointer.
        for gone in ("allowed_llm_models", "nvidia_nim_api_key", "redis_checkpoint_url"):
            assert not hasattr(settings, gone)

    def test_agent_defaults(self):
        settings = Settings(clerk_domain=_CLERK)
        assert settings.guardrail_threshold == 75
        assert settings.max_iterations == 5
        assert settings.conversation_window == 5
        assert settings.default_top_k == 3

    def test_typesafe_defaults(self):
        settings = Settings(clerk_domain=_CLERK)
        assert settings.typesafe_model == "jev-1.13.0"
        assert settings.typesafe_timeout_seconds == 60

    def test_arxiv_crawl_defaults(self):
        settings = Settings(clerk_domain=_CLERK)
        assert settings.arxiv_crawl_page_size == 2000
        assert settings.arxiv_user_agent == ""
        assert settings.triage_max_results == 8000
        assert settings.triage_rerun_delay_seconds == 3600
        assert settings.arxiv_page_delay_seconds == 5.0
        assert settings.arxiv_rate_limit_max_retries == 4
        assert settings.arxiv_rate_limit_backoff_seconds == 30.0
        assert settings.arxiv_rate_limit_backoff_max_seconds == 300.0
        assert settings.triage_crawl_budget_seconds == 1500
        # The crawl budget has to leave classification its share of the task's limit.
        assert settings.triage_crawl_budget_seconds <= settings.triage_task_timeout // 2

    def test_triage_runs_on_tuesday_off_the_top_of_the_hour(self):
        """Tuesday: arXiv releases weekend submissions on Monday evening US time."""
        settings = Settings(clerk_domain=_CLERK)
        minute, _hour, _dom, _month, day_of_week = settings.triage_schedule_cron.split()
        assert minute == "17"
        assert day_of_week == "2"

    def test_the_block_probe_runs_hourly_off_the_top_of_the_hour(self):
        settings = Settings(clerk_domain=_CLERK)
        assert settings.arxiv_probe_schedule_cron == "47 * * * *"
