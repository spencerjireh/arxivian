"""Unit tests for Stage 1 triage and the Stage 2 driver task."""

import asyncio
import re
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from celery.exceptions import SoftTimeLimitExceeded

from src.services.scoring_service.triage import TriageBatchResult, TriageResult


def _paper(arxiv_id: str, title: str = "T", abstract: str = "A", categories=None):
    """Minimal ArxivPaper-like object (only the fields triage reads)."""
    return SimpleNamespace(
        arxiv_id=arxiv_id,
        title=title,
        abstract=abstract,
        categories=categories or ["cs.LG"],
    )


def _verdict(arxiv_id: str, keep: bool):
    return TriageResult(
        arxiv_id=arxiv_id,
        paper_class="method" if keep else "survey",
        rough_implementability=80 if keep else 10,
        keep=keep,
        reasoning="because",
    )


@pytest.fixture
def triage_settings():
    """Settings stub for the triage task."""
    return SimpleNamespace(
        triage_categories=["cs.LG"],
        triage_max_results=100,
        triage_rerun_delay_seconds=3600,
        triage_crawl_budget_seconds=1500,
        triage_batch_concurrency=4,
        triage_max_survivors=150,
    )


def _interrupted(papers, next_offset, reason="rate_limit_retries_spent"):
    from src.clients.arxiv_client import ArxivCrawlInterruptedError

    return ArxivCrawlInterruptedError(
        message=f"arXiv date-filtered search failed: {reason}",
        details={},
        papers=papers,
        next_offset=next_offset,
        reason=reason,
    )


def _mock_gate(block=None):
    """ArxivBlockGate stand-in; `block` is what `claim_probe` hands back."""
    gate = Mock()
    for name in ("set_pending_week", "probe_refused", "probe_inconclusive", "clear"):
        setattr(gate, name, AsyncMock())
    gate.claim_probe = AsyncMock(return_value=block)
    return gate


def _run_triage(crawl, batch_results, triage_settings, task_kwargs=None, probe_block=None):
    """Invoke triage with mocked crawl + LLM + Stage 2 enqueue.

    Args:
        crawl: what the one combined crawl returns: a list of ArxivPaper-like objects, an
            Exception to raise, or a dict whose values are concatenated (the papers of
            several categories, as the combined query returns them).
        batch_results: list of TriageBatchResult (or Exception) returned per batch call.
        task_kwargs: kwargs for `triage_new_papers_task` (week, start_offset, rerun).
        probe_block: when given, run `arxiv_block_probe_task` instead, with this record
            as the claimed probe (None-like records are passed via `_mock_gate`).

    Returns:
        (result_dict, mock_apply_async, mock_generate_structured).
    """
    from src.tasks.triage_tasks import arxiv_block_probe_task, triage_new_papers_task

    async def _search(**_kwargs):
        if isinstance(crawl, Exception):
            raise crawl
        if isinstance(crawl, dict):
            return [paper for papers in crawl.values() for paper in papers]
        return crawl

    mock_arxiv = Mock()
    mock_arxiv.search_papers = AsyncMock(side_effect=_search)
    mock_arxiv.probe = AsyncMock(return_value="ok")

    mock_generate = AsyncMock(side_effect=batch_results)
    mock_llm = Mock()
    mock_llm.generate_structured = mock_generate

    mock_apply_async = Mock(return_value=Mock(id="stage2-id"))
    store = AsyncMock(side_effect=lambda papers: len(papers))
    mark_pending = AsyncMock(side_effect=lambda week_start, ids: len(ids))
    gate = probe_block if isinstance(probe_block, Mock) else _mock_gate(probe_block)

    with (
        patch("src.tasks.triage_tasks.get_arxiv_client", return_value=mock_arxiv),
        patch("src.tasks.triage_tasks.get_arxiv_block_gate", return_value=gate),
        patch("src.tasks.triage_tasks.get_triage_llm_client", return_value=mock_llm),
        patch("src.tasks.triage_tasks.get_settings", return_value=triage_settings),
        patch("src.tasks.triage_tasks.score_paper_task") as mock_score_task,
        patch("src.tasks.triage_tasks._store_survivor_metadata", store),
        patch("src.tasks.triage_tasks._mark_survivors_pending", mark_pending),
        patch.object(triage_new_papers_task, "apply_async") as rerun_apply_async,
    ):
        mock_score_task.apply_async = mock_apply_async
        if probe_block is not None:
            result = arxiv_block_probe_task()
        else:
            result = triage_new_papers_task(**(task_kwargs or {}))

    # Exposed for tests that assert on how the crawl, the gate and the re-run were used.
    _run_triage.search = mock_arxiv.search_papers
    _run_triage.arxiv = mock_arxiv
    _run_triage.gate = gate
    _run_triage.rerun = rerun_apply_async
    _run_triage.store = store
    _run_triage.mark_pending = mark_pending
    return result, mock_apply_async, mock_generate


class TestSurvivorMetadata:
    """Triage writes each survivor's metadata so Stage 2 does not look it up on arXiv."""

    def test_only_survivors_are_stored(self, triage_settings):
        papers = [_paper("2401.001"), _paper("2401.002"), _paper("2401.003")]
        batch = TriageBatchResult(
            results=[
                _verdict("2401.001", True),
                _verdict("2401.002", False),
                _verdict("2401.003", True),
            ]
        )

        _run_triage({"cs.LG": papers}, [batch], triage_settings)

        stored = _run_triage.store.await_args.args[0]
        assert sorted(p.arxiv_id for p in stored) == ["2401.001", "2401.003"]

    async def test_rows_are_metadata_only_and_committed(self):
        from src.tasks.triage_tasks import _store_survivor_metadata

        paper = SimpleNamespace(
            arxiv_id="2611.20537",
            title="T",
            authors=["A"],
            abstract="B",
            categories=["cs.LG"],
            published_date=None,
            pdf_url=None,
        )
        session = AsyncMock()
        factory = MagicMock()
        factory.return_value.__aenter__ = AsyncMock(return_value=session)
        factory.return_value.__aexit__ = AsyncMock(return_value=False)
        repo = Mock(create_if_absent=AsyncMock())

        with (
            patch("src.tasks.triage_tasks.AsyncSessionLocal", factory),
            patch("src.tasks.triage_tasks.PaperRepository", return_value=repo),
        ):
            assert await _store_survivor_metadata([paper]) == 1

        row = repo.create_if_absent.await_args.args[0]
        assert row["pdf_processed"] is False
        assert row["pdf_url"] == "https://arxiv.org/pdf/2611.20537"
        session.commit.assert_awaited_once()

    async def test_a_database_failure_is_logged_not_raised(self):
        from src.tasks.triage_tasks import _store_survivor_metadata

        factory = MagicMock(side_effect=RuntimeError("db down"))
        with patch("src.tasks.triage_tasks.AsyncSessionLocal", factory):
            assert await _store_survivor_metadata([_paper("2611.1")]) == 0


