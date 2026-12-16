"""Stage 1 cheap triage -- the scoring pipeline's entry point.

Weekly Beat-triggered batch task. Crawls one Monday-to-Sunday week of arXiv submissions
for the configured categories in a single combined query (title + abstract only, NO PDF),
runs a single coarse keep/drop classification over batched abstracts on the cheap default
model, and enqueues one Stage 2 `score_paper_task` per survivor.

The same task backfills a past week (`week="2026-11-23"`, a Monday) and re-runs itself
once, an hour later, when arXiv rate-limited the crawl part-way. An arXiv 403 stops it
outright; `arxiv_block_probe_task` then owns the single-request probes and runs the missed
week when one is answered (`clients/arxiv_block.py`).

The prompt is recall-biased on purpose, so triage drops only the obvious non-artifacts --
surveys, position papers, theory, benchmarks -- observed at **~7%**, not the ~70-80% this
docstring claimed until ARX-70. What actually bounds Stage 2 volume, and therefore the feed,
is `triage_max_survivors`.

Mirrors `scheduled_tasks.py::daily_ingest_task`: a fan-out driver (no bind/retry) with an
inner `_run()` coroutine dispatched via `run_async`, deterministic task IDs, and staggered
enqueues. Reject audit is log-only (no triage table); survivors advance by `arxiv_id`, since
Stage 2 ingests the full text and creates the paper row itself.

See `ARX-55` -> "Stage 1 -- Cheap Triage".
"""

import asyncio
import hashlib
import time
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any

from celery.exceptions import SoftTimeLimitExceeded

from src.celery_app import celery_app
from src.clients.arxiv_client import ArxivCrawlInterruptedError
from src.clients.llm_usage import usage_scope
from src.config import get_settings
from src.database import AsyncSessionLocal
from src.exceptions import ArxivBlockedError
from src.factories import get_arxiv_block_gate, get_arxiv_client, get_triage_llm_client
from src.repositories.paper_repository import PaperRepository
from src.repositories.scoring_status_repository import ScoringStatusRepository
from src.services.scoring_service.triage import (
    TriageBatchResult,
    TriageResult,
    get_triage_batch_prompt,
    normalize_arxiv_id,
)
from src.tasks.runtime import run_async
from src.tasks.score_tasks import score_paper_task
from src.utils.logger import get_logger

log = get_logger(__name__)

# Abstracts per classification call. Batching cuts request count against provider rate limits.
TRIAGE_BATCH_SIZE = 20
# Seconds between successive Stage 2 enqueues, to spread external-API load (Semantic Scholar).
STAGGER_SECONDS = 5


def _triage_task_id(week: str, arxiv_id: str) -> str:
    """Deterministic Stage 2 task ID for one paper of one triage week.

    Keyed on the week being triaged, not the day the task runs, so the hour-later re-run
    and a backfill of the same week produce the same id for the same paper.
    """
    key = f"{week}:{arxiv_id}"
    return hashlib.sha256(key.encode()).hexdigest()[:32]


def default_week_start(today: date) -> date:
    """Monday of the most recent Monday-to-Sunday week that has fully ended.

    On the scheduled Tuesday that is the week that ended two days earlier, by which time
    arXiv has released all of it: weekend and late-Friday submissions only appear on
    Monday evening US time, so the newest week is never complete on a Monday morning.
    """
    return today - timedelta(days=today.weekday() + 7)


def resolve_week(week: str | None, today: date) -> date:
    """The Monday to triage: `week` (ISO date) when given, else `default_week_start`.

    Raises ValueError for a date that is not a Monday or a week that has not ended, both
    of which would silently triage the wrong or an incomplete set of papers.
    """
    if week is None:
        return default_week_start(today)
    start = date.fromisoformat(week)
    if start.weekday() != 0:
        raise ValueError(f"triage week must start on a Monday, got {week}")
    if start + timedelta(days=6) >= today:
        raise ValueError(f"triage week starting {week} has not ended yet")
    return start


