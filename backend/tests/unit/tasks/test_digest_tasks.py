"""Unit tests for the Stage 3 digest builder (ARX-7).

Exercises the category filter, provisional-composite ordering, and upsert shape with the DB
layer mocked. `list_scores_for_digest` already applies the gate + week filter at the SQL
layer, so the fabricated rows here are all gate-passing (that boundary is covered by the
integration test).
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from src.services.feed_service.digest import (
    CompositeWeights,
    compute_composite,
    compute_provisional_composite,
)
from src.tasks.digest_tasks import (
    _category_key,
    _week_start,
    build_digest_for_week,
    build_digest_task,
    publication_window,
    resolve_digest_week,
)

NOW = datetime(2026, 8, 5, 12, 0, tzinfo=UTC)  # a Wednesday
WEEK = date(2026, 8, 3)  # the Monday of that week


def _score(method=None, feasibility=None, data=100, demand=None):
    return SimpleNamespace(
        method_clarity_score=method,
        resource_feasibility_score=feasibility,
        data_availability_score=data,
        demand_score=demand,
    )


def _paper(pid, arxiv_id, categories, title="T"):
    return SimpleNamespace(id=pid, arxiv_id=arxiv_id, title=title, categories=categories)


async def _run_build(rows, categories):
    """Invoke build_digest_for_week with the repositories patched; return (result, upsert_kwargs)."""
    scoring_repo = Mock()
    scoring_repo.list_scores_for_digest = AsyncMock(return_value=rows)

    digest_repo = Mock()
    digest_repo.upsert_digest = AsyncMock(return_value=SimpleNamespace(id="digest-uuid"))

    with (
        patch("src.tasks.digest_tasks.ScoringRepository", return_value=scoring_repo),
        patch("src.tasks.digest_tasks.DigestRepository", return_value=digest_repo),
    ):
        result = await build_digest_for_week(Mock(), categories=categories, week_start=WEEK)

    _run_build.query_kwargs = scoring_repo.list_scores_for_digest.call_args.kwargs
    return result, digest_repo.upsert_digest.call_args.kwargs


class TestBuildDigestForWeek:
    async def test_orders_by_provisional_composite_desc(self):
        rows = [
            (_score(40, 40, 100, 20), _paper("p-low", "2401.002", ["cs.LG"])),
            (_score(80, 80, 100, 85), _paper("p-high", "2401.001", ["cs.LG"])),
        ]
        result, kwargs = await _run_build(rows, ["cs.LG"])

        ranking = kwargs["ranking"]
        assert [e["arxiv_id"] for e in ranking] == ["2401.001", "2401.002"]
        assert result["paper_count"] == 2
        assert result["digest_id"] == "digest-uuid"

    async def test_filters_papers_outside_category_set(self):
        rows = [
            (_score(80, 80, 100, 85), _paper("p-in", "2401.001", ["cs.LG", "stat.ML"])),
            (_score(80, 80, 100, 85), _paper("p-out", "2401.002", ["cs.CV"])),
        ]
        _, kwargs = await _run_build(rows, ["cs.LG", "cs.CL"])

        ranking = kwargs["ranking"]
        assert [e["arxiv_id"] for e in ranking] == ["2401.001"]  # cs.CV paper excluded

    async def test_upsert_receives_week_start_and_category_key(self):
        rows = [(_score(80, 80, 100, 85), _paper("p1", "2401.001", ["cs.LG"]))]
        _, kwargs = await _run_build(rows, ["cs.CL", "cs.LG"])

        assert kwargs["week_start"] == _week_start(NOW.date())  # Monday 2026-08-03
        assert kwargs["category_key"] == "cs.CL,cs.LG"  # sorted-joined
        assert kwargs["categories"] == ["cs.CL", "cs.LG"]

    async def test_selects_the_publication_week_before_the_digest_week(self):
        await _run_build([], ["cs.LG"])

        query = _run_build.query_kwargs
        assert query["start"] == datetime(2026, 7, 27, tzinfo=UTC)
        assert query["end"] == datetime(2026, 8, 3, tzinfo=UTC)

    async def test_empty_when_no_scores(self):
        result, kwargs = await _run_build([], ["cs.LG"])
        assert result["paper_count"] == 0
        assert kwargs["ranking"] == []


class TestDigestWeek:
    def test_publication_window_is_the_seven_days_before(self):
        start, end = publication_window(date(2026, 12, 7))
        assert start == datetime(2026, 11, 30, tzinfo=UTC)
        assert end == datetime(2026, 12, 7, tzinfo=UTC)

    def test_no_week_asked(self):
        assert resolve_digest_week(None, NOW.date()) is None

    def test_week_is_parsed(self):
        assert resolve_digest_week("2026-07-27", NOW.date()) == date(2026, 7, 27)
        assert resolve_digest_week("2026-08-03", NOW.date()) == WEEK  # the current week

    def test_week_must_be_a_monday(self):
        with pytest.raises(ValueError, match="Monday"):
            resolve_digest_week("2026-07-28", NOW.date())

    def test_week_must_have_started(self):
        with pytest.raises(ValueError, match="not started"):
            resolve_digest_week("2026-08-10", NOW.date())


class TestBuildDigestTask:
    """The task wrapper: which weeks it builds, with the build itself stubbed."""

    @staticmethod
    def _call(week=None):
        built = []

        async def fake_build(session, *, categories, week_start):
            built.append(week_start)
            return {
                "digest_id": f"d-{week_start}",
                "week_start": week_start.isoformat(),
                "category_key": "cs.LG",
                "paper_count": 1,
            }

        session = Mock()
        session.commit = AsyncMock()
        session_cm = Mock()
        session_cm.__aenter__ = AsyncMock(return_value=session)
        session_cm.__aexit__ = AsyncMock(return_value=False)

        class _Now(datetime):
            @classmethod
            def now(cls, tz=None):
                return NOW

        def run(coro):
            import asyncio

            return asyncio.run(coro)

        with (
            patch("src.tasks.digest_tasks.build_digest_for_week", fake_build),
            patch("src.tasks.digest_tasks.AsyncSessionLocal", return_value=session_cm),
            patch("src.tasks.digest_tasks.datetime", _Now),
            patch("src.tasks.digest_tasks.run_async", run),
            patch(
                "src.tasks.digest_tasks.get_settings",
                return_value=SimpleNamespace(triage_categories=["cs.LG"]),
            ),
        ):
            result = build_digest_task(week) if week else build_digest_task()
        return result, built, session

    def test_default_builds_the_current_week_and_the_one_before(self):
        result, built, session = self._call()

        assert built == [date(2026, 8, 3), date(2026, 7, 27)]
        assert result["status"] == "completed"
        assert result["week_start"] == "2026-08-03"  # top level stays the current week
        assert [w["week_start"] for w in result["weeks"]] == ["2026-08-03", "2026-07-27"]
        session.commit.assert_awaited_once()

    def test_week_argument_builds_that_week_only(self):
        result, built, _ = self._call("2026-07-13")

        assert built == [date(2026, 7, 13)]
        assert result["week_start"] == "2026-07-13"

    def test_bad_week_raises_before_any_build(self):
        with pytest.raises(ValueError, match="Monday"):
            self._call("2026-07-14")


class TestHelpers:
    def test_week_start_is_monday(self):
        assert _week_start(NOW.date()).isoformat() == "2026-08-03"  # Monday of that week

    def test_category_key_is_sorted(self):
        assert _category_key(["cs.LG", "cs.AI", "cs.CV"]) == "cs.AI,cs.CV,cs.LG"

    def test_composite_renormalizes_over_present_scores(self):
        # feasibility NULL: 0.5*80 / 0.5 = 80.0, not 0.5*80 = 40.0
        assert compute_provisional_composite(80, None) == 80.0
        assert compute_provisional_composite(None, 60) == 60.0
        assert compute_provisional_composite(None, None) == 0.0
        # both present: plain weighted mean
        assert compute_provisional_composite(80, 60) == 70.0

    def test_composite_custom_weights(self):
        weights = CompositeWeights(method_clarity=0.75, resource_feasibility=0.25)
        assert compute_composite(80, 60, weights=weights) == 75.0
        assert compute_composite(80, None, weights=weights) == 80.0
        assert compute_composite(None, None, weights=weights) == 0.0


class TestDigestScoringGaps:
    """A digest that is missing survivors of its week's triage says so."""

    async def test_counts_the_triage_weeks_unscored_papers(self):
        from src.tasks import digest_tasks

        repo = Mock()
        repo.counts_for_week = AsyncMock(return_value={"scored": 268, "failed": 9, "pending": 0})
        with patch.object(digest_tasks, "ScoringStatusRepository", return_value=repo):
            gaps = await digest_tasks.scoring_gaps_for_week(Mock(), date(2026, 11, 23))

        # The digest for 11-23 shows the papers of the triage week 11-16.
        repo.counts_for_week.assert_awaited_once_with(date(2026, 11, 16))
        assert gaps == {"failed": 9}

    async def test_no_gaps_when_everything_is_scored_or_the_read_fails(self):
        from src.tasks import digest_tasks

        repo = Mock()
        repo.counts_for_week = AsyncMock(return_value={"scored": 422})
        with patch.object(digest_tasks, "ScoringStatusRepository", return_value=repo):
            assert await digest_tasks.scoring_gaps_for_week(Mock(), date(2026, 11, 23)) == {}

        repo.counts_for_week = AsyncMock(side_effect=OSError("db down"))
        with patch.object(digest_tasks, "ScoringStatusRepository", return_value=repo):
            assert await digest_tasks.scoring_gaps_for_week(Mock(), date(2026, 11, 23)) == {}

    def test_the_task_warns_about_gaps_and_returns_them(self):
        from src.tasks import digest_tasks

        with (
            patch.object(
                digest_tasks, "scoring_gaps_for_week", AsyncMock(return_value={"failed": 9})
            ),
            patch.object(digest_tasks, "log") as log,
        ):
            result, _, _ = TestBuildDigestTask._call("2026-08-03")

        assert result["scoring_gaps"] == {"failed": 9}
        log.warning.assert_called_once()
        assert log.warning.call_args.args == ("digest_scoring_gaps",)
        assert log.warning.call_args.kwargs["failed"] == 9