class TestTriageNewPapersTask:
    def test_enqueues_only_survivors(self, triage_settings):
        papers = [_paper("2401.001"), _paper("2401.002"), _paper("2401.003")]
        batch = TriageBatchResult(
            results=[
                _verdict("2401.001", True),
                _verdict("2401.002", False),
                _verdict("2401.003", True),
            ]
        )
        result, apply_async, _ = _run_triage({"cs.LG": papers}, [batch], triage_settings)

        assert result["status"] == "completed"
        assert result["crawled"] == 3
        assert result["survivors"] == 2
        assert result["rejected"] == 1
        assert apply_async.call_count == 2
        enqueued_ids = {c.kwargs["kwargs"]["arxiv_id"] for c in apply_async.call_args_list}
        assert enqueued_ids == {"2401.001", "2401.003"}

    def test_deterministic_task_ids_are_stable_and_truncated(self, triage_settings):
        papers = [_paper("2401.001")]
        batch = TriageBatchResult(results=[_verdict("2401.001", True)])

        _, apply_async1, _ = _run_triage({"cs.LG": papers}, [batch], triage_settings)
        # second run needs a fresh batch result (side_effect is consumed)
        batch2 = TriageBatchResult(results=[_verdict("2401.001", True)])
        _, apply_async2, _ = _run_triage({"cs.LG": papers}, [batch2], triage_settings)

        id1 = apply_async1.call_args.kwargs["task_id"]
        id2 = apply_async2.call_args.kwargs["task_id"]
        assert len(id1) == 32
        assert id1 == id2  # same week + arxiv_id -> same id

    def test_staggered_countdown(self, triage_settings):
        papers = [_paper("2401.001"), _paper("2401.002")]
        batch = TriageBatchResult(results=[_verdict("2401.001", True), _verdict("2401.002", True)])
        _, apply_async, _ = _run_triage({"cs.LG": papers}, [batch], triage_settings)

        countdowns = [c.kwargs["countdown"] for c in apply_async.call_args_list]
        assert countdowns == [0, 5]  # STAGGER_SECONDS = 5

    def test_batches_split_by_batch_size(self, triage_settings):
        papers = [_paper(f"2401.{i:03d}") for i in range(25)]
        # 25 papers, batch size 20 -> 2 batches
        batch1 = TriageBatchResult(results=[_verdict(f"2401.{i:03d}", True) for i in range(20)])
        batch2 = TriageBatchResult(results=[_verdict(f"2401.{i:03d}", True) for i in range(20, 25)])

        with patch("src.tasks.triage_tasks.TRIAGE_BATCH_SIZE", 20):
            result, _apply_async, generate = _run_triage(
                {"cs.LG": papers}, [batch1, batch2], triage_settings
            )

        assert generate.call_count == 2
        assert result["survivors"] == 25

    def test_global_dedup_across_categories(self, triage_settings):
        # Override on the fixture rather than rebuilding the namespace, so a new triage
        # setting does not break this test the way it used to.
        triage_settings.triage_categories = ["cs.LG", "cs.CV"]
        settings = triage_settings
        # 2401.001 is cross-listed in both categories.
        crawl = {
            "cs.LG": [_paper("2401.001"), _paper("2401.002")],
            "cs.CV": [_paper("2401.001"), _paper("2401.003")],
        }
        batch = TriageBatchResult(
            results=[
                _verdict("2401.001", True),
                _verdict("2401.002", True),
                _verdict("2401.003", True),
            ]
        )
        result, apply_async, _ = _run_triage(crawl, [batch], settings)

        assert result["crawled"] == 3  # deduped, not 4
        assert apply_async.call_count == 3

    def test_decorated_echoed_ids_still_match(self, triage_settings):
        """gpt-5-nano echoes `arXiv:2609.22064` (and sometimes a version) for a bare crawled
        id; on 2026-09-21 that dropped all 336 papers of the first production cycle."""
        papers = [_paper("2401.001"), _paper("2401.002"), _paper("2401.003")]
        batch = TriageBatchResult(
            results=[
                _verdict("arXiv:2401.001", True),
                _verdict("arXiv:2401.002v2", False),
                _verdict("https://arxiv.org/abs/2401.003", True),
            ]
        )
        result, apply_async, _ = _run_triage({"cs.LG": papers}, [batch], triage_settings)

        assert result["survivors"] == 2
        assert result["rejected"] == 1
        enqueued_ids = {c.kwargs["kwargs"]["arxiv_id"] for c in apply_async.call_args_list}
        assert enqueued_ids == {"2401.001", "2401.003"}  # bare ids, as crawled

    def test_batch_failure_is_skipped(self, triage_settings):
        papers = [_paper("2401.001"), _paper("2401.002")]
        result, apply_async, _ = _run_triage(
            {"cs.LG": papers}, [RuntimeError("llm down")], triage_settings
        )

        # No verdicts -> nothing enqueued, nothing counted as rejected.
        assert result["survivors"] == 0
        assert result["rejected"] == 0
        assert result["crawled"] == 2
        apply_async.assert_not_called()