def _apply_survivor_cap(
    keepers: list[tuple[int, dict[str, Any]]], cap: int
) -> list[tuple[int, dict[str, Any]]]:
    """Trim to `cap`, but never split a group of papers sharing a `rough_implementability`.

    A plain `keepers[:cap]` looks like ranking and is not. The sort key is a coarse LLM guess
    with very little resolution -- measured on a 1588-paper crawl it took only 38 distinct
    values across 1363 keepers, with 72% of them on just six round numbers -- so the cut
    almost always lands inside a large tie group, where inclusion is decided by crawl order.
    At the cap of 150 that ran in production, 83 papers tied on 72: nine were enqueued and 74
    were dropped on nothing but their position in the list.

    Taking the whole straddling group removes that arbitrariness. It makes the cap a floor
    rather than a ceiling, which is the right trade: Stage 1 is cents, Stage 2 is ~$1.50 per
    1000 papers, and the feed ranks by the Stage 2 composite anyway -- the cap only decides
    who gets scored. Ordering within a tie is still arbitrary, but it no longer decides
    whether a paper is seen at all.

    Returns every keeper when `cap` is non-positive, matching the previous slice behaviour.
    """
    if cap <= 0 or len(keepers) <= cap:
        return keepers
    boundary_score = keepers[cap - 1][0]
    # keepers is sorted descending, so the tie group runs contiguously past the cut.
    end = cap
    while end < len(keepers) and keepers[end][0] == boundary_score:
        end += 1
    return keepers[:end]


def _chunked(items: Sequence[Any], size: int) -> list[Sequence[Any]]:
    """Split a sequence into consecutive chunks of at most `size`."""
    return [items[i : i + size] for i in range(0, len(items), size)]


_TRIAGE_TIMEOUT = get_settings().triage_task_timeout


async def _store_survivor_metadata(papers: Sequence[Any]) -> int:
    """Write a metadata-only `papers` row for each survivor that has none.

    Stage 2 then reads the title, dates and PDF URL from the row instead of looking each
    paper up on arXiv again, which on 2026-12-14 was 3573 search requests in 2.5 hours for
    422 survivors. The row is `pdf_processed=False`, the same shape the public score
    endpoint writes, and ingest fills it in place. An existing row is left alone. A failure
    here only costs Stage 2 the lookup it would have made anyway, so it is logged, not
    raised.
    """
    if not papers:
        return 0
    try:
        async with AsyncSessionLocal() as session:
            repo = PaperRepository(session)
            for paper in papers:
                await repo.create_if_absent(
                    {
                        "arxiv_id": paper.arxiv_id,
                        "title": paper.title,
                        "authors": paper.authors,
                        "abstract": paper.abstract,
                        "categories": paper.categories,
                        "published_date": paper.published_date,
                        "pdf_url": paper.pdf_url or f"https://arxiv.org/pdf/{paper.arxiv_id}",
                        "pdf_processed": False,
                        "ingested_by": None,
                    }
                )
            await session.commit()
    except Exception as e:
        log.warning("triage_metadata_store_failed", count=len(papers), error=str(e))
        return 0
    return len(papers)


async def _mark_survivors_pending(week_start: date, arxiv_ids: Sequence[str]) -> int:
    """Record in `scoring_status` that this week's triage enqueued these papers.

    The scoring task writes each paper's outcome there, so a week's failures can be listed
    and re-scored (`rescore_failed_task`). Bookkeeping only: a failure is logged, not raised.
    """
    if not arxiv_ids:
        return 0
    try:
        async with AsyncSessionLocal() as session:
            marked = await ScoringStatusRepository(session).mark_pending(arxiv_ids, week_start)
            await session.commit()
    except Exception as e:
        log.warning("triage_status_mark_failed", count=len(arxiv_ids), error=str(e))
        return 0
    return marked


def _stopped(status: str, reason: str, week: str, categories: list[str]) -> dict[str, Any]:
    """Result for a run that ended before classification."""
    return {
        "status": status,
        "reason": reason,
        "week": week,
        "categories": categories,
        "crawled": 0,
        "survivors": 0,
        "rejected": 0,
        "capped": 0,
        "no_verdict": 0,
        "timed_out": False,
        "rerun_scheduled": False,
    }


