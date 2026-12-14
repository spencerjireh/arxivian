"""Tests for ArxivClient date-filtered search."""

import time
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from unittest.mock import AsyncMock, MagicMock, patch

import arxiv
import httpx
import pytest
import requests

from src.clients.arxiv_client import (
    _DATE_FILTER_SCAN_LIMIT,
    _TRANSIENT_PAGE_RETRIES,
    _TRANSIENT_RETRY_BASE_SECONDS,
    ArxivClient,
    ArxivCrawlInterruptedError,
    ArxivPaper,
    parse_retry_after,
)
from src.exceptions import ArxivAPIError, ArxivBlockedError, ArxivRateLimitedError


def _make_result(
    arxiv_id: str,
    published: datetime,
    title: str = "Test Paper",
) -> MagicMock:
    """Build a mock arxiv.Result with the fields ArxivPaper reads."""
    r = MagicMock(spec=arxiv.Result)
    r.entry_id = f"http://arxiv.org/abs/{arxiv_id}v1"
    r.title = title
    r.authors = []
    r.summary = "abstract"
    r.categories = ["cs.CL"]
    r.published = published
    r.pdf_url = f"http://arxiv.org/pdf/{arxiv_id}v1"
    r.updated = published
    return r


def _utc(year: int, month: int, day: int) -> datetime:
    return datetime(year, month, day, tzinfo=UTC)


# Papers spanning Feb 8-16, sorted descending (like arXiv would return).
_PAPERS = [
    _make_result("2602.99005", _utc(2026, 2, 16), "Paper Feb 16"),
    _make_result("2602.99004", _utc(2026, 2, 15), "Paper Feb 15"),
    _make_result("2602.99003", _utc(2026, 2, 14), "Paper Feb 14"),
    _make_result("2602.99002", _utc(2026, 2, 10), "Paper Feb 10"),
    _make_result("2602.99001", _utc(2026, 2, 8), "Paper Feb 8"),
]


@pytest.fixture
def client() -> ArxivClient:
    return ArxivClient(rate_limit_delay=0.0)


class TestDateFilteredSearchEarlyTermination:
    """Verify the lazy iterator stops once past the date window."""

    @pytest.mark.asyncio
    async def test_stops_at_paper_before_start_date(self, client: ArxivClient):
        """Feed 5 papers Feb 8-16, filter start_date=Feb 13.

        Should collect Feb 14 and Feb 15 (Feb 16 is after end_date),
        then hit Feb 10 which is before start_date and stop -- never
        reaching Feb 8.
        """
        consumed: list[MagicMock] = []

        def tracking_generator(search: arxiv.Search, offset: int = 0):
            for paper in _PAPERS:
                consumed.append(paper)
                yield paper

        with patch.object(client.client, "results", side_effect=tracking_generator):
            results = await client.search_papers(
                query="large language models",
                max_results=10,
                start_date="2026-02-13",
                end_date="2026-02-15",
            )

        # Should return Feb 15 and Feb 14 (Feb 16 is outside end_date)
        assert len(results) == 2
        ids = [p.arxiv_id for p in results]
        assert "2602.99004" in ids  # Feb 15
        assert "2602.99003" in ids  # Feb 14

        # Early termination: consumed Feb 16, 15, 14, then 10 triggers stop.
        # Should NOT have reached Feb 8.
        assert len(consumed) == 4

    @pytest.mark.asyncio
    async def test_collects_up_to_max_results(self, client: ArxivClient):
        """When max_results is reached, stop even if more papers are in range."""
        all_in_range = [
            _make_result(f"2602.0000{i}", _utc(2026, 2, 15 - i), f"Paper {i}") for i in range(5)
        ]

        with patch.object(client.client, "results", return_value=iter(all_in_range)):
            results = await client.search_papers(
                query="transformers",
                max_results=2,
                start_date="2026-02-01",
                end_date="2026-02-28",
            )

        assert len(results) == 2

    @pytest.mark.asyncio
    async def test_skips_papers_after_end_date_without_stopping(self, client: ArxivClient):
        """Papers newer than end_date are skipped but don't trigger early stop."""
        papers = [
            _make_result("2602.99010", _utc(2026, 2, 20), "Too new"),
            _make_result("2602.99009", _utc(2026, 2, 18), "Also too new"),
            _make_result("2602.99003", _utc(2026, 2, 14), "In range"),
        ]

        with patch.object(client.client, "results", return_value=iter(papers)):
            results = await client.search_papers(
                query="attention",
                max_results=10,
                start_date="2026-02-13",
                end_date="2026-02-15",
            )

        assert len(results) == 1
        assert results[0].arxiv_id == "2602.99003"

    @pytest.mark.asyncio
    async def test_empty_results(self, client: ArxivClient):
        """Returns empty list when no papers match the date window."""
        papers = [
            _make_result("2602.99001", _utc(2026, 2, 1), "Too old"),
        ]

        with patch.object(client.client, "results", return_value=iter(papers)):
            results = await client.search_papers(
                query="quantum computing",
                max_results=10,
                start_date="2026-02-14",
                end_date="2026-02-14",
            )

        assert results == []