class TestTriageConcurrency:
    """Stage 1 batches run in parallel under a semaphore (ARX-67)."""

    def test_batches_overlap_but_stay_within_the_concurrency_cap(self, triage_settings):
        # 10 batches of 20, concurrency 4: the classification phase has to overlap, since
        # sequential batches are exactly what pushed the task past the hard time limit.
        triage_settings.triage_batch_concurrency = 4
        papers = [_paper(f"2401.{i:03d}") for i in range(200)]

        in_flight = 0
        peak = 0

        async def _generate(messages, response_format):
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            await asyncio.sleep(0)  # yield, so overlapping calls are observable
            in_flight -= 1
            # Echo a verdict per id in the prompt, as a real response would. Returning an
            # empty list here would leave every paper without a verdict and trigger the
            # ARX-70 re-batch, doubling the call count this test asserts on.
            ids = re.findall(r"arxiv_id: (\S+)", messages[1]["content"])
            return TriageBatchResult(results=[_verdict(i, True) for i in ids])

        from src.tasks.triage_tasks import triage_new_papers_task

        async def _search(query, categories, max_results, start_date, end_date, **_resume):
            return papers

        mock_arxiv = Mock()
        mock_arxiv.search_papers = AsyncMock(side_effect=_search)
        mock_llm = Mock()
        mock_llm.generate_structured = AsyncMock(side_effect=_generate)

        with (
            patch("src.tasks.triage_tasks.get_arxiv_client", return_value=mock_arxiv),
            patch("src.tasks.triage_tasks.get_triage_llm_client", return_value=mock_llm),
            patch("src.tasks.triage_tasks.get_settings", return_value=triage_settings),
            patch("src.tasks.triage_tasks.score_paper_task"),
        ):
            triage_new_papers_task()

        assert mock_llm.generate_structured.await_count == 10
        assert peak > 1, "batches ran sequentially; the timeout fix is not in effect"
        assert peak <= 4, f"concurrency cap exceeded: peak {peak}"

    def test_soft_time_limit_still_enqueues_the_completed_batches(self, triage_settings):
        """A slow run is degraded, not wasted -- the ARX-63 lesson applied to triage."""
        triage_settings.triage_batch_concurrency = 1
        papers = [_paper(f"2401.{i:03d}") for i in range(40)]

        first = TriageBatchResult(results=[_verdict(f"2401.{i:03d}", True) for i in range(20)])
        result, apply_async, _ = _run_triage(
            {"cs.LG": papers}, [first, SoftTimeLimitExceeded()], triage_settings
        )

        assert result["timed_out"] is True
        # The 20 papers classified before the limit are still enqueued, not discarded.
        assert result["survivors"] == 20
        assert apply_async.call_count == 20


class TestTriageMissingVerdicts:
    """A verdict the model omits gets one more pass, not a silent drop (ARX-70)."""

    def test_missing_ids_are_reclassified_once_and_enqueued(self, triage_settings):
        papers = [_paper("2401.001"), _paper("2401.002")]
        # First pass answers for one paper only; the re-batch supplies the other.
        first = TriageBatchResult(results=[_verdict("2401.001", True)])
        second = TriageBatchResult(results=[_verdict("2401.002", True)])
        result, apply_async, generate = _run_triage(
            {"cs.LG": papers}, [first, second], triage_settings
        )

        assert generate.await_count == 2, "expected exactly one re-batch"
        assert result["no_verdict"] == 0
        assert result["survivors"] == 2
        assert {c.kwargs["kwargs"]["arxiv_id"] for c in apply_async.call_args_list} == {
            "2401.001",
            "2401.002",
        }

    def test_still_missing_after_the_retry_is_dropped_and_reported(self, triage_settings):
        papers = [_paper("2401.001"), _paper("2401.002")]
        answered = TriageBatchResult(results=[_verdict("2401.001", True)])
        # The re-batch answers for nobody, so 2401.002 is dropped -- but counted.
        result, apply_async, generate = _run_triage(
            {"cs.LG": papers}, [answered, TriageBatchResult(results=[])], triage_settings
        )

        assert generate.await_count == 2
        assert result["no_verdict"] == 1
        assert result["survivors"] == 1
        assert apply_async.call_count == 1

    def test_no_second_call_when_every_paper_got_a_verdict(self, triage_settings):
        """Guards against burning an extra LLM request on every healthy weekly run."""
        papers = [_paper("2401.001")]
        batch = TriageBatchResult(results=[_verdict("2401.001", True)])
        result, _, generate = _run_triage({"cs.LG": papers}, [batch], triage_settings)

        assert generate.await_count == 1
        assert result["no_verdict"] == 0

    def test_a_run_where_every_batch_fails_is_failed(self, triage_settings):
        """3317 papers and no verdicts read as `completed` on 2026-12-11 (model shut down)."""
        papers = [_paper(f"2401.{i:03d}") for i in range(3)]
        result, apply_async, _ = _run_triage(
            {"cs.LG": papers}, [RuntimeError("404 model_not_found")] * 2, triage_settings
        )
        assert result["status"] == "failed"
        assert result["reason"] == "no paper got a verdict"
        assert result["no_verdict"] == 3
        apply_async.assert_not_called()

    def test_soft_timeout_skips_the_retry(self, triage_settings):
        """More calls after the soft limit would reach the hard limit -- the ARX-67 failure."""
        triage_settings.triage_batch_concurrency = 1
        papers = [_paper(f"2401.{i:03d}") for i in range(40)]
        first = TriageBatchResult(results=[_verdict(f"2401.{i:03d}", True) for i in range(20)])
        result, _, generate = _run_triage(
            {"cs.LG": papers}, [first, SoftTimeLimitExceeded()], triage_settings
        )

        assert result["timed_out"] is True
        # Two calls: the batch that succeeded and the one that raised. No third.
        assert generate.await_count == 2
        assert result["no_verdict"] == 20
        assert result["survivors"] == 20


class TestTriageWeek:
    """Which Monday-to-Sunday week a run triages."""

    @pytest.mark.parametrize(
        ("today", "expected"),
        [
            ("2026-12-08", "2026-11-30"),  # the scheduled Tuesday: ended two days earlier
            ("2026-12-07", "2026-11-30"),  # a Monday run by hand: the week that just ended
            ("2026-12-06", "2026-11-23"),  # a Sunday: its own week is not over yet
            ("2026-12-13", "2026-11-30"),
            ("2026-12-14", "2026-12-07"),
        ],
    )
    def test_default_is_the_last_week_that_has_ended(self, today, expected):
        from datetime import date

        from src.tasks.triage_tasks import default_week_start

        assert default_week_start(date.fromisoformat(today)).isoformat() == expected

    def test_the_crawl_window_is_monday_to_sunday(self, triage_settings):
        _run_triage([], [], triage_settings, task_kwargs={"week": "2026-11-23"})

        kwargs = _run_triage.search.await_args.kwargs
        assert kwargs["start_date"] == "2026-11-23"
        assert kwargs["end_date"] == "2026-11-29"

    def test_a_week_must_start_on_a_monday(self, triage_settings):
        with pytest.raises(ValueError, match="Monday"):
            _run_triage([], [], triage_settings, task_kwargs={"week": "2026-11-24"})

    def test_a_week_that_has_not_ended_is_refused(self):
        from datetime import date

        from src.tasks.triage_tasks import resolve_week

        with pytest.raises(ValueError, match="not ended"):
            resolve_week("2026-12-07", date(2026, 12, 8))
        # The day after its Sunday is the first day it may run.
        assert resolve_week("2026-11-30", date(2026, 12, 7)).isoformat() == "2026-11-30"

    def test_task_ids_follow_the_week_not_the_run(self, triage_settings):
        """A re-run or a backfill of one week must produce the same Stage 2 id."""
        from src.tasks.triage_tasks import _triage_task_id

        assert _triage_task_id("2026-11-23", "2401.001") == _triage_task_id(
            "2026-11-23", "2401.001"
        )
        assert _triage_task_id("2026-11-23", "2401.001") != _triage_task_id(
            "2026-11-30", "2401.001"
        )


