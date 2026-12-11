"""Integration test: build_digest_for_week snapshots the right papers (ARX-7).

Real test DB + real repositories. Proves the selection boundaries that live in SQL (data
gate + publication-week window) and in the task (category-set filter), the provisional-composite order,
and the upsert (a rebuild refreshes one row, never duplicates).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from src.models.digest import Digest
from src.models.paper_score import PaperScore
from src.repositories.digest_repository import DigestRepository
from src.repositories.paper_repository import PaperRepository
from src.services.scoring_service.state import RUBRIC_VERSION
from src.tasks.digest_tasks import _category_key, _week_start, build_digest_for_week


async def _make_scored_paper(
    db_session, sample_paper_data, *, arxiv_id, categories, scores, published_date, created_at=None
):
    """Create a processed paper published on `published_date` + its paper_scores row."""
    paper = await PaperRepository(db_session).create(
        {
            **sample_paper_data,
            "arxiv_id": arxiv_id,
            "categories": categories,
            "pdf_processed": True,
            "published_date": published_date,
        }
    )
    method, feasibility, data = scores
    db_session.add(
        PaperScore(
            paper_id=paper.id,
            rubric_version=RUBRIC_VERSION,
            method_clarity_score=method,
            resource_feasibility_score=feasibility,
            data_availability_score=data,
            **({"created_at": created_at} if created_at else {}),
        )
    )
    await db_session.flush()
    return paper


@pytest.mark.asyncio
async def test_build_digest_selects_and_orders(db_session, sample_paper_data):
    now = datetime.now(UTC)
    week_start = _week_start(now.date())
    week_dt = datetime(week_start.year, week_start.month, week_start.day, tzinfo=UTC)
    in_week = week_dt - timedelta(days=3)  # published in the week the digest covers
    before_week = week_dt - timedelta(days=8)

    # composite 80.0 -- highest
    await _make_scored_paper(
        db_session,
        sample_paper_data,
        arxiv_id="d-high",
        categories=["cs.LG"],
        scores=(80, 80, 100),
        published_date=in_week,
        # scored weeks later (a backfill): membership follows publication, not scoring
        created_at=week_dt + timedelta(days=20),
    )
    # composite 37.5 -- lower
    await _make_scored_paper(
        db_session,
        sample_paper_data,
        arxiv_id="d-low",
        categories=["cs.CL"],
        scores=(50, 40, 100),
        published_date=in_week,
    )
    # gate FAIL -- excluded by the SQL query
    await _make_scored_paper(
        db_session,
        sample_paper_data,
        arxiv_id="d-fail",
        categories=["cs.LG"],
        scores=(90, 90, 0),
        published_date=in_week,
    )
    # category outside the digest set -- excluded by the task filter
    await _make_scored_paper(
        db_session,
        sample_paper_data,
        arxiv_id="d-cv",
        categories=["cs.CV"],
        scores=(80, 80, 100),
        published_date=in_week,
    )
    # published a week too early -- excluded by the publication window
    await _make_scored_paper(
        db_session,
        sample_paper_data,
        arxiv_id="d-old",
        categories=["cs.LG"],
        scores=(80, 80, 100),
        published_date=before_week,
    )
    # published in the digest week itself -- belongs to next week's digest
    await _make_scored_paper(
        db_session,
        sample_paper_data,
        arxiv_id="d-new",
        categories=["cs.LG"],
        scores=(80, 80, 100),
        published_date=week_dt,
    )

    result = await build_digest_for_week(
        db_session, categories=["cs.LG", "cs.CL"], week_start=week_start
    )

    assert result["paper_count"] == 2
    digest = await DigestRepository(db_session).get_by_week(week_start, "cs.CL,cs.LG")
    assert digest is not None
    assert [entry["arxiv_id"] for entry in digest.ranking] == ["d-high", "d-low"]
    assert digest.ranking[0]["provisional_composite"] == 80.0  # 0.5*80 + 0.5*80


@pytest.mark.asyncio
async def test_rebuild_upserts_single_row(db_session, sample_paper_data):
    now = datetime.now(UTC)
    week_start = _week_start(now.date())
    week_dt = datetime(week_start.year, week_start.month, week_start.day, tzinfo=UTC)
    in_week = week_dt - timedelta(days=3)

    await _make_scored_paper(
        db_session,
        sample_paper_data,
        arxiv_id="d-only",
        categories=["cs.LG"],
        scores=(70, 70, 100),
        published_date=in_week,
    )

    await build_digest_for_week(db_session, categories=["cs.LG"], week_start=week_start)
    await build_digest_for_week(db_session, categories=["cs.LG"], week_start=week_start)

    rows = (
        (
            await db_session.execute(
                select(Digest).where(
                    Digest.week_start == week_start,
                    Digest.category_key == _category_key(["cs.LG"]),
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1  # upsert, not duplicate
    assert len(rows[0].ranking) == 1
