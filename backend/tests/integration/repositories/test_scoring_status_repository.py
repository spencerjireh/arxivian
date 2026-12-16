"""Integration tests for ScoringStatusRepository (and migration 027)."""

from __future__ import annotations

import uuid
from datetime import date

from src.repositories.scoring_status_repository import MAX_ERROR_CHARS, ScoringStatusRepository

WEEK = date(2026, 11, 16)


def _ids(count: int) -> list[str]:
    return [f"2611.{uuid.uuid4().hex[:8]}" for _ in range(count)]


async def test_survivors_start_pending_and_outcomes_are_recorded(db_session):
    repo = ScoringStatusRepository(db_session)
    scored, transient, permanent, waiting = _ids(4)

    assert await repo.mark_pending([scored, transient, permanent, waiting], WEEK) == 4
    await repo.record(scored, "scored", attempts=1)
    await repo.record(
        transient, "failed", attempts=4, error_type="ReadTimeout", error="ReadTimeout: slow"
    )
    await repo.record(
        permanent,
        "failed",
        attempts=1,
        error_type="HTTPStatusError",
        error="HTTPStatusError: 404",
        permanent=True,
    )

    assert await repo.counts_for_week(WEEK) == {"scored": 1, "failed": 2, "pending": 1}
    assert await repo.list_failed(WEEK) == [transient]
    assert sorted(await repo.list_failed(WEEK, include_permanent=True)) == sorted(
        [transient, permanent]
    )
    assert await repo.list_failed(date(2026, 11, 23)) == []


async def test_marking_pending_again_clears_the_earlier_failure(db_session):
    repo = ScoringStatusRepository(db_session)
    (arxiv_id,) = _ids(1)
    await repo.mark_pending([arxiv_id], WEEK)
    await repo.record(arxiv_id, "failed", attempts=4, error_type="X", error="X: y", permanent=True)

    await repo.mark_pending([arxiv_id], WEEK)

    assert await repo.list_failed(WEEK, include_permanent=True) == []
    assert await repo.counts_for_week(WEEK) == {"pending": 1}


async def test_an_on_demand_paper_has_no_week_and_a_long_error_is_cut(db_session):
    repo = ScoringStatusRepository(db_session)
    (arxiv_id,) = _ids(1)
    other_week = date(2026, 1, 5)

    # No triage row first: the scoring task records straight away.
    await repo.record(arxiv_id, "failed", attempts=1, error_type="E" * 300, error="x" * 5000)
    await repo.record(arxiv_id, "failed", attempts=2, error_type="E", error="x" * 5000)

    assert await repo.counts_for_week(other_week) == {}
    from sqlalchemy import select

    from src.models.scoring_status import ScoringStatus

    row = (
        await db_session.execute(select(ScoringStatus).where(ScoringStatus.arxiv_id == arxiv_id))
    ).scalar_one()
    assert row.week is None
    assert row.attempts == 2
    assert len(row.error) == MAX_ERROR_CHARS


async def test_marking_nothing_pending_is_a_no_op(db_session):
    assert await ScoringStatusRepository(db_session).mark_pending([], WEEK) == 0