class TestDateScanCoverage:
    """`stop_reason` says whether a crawl surveyed the window or only sampled it (ARX-70)."""

    @staticmethod
    def _scan_log(mock_log) -> dict:
        calls = [
            c for c in mock_log.info.call_args_list if c.args and c.args[0] == "arxiv date scan"
        ]
        assert len(calls) == 1, f"expected one coverage line, got {len(calls)}"
        return calls[0].kwargs

    @pytest.mark.asyncio
    async def test_window_start_means_the_whole_window_was_seen(self, client: ArxivClient):
        with (
            patch("src.clients.arxiv_client.log") as mock_log,
            patch.object(client.client, "results", return_value=iter(_PAPERS)),
        ):
            await client.search_papers(
                query="q", max_results=10, start_date="2026-02-13", end_date="2026-02-15"
            )

        fields = self._scan_log(mock_log)
        assert fields["stop_reason"] == "window_start"
        assert fields["scanned"] == 4  # Feb 16, 15, 14, then Feb 10 ends it
        assert fields["matched"] == 2

    @pytest.mark.asyncio
    async def test_max_results_means_in_window_papers_were_missed(self, client: ArxivClient):
        all_in_range = [
            _make_result(f"2602.1000{i}", _utc(2026, 2, 15 - i), f"Paper {i}") for i in range(5)
        ]
        with (
            patch("src.clients.arxiv_client.log") as mock_log,
            patch.object(client.client, "results", return_value=iter(all_in_range)),
        ):
            await client.search_papers(
                query="q", max_results=2, start_date="2026-02-01", end_date="2026-02-28"
            )

        fields = self._scan_log(mock_log)
        assert fields["stop_reason"] == "max_results"
        assert fields["matched"] == 2

    @pytest.mark.asyncio
    async def test_scan_exhausted_when_the_feed_runs_out_inside_the_window(
        self, client: ArxivClient
    ):
        """No break fires: the iterator simply ends while still inside the window.

        `scanned` versus `scan_cap` is what separates the two readings of this -- short of
        the cap means arXiv had nothing more, at the cap means we were truncated.
        """
        in_range = [
            _make_result(f"2602.2000{i}", _utc(2026, 2, 15 - i), f"Paper {i}") for i in range(3)
        ]
        with (
            patch("src.clients.arxiv_client.log") as mock_log,
            patch.object(client.client, "results", return_value=iter(in_range)),
        ):
            await client.search_papers(
                query="q", max_results=50, start_date="2026-02-01", end_date="2026-02-28"
            )

        fields = self._scan_log(mock_log)
        assert fields["stop_reason"] == "scan_exhausted"
        assert fields["scanned"] == 3
        assert fields["scanned"] < fields["scan_cap"]