async def _triage(
    week_start: date, start_offset: int = 0, rerun: bool = False, probe: bool = False
) -> dict[str, Any]:
    """Crawl one week, classify it and enqueue the survivors.

    Args:
        week_start: Monday of the week to triage.
        start_offset: Result index to resume the crawl from (the re-run after a 429).
        rerun: This is that re-run: it does not back off and never schedules another.
        probe: The first request of this crawl is the probe after an arXiv 403; the caller
            holds the claim, and the outcome is written to the block record here.
    """
    settings = get_settings()
    arxiv_client = get_arxiv_client()
    gate = get_arxiv_block_gate()
    llm_client = get_triage_llm_client()  # TRIAGE_LLM_MODEL, else the default

    week = week_start.isoformat()
    start_date = week
    end_date = (week_start + timedelta(days=6)).isoformat()
    categories = list(settings.triage_categories)

    # The crawl phase's wall-clock budget. The client starts no rate-limit backoff that
    # would end past it and reads no further page after it, so however arXiv behaves the
    # crawl overruns by at most one request in flight and classification keeps about half
    # of the task's time limit.
    crawl_budget = min(settings.triage_crawl_budget_seconds, _TRIAGE_TIMEOUT // 2)
    crawl_deadline = time.monotonic() + crawl_budget

    # One query over every category with the week named as a submittedDate range, newest
    # first. Measured on production: the whole week (about 3700 papers) in 2-3 requests,
    # where one scan per category capped at 500 took 20-30 and returned about half of it.
    # The range is what lets a backfill start at its own week: without it a crawl of a
    # week three weeks back read about 10000 newer results first, and arXiv answered HTTP
    # 500 at offset 10000 (2026-12-11).
    papers: Sequence[Any] = ()
    interrupted: ArxivCrawlInterruptedError | None = None
    try:
        papers = await arxiv_client.search_papers(
            query="",
            categories=categories,
            max_results=settings.triage_max_results,
            start_date=start_date,
            end_date=end_date,
            start_offset=start_offset,
            deadline=crawl_deadline,
            scan_limit=settings.triage_max_results * 3,
            rate_limit_max_retries=0 if rerun else None,
            probe=probe,
            date_range_in_query=True,
        )
    except SoftTimeLimitExceeded:
        raise
    except ArxivBlockedError as exc:
        # A 403 is on record, so nothing was sent. Leave the week for the probe task.
        await gate.set_pending_week(week)
        log.error("triage_blocked", week=week, sent_request=False, error=str(exc))
        return _stopped("blocked", "arXiv 403 on record; no request sent", week, categories)
    except ArxivCrawlInterruptedError as exc:
        interrupted = exc
        papers = exc.papers
        log.error(
            "triage_crawl_interrupted",
            week=week,
            reason=exc.reason,
            kept_partial=len(papers),
            resume_offset=exc.next_offset,
            error=str(exc),
        )
    except Exception as exc:
        log.error("triage_crawl_failed", week=week, error=str(exc))
        if probe:
            await gate.probe_inconclusive()
        return _stopped("failed", f"crawl failed: {exc!s}", week, categories)

    if interrupted is not None and interrupted.reason == "blocked":
        # arXiv answered 403 during this crawl. The client has recorded it; nothing more is
        # sent, pages that did arrive are dropped with the run, and the probe task crawls
        # the week from the start once arXiv answers again.
        if probe:
            await gate.probe_refused()
        await gate.set_pending_week(week)
        log.error("triage_blocked", week=week, sent_request=True)
        return _stopped("blocked", "arXiv answered 403", week, categories)

    if probe:
        if papers or interrupted is None:
            await gate.clear()
        else:
            # Refused, but not with a 403, before a single page arrived.
            await gate.probe_inconclusive()

    # One more attempt at what is missing, later rather than harder: arXiv describes its
    # 429 as server capacity, which no pacing on our side fixes. The re-run resumes at the
    # failed page, stops at its first refusal and never schedules another.
    rerun_scheduled = False
    if interrupted is not None and not rerun and not (probe and not papers):
        triage_new_papers_task.apply_async(
            kwargs={"week": week, "start_offset": interrupted.next_offset, "rerun": True},
            countdown=settings.triage_rerun_delay_seconds,
        )
        rerun_scheduled = True
        log.info(
            "triage_rerun_scheduled",
            week=week,
            resume_offset=interrupted.next_offset,
            delay_seconds=settings.triage_rerun_delay_seconds,
        )

    # Cross-listed papers come back once from a combined query; the dict guards a resumed
    # crawl whose page boundary moved. `category` is the first of the paper's categories
    # that we asked for (arXiv lists the primary first).
    candidates: dict[str, dict[str, Any]] = {}
    paper_by_id: dict[str, Any] = {}
    for paper in papers:
        if paper.arxiv_id in candidates:
            continue
        paper_by_id[paper.arxiv_id] = paper
        category = next((c for c in paper.categories if c in categories), categories[0])
        candidates[paper.arxiv_id] = {
            "arxiv_id": paper.arxiv_id,
            "title": paper.title,
            "abstract": paper.abstract,
            "category": category,
        }

    crawled = list(candidates.values())
    log.info(
        "triage_crawl_complete",
        week=week,
        crawled=len(crawled),
        categories=categories,
        start_offset=start_offset,
        interrupted=interrupted.reason if interrupted else None,
        rerun_scheduled=rerun_scheduled,
    )
    if not crawled:
        if interrupted is None and start_offset > 0:
            # A re-run that found the rest of the scan lay outside the week.
            return _stopped("completed", "nothing left to crawl", week, categories)
        # Returning here rather than running the phases below keeps the failure legible:
        # an empty verdict set downstream is indistinguishable from "nothing qualified",
        # which is how ARX-67 stayed hidden for a week.
        log.error("triage_crawl_empty", week=week)
        result = _stopped("failed", "the crawl returned no papers", week, categories)
        result["rerun_scheduled"] = rerun_scheduled
        return result

    # Classify in batches, concurrently under a semaphore. Sequentially this was ~33s
    # per batch, so 4x100 candidates ran ~660s past the 600s limit and the SIGKILL threw
    # the entire run away (ARX-67). A failed batch is logged and skipped (those papers
    # get no verdict this run and are neither enqueued nor counted as rejected).
    verdicts: dict[str, TriageResult] = {}
    batches = _chunked(crawled, TRIAGE_BATCH_SIZE)
    semaphore = asyncio.Semaphore(settings.triage_batch_concurrency)

    async def classify(batch: Sequence[Any]) -> None:
        """Classify one batch and merge its verdicts into `verdicts` immediately.

        Writing into the shared dict as each batch lands, rather than returning results
        for the caller to collect, is deliberate: `asyncio.gather` discards the results
        of completed coroutines when it propagates an exception, so on a soft timeout a
        collect-at-the-end version would still throw away every finished batch.
        """
        system, user = get_triage_batch_prompt(batch)
        async with semaphore:
            try:
                result = await llm_client.generate_structured(
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                    response_format=TriageBatchResult,
                )
            except SoftTimeLimitExceeded:
                # Must not be swallowed by the handler below: it has to unwind so the
                # remaining batches stop instead of running on past the hard limit.
                raise
            except Exception as exc:
                log.error("triage_batch_failed", error=str(exc), batch_size=len(batch))
                return
        for verdict in result.results:
            verdicts[normalize_arxiv_id(verdict.arxiv_id)] = verdict

    # The soft limit is raised into whichever batch is in flight. Catching it here turns
    # a wasted run into a degraded one: everything classified so far is still enqueued.
    # Every call inside the scope adds its tokens to `usage`, which `triage_classified`
    # reports; the per-call `llm_usage` lines carry the detail.
    with usage_scope() as usage:
        classify_started = time.monotonic()
        timed_out = False
        try:
            await asyncio.gather(*(classify(batch) for batch in batches))
        except SoftTimeLimitExceeded:
            log.error(
                "triage_soft_time_limit",
                batches=len(batches),
                verdicts=len(verdicts),
                timeout=_TRIAGE_TIMEOUT,
            )
            timed_out = True

        # The model sometimes omits ids from a batch response: 20 of 366 in the first
        # production run. Dropping those silently contradicts the prompt's own economics
        # ("a false keep is far cheaper than a false drop"), so give them one more pass
        # (ARX-70). Skipped after a soft timeout -- more calls then would reach the hard
        # limit and lose the whole run, which is the ARX-67 failure.
        missing = [c for c in candidates.values() if c["arxiv_id"] not in verdicts]
        if missing and not timed_out:
            try:
                await asyncio.gather(
                    *(classify(batch) for batch in _chunked(missing, TRIAGE_BATCH_SIZE))
                )
            except SoftTimeLimitExceeded:
                log.error("triage_soft_time_limit", phase="reclassify", verdicts=len(verdicts))
                timed_out = True
            recovered = sum(1 for c in missing if c["arxiv_id"] in verdicts)
            log.info("triage_reclassified", missing=len(missing), recovered=recovered)

    no_verdict = sum(1 for c in candidates.values() if c["arxiv_id"] not in verdicts)

    log.info(
        "triage_classified",
        batches=len(batches),
        verdicts=len(verdicts),
        no_verdict=no_verdict,
        concurrency=settings.triage_batch_concurrency,
        timed_out=timed_out,
        classify_seconds=round(time.monotonic() - classify_started, 1),
        model=llm_client.model,
        **usage.as_log(),
    )

    # Select survivors, then enqueue. Separating the two passes is what lets the cap
    # keep the *best* candidates rather than whichever happen to come first out of the
    # crawl dedupe, which is insertion-ordered by category.
    keepers: list[tuple[int, dict[str, Any]]] = []
    rejected = 0
    for candidate in candidates.values():
        arxiv_id = candidate["arxiv_id"]
        verdict = verdicts.get(arxiv_id)
        if verdict is None:
            log.warning("triage_no_verdict", arxiv_id=arxiv_id)
            continue
        if not verdict.keep:
            rejected += 1
            log.info(
                "triage_paper_rejected",
                arxiv_id=arxiv_id,
                paper_class=verdict.paper_class,
                reasoning=verdict.reasoning,
            )
            continue
        keepers.append((verdict.rough_implementability, candidate))

    keepers.sort(key=lambda pair: pair[0], reverse=True)
    all_keepers = keepers
    keepers = _apply_survivor_cap(keepers, settings.triage_max_survivors)
    capped = max(0, len(all_keepers) - len(keepers))
    if capped or len(keepers) > settings.triage_max_survivors:
        log.warning(
            "triage_survivors_capped",
            kept=len(keepers),
            dropped=capped,
            cap=settings.triage_max_survivors,
            tie_extra=len(keepers) - settings.triage_max_survivors,
            boundary_score=keepers[-1][0] if keepers else None,
        )

    stored = await _store_survivor_metadata(
        [paper_by_id[c["arxiv_id"]] for _, c in keepers if c["arxiv_id"] in paper_by_id]
    )
    log.info("triage_metadata_stored", stored=stored, survivors=len(keepers))
    await _mark_survivors_pending(week_start, [c["arxiv_id"] for _, c in keepers])

    enqueued: list[dict[str, str]] = []
    for _, candidate in keepers:
        arxiv_id = candidate["arxiv_id"]
        det_id = _triage_task_id(week, arxiv_id)
        score_paper_task.apply_async(
            kwargs={"arxiv_id": arxiv_id},
            countdown=len(enqueued) * STAGGER_SECONDS,
            task_id=det_id,
        )
        enqueued.append(
            {"arxiv_id": arxiv_id, "task_id": det_id, "category": candidate["category"]}
        )
        log.info("triage_paper_kept", arxiv_id=arxiv_id, task_id=det_id)

    # `failed` when papers were crawled but not one got a verdict: every classification
    # call failed (the 2026-12-11 backfill, when the model had been shut down, reported
    # `completed` with 3317 papers and no verdicts). `partial`: the crawl stopped early, so
    # the week is incomplete until the re-run (or a backfill) lands.
    if not verdicts:
        status = "failed"
    elif interrupted is not None:
        status = "partial"
    else:
        status = "completed"
    return {
        "status": status,
        "reason": "no paper got a verdict" if not verdicts else None,
        "week": week,
        "categories": categories,
        "crawled": len(crawled),
        "survivors": len(enqueued),
        "rejected": rejected,
        "capped": capped,
        "no_verdict": no_verdict,
        "timed_out": timed_out,
        "rerun_scheduled": rerun_scheduled,
        "enqueued": enqueued,
    }


def _log_completed(result: dict[str, Any]) -> None:
    log.info(
        "triage_completed",
        status=result["status"],
        week=result["week"],
        reason=result.get("reason"),
        crawled=result["crawled"],
        survivors=result["survivors"],
        rejected=result["rejected"],
        capped=result["capped"],
        no_verdict=result["no_verdict"],
        timed_out=result["timed_out"],
        rerun_scheduled=result["rerun_scheduled"],
    )


@celery_app.task(
    name="src.tasks.triage_tasks.triage_new_papers_task",
    # Overrides the global task_time_limit for this one task. soft fires a catchable
    # exception first so a slow run still enqueues what it has; hard is the backstop.
    soft_time_limit=_TRIAGE_TIMEOUT,
    time_limit=_TRIAGE_TIMEOUT + 60,
)
def triage_new_papers_task(
    week: str | None = None, start_offset: int = 0, rerun: bool = False
) -> dict[str, Any]:
    """Crawl, triage, and enqueue survivors for deep scoring.

    Args:
        week: ISO date of the Monday whose week to triage, for a backfill. Default: the
            most recent Monday-to-Sunday week that has ended.
        start_offset: Crawl result index to resume from. Set by the scheduled re-run.
        rerun: Set by the scheduled re-run; such a run never schedules another.

    Returns:
        Summary dict with crawl/survivor/reject counts and the enqueued survivors.
    """
    week_start = resolve_week(week, datetime.now(UTC).date())
    log.info("triage_started", week=week_start.isoformat(), start_offset=start_offset, rerun=rerun)
    # +30s so the Celery soft limit (which the task catches, preserving partial work) always
    # fires before this backstop. Ordering: soft _TRIAGE_TIMEOUT -> this -> hard +60.
    result = run_async(_triage(week_start, start_offset, rerun), timeout=_TRIAGE_TIMEOUT + 30)
    _log_completed(result)
    return result


@celery_app.task(name="src.tasks.triage_tasks.rescore_failed_task")
def rescore_failed_task(week: str, include_permanent: bool = False) -> dict[str, Any]:
    """Enqueue scoring again for the papers of one triage week whose scoring failed.

    Reads the failures from `scoring_status`, so it works after Celery has forgotten the
    task results. Run by hand:

        celery -A src.celery_app call src.tasks.triage_tasks.rescore_failed_task \
            --kwargs '{"week": "2026-12-07"}'

    Args:
        week: ISO date of the Monday of the triage week (the week the papers were
            published in, one week before the digest that shows them).
        include_permanent: Also retry failures marked permanent, after a fix that could
            change their outcome.

    Returns:
        Summary dict with the papers enqueued.
    """
    week_start = date.fromisoformat(week)
    if week_start.weekday() != 0:
        raise ValueError(f"week must be a Monday, got {week}")

    async def _claim() -> list[str]:
        async with AsyncSessionLocal() as session:
            repo = ScoringStatusRepository(session)
            failed = await repo.list_failed(week_start, include_permanent=include_permanent)
            # Back to pending before enqueueing, so a second call does not enqueue them twice.
            await repo.mark_pending(failed, week_start)
            await session.commit()
        return failed

    arxiv_ids = run_async(_claim())
    for position, arxiv_id in enumerate(arxiv_ids):
        score_paper_task.apply_async(
            kwargs={"arxiv_id": arxiv_id},
            countdown=position * STAGGER_SECONDS,
            task_id=_triage_task_id(week, arxiv_id),
        )
    log.info(
        "rescore_failed_enqueued",
        week=week,
        enqueued=len(arxiv_ids),
        include_permanent=include_permanent,
    )
    return {"status": "enqueued", "week": week, "enqueued": len(arxiv_ids), "papers": arxiv_ids}


@celery_app.task(
    name="src.tasks.triage_tasks.arxiv_block_probe_task",
    # A probe that is answered turns into the missed week's crawl, so it gets triage's limits.
    soft_time_limit=_TRIAGE_TIMEOUT,
    time_limit=_TRIAGE_TIMEOUT + 60,
)
def arxiv_block_probe_task() -> dict[str, Any]:
    """Send the one request arXiv is owed after a 403, when it is due.

    Scheduled hourly and almost always a single Redis read: it does nothing unless a block
    is on record, its `next_probe_at` has passed, and this process wins the claim. Then
    exactly one request goes out. With a triage week pending, that request is the first
    page of the week's crawl, which simply continues if arXiv answers; otherwise it is a
    one-result query. A 403 pushes the next probe out (1, 2, 4, then 7 days); an answer
    clears the block for every caller.
    """

    async def _run() -> dict[str, Any]:
        gate = get_arxiv_block_gate()
        block = await gate.claim_probe()
        if block is None:
            return {"status": "not_due"}
        log.info(
            "arxiv_probe_started",
            probes_refused=block.probes_refused,
            pending_week=block.pending_week,
        )
        if block.pending_week:
            result = await _triage(date.fromisoformat(block.pending_week), probe=True)
            _log_completed(result)
            return {"status": "probed", "triage": result}
        outcome = await get_arxiv_client().probe()
        if outcome == "ok":
            await gate.clear()
        elif outcome == "blocked":
            await gate.probe_refused()
        else:
            await gate.probe_inconclusive()
        return {"status": "probed", "outcome": outcome}

    return run_async(_run(), timeout=_TRIAGE_TIMEOUT + 30)