class TestCombinedCrawl:
    """The week is one query over every category, not one scan per category.

    Measured on production: per-category scans capped at 500 took 20-30 requests and
    returned about half the week; one combined query returned all of it in 2-3.
    """

    def test_one_call_carries_every_category(self, triage_settings):
        triage_settings.triage_categories = ["cs.LG", "cs.CL", "cs.CV"]

        _run_triage([], [], triage_settings)

        assert _run_triage.search.await_count == 1
        kwargs = _run_triage.search.await_args.kwargs
        assert kwargs["categories"] == ["cs.LG", "cs.CL", "cs.CV"]
        assert kwargs["query"] == ""
        assert kwargs["max_results"] == 100
        assert kwargs["scan_limit"] == 300
        assert kwargs["start_offset"] == 0
        assert kwargs["rate_limit_max_retries"] is None
        assert kwargs["probe"] is False
        assert kwargs["date_range_in_query"] is True
        assert isinstance(kwargs["deadline"], float)

    def test_a_paper_is_filed_under_its_first_wanted_category(self, triage_settings):
        triage_settings.triage_categories = ["cs.LG", "cs.CV"]
        papers = [
            _paper("2401.001", categories=["stat.ML", "cs.CV", "cs.LG"]),
            _paper("2401.002", categories=["cs.LG"]),
        ]
        batch = TriageBatchResult(results=[_verdict("2401.001", True), _verdict("2401.002", True)])

        result, _, _ = _run_triage(papers, [batch], triage_settings)

        by_id = {e["arxiv_id"]: e["category"] for e in result["enqueued"]}
        assert by_id == {"2401.001": "cs.CV", "2401.002": "cs.LG"}

    def test_an_empty_crawl_reports_failed_not_empty_success(self, triage_settings):
        """A dead crawl must not look like "nothing qualified" (how ARX-67 stayed hidden)."""
        result, apply_async, generate = _run_triage([], [], triage_settings)

        assert result["status"] == "failed"
        assert result["crawled"] == 0
        assert generate.call_count == 0
        assert apply_async.call_count == 0

    def test_an_unexpected_crawl_error_reports_failed(self, triage_settings):
        result, apply_async, _ = _run_triage(RuntimeError("boom"), [], triage_settings)

        assert result["status"] == "failed"
        assert "boom" in result["reason"]
        assert apply_async.call_count == 0
        _run_triage.rerun.assert_not_called()

    def test_the_crawl_budget_is_clamped_to_half_the_task_timeout(self, triage_settings):
        """A misconfigured budget must not starve classification of the time limit."""
        import time

        from src.tasks import triage_tasks

        triage_settings.triage_crawl_budget_seconds = 10**9
        before = time.monotonic()

        _run_triage([], [], triage_settings)

        deadline = _run_triage.search.await_args.kwargs["deadline"]
        assert deadline - before <= triage_tasks._TRIAGE_TIMEOUT // 2 + 5


class TestRerunAfterRateLimit:
    """A crawl arXiv rate-limited part-way keeps its pages and comes back once, later.

    arXiv staff describe the 429 as server capacity, so nothing on our side prevents it;
    on 2026-11-23 and -30 the run gave up within seconds and the week was lost.
    """

    def test_partial_pages_are_triaged_and_one_rerun_is_scheduled(self, triage_settings):
        batch = TriageBatchResult(results=[_verdict("2401.001", True)])

        result, apply_async, _ = _run_triage(
            _interrupted([_paper("2401.001")], 2000),
            [batch],
            triage_settings,
            task_kwargs={"week": "2026-11-23"},
        )

        assert result["status"] == "partial"
        assert result["crawled"] == 1
        assert result["rerun_scheduled"] is True
        assert apply_async.call_count == 1
        _run_triage.rerun.assert_called_once_with(
            kwargs={"week": "2026-11-23", "start_offset": 2000, "rerun": True},
            countdown=3600,
        )

    def test_a_refusal_on_the_first_page_still_schedules_the_rerun(self, triage_settings):
        result, apply_async, generate = _run_triage(_interrupted([], 0), [], triage_settings)

        assert result["status"] == "failed"
        assert result["rerun_scheduled"] is True
        assert generate.call_count == 0
        assert apply_async.call_count == 0
        assert _run_triage.rerun.call_args.kwargs["kwargs"]["start_offset"] == 0

    def test_the_rerun_resumes_does_not_back_off_and_never_schedules_another(self, triage_settings):
        batch = TriageBatchResult(results=[_verdict("2401.002", True)])

        result, _, _ = _run_triage(
            _interrupted([_paper("2401.002")], 4000),
            [batch],
            triage_settings,
            task_kwargs={"week": "2026-11-23", "start_offset": 2000, "rerun": True},
        )

        kwargs = _run_triage.search.await_args.kwargs
        assert kwargs["start_offset"] == 2000
        assert kwargs["rate_limit_max_retries"] == 0
        assert result["status"] == "partial"
        assert result["rerun_scheduled"] is False
        _run_triage.rerun.assert_not_called()

    def test_a_rerun_with_nothing_left_is_a_success(self, triage_settings):
        result, _, _ = _run_triage(
            [],
            [],
            triage_settings,
            task_kwargs={"week": "2026-11-23", "start_offset": 4000, "rerun": True},
        )

        assert result["status"] == "completed"
        assert result["crawled"] == 0

    def test_a_complete_crawl_schedules_nothing(self, triage_settings):
        batch = TriageBatchResult(results=[_verdict("2401.001", True)])

        result, _, _ = _run_triage([_paper("2401.001")], [batch], triage_settings)

        assert result["status"] == "completed"
        assert result["rerun_scheduled"] is False
        _run_triage.rerun.assert_not_called()