class TestDateFilteredSearchConfig:
    """Verify the search is configured correctly for date-filtered queries."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("max_results", "expected_scan"),
        [(5, 15), (100, 300), (500, _DATE_FILTER_SCAN_LIMIT)],
    )
    async def test_search_scan_limit_scales_with_request(
        self, client: ArxivClient, max_results: int, expected_scan: int
    ):
        """The scan cap is 3x the request, never above _DATE_FILTER_SCAN_LIMIT (ARX-16)."""
        captured_search: list[arxiv.Search] = []

        def capture_search(search: arxiv.Search, offset: int = 0):
            captured_search.append(search)
            return iter([])

        with patch.object(client.client, "results", side_effect=capture_search):
            await client.search_papers(
                query="nlp",
                max_results=max_results,
                start_date="2026-02-14",
            )

        assert len(captured_search) == 1
        assert captured_search[0].max_results == expected_scan

    @pytest.mark.asyncio
    async def test_search_sorted_by_date_descending(self, client: ArxivClient):
        """Date-filtered searches must sort by SubmittedDate descending."""
        captured_search: list[arxiv.Search] = []

        def capture_search(search: arxiv.Search, offset: int = 0):
            captured_search.append(search)
            return iter([])

        with patch.object(client.client, "results", side_effect=capture_search):
            await client.search_papers(
                query="nlp",
                max_results=5,
                start_date="2026-02-14",
            )

        assert captured_search[0].sort_by == arxiv.SortCriterion.SubmittedDate
        assert captured_search[0].sort_order == arxiv.SortOrder.Descending


class TestDateRangeInQuery:
    """A crawl can name its window to arXiv, so it starts there instead of at today.

    Without it a backfill of a week three weeks back read about 10000 newer results first,
    and arXiv answered HTTP 500 at offset 10000 (2026-12-11).
    """

    @staticmethod
    def _capture(client: ArxivClient, results: list | None = None):
        captured: list[arxiv.Search] = []

        def capture(search: arxiv.Search, offset: int = 0):
            captured.append(search)
            return iter(results or [])

        return captured, patch.object(client.client, "results", side_effect=capture)

    @pytest.mark.asyncio
    async def test_the_week_is_sent_as_a_submitted_date_range(self, client: ArxivClient):
        captured, patched = self._capture(client)
        with patched:
            await client.search_papers(
                query="",
                categories=["cs.LG", "cs.CL"],
                max_results=100,
                start_date="2026-11-16",
                end_date="2026-11-22",
                date_range_in_query=True,
            )

        assert captured[0].query == (
            "(cat:cs.LG OR cat:cs.CL) AND submittedDate:[202611160000 TO 202611230000]"
        )
        assert captured[0].sort_by == arxiv.SortCriterion.SubmittedDate

    @pytest.mark.asyncio
    async def test_off_by_default(self, client: ArxivClient):
        captured, patched = self._capture(client)
        with patched:
            await client.search_papers(
                query="",
                categories=["cs.LG"],
                max_results=100,
                start_date="2026-11-16",
                end_date="2026-11-22",
            )

        assert "submittedDate" not in captured[0].query

    @pytest.mark.asyncio
    async def test_needs_both_ends_of_the_window(self, client: ArxivClient):
        captured, patched = self._capture(client)
        with patched:
            await client.search_papers(
                query="",
                categories=["cs.LG"],
                max_results=100,
                start_date="2026-11-16",
                date_range_in_query=True,
            )

        assert "submittedDate" not in captured[0].query

    @pytest.mark.asyncio
    async def test_the_paper_at_midnight_after_the_window_is_still_filtered_out(
        self, client: ArxivClient
    ):
        feed = [
            _make_result("2611.00003", _utc(2026, 11, 23), "midnight after"),
            _make_result("2611.00002", _utc(2026, 11, 22), "last day"),
            _make_result("2611.00001", _utc(2026, 11, 16), "first day"),
        ]
        _, patched = self._capture(client, feed)
        with patched:
            results = await client.search_papers(
                query="",
                categories=["cs.LG"],
                max_results=100,
                start_date="2026-11-16",
                end_date="2026-11-22",
                date_range_in_query=True,
            )

        assert [p.arxiv_id for p in results] == ["2611.00002", "2611.00001"]

    @pytest.mark.asyncio
    async def test_running_out_of_the_range_is_complete_coverage(self, client: ArxivClient):
        feed = [_make_result(f"2611.0000{i}", _utc(2026, 11, 20), f"P{i}") for i in range(3)]
        _, patched = self._capture(client, feed)
        with patched, patch("src.clients.arxiv_client.log") as mock_log:
            await client.search_papers(
                query="",
                categories=["cs.LG"],
                max_results=100,
                start_date="2026-11-16",
                end_date="2026-11-22",
                date_range_in_query=True,
            )

        fields = TestDateScanCoverage._scan_log(mock_log)
        assert fields["stop_reason"] == "range_exhausted"
        assert fields["scanned"] == 3

    @pytest.mark.asyncio
    async def test_hitting_the_scan_cap_is_still_truncation(self, client: ArxivClient):
        feed = [_make_result(f"2611.{i:05d}", _utc(2026, 11, 20), f"P{i}") for i in range(6)]
        _, patched = self._capture(client, feed)
        with patched, patch("src.clients.arxiv_client.log") as mock_log:
            await client.search_papers(
                query="",
                categories=["cs.LG"],
                max_results=100,
                start_date="2026-11-16",
                end_date="2026-11-22",
                scan_limit=6,
                date_range_in_query=True,
            )

        assert TestDateScanCoverage._scan_log(mock_log)["stop_reason"] == "scan_exhausted"


class TestNonDateSearch:
    """Ensure non-date searches are unaffected by the refactor."""

    @pytest.mark.asyncio
    async def test_non_date_search_uses_relevance_sort(self, client: ArxivClient):
        """Without date filters, search should sort by Relevance."""
        captured_search: list[arxiv.Search] = []

        def capture_search(search: arxiv.Search, offset: int = 0):
            captured_search.append(search)
            return iter([])

        with patch.object(client.client, "results", side_effect=capture_search):
            await client.search_papers(query="machine learning", max_results=5)

        assert captured_search[0].sort_by == arxiv.SortCriterion.Relevance
        assert captured_search[0].max_results == 5


class TestGetPaperById:
    """The read-path single-id fetch: one id_list query, no pacing sleep."""

    @pytest.mark.asyncio
    async def test_returns_paper_without_sleeping(self):
        client = ArxivClient(rate_limit_delay=3.0)
        captured: list[arxiv.Search] = []

        def capture(search: arxiv.Search):
            captured.append(search)
            return iter([_make_result("2602.99001", _utc(2026, 2, 8), "Found")])

        with (
            patch.object(client.client, "results", side_effect=capture),
            patch("src.clients.arxiv_client.asyncio.sleep") as sleep,
        ):
            paper = await client.get_paper_by_id("2602.99001")

        assert paper is not None and paper.arxiv_id == "2602.99001" and paper.title == "Found"
        assert captured[0].id_list == ["2602.99001"] and captured[0].max_results == 1
        sleep.assert_not_called()

    @pytest.mark.asyncio
    async def test_unknown_id_is_none(self, client: ArxivClient):
        with patch.object(client.client, "results", return_value=iter([])):
            assert await client.get_paper_by_id("2602.00000") is None


def _window_results(count: int) -> list[MagicMock]:
    """`count` results all inside the Feb 14 window, so nothing stops the scan early."""
    return [_make_result(f"2602.{i:05d}", _utc(2026, 2, 14), f"Paper {i}") for i in range(count)]


def _http_error(status: int) -> arxiv.HTTPError:
    return arxiv.HTTPError("https://export.arxiv.org/api/query?start=100", 0, status)


class _FlakyFeed:
    """Stands in for `arxiv.Client.results`: serves `results` from `offset`.

    While `failures` remain, reaching result index `fail_at` raises the next one instead
    of serving it -- a page request that failed. Each call records the offset it was asked
    for, which is the evidence that a retry resumed rather than started over.
    """

    def __init__(self, results: list, failures: list, fail_at: int = 2, on_failure=None):
        self.results = results
        self.failures = list(failures)
        self.fail_at = fail_at
        self.on_failure = on_failure
        self.offsets: list[int] = []

    def __call__(self, search: arxiv.Search, offset: int = 0):
        self.offsets.append(offset)
        for index, result in enumerate(self.results[offset:], start=offset):
            if self.failures and index == self.fail_at:
                failure = self.failures.pop(0)
                if self.on_failure:
                    self.on_failure(failure)
                raise failure
            yield result


async def _crawl(client: ArxivClient, feed, **kwargs) -> tuple[list, AsyncMock]:
    """Run a date-filtered search over `feed` with `asyncio.sleep` mocked out."""
    sleep = AsyncMock()
    with (
        patch.object(client.client, "results", side_effect=feed),
        patch("src.clients.arxiv_client.asyncio.sleep", sleep),
    ):
        results = await client.search_papers(
            query="",
            categories=["cs.LG"],
            max_results=500,
            start_date="2026-02-14",
            end_date="2026-02-14",
            **kwargs,
        )
    return results, sleep


def _waits(sleep: AsyncMock) -> list[float]:
    return [call.args[0] for call in sleep.await_args_list]


class TestParseRetryAfter:
    def test_delta_seconds(self):
        assert parse_retry_after("120") == 120.0
        assert parse_retry_after(" 7 ") == 7.0

    def test_http_date_in_the_future(self):
        when = datetime.now(UTC) + timedelta(seconds=90)
        seconds = parse_retry_after(format_datetime(when, usegmt=True))
        assert seconds is not None
        assert 85 <= seconds <= 90

    def test_http_date_in_the_past_is_zero(self):
        when = datetime.now(UTC) - timedelta(hours=1)
        assert parse_retry_after(format_datetime(when, usegmt=True)) == 0.0

    @pytest.mark.parametrize("value", [None, "", "soon", "-5x"])
    def test_absent_or_unreadable_is_none(self, value):
        assert parse_retry_after(value) is None

    def test_negative_seconds_clamp_to_zero(self):
        assert parse_retry_after("-5") == 0.0


class TestClientConfiguration:
    def test_page_delay_reaches_the_library_and_its_blind_retries_are_off(self):
        """The library retried a 429 after only its page delay; retrying is ours now."""
        client = ArxivClient(page_delay_seconds=7.5)
        assert client.client.delay_seconds == 7.5
        assert client.client.num_retries == 0

    def test_response_hook_records_retry_after_only_from_rate_limited_responses(self):
        client = ArxivClient()
        hooks = client.client._session.hooks["response"]
        assert client._record_retry_after in hooks

        ok = MagicMock(status_code=200, headers={"Retry-After": "99"})
        client._record_retry_after(ok)
        assert client._retry_after is None

        limited = MagicMock(status_code=429, headers={"Retry-After": "42"})
        client._record_retry_after(limited)
        assert client._retry_after == 42.0

    def test_hook_fires_on_a_real_session_response(self):
        """End to end through requests: the header on a 429 lands on the client."""
        client = ArxivClient()
        response = requests.Response()
        response.status_code = 429
        response.headers["Retry-After"] = "15"
        adapter = MagicMock()
        adapter.send.return_value = response
        client.client._session.mount("https://", adapter)

        client.client._session.get("https://export.arxiv.org/api/query")

        assert client._retry_after == 15.0


class TestRateLimitBackoff:
    """A 429 is waited out and the crawl resumes at the page that failed.

    Before this, `arxiv.Client` re-requested a rate-limited page three times about 3s
    apart and gave up, which lost every category on 2026-11-23 and 2026-11-30.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [429, 503])
    async def test_backs_off_then_resumes_at_the_failed_page(self, status: int):
        client = ArxivClient()
        feed = _FlakyFeed(_window_results(5), [_http_error(status)])

        results, sleep = await _crawl(client, feed)

        assert _waits(sleep) == [30.0]
        # Second call starts at result 2: the first page is kept, not fetched again.
        assert feed.offsets == [0, 2]
        assert [p.arxiv_id for p in results] == [f"2602.{i:05d}" for i in range(5)]

    @pytest.mark.asyncio
    async def test_backoff_doubles_per_retry(self):
        client = ArxivClient()
        feed = _FlakyFeed(_window_results(3), [_http_error(429)] * 4, fail_at=0)

        results, sleep = await _crawl(client, feed)

        assert _waits(sleep) == [30.0, 60.0, 120.0, 240.0]
        assert len(results) == 3

    @pytest.mark.asyncio
    async def test_backoff_is_held_under_the_ceiling(self):
        client = ArxivClient(rate_limit_backoff_seconds=200, rate_limit_backoff_max_seconds=300)
        feed = _FlakyFeed(_window_results(1), [_http_error(429)] * 3, fail_at=0)

        _, sleep = await _crawl(client, feed)

        assert _waits(sleep) == [200, 300, 300]

    @pytest.mark.asyncio
    async def test_retry_after_wins_over_the_exponential_schedule(self):
        client = ArxivClient()

        def arxiv_says_wait(_failure):
            # What the response hook does when the 429 carries the header.
            client._retry_after = 77.0

        feed = _FlakyFeed(
            _window_results(1), [_http_error(429)] * 2, fail_at=0, on_failure=arxiv_says_wait
        )

        _, sleep = await _crawl(client, feed)

        assert _waits(sleep) == [77.0, 77.0]

    @pytest.mark.asyncio
    async def test_retry_after_is_capped_so_the_worst_case_stays_bounded(self):
        client = ArxivClient(rate_limit_backoff_max_seconds=300)

        def arxiv_says_wait_an_hour(_failure):
            client._retry_after = 3600.0

        feed = _FlakyFeed(
            _window_results(1), [_http_error(429)], fail_at=0, on_failure=arxiv_says_wait_an_hour
        )

        _, sleep = await _crawl(client, feed)

        assert _waits(sleep) == [300]

    @pytest.mark.asyncio
    async def test_a_stale_retry_after_does_not_leak_into_the_next_failure(self):
        client = ArxivClient()
        headers = [77.0, None]

        def first_only(_failure):
            value = headers.pop(0)
            if value is not None:
                client._retry_after = value

        feed = _FlakyFeed(
            _window_results(1), [_http_error(429)] * 2, fail_at=0, on_failure=first_only
        )

        _, sleep = await _crawl(client, feed)

        # Second 429 had no header: back to the schedule, at its own (second) step.
        assert _waits(sleep) == [77.0, 60.0]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("header", [0.0, 5.0])
    async def test_a_short_retry_after_cannot_shorten_the_backoff(self, header: float):
        """`Retry-After: 0` (or a date already past) used to mean an immediate retry."""
        client = ArxivClient()

        def arxiv_says_now(_failure):
            client._retry_after = header

        feed = _FlakyFeed(
            _window_results(1), [_http_error(429)] * 2, fail_at=0, on_failure=arxiv_says_now
        )

        _, sleep = await _crawl(client, feed)

        assert _waits(sleep) == [30.0, 60.0]

    @pytest.mark.asyncio
    async def test_gives_up_after_the_bounded_retries_and_hands_back_what_it_fetched(self):
        client = ArxivClient(rate_limit_max_retries=2)
        feed = _FlakyFeed(_window_results(6), [_http_error(429)] * 3)

        with pytest.raises(ArxivCrawlInterruptedError) as excinfo:
            await _crawl(client, feed)

        err = excinfo.value
        assert isinstance(err, ArxivAPIError)
        # One page (2 results) arrived before the first 429 and nothing after.
        assert [p.arxiv_id for p in err.papers] == ["2602.00000", "2602.00001"]
        assert err.next_offset == 2
        assert err.details["status"] == 429
        assert err.details["reason"] == "rate_limit_retries_spent"
        # 1 try + 2 retries, all at the same offset.
        assert feed.offsets == [0, 2, 2]

    @pytest.mark.asyncio
    async def test_retry_budget_is_per_crawl_not_per_page(self):
        """Progress between 429s does not refill the budget, or the worst case is unbounded."""
        client = ArxivClient(rate_limit_max_retries=2)

        class FailsEveryPage(_FlakyFeed):
            def __call__(self, search, offset=0):
                self.offsets.append(offset)
                yield from self.results[offset : offset + 1]
                raise _http_error(429)

        feed = FailsEveryPage(_window_results(10), [])

        with pytest.raises(ArxivCrawlInterruptedError) as excinfo:
            await _crawl(client, feed)

        assert feed.offsets == [0, 1, 2]
        assert len(excinfo.value.papers) == 3

    @pytest.mark.asyncio
    async def test_no_backoff_starts_past_the_deadline(self):
        client = ArxivClient()
        feed = _FlakyFeed(_window_results(4), [_http_error(429)])

        with (
            patch.object(client.client, "results", side_effect=feed),
            patch("src.clients.arxiv_client.asyncio.sleep", AsyncMock()) as sleep,
            pytest.raises(ArxivCrawlInterruptedError) as excinfo,
        ):
            await client.search_papers(
                query="",
                categories=["cs.LG"],
                max_results=500,
                start_date="2026-02-14",
                # A 30s backoff cannot fit in the 10s that are left.
                deadline=time.monotonic() + 10,
            )

        sleep.assert_not_awaited()
        assert excinfo.value.details["reason"] == "deadline"
        assert len(excinfo.value.papers) == 2

    @pytest.mark.asyncio
    async def test_no_further_page_is_read_past_the_deadline(self):
        """A slow arXiv must not carry a crawl far past its budget: stop at a page boundary."""
        client = ArxivClient()
        client.client.page_size = 2
        feed = _FlakyFeed(_window_results(6), [])

        with pytest.raises(ArxivCrawlInterruptedError) as excinfo:
            # Already past: the first page is still read, since there is nothing to keep
            # otherwise, and the scan stops before taking anything from the second.
            await _crawl(client, feed, deadline=time.monotonic() - 1)

        assert excinfo.value.details["reason"] == "deadline"
        assert [p.arxiv_id for p in excinfo.value.papers] == ["2602.00000", "2602.00001"]
        assert excinfo.value.next_offset == 2
        assert feed.offsets == [0]

    @pytest.mark.asyncio
    async def test_a_backoff_that_fits_before_the_deadline_still_runs(self):
        client = ArxivClient()
        feed = _FlakyFeed(_window_results(4), [_http_error(429)])

        results, sleep = await _crawl(client, feed, deadline=time.monotonic() + 600)

        assert _waits(sleep) == [30.0]
        assert len(results) == 4


