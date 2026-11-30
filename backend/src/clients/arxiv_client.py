"""arXiv API client for fetching papers and PDFs."""

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import arxiv
import httpx
import requests
from tenacity import (
    before_sleep_log,
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from src.exceptions import ArxivAPIError
from src.utils.logger import get_logger

log = get_logger(__name__)
_tenacity_logger = logging.getLogger(__name__)

# Safety cap on total papers scanned during date-filtered searches. The window itself is
# the intended stop (see `window_start` in `_execute_date_filtered_search_sync`); this only
# bounds a runaway. Raised from 500 with ARX-70's wider triage crawl, so that the cap on
# results, not the scan budget, is what a caller tunes.
_DATE_FILTER_SCAN_LIMIT = 1500

# Statuses arXiv uses to say "slow down". Anything else is an ordinary failure.
_RATE_LIMIT_STATUSES = frozenset({429, 503})
# Consecutive immediate retries of one page for failures that are not rate limiting (a
# dropped connection, an unexpectedly empty page, a 5xx). `arxiv.Client` still spaces them
# by its page delay. This replaces the library's own `num_retries`, which is off -- see
# `ArxivClient.__init__`.
_TRANSIENT_PAGE_RETRIES = 3
_TRANSIENT_ERRORS: tuple[type[BaseException], ...] = (
    arxiv.HTTPError,
    arxiv.UnexpectedEmptyPageError,
    requests.exceptions.ConnectionError,
)


def parse_retry_after(value: str | None) -> float | None:
    """Seconds to wait from a `Retry-After` header, or None when absent or unreadable.

    The header is either delta-seconds or an HTTP-date (RFC 9110); a date in the past is 0.
    """
    if not value:
        return None
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


class ArxivPaper:
    """arXiv paper metadata."""

    def __init__(self, entry: arxiv.Result):
        self.arxiv_id = entry.entry_id.split("/")[-1].split("v")[0]
        self.title = entry.title
        self.authors = [author.name for author in entry.authors]
        self.abstract = entry.summary
        self.categories = entry.categories
        self.published_date = entry.published
        self.pdf_url = entry.pdf_url
        self.updated_date = entry.updated


class ArxivCrawlInterruptedError(ArxivAPIError):
    """A date-filtered crawl gave up part-way; carries what it had fetched.

    `papers` are the in-window papers from the pages that did arrive and `next_offset` is
    the result index the failed page started at, so a caller can keep the former and resume
    from the latter (`search_papers(start_offset=...)`) rather than re-request pages arXiv
    already served.
    """

    def __init__(
        self,
        message: str,
        details: dict[str, Any] | None,
        papers: list[ArxivPaper],
        next_offset: int,
    ):
        super().__init__(message=message, details=details)
        self.papers = papers
        self.next_offset = next_offset


class _CrawlDeadlineReached(Exception):
    """Raised between pages by the sync scan once the caller's deadline has passed."""


@dataclass
class _DateScan:
    """Progress of one date-filtered crawl, shared across its retried segments."""

    start_offset: int = 0
    scanned: int = 0
    matched: list[ArxivPaper] = field(default_factory=list)

    @property
    def offset(self) -> int:
        return self.start_offset + self.scanned


class ArxivClient:
    """Client for interacting with arXiv API."""

    def __init__(
        self,
        rate_limit_delay: float = 3.0,
        page_delay_seconds: float = 3.0,
        rate_limit_max_retries: int = 4,
        rate_limit_backoff_seconds: float = 30.0,
        rate_limit_backoff_max_seconds: float = 300.0,
    ):
        """
        Initialize arXiv client.

        Args:
            rate_limit_delay: Seconds to wait between results in `get_papers_by_ids`
            page_delay_seconds: Minimum gap between any two API requests (arXiv asks for 3s)
            rate_limit_max_retries: Backoffs allowed per date-filtered crawl on a 429/503
            rate_limit_backoff_seconds: First backoff; doubles on each further one
            rate_limit_backoff_max_seconds: Ceiling on one backoff, `Retry-After` included
        """
        self.rate_limit_delay = rate_limit_delay
        self.rate_limit_max_retries = rate_limit_max_retries
        self.rate_limit_backoff_seconds = rate_limit_backoff_seconds
        self.rate_limit_backoff_max_seconds = rate_limit_backoff_max_seconds
        # num_retries=0: the library retries any failure, a 429 included, after only its
        # page delay, so a rate-limited page was re-requested three more times within ~10s
        # and then abandoned. Retrying is done here instead, where a 429 can be told apart
        # and waited out (`_execute_date_filtered_search`, tenacity on `_execute_search`).
        self.client = arxiv.Client(delay_seconds=page_delay_seconds, num_retries=0)
        # arxiv.HTTPError carries only the status, so the header is read off the response.
        self._retry_after: float | None = None
        self.client._session.hooks["response"].append(self._record_retry_after)

    def _record_retry_after(self, response: Any, *args: Any, **kwargs: Any) -> None:
        """requests response hook: remember `Retry-After` from a rate-limited response."""
        if response.status_code in _RATE_LIMIT_STATUSES:
            self._retry_after = parse_retry_after(response.headers.get("Retry-After"))

    def _rate_limit_wait(self, attempt: int) -> float:
        """Seconds to back off before retry number `attempt` (0-based) of a 429/503.

        arXiv's `Retry-After` wins when present; otherwise exponential from the base. Both
        are held under the ceiling so the worst case stays computable.
        """
        if self._retry_after is not None:
            wait = self._retry_after
        else:
            wait = self.rate_limit_backoff_seconds * (2**attempt)
        return min(wait, self.rate_limit_backoff_max_seconds)

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        retry=retry_if_exception_type(
            (
                arxiv.HTTPError,
                arxiv.UnexpectedEmptyPageError,
                requests.exceptions.ConnectionError,
                ConnectionError,
                TimeoutError,
            )
        ),
        before_sleep=before_sleep_log(_tenacity_logger, logging.WARNING),
        reraise=True,
    )
    def _execute_search_sync(self, search: arxiv.Search) -> list[arxiv.Result]:
        """
        Execute arXiv search synchronously with retry logic.

        Args:
            search: arXiv Search object

        Returns:
            List of arxiv.Result objects

        Raises:
            ArxivAPIError: If search fails after retries
        """
        try:
            return list(self.client.results(search))
        except Exception as e:
            log.warning("arxiv search attempt failed", error=str(e), error_type=type(e).__name__)
            raise

    async def _execute_search(self, search: arxiv.Search) -> list[arxiv.Result]:
        """
        Execute arXiv search asynchronously with retry logic.

        Args:
            search: arXiv Search object

        Returns:
            List of arxiv.Result objects

        Raises:
            ArxivAPIError: If search fails after all retries
        """
        loop = asyncio.get_running_loop()
        try:
            return await loop.run_in_executor(None, self._execute_search_sync, search)
        except Exception as e:
            raise ArxivAPIError(
                message=f"arXiv search failed after retries: {e!s}",
                details={"query": str(search.query), "error_type": type(e).__name__},
            ) from e

    def _execute_date_filtered_search_sync(
        self,
        search: arxiv.Search,
        max_results: int,
        start_dt: datetime | None,
        end_dt: datetime | None,
        scan: _DateScan,
        deadline: float | None = None,
    ) -> str:
        """Lazily iterate date-sorted results from `scan.offset`, stopping past the window.

        Progress is written into `scan` as it goes, so when a page request raises the
        caller still holds every page before it and can resume at `scan.offset`. Returns
        the ``stop_reason``, one of three, which is what makes crawl coverage measurable
        (ARX-70):
        1. ``max_results`` -- collected enough matching papers, but we were still inside
           the window, so more in-window papers exist that we never saw.
        2. ``window_start`` -- current paper's date is before ``start_dt`` (early
           termination; results are sorted descending). The only outcome that proves the
           whole window was scanned.
        3. ``scan_exhausted`` -- ``search.max_results`` library-level scan cap ran out
           before reaching the window start; also a partial view, of unknown extent.

        No retry here: one call is one uninterrupted run of pages. Past `deadline` it stops
        at the next page boundary, so a slow arXiv (a page can take 40s to answer) cannot
        carry one crawl far beyond its budget.
        """
        page_size = self.client.page_size
        for result in self.client.results(search, offset=scan.offset):
            if (
                deadline is not None
                and scan.scanned
                and scan.offset % page_size == 0
                and time.monotonic() >= deadline
            ):
                raise _CrawlDeadlineReached(f"crawl deadline reached at offset {scan.offset}")
            scan.scanned += 1
            paper = ArxivPaper(result)
            # Early termination: if the paper is older than the start date,
            # all subsequent papers will be older too (descending sort).
            if (
                start_dt
                and paper.published_date is not None
                and paper.published_date.date() < start_dt.date()
            ):
                log.debug(
                    "date filtered search early stop",
                    paper_date=str(paper.published_date.date()),
                    start_date=str(start_dt.date()),
                )
                return "window_start"
            if self._paper_in_date_range(paper, start_dt, end_dt):
                scan.matched.append(paper)
                log.debug(
                    "arxiv paper found",
                    arxiv_id=paper.arxiv_id,
                    title=paper.title[:60],
                )
                if len(scan.matched) >= max_results:
                    return "max_results"
        # The exhausted-iterator case, the one exit with no explicit stop.
        return "scan_exhausted"

    async def _execute_date_filtered_search(
        self,
        search: arxiv.Search,
        max_results: int,
        start_dt: datetime | None,
        end_dt: datetime | None,
        start_offset: int = 0,
        deadline: float | None = None,
    ) -> list[ArxivPaper]:
        """Run the date-filtered scan, waiting out rate limits and resuming where it stopped.

        A 429/503 is backed off (`_rate_limit_wait`) at most `rate_limit_max_retries` times
        per call -- per crawl, not per page, so the worst case is a fixed sum. Other
        transient failures get `_TRANSIENT_PAGE_RETRIES` immediate retries per page. Each
        retry resumes at the failed page; pages already fetched are never re-requested.

        The waits are `asyncio.sleep` on the caller's loop rather than `time.sleep` in the
        executor thread, so cancelling the task stops them.

        Args:
            start_offset: Result index to start from, to resume an interrupted crawl.
            deadline: `time.monotonic()` value bounding the crawl: no backoff runs if it
                would end past it, and no further page is read after it.

        Raises:
            ArxivCrawlInterruptedError: retries or the deadline ran out, or the failure is
                not retryable. Carries the papers fetched so far and the resume offset.
        """
        loop = asyncio.get_running_loop()
        scan = _DateScan(start_offset=start_offset)
        rate_limit_retries = 0
        transient_retries = 0
        while True:
            scanned_before = scan.scanned
            self._retry_after = None
            try:
                stop_reason = await loop.run_in_executor(
                    None,
                    self._execute_date_filtered_search_sync,
                    search,
                    max_results,
                    start_dt,
                    end_dt,
                    scan,
                    deadline,
                )
                break
            except Exception as e:
                if scan.scanned > scanned_before:
                    transient_retries = 0
                status = e.status if isinstance(e, arxiv.HTTPError) else None
                wait: float | None = None
                gave_up = "not_retryable"
                if isinstance(e, _CrawlDeadlineReached):
                    gave_up = "deadline"
                elif status in _RATE_LIMIT_STATUSES:
                    gave_up = "rate_limit_retries_spent"
                    if rate_limit_retries < self.rate_limit_max_retries:
                        wait = self._rate_limit_wait(rate_limit_retries)
                        rate_limit_retries += 1
                elif isinstance(e, _TRANSIENT_ERRORS):
                    gave_up = "transient_retries_spent"
                    if transient_retries < _TRANSIENT_PAGE_RETRIES:
                        transient_retries += 1
                        wait = 0.0
                if wait is not None and deadline is not None and time.monotonic() + wait > deadline:
                    wait = None
                    gave_up = "deadline"
                if wait is None:
                    log.warning(
                        "arxiv date scan interrupted",
                        reason=gave_up,
                        status=status,
                        offset=scan.offset,
                        scanned=scan.scanned,
                        matched=len(scan.matched),
                        rate_limit_retries=rate_limit_retries,
                        error=str(e),
                    )
                    raise ArxivCrawlInterruptedError(
                        message=f"arXiv date-filtered search failed: {e!s}",
                        details={
                            "query": str(search.query),
                            "error_type": type(e).__name__,
                            "status": status,
                            "reason": gave_up,
                            "next_offset": scan.offset,
                        },
                        papers=scan.matched,
                        next_offset=scan.offset,
                    ) from e
                log.warning(
                    "arxiv page retry",
                    status=status,
                    offset=scan.offset,
                    wait_seconds=wait,
                    retry_after=self._retry_after,
                    rate_limit_retry=rate_limit_retries,
                    transient_retry=transient_retries,
                    error_type=type(e).__name__,
                )
                await asyncio.sleep(wait)

        # `window_start` is the only outcome that proves the whole window was seen. For
        # `scan_exhausted`, compare `scanned` with `scan_cap`: short of it means arXiv had
        # nothing more, at it means we were truncated. `scanned` doubles as the cost signal,
        # since arxiv.Client pages at 100 with its page delay between pages.
        log.info(
            "arxiv date scan",
            scanned=scan.scanned,
            matched=len(scan.matched),
            max_results=max_results,
            scan_cap=search.max_results,
            start_offset=start_offset,
            rate_limit_retries=rate_limit_retries,
            stop_reason=stop_reason,
        )
        return scan.matched

    # Matches bare submittedDate:YYYY-MM-DD or submittedDate:YYYYMMDD in a query.
    # Does NOT match the valid range form submittedDate:[... TO ...].
    _BARE_DATE_RE = re.compile(
        r"(?:\s*(?:AND|OR)\s+)?"  # optional leading boolean operator
        r"submittedDate:(\d{4}-?\d{2}-?\d{2})"
        r"(?:\s+(?:AND|OR)\s*)?",  # optional trailing boolean operator
        re.IGNORECASE,
    )

    @staticmethod
    def _date_to_arxiv_fmt(date_str: str, end_of_day: bool = False) -> str:
        """Convert a YYYY-MM-DD string to arXiv YYYYMMDDHHNN format."""
        dt = datetime.fromisoformat(date_str)
        suffix = "2359" if end_of_day else "0000"
        return dt.strftime("%Y%m%d") + suffix

    @classmethod
    def _sanitize_query(cls, query: str) -> tuple[str, str | None]:
        """Extract bare submittedDate: terms from the query and convert to range syntax.

        LLMs often produce invalid forms like ``submittedDate:2026-02-14`` which
        cause HTTP 500 from the arXiv API.  The only valid syntax is the bracket
        range: ``submittedDate:[YYYYMMDD0000 TO YYYYMMDD2359]``.

        All bare submittedDate: terms are stripped from the query, but only the
        first match is used for the returned date clause.

        Returns:
            (cleaned_query, date_clause | None)
        """
        match = cls._BARE_DATE_RE.search(query)
        if not match:
            return query, None

        raw_date = match.group(1)
        cleaned = cls._BARE_DATE_RE.sub(" ", query).strip()
        # Remove dangling boolean operators left at the edges
        cleaned = re.sub(r"^\s*(AND|OR)\s+", "", cleaned)
        cleaned = re.sub(r"\s+(AND|OR)\s*$", "", cleaned)

        # Normalise to YYYY-MM-DD for fromisoformat
        if "-" in raw_date:
            normalised = raw_date
        else:
            normalised = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}"
        low = cls._date_to_arxiv_fmt(normalised)
        high = cls._date_to_arxiv_fmt(normalised, end_of_day=True)
        date_clause = f"submittedDate:[{low} TO {high}]"

        log.debug(
            "sanitized bare submittedDate in query",
            original=raw_date,
            clause=date_clause,
        )
        return cleaned, date_clause

    @staticmethod
    def _paper_in_date_range(
        paper: ArxivPaper,
        start_dt: datetime | None = None,
        end_dt: datetime | None = None,
    ) -> bool:
        """Check whether a paper's published_date falls within the date range."""
        pub = paper.published_date
        if pub is None:
            return False
        pub_date = pub.date()
        if start_dt and pub_date < start_dt.date():
            return False
        return not (end_dt and pub_date > end_dt.date())

    async def search_papers(
        self,
        query: str,
        max_results: int = 10,
        categories: list[str] | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        start_offset: int = 0,
        deadline: float | None = None,
    ) -> list[ArxivPaper]:
        """
        Search arXiv for papers matching criteria.

        When date filters are provided the arXiv API's submittedDate clause is
        NOT appended (it is silently ignored when combined with keyword search).
        Instead we sort by SubmittedDate descending, over-fetch, and filter
        client-side.

        Args:
            query: Search query string
            max_results: Maximum number of results to return
            categories: Optional list of arXiv categories to filter by
            start_date: Optional start date (YYYY-MM-DD)
            end_date: Optional end date (YYYY-MM-DD)
            start_offset: Date-filtered only. Result index to resume an interrupted crawl
                from (`ArxivCrawlInterruptedError.next_offset`)
            deadline: Date-filtered only. `time.monotonic()` value past which no
                rate-limit backoff may run and no further page is read

        Returns:
            List of ArxivPaper objects

        Raises:
            ArxivCrawlInterruptedError: a date-filtered crawl gave up part-way
        """
        has_date_filter = bool(start_date or end_date)

        # Parse date strings once for client-side filtering (must be tz-aware
        # because ArxivPaper.published_date comes from the API as UTC)
        start_dt = datetime.fromisoformat(start_date).replace(tzinfo=UTC) if start_date else None
        end_dt = datetime.fromisoformat(end_date).replace(tzinfo=UTC) if end_date else None

        # Sanitize any bare submittedDate: terms the LLM put in the query
        full_query, extracted_date = self._sanitize_query(query)

        if categories:
            cat_query = " OR ".join([f"cat:{cat}" for cat in categories])
            full_query = f"({full_query}) AND ({cat_query})" if full_query else cat_query

        # Only append date clause when there is NO keyword search
        # (the arXiv API ignores submittedDate when combined with keywords)
        if not has_date_filter:
            date_clause = extracted_date
            if date_clause:
                full_query = f"({full_query}) AND {date_clause}" if full_query else date_clause

        if has_date_filter:
            # Lazy iteration: sort by date descending, scan up to the limit,
            # stop early once past the target window. The scan cap scales with the
            # request so a small crawl does not page through 500 results (ARX-16).
            # The library counts the cap from index 0, so a resumed crawl adds its offset.
            fetch_count = min(_DATE_FILTER_SCAN_LIMIT, max(max_results * 3, 1) + start_offset)
            sort_by = arxiv.SortCriterion.SubmittedDate
            sort_order = arxiv.SortOrder.Descending
        else:
            fetch_count = max_results
            sort_by = arxiv.SortCriterion.Relevance
            sort_order = arxiv.SortOrder.Descending

        log.debug(
            "arxiv search",
            query=full_query,
            max_results=fetch_count,
            sort_by=sort_by.value,
            date_filter=has_date_filter,
        )

        search = arxiv.Search(
            query=full_query,
            max_results=fetch_count,
            sort_by=sort_by,
            sort_order=sort_order,
        )

        if has_date_filter:
            results = await self._execute_date_filtered_search(
                search,
                max_results,
                start_dt,
                end_dt,
                start_offset=start_offset,
                deadline=deadline,
            )
        else:
            raw_results = await self._execute_search(search)
            results = [ArxivPaper(r) for r in raw_results]
            for paper in results:
                log.debug("arxiv paper found", arxiv_id=paper.arxiv_id, title=paper.title[:60])

        log.info(
            "arxiv search complete",
            query=query[:50],
            results=len(results),
            date_filtered=has_date_filter,
        )
        return results

    async def download_pdf(self, pdf_url: str, save_path: str) -> str:
        """
        Download PDF from arXiv with retry logic.

        Args:
            pdf_url: URL to PDF
            save_path: Path to save PDF

        Returns:
            Path to downloaded PDF

        Raises:
            ArxivAPIError: If download fails after retries
        """
        Path(save_path).parent.mkdir(parents=True, exist_ok=True)

        log.debug("downloading pdf", url=pdf_url)

        # Use tenacity for async retry
        @retry(
            stop=stop_after_attempt(3),
            wait=wait_exponential(multiplier=1, min=2, max=10),
            retry=retry_if_exception_type(
                (httpx.HTTPStatusError, httpx.TimeoutException, httpx.ConnectError)
            ),
            before_sleep=before_sleep_log(_tenacity_logger, logging.WARNING),
            reraise=True,
        )
        async def _download_with_retry() -> bytes:
            async with httpx.AsyncClient(timeout=60.0) as client:
                response = await client.get(pdf_url, follow_redirects=True)
                response.raise_for_status()
                return response.content

        try:
            content = await _download_with_retry()
            await asyncio.to_thread(Path(save_path).write_bytes, content)
            log.debug("pdf downloaded", path=save_path, size_kb=len(content) // 1024)
            return save_path
        except (httpx.HTTPStatusError, httpx.TimeoutException, httpx.ConnectError) as e:
            raise ArxivAPIError(
                message=f"PDF download failed after retries: {e!s}",
                details={"url": pdf_url, "error_type": type(e).__name__},
            ) from e

    async def get_papers_by_ids(self, arxiv_ids: list[str]) -> list[ArxivPaper]:
        """
        Fetch papers by arXiv IDs.

        Args:
            arxiv_ids: List of arXiv paper IDs (e.g., ["2301.00001", "2312.12345"])

        Returns:
            List of ArxivPaper objects
        """
        log.debug("arxiv fetch by ids", count=len(arxiv_ids))

        # Cap the page to the request: without it a single-ID lookup (the scoring
        # ingest path) asks arXiv for a 100-result page (ARX-16).
        search = arxiv.Search(id_list=arxiv_ids, max_results=len(arxiv_ids))

        # Use retry-enabled helper
        raw_results = await self._execute_search(search)

        results = []
        for result in raw_results:
            paper = ArxivPaper(result)
            results.append(paper)
            log.debug("arxiv paper fetched", arxiv_id=paper.arxiv_id)
            await asyncio.sleep(self.rate_limit_delay)

        log.info("arxiv id fetch complete", requested=len(arxiv_ids), found=len(results))
        return results

    async def get_paper_by_id(self, arxiv_id: str) -> ArxivPaper | None:
        """One paper's metadata for the read path: a single id_list query with no pacing
        sleep (`get_papers_by_ids` paces a crawl between results). None when arXiv has no
        entry for the id; ArxivAPIError after the search retries are spent."""
        search = arxiv.Search(id_list=[arxiv_id], max_results=1)
        results = await self._execute_search(search)
        if not results:
            log.info("arxiv paper not found", arxiv_id=arxiv_id)
            return None
        return ArxivPaper(results[0])