class TestBlockedByArxiv:
    """A 403 ends the run at once: no classification, no re-run, the week left pending.

    arXiv's terms treat requests that continue after a 403 as an attack. It answered the
    production host 403 on 2026-12-02.
    """

    def test_a_block_on_record_sends_nothing_and_leaves_the_week_pending(self, triage_settings):
        from src.exceptions import ArxivBlockedError

        result, apply_async, generate = _run_triage(
            ArxivBlockedError("blocked"), [], triage_settings, task_kwargs={"week": "2026-11-23"}
        )

        assert result["status"] == "blocked"
        assert generate.call_count == 0
        assert apply_async.call_count == 0
        _run_triage.gate.set_pending_week.assert_awaited_once_with("2026-11-23")
        _run_triage.rerun.assert_not_called()
        _run_triage.gate.probe_refused.assert_not_awaited()

    def test_a_403_during_the_crawl_drops_the_run_and_schedules_no_rerun(self, triage_settings):
        result, apply_async, generate = _run_triage(
            _interrupted([_paper("2401.001")], 2000, reason="blocked"),
            [],
            triage_settings,
            task_kwargs={"week": "2026-11-23"},
        )

        assert result["status"] == "blocked"
        assert result["crawled"] == 0
        assert generate.call_count == 0
        assert apply_async.call_count == 0
        _run_triage.gate.set_pending_week.assert_awaited_once_with("2026-11-23")
        _run_triage.rerun.assert_not_called()


class TestBlockProbeTask:
    """The single request arXiv is owed after a 403, and what each answer does."""

    @staticmethod
    def _block(pending_week=None):
        return SimpleNamespace(probes_refused=0, pending_week=pending_week)

    def test_nothing_is_sent_when_no_probe_is_due(self, triage_settings):
        gate = _mock_gate(None)

        result, _, _ = _run_triage([], [], triage_settings, probe_block=gate)

        assert result == {"status": "not_due"}
        assert _run_triage.search.await_count == 0
        _run_triage.arxiv.probe.assert_not_awaited()

    def test_without_a_pending_week_it_is_one_small_request(self, triage_settings):
        result, _, _ = _run_triage([], [], triage_settings, probe_block=self._block())

        assert result == {"status": "probed", "outcome": "ok"}
        _run_triage.arxiv.probe.assert_awaited_once()
        assert _run_triage.search.await_count == 0
        _run_triage.gate.clear.assert_awaited_once()

    @pytest.mark.parametrize(
        ("outcome", "method"),
        [("blocked", "probe_refused"), ("inconclusive", "probe_inconclusive")],
    )
    def test_a_probe_that_is_not_answered_keeps_the_block(self, triage_settings, outcome, method):
        gate = _mock_gate(self._block())

        with patch("src.tasks.triage_tasks.get_arxiv_client") as get_client:
            get_client.return_value.probe = AsyncMock(return_value=outcome)
            with patch("src.tasks.triage_tasks.get_arxiv_block_gate", return_value=gate):
                from src.tasks.triage_tasks import arxiv_block_probe_task

                result = arxiv_block_probe_task()

        assert result["outcome"] == outcome
        getattr(gate, method).assert_awaited_once()
        gate.clear.assert_not_awaited()

    def test_with_a_pending_week_the_probe_is_that_weeks_crawl(self, triage_settings):
        batch = TriageBatchResult(results=[_verdict("2401.001", True)])

        result, apply_async, _ = _run_triage(
            [_paper("2401.001")], [batch], triage_settings, probe_block=self._block("2026-11-23")
        )

        kwargs = _run_triage.search.await_args.kwargs
        assert kwargs["probe"] is True
        assert kwargs["start_date"] == "2026-11-23"
        assert result["triage"]["status"] == "completed"
        assert apply_async.call_count == 1
        _run_triage.gate.clear.assert_awaited_once()
        _run_triage.arxiv.probe.assert_not_awaited()

    def test_a_refused_week_probe_advances_the_schedule(self, triage_settings):
        result, _, generate = _run_triage(
            _interrupted([], 0, reason="blocked"),
            [],
            triage_settings,
            probe_block=self._block("2026-11-23"),
        )

        assert result["triage"]["status"] == "blocked"
        assert generate.call_count == 0
        _run_triage.gate.probe_refused.assert_awaited_once()
        _run_triage.gate.clear.assert_not_awaited()
        _run_triage.rerun.assert_not_called()

    def test_a_week_probe_refused_with_a_429_proves_nothing(self, triage_settings):
        result, _, _ = _run_triage(
            _interrupted([], 0), [], triage_settings, probe_block=self._block("2026-11-23")
        )

        assert result["triage"]["status"] == "failed"
        _run_triage.gate.probe_inconclusive.assert_awaited_once()
        _run_triage.gate.clear.assert_not_awaited()
        # The block is still on record, so a re-run could not send anything.
        _run_triage.rerun.assert_not_called()

    def test_pages_before_a_429_mean_arxiv_answered(self, triage_settings):
        batch = TriageBatchResult(results=[_verdict("2401.001", True)])

        result, _, _ = _run_triage(
            _interrupted([_paper("2401.001")], 2000),
            [batch],
            triage_settings,
            probe_block=self._block("2026-11-23"),
        )

        assert result["triage"]["status"] == "partial"
        _run_triage.gate.clear.assert_awaited_once()
        _run_triage.rerun.assert_called_once()