class TestTransientPageRetries:
    """Failures that are not rate limiting keep the quick retries the library used to do."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "failure",
        [
            _http_error(500),
            requests.exceptions.ConnectionError("reset"),
            arxiv.UnexpectedEmptyPageError("u", 0, MagicMock()),
        ],
    )
    async def test_retried_after_a_short_wait(self, failure):
        client = ArxivClient()
        feed = _FlakyFeed(_window_results(4), [failure])

        results, sleep = await _crawl(client, feed)

        assert _waits(sleep) == [_TRANSIENT_RETRY_BASE_SECONDS]
        assert feed.offsets == [0, 2]
        assert len(results) == 4

    @pytest.mark.asyncio
    async def test_gives_up_after_the_consecutive_limit(self):
        client = ArxivClient()
        feed = _FlakyFeed(
            _window_results(4), [_http_error(500)] * (_TRANSIENT_PAGE_RETRIES + 1), fail_at=0
        )

        with pytest.raises(ArxivCrawlInterruptedError) as excinfo:
            await _crawl(client, feed)

        assert excinfo.value.details["reason"] == "transient_retries_spent"
        assert len(feed.offsets) == _TRANSIENT_PAGE_RETRIES + 1

    @pytest.mark.asyncio
    async def test_retries_of_a_failing_page_are_spaced_out_doubling(self):
        """Four requests to a page answering 500 went out inside 17s on 2026-12-11."""
        client = ArxivClient()
        feed = _FlakyFeed(
            _window_results(2), [_http_error(500)] * _TRANSIENT_PAGE_RETRIES, fail_at=0
        )

        results, sleep = await _crawl(client, feed)

        base = _TRANSIENT_RETRY_BASE_SECONDS
        assert _waits(sleep) == [base * 2**i for i in range(_TRANSIENT_PAGE_RETRIES)]
        assert len(results) == 2

    @pytest.mark.asyncio
    async def test_an_unknown_error_is_not_retried(self):
        client = ArxivClient()

        def broken(search, offset=0):
            raise ValueError("malformed feed")
            yield  # pragma: no cover

        with pytest.raises(ArxivAPIError) as excinfo:
            await _crawl(client, broken)

        assert excinfo.value.details["reason"] == "not_retryable"
        assert "date-filtered search failed" in excinfo.value.message


class TestResumeFromOffset:
    @pytest.mark.asyncio
    async def test_start_offset_reaches_the_library_and_widens_the_scan_cap(self):
        """The library counts its cap from index 0, so a resumed crawl must add the offset."""
        client = ArxivClient()
        captured: list[tuple[arxiv.Search, int]] = []

        def capture(search: arxiv.Search, offset: int = 0):
            captured.append((search, offset))
            return iter([])

        with patch.object(client.client, "results", side_effect=capture):
            await client.search_papers(
                query="",
                categories=["cs.LG"],
                max_results=100,
                start_date="2026-02-14",
                start_offset=200,
            )

        search, offset = captured[0]
        assert offset == 200
        assert search.max_results == 500


def _gate(blocked: bool = False, cooldown: float = 0.0) -> MagicMock:
    """ArxivBlockGate stand-in: `check` raises when `blocked`; `cooldown` seconds remain."""
    gate = MagicMock()
    gate.check = AsyncMock(side_effect=ArxivBlockedError("blocked") if blocked else None)
    gate.record_403 = AsyncMock()
    gate.cooldown_remaining = AsyncMock(return_value=cooldown)
    gate.start_cooldown = AsyncMock()
    return gate


class TestBlockedBy403:
    """A 403 is sent once and never again.

    arXiv's terms treat requests that continue after a 403 as an attack. Before this, a
    403 was an `arxiv.HTTPError` like any other: three more tries per page on the crawl,
    three attempts on a lookup.
    """

    @pytest.mark.asyncio
    async def test_a_crawl_stops_on_the_403_and_records_it(self):
        gate = _gate()
        client = ArxivClient(block_gate=gate)
        feed = _FlakyFeed(_window_results(5), [_http_error(403)] * 5, fail_at=2)

        with pytest.raises(ArxivCrawlInterruptedError) as excinfo:
            await _crawl(client, feed)

        # One run of pages, no second call: the failed page was not asked for again.
        assert feed.offsets == [0]
        assert excinfo.value.reason == "blocked"
        assert excinfo.value.details["status"] == 403
        assert len(excinfo.value.papers) == 2
        gate.record_403.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_403_on_the_first_request_is_one_request(self):
        gate = _gate()
        client = ArxivClient(block_gate=gate)
        feed = _FlakyFeed(_window_results(5), [_http_error(403)] * 5, fail_at=0)

        with pytest.raises(ArxivCrawlInterruptedError):
            await _crawl(client, feed)

        assert feed.offsets == [0]
        gate.record_403.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_lookup_does_not_retry_a_403(self):
        gate = _gate()
        client = ArxivClient(block_gate=gate)
        calls = MagicMock(side_effect=_http_error(403))

        with (
            patch.object(client.client, "results", calls),
            pytest.raises(ArxivBlockedError),
        ):
            await client.get_paper_by_id("2602.99001")

        assert calls.call_count == 1
        gate.record_403.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_lookup_still_retries_other_http_errors(self):
        client = ArxivClient(block_gate=_gate())
        calls = MagicMock(side_effect=_http_error(500))

        with (
            patch.object(client.client, "results", calls),
            patch("tenacity.nap.time.sleep"),
            pytest.raises(ArxivAPIError) as excinfo,
        ):
            await client.get_paper_by_id("2602.99001")

        assert calls.call_count == 3
        assert not isinstance(excinfo.value, ArxivBlockedError)
        client.block_gate.record_403.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_without_a_gate_a_403_still_is_not_retried(self):
        client = ArxivClient()
        feed = _FlakyFeed(_window_results(5), [_http_error(403)] * 5, fail_at=2)

        with pytest.raises(ArxivCrawlInterruptedError):
            await _crawl(client, feed)

        assert feed.offsets == [0]


class TestBlockOnRecord:
    """While a 403 is on record, no public method sends anything."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "call",
        [
            lambda c: c.search_papers(query="x", max_results=5),
            lambda c: c.search_papers(query="", categories=["cs.LG"], start_date="2026-02-14"),
            lambda c: c.get_paper_by_id("2602.99001"),
            lambda c: c.get_papers_by_ids(["2602.99001"]),
            lambda c: c.download_pdf("https://arxiv.org/pdf/2602.99001", "/nonexistent/x.pdf"),
        ],
    )
    async def test_every_entry_point_refuses_without_sending(self, call):
        client = ArxivClient(block_gate=_gate(blocked=True))
        results = MagicMock()

        with (
            patch.object(client.client, "results", results),
            patch("src.clients.arxiv_client.httpx.AsyncClient") as http,
            pytest.raises(ArxivBlockedError),
        ):
            await call(client)

        results.assert_not_called()
        http.assert_not_called()

    @pytest.mark.asyncio
    async def test_the_probe_crawl_is_the_one_call_let_through(self):
        client = ArxivClient(block_gate=_gate(blocked=True))
        feed = _FlakyFeed(_window_results(3), [])

        results, _ = await _crawl(client, feed, probe=True)

        assert len(results) == 3
        assert feed.offsets == [0]


