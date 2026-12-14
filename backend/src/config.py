"""Application configuration using Pydantic Settings."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(env_file=".env", case_sensitive=False, extra="ignore")

    # Database
    postgres_url: str = "postgresql+asyncpg://user:password@localhost:5432/arxiv_rag"

    # LLM configuration. Model strings are "provider/model" and the prefix picks the client
    # (`clients/base_llm_client.py::provider_from_model`), so `openai/gpt-6-luna` and
    # `anthropic/claude-haiku-4-5-20251001` are both valid anywhere a model is named. A bare
    # id with no prefix is read as OpenAI, which keeps older values working.
    default_llm_model: str = "openai/gpt-6-luna"
    # Model override for structured-output calls (classify_and_route, evaluate_batch, triage).
    # None means use default_llm_model.
    structured_output_model: str | None = "openai/gpt-6-luna"
    default_temperature: float = 0.3

    # Per-role overrides, each falling back to default_llm_model when unset. The roles pull in
    # different directions, which is why they are separable: triage is bulk and cost-driven
    # (~1600 abstracts a week in batches of 20, leaning hard on structured output), while the
    # paper-scoped chat re-sends the same paper context every turn and is where answer quality
    # and Anthropic prompt caching pay off. Providers can differ per role.
    triage_llm_model: str | None = None
    # OpenAI service tier for triage calls. "flex" is half the standard price, slower, and
    # may be refused for capacity, in which case the call falls back to the standard tier.
    # Empty sends no tier. Chat never uses flex: a user is waiting on it.
    triage_service_tier: str | None = "flex"
    agent_llm_model: str | None = None
    # Mark the Anthropic system prompt cacheable for the chat role. Off by default: a cache
    # write costs more than a plain read, so it only pays where the prefix actually recurs.
    agent_prompt_caching: bool = False

    # Provider API Keys
    openai_api_key: str = ""
    # Required only if a model string names anthropic/; the factory fails loudly if it is
    # missing rather than falling back to another provider silently.
    anthropic_api_key: str = ""

    # Semantic Scholar -- citation metrics for the paper-scoped chat tool. Not a scoring
    # dimension since ARX-73. Key is optional: the keyless public pool works, just with
    # tighter rate limits (the client's backoff path handles 429s either way).
    semantic_scholar_api_key: str = ""
    semantic_scholar_cache_ttl_seconds: int = 604800  # 7 days
    # The keyless pool is ~1 req/s shared; this Redis slot spaces calls across every worker.
    semantic_scholar_min_interval_ms: int = 1500

    # TypeSafe Jev -- the Stage 2 scoring judgment engine (method clarity, resource
    # feasibility, data availability, product attributes). Key is required for scoring;
    # the client is only constructed inside the scoring task, never at import.
    typesafe_api_key: str = ""
    typesafe_model: str = "jev-1.13.0"
    typesafe_timeout_seconds: int = 60

    # On-demand scoring (paper detail, ARX-12): Redis lock TTL that dedupes repeated
    # GET /papers/{id}/score polls into one score_paper_task per paper.
    ondemand_score_lock_seconds: int = 1800
    # Daily budget for on-demand scoring (ARX-35). Scoring is a shared cost, so the caps
    # are a global count across all users plus a flat per-user count, both per UTC day.
    ondemand_score_daily_budget: int = 30
    ondemand_score_daily_per_user: int = 10

    # Search configuration
    default_top_k: int = 3
    rrf_k: int = 60

    # Chunking configuration
    chunk_size_words: int = 600
    chunk_overlap_words: int = 100
    min_chunk_words: int = 100

    # Agent Configuration (paper-scoped chat)
    guardrail_threshold: int = 75  # scope score below this is answered as out of scope
    max_iterations: int = 5  # classify -> execute -> evaluate loops per turn
    conversation_window: int = 5  # previous turns included in the prompt

    # Request Lifecycle Configuration
    agent_timeout_seconds: int = 180  # 3 minutes max per request
    llm_call_timeout_seconds: int = 60  # 1 minute per LLM call
    # A Flex-tier call is slower by design, so it gets its own bound; past it the call is
    # sent again on the standard tier (`clients/openai_client.py`).
    llm_flex_timeout_seconds: int = 180

    # Redis
    redis_url: str = "redis://redis:6379/2"

    # CORS
    cors_origins: str = (
        ""  # comma-separated allowed origins; empty = block all cross-origin requests
    )

    # App
    debug: bool = False
    sql_echo: bool = False
    log_level: str = "INFO"
    log_request_body: bool = True
    log_response_body: bool = True
    # When true, all API routes except health return 503 (pivot maintenance curtain).
    maintenance_mode: bool = False

    # Tracing: Logfire reads LOGFIRE_TOKEN / LOGFIRE_ENVIRONMENT itself (src/observability.py).

    # Clerk Authentication
    clerk_domain: str  # e.g. "your-app.clerk.accounts.dev"
    clerk_jwt_audience: str = ""
    clerk_webhook_secret: str = ""

    # Celery/Redis
    celery_broker_url: str = "redis://redis:6379/0"
    celery_result_backend: str = "redis://redis:6379/1"
    celery_task_timeout: int = 600  # 10 minutes
    # Seconds the Redis broker waits for an ack before handing a task to another worker. A
    # countdown or ETA task is held unacked by the worker until it runs, so any delay at or
    # past this is delivered twice: Redis's default is 3600s, the triage re-run delay was
    # 3600s, and the 2026-12-11 re-run ran twice under one task id. Keep it well above the
    # longest countdown (`triage_rerun_delay_seconds`, the Stage 2 enqueue stagger). The
    # cost is that a task held by a worker that dies is redelivered only this long after.
    celery_broker_visibility_timeout: int = 21600

    # API Authentication
    api_key: str = ""

    # Scheduled jobs
    ingest_schedule_cron: str = "0 2 * * *"  # Daily at 2am UTC
    cleanup_schedule_cron: str = "0 3 * * *"  # Daily at 3am UTC
    cleanup_retention_days: int = 90

    # Stage 1 triage (scoring pipeline entry point)
    # Weekly, Tuesday 06:17 UTC, over the Monday-to-Sunday week that ended two days
    # earlier. Tuesday because arXiv releases weekend and late-Friday submissions on Monday
    # evening US time: a Monday-morning crawl measured 2876 papers for a week that held
    # 3700 a day later, and nothing ever went back for the rest. Off the top of the hour
    # because that is when every cron job on the internet hits arXiv at once.
    triage_schedule_cron: str = "17 6 * * 2"
    triage_categories: list[str] = ["cs.LG", "cs.CL", "cs.CV", "cs.AI"]
    # Cap on papers taken from one week's crawl. A runaway bound, not a tuning knob: a
    # normal week is about 3700 across the four categories, and the crawl is meant to stop
    # at the window: `stop_reason=range_exhausted` (arXiv returned the whole submittedDate
    # range) or `window_start` on the `arxiv date scan` line. Anything else means the week
    # was truncated. The scan itself may read 3x this many results.
    triage_max_results: int = 8000
    # Results per arXiv API page. 2000 is arXiv's maximum and what makes a week two or
    # three requests instead of forty; the client caps it per search at what is needed.
    arxiv_crawl_page_size: int = 2000
    # A crawl that 429s through its whole in-run backoff triages what it has and schedules
    # one re-run this long after, resuming at the failed page. arXiv says its 429 is server
    # capacity, so later is the only remedy. The re-run stops at its first refusal. Must
    # stay below `celery_broker_visibility_timeout`, or the re-run is delivered twice.
    triage_rerun_delay_seconds: int = 3600
    # Sent as User-Agent on every arXiv request when set, e.g.
    # "Arxivian/1.0 (+https://example.org)". Empty keeps the arxiv library's own.
    arxiv_user_agent: str = ""
    # How often to look for a due probe after an arXiv 403 (`clients/arxiv_block.py`).
    # The task is a Redis read unless a probe is due, and then it is one request.
    arxiv_probe_schedule_cron: str = "47 * * * *"
    # Minimum gap between any two arXiv API requests from one process. arXiv asks for 3s;
    # 3s is what was being rate-limited, and the extra costs ~40s over a full crawl.
    arxiv_page_delay_seconds: float = 5.0
    # On a 429/503 a date-filtered crawl waits `Retry-After` when arXiv sends one, else
    # backoff * 2^n, each wait held under the max, at most max_retries times per crawl:
    # 30 + 60 + 120 + 240 = 450s with the defaults. Then it resumes at the failed page.
    arxiv_rate_limit_max_retries: int = 4
    arxiv_rate_limit_backoff_seconds: float = 30.0
    arxiv_rate_limit_backoff_max_seconds: float = 300.0
    # A 429/503 anywhere starts a shared cooldown this long: until it ends no worker sends
    # an id lookup or a PDF download (the crawl keeps its own backoff above). Stage 2 used
    # to retry each refused lookup within seconds, 3573 requests in 2.5h on 2026-12-14.
    arxiv_cooldown_seconds: int = 300
    # Wall-clock budget for the whole crawl phase of triage.
    # No backoff starts if it would end past this and no page is read after it, which
    # is what keeps a rate-limited crawl from eating the classification phase's share of
    # `triage_task_timeout`. The task clamps it to half that timeout.
    triage_crawl_budget_seconds: int = 1500
    # Stage 1 classification calls run concurrently, not one after another. Sequential
    # batches put 4x100 candidates at ~33s per batch past celery_task_timeout, and the
    # SIGKILL discarded the whole run (ARX-67). Keep this modest: the cap exists to stay
    # inside the default model's rate limit, not to go as wide as possible.
    triage_batch_concurrency: int = 4
    # Target for Stage 2 enqueues per run, highest rough_implementability first. Bounds
    # queue depth at --concurrency=2 so a keep-everything prompt regression cannot flood
    # the worker for hours; it is not a spend control (a full run is cents).
    # A FLOOR, not a ceiling: a tie group straddling the cut is taken whole, because the
    # sort key is too coarse to split one (38 distinct values over 1363 keepers on a real
    # crawl). Expect runs to exceed this by the size of the boundary group -- at 400 on a
    # 1588-paper crawl that was 456. See `_apply_survivor_cap`.
    triage_max_survivors: int = 150
    # Triage's own limit, overriding celery_task_timeout for this one task. The soft limit
    # fires first and is caught, so a slow run still enqueues the verdicts it already has
    # instead of losing all of them to the hard kill.
    triage_task_timeout: int = 3000

    # Stage 3 digest -- cached ranking snapshots, rebuilt nightly for the current digest week
    # and the one before it. Weekly was wrong: the feed reads nothing but digest.ranking and
    # Stage 2 takes far longer than the 2h that used to separate it from triage, so anything
    # scored later stayed invisible until the next Monday (ARX-67). The build is an
    # idempotent upsert, so re-running it nightly is safe.
    digest_schedule_cron: str = "0 8 * * *"  # Daily at 8am UTC


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Get cached settings instance."""
    return Settings()  # pydantic_settings reads from env