class TestTriageSurvivorCap:
    """The fan-out is bounded, best-first (ARX-67)."""

    def test_cap_keeps_the_highest_rough_implementability(self, triage_settings):
        triage_settings.triage_max_survivors = 2
        papers = [_paper("2401.001"), _paper("2401.002"), _paper("2401.003")]
        batch = TriageBatchResult(
            results=[
                TriageResult(
                    arxiv_id="2401.001",
                    paper_class="method",
                    rough_implementability=40,
                    keep=True,
                    reasoning="mid",
                ),
                TriageResult(
                    arxiv_id="2401.002",
                    paper_class="method",
                    rough_implementability=90,
                    keep=True,
                    reasoning="best",
                ),
                TriageResult(
                    arxiv_id="2401.003",
                    paper_class="method",
                    rough_implementability=70,
                    keep=True,
                    reasoning="good",
                ),
            ]
        )
        result, apply_async, _ = _run_triage({"cs.LG": papers}, [batch], triage_settings)

        assert result["survivors"] == 2
        assert result["capped"] == 1
        enqueued = [c.kwargs["kwargs"]["arxiv_id"] for c in apply_async.call_args_list]
        # Best first, and the weakest keep is the one dropped -- not an arbitrary one.
        assert enqueued == ["2401.002", "2401.003"]

    def test_a_tie_straddling_the_cap_is_taken_whole(self, triage_settings):
        """The cap must not split papers that scored identically.

        The sort key is coarse -- measured on a real crawl it took 38 distinct values over
        1363 keepers -- so the cut usually lands inside a tie group, and a plain slice then
        decides inclusion by crawl order. At the production cap of 150, 83 papers tied on 72
        and nine of them were enqueued while 74 were dropped on list position alone.
        """
        triage_settings.triage_max_survivors = 2
        papers = [_paper(f"2401.00{i}") for i in range(1, 5)]
        batch = TriageBatchResult(
            results=[
                TriageResult(
                    arxiv_id="2401.001",
                    paper_class="method",
                    rough_implementability=90,
                    keep=True,
                    reasoning="clear best",
                ),
                # Three-way tie that the cap of 2 would otherwise slice after the first.
                *(
                    TriageResult(
                        arxiv_id=f"2401.00{i}",
                        paper_class="method",
                        rough_implementability=70,
                        keep=True,
                        reasoning="tied",
                    )
                    for i in (2, 3, 4)
                ),
            ]
        )
        result, apply_async, _ = _run_triage({"cs.LG": papers}, [batch], triage_settings)

        # Cap is 2, but the tie group is taken whole: 1 + 3 = 4.
        assert result["survivors"] == 4
        assert result["capped"] == 0
        enqueued = {c.kwargs["kwargs"]["arxiv_id"] for c in apply_async.call_args_list}
        assert enqueued == {"2401.001", "2401.002", "2401.003", "2401.004"}

    def test_a_tie_below_the_cap_is_still_dropped(self, triage_settings):
        """Only the group the cut lands in is rescued; weaker ties stay dropped."""
        triage_settings.triage_max_survivors = 2
        papers = [_paper(f"2401.00{i}") for i in range(1, 5)]
        batch = TriageBatchResult(
            results=[
                *(
                    TriageResult(
                        arxiv_id=f"2401.00{i}",
                        paper_class="method",
                        rough_implementability=80,
                        keep=True,
                        reasoning="top tie",
                    )
                    for i in (1, 2)
                ),
                *(
                    TriageResult(
                        arxiv_id=f"2401.00{i}",
                        paper_class="method",
                        rough_implementability=30,
                        keep=True,
                        reasoning="weak tie",
                    )
                    for i in (3, 4)
                ),
            ]
        )
        result, apply_async, _ = _run_triage({"cs.LG": papers}, [batch], triage_settings)

        assert result["survivors"] == 2
        assert result["capped"] == 2
        enqueued = {c.kwargs["kwargs"]["arxiv_id"] for c in apply_async.call_args_list}
        assert enqueued == {"2401.001", "2401.002"}

    def test_distinct_scores_at_the_boundary_cut_exactly_at_the_cap(self, triage_settings):
        """With no tie at the cut, behaviour is unchanged from the plain slice."""
        triage_settings.triage_max_survivors = 2
        papers = [_paper(f"2401.00{i}") for i in range(1, 4)]
        batch = TriageBatchResult(
            results=[
                TriageResult(
                    arxiv_id=f"2401.00{i}",
                    paper_class="method",
                    rough_implementability=score,
                    keep=True,
                    reasoning="r",
                )
                for i, score in [(1, 90), (2, 80), (3, 70)]
            ]
        )
        result, apply_async, _ = _run_triage({"cs.LG": papers}, [batch], triage_settings)

        assert result["survivors"] == 2
        assert result["capped"] == 1
        enqueued = [c.kwargs["kwargs"]["arxiv_id"] for c in apply_async.call_args_list]
        assert enqueued == ["2401.001", "2401.002"]

    def test_no_cap_reported_when_under_the_limit(self, triage_settings):
        papers = [_paper("2401.001")]
        batch = TriageBatchResult(results=[_verdict("2401.001", True)])
        result, _, _ = _run_triage({"cs.LG": papers}, [batch], triage_settings)

        assert result["capped"] == 0
        assert result["timed_out"] is False


class TestScoringStatusBookkeeping:
    """Triage records its survivors as pending; a week's failures can be re-enqueued."""

    def test_triage_marks_its_survivors_pending_for_the_week(self, triage_settings):
        papers = [_paper("2611.00001"), _paper("2611.00002"), _paper("2611.00003")]
        batch = TriageBatchResult(
            results=[
                _verdict("2611.00001", True),
                _verdict("2611.00002", False),
                _verdict("2611.00003", True),
            ]
        )

        _, mock_apply_async, _ = _run_triage(
            {"cs.LG": papers}, [batch], triage_settings, task_kwargs={"week": "2026-11-16"}
        )

        _run_triage.mark_pending.assert_awaited_once()
        week_start, ids = _run_triage.mark_pending.await_args.args
        assert week_start == date(2026, 11, 16)
        assert sorted(ids) == ["2611.00001", "2611.00003"]
        assert mock_apply_async.call_count == 2

    async def test_a_failed_write_is_logged_not_raised(self):
        from src.tasks import triage_tasks

        with patch.object(triage_tasks, "AsyncSessionLocal", side_effect=OSError("db down")):
            marked = await triage_tasks._mark_survivors_pending(date(2026, 11, 16), ["2611.1"])

        assert marked == 0

    @staticmethod
    def _rescore(failed, **kwargs):
        from src.tasks import triage_tasks

        repo = Mock()
        repo.list_failed = AsyncMock(return_value=failed)
        repo.mark_pending = AsyncMock(return_value=len(failed))
        session = Mock()
        session.commit = AsyncMock()
        session_cm = Mock()
        session_cm.__aenter__ = AsyncMock(return_value=session)
        session_cm.__aexit__ = AsyncMock(return_value=False)
        with (
            patch.object(triage_tasks, "AsyncSessionLocal", return_value=session_cm),
            patch.object(triage_tasks, "ScoringStatusRepository", return_value=repo),
            patch.object(triage_tasks, "score_paper_task") as score_task,
        ):
            result = triage_tasks.rescore_failed_task(**kwargs)
        return result, repo, score_task, session

    def test_rescore_enqueues_the_weeks_failures_spaced_out(self):
        from src.tasks import triage_tasks

        result, repo, score_task, session = self._rescore(
            ["2611.00001", "2611.00002"], week="2026-11-16"
        )

        repo.list_failed.assert_awaited_once_with(date(2026, 11, 16), include_permanent=False)
        # Back to pending and committed before anything is enqueued.
        repo.mark_pending.assert_awaited_once_with(["2611.00001", "2611.00002"], date(2026, 11, 16))
        session.commit.assert_awaited_once()
        calls = score_task.apply_async.call_args_list
        assert [c.kwargs["kwargs"] for c in calls] == [
            {"arxiv_id": "2611.00001"},
            {"arxiv_id": "2611.00002"},
        ]
        assert [c.kwargs["countdown"] for c in calls] == [0, triage_tasks.STAGGER_SECONDS]
        assert calls[0].kwargs["task_id"] == triage_tasks._triage_task_id(
            "2026-11-16", "2611.00001"
        )
        assert result == {
            "status": "enqueued",
            "week": "2026-11-16",
            "enqueued": 2,
            "papers": ["2611.00001", "2611.00002"],
        }

    def test_rescore_can_include_permanent_failures(self):
        _, repo, _, _ = self._rescore([], week="2026-11-16", include_permanent=True)

        repo.list_failed.assert_awaited_once_with(date(2026, 11, 16), include_permanent=True)

    def test_rescore_with_nothing_failed_enqueues_nothing(self):
        result, _, score_task, _ = self._rescore([], week="2026-11-16")

        score_task.apply_async.assert_not_called()
        assert result["enqueued"] == 0

    def test_rescore_week_must_be_a_monday(self):
        from src.tasks import triage_tasks

        with pytest.raises(ValueError, match="Monday"):
            triage_tasks.rescore_failed_task(week="2026-11-17")