class TestProbe:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("failure", "outcome"),
        [
            (None, "ok"),
            (_http_error(403), "blocked"),
            (_http_error(429), "inconclusive"),
            (requests.exceptions.ConnectionError("reset"), "inconclusive"),
        ],
    )
    async def test_one_request_whatever_the_answer(self, failure, outcome):
        client = ArxivClient(block_gate=_gate(blocked=True))
        calls = MagicMock(side_effect=failure, return_value=iter([]))

        with patch.object(client.client, "results", calls):
            assert await client.probe() == outcome

        assert calls.call_count == 1
        assert calls.call_args.args[0].max_results == 1


class TestPageSizeAndIdentity:
    def _sent(self, client: ArxivClient, search: arxiv.Search, entries: int = 0) -> MagicMock:
        """Run `search` through the real library against a canned 200 and return the
        adapter, whose `send` calls are the requests that would have reached arXiv."""
        body = (
            '<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom" '
            'xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">'
            f"<opensearch:totalResults>{entries}</opensearch:totalResults></feed>"
        )
        response = requests.Response()
        response.status_code = 200
        response._content = body.encode()
        adapter = MagicMock()
        adapter.send.return_value = response
        client.client._session.mount("https://", adapter)
        list(client.client.results(search))
        return adapter

    def test_a_crawl_asks_for_full_pages(self):
        client = ArxivClient(page_size=2000)
        adapter = self._sent(client, arxiv.Search(query="cat:cs.LG", max_results=24000))

        url = adapter.send.call_args.args[0].url
        assert "max_results=2000" in url

    def test_a_small_search_asks_only_for_what_it_needs(self):
        """One client serves both: a one-paper lookup must not download a 2000-entry page."""
        client = ArxivClient(page_size=2000)
        adapter = self._sent(client, arxiv.Search(id_list=["2602.99001"], max_results=1))

        url = adapter.send.call_args.args[0].url
        assert "max_results=1&" in url or url.endswith("max_results=1")

    def test_the_last_page_is_capped_at_what_is_left_of_the_scan(self):
        client = ArxivClient(page_size=2000)
        search = arxiv.Search(query="cat:cs.LG", max_results=2500)

        assert "max_results=500" in client.client._format_url(search, 2000, 2000)

    def test_the_configured_user_agent_replaces_the_librarys(self):
        client = ArxivClient(user_agent="Arxivian/1.0 (+https://example.org)")
        adapter = self._sent(client, arxiv.Search(query="cat:cs.LG", max_results=1))

        assert adapter.send.call_args.args[0].headers["User-Agent"] == (
            "Arxivian/1.0 (+https://example.org)"
        )

    def test_without_one_the_librarys_own_is_kept(self):
        client = ArxivClient()
        adapter = self._sent(client, arxiv.Search(query="cat:cs.LG", max_results=1))

        assert adapter.send.call_args.args[0].headers["User-Agent"].startswith("arxiv.py/")


