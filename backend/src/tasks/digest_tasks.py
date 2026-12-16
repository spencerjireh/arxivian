"""Stage 3 driver: build the weekly digest snapshot (ARX-7).

Snapshots a week's gate-passing scored papers into a cached `digests` ranking so past weeks
render without recomputation. A digest week holds the papers **published in the Monday-to-Sunday
week before it**, which is the week `weekly-triage` crawls on that Tuesday; membership follows
the paper's publication date, never the day it happened to be scored. The per-user weighted composite + compute-profile match
are applied at read time (ARX-10), not here -- the baked order is a provisional default only.
Scheduled after `weekly-triage` so scored papers exist. Follows the `daily_ingest_task` /
`triage_new_papers_task` driver shape (no bind/retry; owns its commit).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from src.celery_app import celery_app
from src.config import get_settings
from src.database import AsyncSessionLocal
from src.models.scoring_status import STATUS_SCORED
from src.repositories.digest_repository import DigestRepository
from src.repositories.scoring_repository import ScoringRepository
from src.repositories.scoring_status_repository import ScoringStatusRepository
from src.services.feed_service.digest import (
    DigestRankingEntry,
    category_key_for,
    compute_provisional_composite,
    week_start_for,
)
from src.services.scoring_service.state import RUBRIC_VERSION
from src.tasks.runtime import run_async
from src.utils.logger import get_logger

log = get_logger(__name__)


# Kept as module-level names for the existing unit tests; the helpers live in
# `services/feed_service/digest.py` so the feed read path can import them without pulling in Celery.
_week_start = week_start_for
_category_key = category_key_for


# The nightly build refreshes this many digest weeks, newest first: the current one and the
# one before it, so a paper whose Stage 2 finished after its digest week ended still lands in
# that week. Older weeks are rebuilt only by hand (`week=`).
RECENT_DIGEST_WEEKS = 2


def publication_window(week_start: date) -> tuple[datetime, datetime]:
    """`[start, end)` of the publication week a digest keyed `week_start` covers."""
    end = datetime(week_start.year, week_start.month, week_start.day, tzinfo=UTC)
    return end - timedelta(days=7), end


def resolve_digest_week(week: str | None, today: date) -> date | None:
    """The Monday named by `week` (ISO date), or None when no week was asked for."""
    if week is None:
        return None
    week_start = date.fromisoformat(week)
    if week_start.weekday() != 0:
        raise ValueError(f"week must be a Monday, got {week}")
    if week_start > _week_start(today):
        raise ValueError(f"week {week} has not started")
    return week_start


async def build_digest_for_week(
    session: AsyncSession,
    *,
    categories: list[str],
    week_start: date,
) -> dict[str, Any]:
    """Build (or refresh) the digest snapshot keyed `week_start` for `categories`.

    Selects gate-passing scores of papers published in the week before `week_start`, keeps
    those whose categories intersect the set, ranks them by provisional composite, and
    upserts the `digests` row. Flushes but does NOT commit -- the caller owns the
    transaction.
    """
    category_set = set(categories)
    category_key = _category_key(categories)

    start_dt, end_dt = publication_window(week_start)

    rows = await ScoringRepository(session).list_scores_for_digest(
        start=start_dt, end=end_dt, rubric_version=RUBRIC_VERSION
    )

    entries: list[DigestRankingEntry] = []
    for score, paper in rows:
        # Keep papers whose categories intersect the digest's configured set.
        if category_set.isdisjoint(paper.categories or []):
            continue
        entries.append(
            DigestRankingEntry(
                paper_id=str(paper.id),
                arxiv_id=paper.arxiv_id,
                title=paper.title,
                method_clarity_score=score.method_clarity_score,
                resource_feasibility_score=score.resource_feasibility_score,
                data_availability_score=score.data_availability_score,
                provisional_composite=compute_provisional_composite(
                    score.method_clarity_score,
                    score.resource_feasibility_score,
                ),
            )
        )

    entries.sort(key=lambda e: e.provisional_composite, reverse=True)
    ranking = [entry.model_dump() for entry in entries]

    digest = await DigestRepository(session).upsert_digest(
        week_start=week_start,
        category_key=category_key,
        categories=categories,
        ranking=ranking,
    )
    return {
        "digest_id": str(digest.id),  # captured pre-commit while the instance is live
        "week_start": week_start.isoformat(),
        "category_key": category_key,
        "paper_count": len(ranking),
    }


async def scoring_gaps_for_week(session: AsyncSession, week_start: date) -> dict[str, int]:
    """Papers triage kept for digest week `week_start` that are not scored, by status.

    Empty when every survivor is scored, or when the week predates `scoring_status`. The
    digest for 2026-11-23 was first built with 248 papers while 277 more had failed
    scoring, and nothing said so. Bookkeeping only: an error here is logged, and the digest
    is built either way.
    """
    try:
        counts = await ScoringStatusRepository(session).counts_for_week(
            week_start - timedelta(days=7)
        )
    except Exception as e:
        log.warning("digest_scoring_gaps_unavailable", week_start=str(week_start), error=str(e))
        return {}
    return {
        status: count for status, count in counts.items() if status != STATUS_SCORED and count > 0
    }


@celery_app.task(name="src.tasks.digest_tasks.build_digest_task")
def build_digest_task(week: str | None = None) -> dict[str, Any]:
    """Build (or refresh) digest snapshots for the configured categories.

    With no argument: the current digest week and the one before it. With `week` (the
    Monday of a digest week, ISO date): that week only, for a backfill.
    """
    today = datetime.now(UTC).date()
    asked = resolve_digest_week(week, today)
    current = _week_start(today)
    weeks = (
        [asked]
        if asked is not None
        else [current - timedelta(days=7 * n) for n in range(RECENT_DIGEST_WEEKS)]
    )
    log.info("build_digest_started", weeks=[w.isoformat() for w in weeks])

    async def _run() -> list[dict[str, Any]]:
        settings = get_settings()
        async with AsyncSessionLocal() as session:
            built = [
                await build_digest_for_week(
                    session,
                    categories=settings.triage_categories,
                    week_start=week_start,
                )
                for week_start in weeks
            ]
            await session.commit()
            for result, week_start in zip(built, weeks, strict=True):
                result["scoring_gaps"] = await scoring_gaps_for_week(session, week_start)
        return built

    built = run_async(_run())
    for result in built:
        log.info(
            "build_digest_completed",
            week_start=result["week_start"],
            category_key=result["category_key"],
            paper_count=result["paper_count"],
        )
        if result["scoring_gaps"]:
            # Survivors of the week's triage that the digest is missing. `failed` ones stay
            # missing until `rescore_failed_task` (or a fix) scores them.
            log.warning(
                "digest_scoring_gaps",
                week_start=result["week_start"],
                paper_count=result["paper_count"],
                **result["scoring_gaps"],
            )
    # The first entry is the week asked for, or the current one; its fields stay at the top
    # level so the result reads as it did when the task built a single week.
    return {"status": "completed", **built[0], "weeks": built}