class TestScorePaperTask:
    @pytest.fixture(autouse=True)
    def record_status(self):
        """Stub the `scoring_status` write; the tests below read what it was asked to write."""
        from src.tasks import score_tasks

        with patch.object(score_tasks, "_record_status") as record:
            yield record

    def test_delegates_to_scoring_run(self):
        from src.tasks import score_tasks

        summary = {"status": "scored", "arxiv_id": "2401.001"}
        score_tasks.score_paper_task.push_request(id="test-task-id")
        try:
            with (
                patch.object(score_tasks, "_run", AsyncMock(return_value=summary)) as mock_run,
                patch.object(score_tasks, "release_ondemand_lock") as release,
            ):
                result = score_tasks.score_paper_task._orig_run(arxiv_id="2401.001")
        finally:
            score_tasks.score_paper_task.pop_request()

        assert result == summary
        mock_run.assert_awaited_once_with("2401.001")
        release.assert_called_once_with("2401.001")

    def test_releases_lock_on_hard_failure_but_not_on_rate_limit_retry(self):
        from celery.exceptions import Retry

        from src.exceptions import TypeSafeError, TypeSafeRateLimitError
        from src.tasks import score_tasks

        score_tasks.score_paper_task.push_request(id="test-task-id", retries=0)
        try:
            with (
                patch.object(score_tasks, "_run", AsyncMock(side_effect=TypeSafeError("boom"))),
                patch.object(score_tasks, "release_ondemand_lock") as release,
            ):
                with pytest.raises(TypeSafeError):
                    score_tasks.score_paper_task._orig_run(arxiv_id="2401.001")
            release.assert_called_once_with("2401.001")

            with (
                patch.object(
                    score_tasks,
                    "_run",
                    AsyncMock(side_effect=TypeSafeRateLimitError(retry_after=1)),
                ),
                patch.object(score_tasks, "release_ondemand_lock") as release,
                patch.object(score_tasks.score_paper_task, "retry", side_effect=Retry()),
            ):
                with pytest.raises(Retry):
                    score_tasks.score_paper_task.run(arxiv_id="2401.001")
            release.assert_not_called()
        finally:
            score_tasks.score_paper_task.pop_request()

    def test_release_lock_swallows_redis_errors(self):
        from src.tasks import score_tasks

        with patch.object(score_tasks.redis.Redis, "from_url", side_effect=OSError("down")):
            score_tasks.release_ondemand_lock("2401.001")  # no raise

        client = MagicMock()
        with patch.object(score_tasks.redis.Redis, "from_url", return_value=client):
            score_tasks.release_ondemand_lock("2401.001")
        client.delete.assert_called_once_with("score:ondemand:2401.001")
        client.close.assert_called_once()

    @pytest.mark.parametrize(("retry_after", "countdown"), [(120.0, 120), (5.0, 60), (None, 60)])
    def test_rate_limit_retries_after_server_hint(self, retry_after, countdown):
        from celery.exceptions import Retry

        from src.exceptions import TypeSafeRateLimitError
        from src.tasks import score_tasks

        error = TypeSafeRateLimitError(retry_after=retry_after)
        score_tasks.score_paper_task.push_request(id="test-task-id", retries=0)
        try:
            with (
                patch.object(score_tasks, "_run", AsyncMock(side_effect=error)),
                patch.object(score_tasks, "release_ondemand_lock"),
                patch.object(score_tasks.score_paper_task, "retry", side_effect=Retry()) as retry,
            ):
                with pytest.raises(Retry):
                    score_tasks.score_paper_task.run(arxiv_id="2401.001")
        finally:
            score_tasks.score_paper_task.pop_request()

        retry.assert_called_once()
        assert retry.call_args.kwargs["countdown"] == countdown
        assert retry.call_args.kwargs["exc"] is error

    def test_an_arxiv_rate_limit_retries_after_the_cooldown(self):
        from celery.exceptions import Retry

        from src.exceptions import ArxivRateLimitedError
        from src.tasks import score_tasks

        error = ArxivRateLimitedError("429", retry_after=300)
        score_tasks.score_paper_task.push_request(id="test-task-id", retries=3)
        try:
            with (
                patch.object(score_tasks, "_run", AsyncMock(side_effect=error)),
                patch.object(score_tasks, "release_ondemand_lock") as release,
                patch.object(score_tasks.score_paper_task, "retry", side_effect=Retry()) as retry,
            ):
                with pytest.raises(Retry):
                    score_tasks.score_paper_task.run(arxiv_id="2401.001")
        finally:
            score_tasks.score_paper_task.pop_request()

        countdown = retry.call_args.kwargs["countdown"]
        assert 300 <= countdown <= 300 + score_tasks.ARXIV_COOLDOWN_RETRY_SPREAD_SECONDS
        # Past the ordinary max_retries of 3: waiting sends nothing to arXiv.
        assert (
            retry.call_args.kwargs["max_retries"] == score_tasks.ARXIV_RATE_LIMIT_MAX_TASK_RETRIES
        )
        release.assert_not_called()

    def test_an_arxiv_rate_limit_gives_up_after_its_own_limit(self):
        from src.exceptions import ArxivRateLimitedError
        from src.tasks import score_tasks

        error = ArxivRateLimitedError("429", retry_after=300)
        score_tasks.score_paper_task.push_request(
            id="test-task-id", retries=score_tasks.ARXIV_RATE_LIMIT_MAX_TASK_RETRIES
        )
        try:
            with (
                patch.object(score_tasks, "_run", AsyncMock(side_effect=error)),
                patch.object(score_tasks, "release_ondemand_lock") as release,
                patch.object(score_tasks.score_paper_task, "retry") as retry,
            ):
                with pytest.raises(ArxivRateLimitedError):
                    score_tasks.score_paper_task.run(arxiv_id="2401.001")
        finally:
            score_tasks.score_paper_task.pop_request()

        retry.assert_not_called()
        release.assert_called_once_with("2401.001")

    def test_a_scored_paper_is_recorded(self, record_status):
        from src.tasks import score_tasks

        score_tasks.score_paper_task.push_request(id="test-task-id", retries=2)
        try:
            with (
                patch.object(score_tasks, "_run", AsyncMock(return_value={"status": "scored"})),
                patch.object(score_tasks, "release_ondemand_lock"),
            ):
                score_tasks.score_paper_task._orig_run(arxiv_id="2401.001")
        finally:
            score_tasks.score_paper_task.pop_request()

        record_status.assert_called_once_with("2401.001", "scored", attempts=3)

    def test_a_permanent_failure_fails_at_once_and_is_recorded(self, record_status):
        """A PDF 404 or rejected embedding input used to be retried three times."""
        from src.exceptions import PaperUnscorableError
        from src.tasks import score_tasks

        error = PaperUnscorableError("2401.001", "HTTPStatusError: 404")
        score_tasks.score_paper_task.push_request(id="test-task-id", retries=0)
        try:
            with (
                patch.object(score_tasks, "_run", AsyncMock(side_effect=error)),
                patch.object(score_tasks, "release_ondemand_lock") as release,
                patch.object(score_tasks.score_paper_task, "retry") as retry,
            ):
                with pytest.raises(PaperUnscorableError):
                    score_tasks.score_paper_task.run(arxiv_id="2401.001")
        finally:
            score_tasks.score_paper_task.pop_request()

        retry.assert_not_called()
        release.assert_called_once_with("2401.001")
        record_status.assert_called_once_with(
            "2401.001", "failed", attempts=1, exc=error, permanent=True
        )

    @pytest.mark.parametrize(("retries", "status"), [(0, "retrying"), (3, "failed")])
    def test_a_transient_failure_is_retrying_until_its_last_attempt(
        self, record_status, retries, status
    ):
        from src.exceptions import ScoringError
        from src.tasks import score_tasks

        error = ScoringError("No usable full text for 2401.001: ReadTimeout: slow")
        score_tasks.score_paper_task.push_request(id="test-task-id", retries=retries)
        try:
            with (
                patch.object(score_tasks, "_run", AsyncMock(side_effect=error)),
                patch.object(score_tasks, "release_ondemand_lock"),
            ):
                with pytest.raises(ScoringError):
                    score_tasks.score_paper_task._orig_run(arxiv_id="2401.001")
        finally:
            score_tasks.score_paper_task.pop_request()

        record_status.assert_called_once_with(
            "2401.001", status, attempts=retries + 1, exc=error, permanent=False
        )

    def test_a_rate_limit_is_recorded_as_retrying(self, record_status):
        from celery.exceptions import Retry

        from src.exceptions import ArxivRateLimitedError
        from src.tasks import score_tasks

        error = ArxivRateLimitedError("429", retry_after=300)
        score_tasks.score_paper_task.push_request(id="test-task-id", retries=0)
        try:
            with (
                patch.object(score_tasks, "_run", AsyncMock(side_effect=error)),
                patch.object(score_tasks, "release_ondemand_lock"),
                patch.object(score_tasks.score_paper_task, "retry", side_effect=Retry()),
            ):
                with pytest.raises(Retry):
                    score_tasks.score_paper_task.run(arxiv_id="2401.001")
        finally:
            score_tasks.score_paper_task.pop_request()

        record_status.assert_called_once_with("2401.001", "retrying", attempts=1, exc=error)

    def test_autoretry_only_for_transient_errors(self):
        from src.exceptions import ScoringError, TypeSafeConnectionError
        from src.tasks import score_tasks

        assert score_tasks.score_paper_task.autoretry_for == (ScoringError, TypeSafeConnectionError)
        assert score_tasks.score_paper_task.retry_backoff == 120