class TestCrawlOverrides:
    @pytest.mark.asyncio
    async def test_scan_limit_replaces_the_default_cap(self, client: ArxivClient):
        captured: list[arxiv.Search] = []

        def capture(search: arxiv.Search, offset: int = 0):
            captured.append(search)
            return iter([])

        with patch.object(client.client, "results", side_effect=capture):
            await client.search_papers(
                query="",
                categories=["cs.LG", "cs.CV"],
                max_results=8000,
                start_date="2026-02-14",
                scan_limit=24000,
            )

        assert captured[0].max_results == 24000
        assert captured[0].query == "cat:cs.LG OR cat:cs.CV"

    @pytest.mark.asyncio
    async def test_zero_rate_limit_retries_stops_at_the_first_429(self):
        """The hour-later re-run: one refusal and it is done, with no backoff."""
        client = ArxivClient()
        feed = _FlakyFeed(_window_results(5), [_http_error(429)] * 5, fail_at=2)

        with pytest.raises(ArxivCrawlInterruptedError) as excinfo:
            await _crawl(client, feed, rate_limit_max_retries=0)

        assert feed.offsets == [0]
        assert excinfo.value.reason == "rate_limit_retries_spent"
        assert excinfo.value.next_offset == 2


def _pdf_response(status: int) -> MagicMock:
    """An httpx.AsyncClient stand-in whose GET answers `status`."""
    request = httpx.Request("GET", "https://arxiv.org/pdf/2602.99001")
    response = httpx.Response(status, request=request, content=b"%PDF-1.4")
    http = MagicMock()
    http.return_value.__aenter__ = AsyncMock(return_value=http.return_value)
    http.return_value.__aexit__ = AsyncMock(return_value=False)
    http.return_value.get = AsyncMock(return_value=response)
    return http