class TestRecordStatus:
    """The `scoring_status` write itself: what it stores, and that it never raises."""

    def test_writes_the_root_cause_and_commits(self):
        from src.tasks import score_tasks

        repo = Mock()
        repo.record = AsyncMock()
        session = Mock()
        session.commit = AsyncMock()
        session_cm = Mock()
        session_cm.__aenter__ = AsyncMock(return_value=session)
        session_cm.__aexit__ = AsyncMock(return_value=False)
        try:
            try:
                raise UnicodeEncodeError("utf-8", "\ud835", 0, 1, "surrogates not allowed")
            except UnicodeEncodeError as cause:
                raise RuntimeError("Failed to generate embeddings") from cause
        except RuntimeError as e:
            error = e

        with (
            patch.object(score_tasks, "AsyncSessionLocal", return_value=session_cm),
            patch.object(score_tasks, "ScoringStatusRepository", return_value=repo),
        ):
            score_tasks._record_status("2401.001", "failed", attempts=2, exc=error, permanent=True)

        repo.record.assert_awaited_once()
        assert repo.record.await_args.args == ("2401.001", "failed")
        written = repo.record.await_args.kwargs
        assert written["attempts"] == 2
        assert written["permanent"] is True
        assert written["error_type"] == "UnicodeEncodeError"
        assert "Failed to generate embeddings" in written["error"]
        assert "surrogates not allowed" in written["error"]
        session.commit.assert_awaited_once()

    def test_a_failed_write_is_logged_not_raised(self):
        from src.tasks import score_tasks

        with patch.object(score_tasks, "AsyncSessionLocal", side_effect=OSError("db down")):
            score_tasks._record_status("2401.001", "scored", attempts=1)  # no raise