class TestRateLimitCooldown:
    """A 429 outside the crawl is sent once, starts the shared cooldown, and nothing goes
    to the search API or the PDF host until it ends.

    Before this a refused id lookup was retried twice within seconds by every Stage 2
    task: 3573 requests in 2.5 hours, 3478 of them refused (2026-12-14).
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [429, 503])
    async def test_a_lookup_sends_once_and_starts_the_cooldown(self, status):
        gate = _gate()
        client = ArxivClient(block_gate=gate, cooldown_seconds=300)
        calls = MagicMock(side_effect=_http_error(status))

        with (
            patch.object(client.client, "results", calls),
            patch("tenacity.nap.time.sleep") as nap,
            pytest.raises(ArxivRateLimitedError) as excinfo,
        ):
            await client.get_papers_by_ids(["2602.99001"])

        assert calls.call_count == 1
        nap.assert_not_called()
        gate.start_cooldown.assert_awaited_once_with(300)
        assert excinfo.value.retry_after == 300

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "call",
        [
            lambda c: c.get_paper_by_id("2602.99001"),
            lambda c: c.get_papers_by_ids(["2602.99001"]),
            lambda c: c.download_pdf("https://arxiv.org/pdf/2602.99001", "/nonexistent/x.pdf"),
        ],
    )
    async def test_nothing_is_sent_while_the_cooldown_runs(self, call):
        client = ArxivClient(block_gate=_gate(cooldown=120))
        results = MagicMock()

        with (
            patch.object(client.client, "results", results),
            patch("src.clients.arxiv_client.httpx.AsyncClient") as http,
            pytest.raises(ArxivRateLimitedError) as excinfo,
        ):
            await call(client)

        results.assert_not_called()
        http.assert_not_called()
        assert excinfo.value.retry_after == 120

    @pytest.mark.asyncio
    async def test_a_pdf_429_is_one_request_and_starts_the_cooldown(self, tmp_path):
        gate = _gate()
        client = ArxivClient(block_gate=gate, cooldown_seconds=300)
        http = _pdf_response(429)

        with (
            patch("src.clients.arxiv_client.httpx.AsyncClient", http),
            patch("asyncio.sleep", AsyncMock()) as nap,
            pytest.raises(ArxivRateLimitedError),
        ):
            await client.download_pdf("https://arxiv.org/pdf/2602.99001", str(tmp_path / "x.pdf"))

        assert http.return_value.get.await_count == 1
        nap.assert_not_awaited()
        gate.start_cooldown.assert_awaited_once_with(300)

    @pytest.mark.asyncio
    async def test_a_crawl_429_starts_the_cooldown_and_still_backs_off(self):
        gate = _gate()
        client = ArxivClient(block_gate=gate)
        feed = _FlakyFeed(_window_results(3), [_http_error(429)], fail_at=0)

        results, _ = await _crawl(client, feed)

        assert len(results) == 3
        gate.start_cooldown.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_other_lookup_errors_are_retried_10_then_20_seconds_apart(self):
        client = ArxivClient(block_gate=_gate())
        calls = MagicMock(side_effect=_http_error(500))

        with (
            patch.object(client.client, "results", calls),
            patch("tenacity.nap.time.sleep") as nap,
            pytest.raises(ArxivAPIError),
        ):
            await client.get_papers_by_ids(["2602.99001"])

        assert calls.call_count == 3
        assert [c.args[0] for c in nap.call_args_list] == [10, 20]
        client.block_gate.start_cooldown.assert_not_awaited()


class TestFromFields:
    def test_builds_a_paper_from_stored_metadata(self):
        published = datetime(2026, 11, 17, tzinfo=UTC)
        paper = ArxivPaper.from_fields(
            arxiv_id="2611.20537",
            title="T",
            authors=["A"],
            abstract="B",
            categories=["cs.LG"],
            published_date=published,
            pdf_url="https://arxiv.org/pdf/2611.20537",
        )

        assert paper.arxiv_id == "2611.20537"
        assert paper.pdf_url == "https://arxiv.org/pdf/2611.20537"
        assert paper.published_date == published
        assert paper.updated_date == published
