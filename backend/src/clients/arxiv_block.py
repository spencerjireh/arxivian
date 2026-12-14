"""Shared record of an arXiv 403, and the schedule of single-request probes after it.

arXiv's API terms say requests that continue after a 403 may be treated as an attack. A
403 is therefore recorded in Redis, where the API process and every Celery worker see it,
and while the record exists `ArxivClient` sends nothing. One request (a "probe") is allowed
when `next_probe_at` passes: 1 day after the 403, then 2 and 4 days after each refused
probe, then every 7. A probe that is answered clears the record.

Any Redis failure reads as "blocked": not knowing is not permission to send.

The same store holds a short **cooldown** after a 429/503 (`COOLDOWN_KEY`, a TTL key). Until
it expires no process sends an id lookup or a PDF download, so a rate limit is answered by
every worker going quiet rather than each one retrying on its own schedule.
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass

import redis.asyncio as aioredis
from redis.exceptions import RedisError

from src.exceptions import ArxivBlockedError
from src.utils.logger import get_logger

log = get_logger(__name__)

BLOCK_KEY = "arxiv:block"
PROBE_LOCK_KEY = "arxiv:block:probe"
COOLDOWN_KEY = "arxiv:cooldown"
DAY_SECONDS = 86400
# Days until the next probe, indexed by probes already refused; the last value repeats.
PROBE_GAPS_DAYS: tuple[int, ...] = (1, 2, 4, 7)
# A probe that ended in something other than 200 or 403 (a 429, a dropped connection)
# proves nothing either way; it is repeated after this long without advancing the schedule.
INCONCLUSIVE_RETRY_SECONDS = 6 * 3600
# Long enough to cover a probe that turns into a full crawl (`triage_task_timeout`).
PROBE_LOCK_SECONDS = 2 * 3600


@dataclass
class ArxivBlock:
    """The record. Times are epoch seconds. `pending_week` is the Monday of a triage week
    that could not be crawled because of the block, for the probe to run when it clears."""

    blocked_at: float
    next_probe_at: float
    probes_refused: int = 0
    pending_week: str | None = None


def probe_gap_seconds(probes_refused: int) -> int:
    """Seconds from a 403 to the next probe, given how many probes were already refused."""
    index = min(probes_refused, len(PROBE_GAPS_DAYS) - 1)
    return PROBE_GAPS_DAYS[index] * DAY_SECONDS


class ArxivBlockGate:
    """Reads and writes the block record. One instance per process (see `factories`)."""

    def __init__(self, redis_url: str):
        self._redis_url = redis_url
        self._redis: aioredis.Redis | None = None

    def _client(self) -> aioredis.Redis:
        if self._redis is None:
            self._redis = aioredis.from_url(
                self._redis_url, decode_responses=True, socket_connect_timeout=2, socket_timeout=2
            )
        return self._redis

    async def get(self) -> ArxivBlock | None:
        """The current record, or None. Raises RedisError when Redis cannot say."""
        raw = await self._client().get(BLOCK_KEY)
        if not raw:
            return None
        return ArxivBlock(**json.loads(raw))

    async def _put(self, block: ArxivBlock) -> None:
        await self._client().set(BLOCK_KEY, json.dumps(asdict(block)))

    async def check(self) -> None:
        """Raise ArxivBlockedError when a block is on record, or when Redis cannot say."""
        try:
            block = await self.get()
        except (RedisError, OSError, ValueError, TypeError) as exc:
            log.error("arxiv_block_state_unavailable", error=str(exc))
            raise ArxivBlockedError(
                message="arXiv block state is unavailable; no request sent",
                details={"reason": "block_state_unavailable"},
            ) from exc
        if block is not None:
            raise ArxivBlockedError(
                message="arXiv answered 403 earlier; no request sent until a probe succeeds",
                details={
                    "reason": "blocked",
                    "blocked_at": block.blocked_at,
                    "next_probe_at": block.next_probe_at,
                },
            )

    async def record_403(self, pending_week: str | None = None) -> None:
        """Record a 403 seen on an ordinary request. Keeps an existing record's schedule,
        so two requests refused together do not push the first probe out."""
        try:
            block = await self.get()
            now = time.time()
            if block is None:
                block = ArxivBlock(blocked_at=now, next_probe_at=now + probe_gap_seconds(0))
            if pending_week:
                block.pending_week = pending_week
            await self._put(block)
            log.error(
                "arxiv_blocked",
                blocked_at=block.blocked_at,
                next_probe_at=block.next_probe_at,
                probes_refused=block.probes_refused,
                pending_week=block.pending_week,
            )
        except (RedisError, OSError, ValueError, TypeError) as exc:
            log.error("arxiv_block_record_failed", error=str(exc))

    async def set_pending_week(self, week: str) -> None:
        """Note a triage week the block prevented. The newest one wins."""
        try:
            block = await self.get()
            if block is not None and block.pending_week != week:
                block.pending_week = week
                await self._put(block)
        except (RedisError, OSError, ValueError, TypeError) as exc:
            log.error("arxiv_block_record_failed", error=str(exc))

    async def claim_probe(self) -> ArxivBlock | None:
        """The record, if a probe is due and this caller won the right to send it.

        The lock makes the probe single: of all processes that find it due, one gets the
        record back and the rest get None.
        """
        try:
            block = await self.get()
            if block is None or time.time() < block.next_probe_at:
                return None
            won = await self._client().set(PROBE_LOCK_KEY, "1", nx=True, ex=PROBE_LOCK_SECONDS)
            return block if won else None
        except (RedisError, OSError, ValueError, TypeError) as exc:
            log.error("arxiv_block_state_unavailable", error=str(exc))
            return None

    async def probe_refused(self) -> None:
        """The probe got a 403: move the next probe out by the next gap."""
        block = await self.get()
        now = time.time()
        if block is None:
            block = ArxivBlock(blocked_at=now, next_probe_at=now)
        block.probes_refused += 1
        block.next_probe_at = now + probe_gap_seconds(block.probes_refused)
        await self._put(block)
        await self._client().delete(PROBE_LOCK_KEY)
        log.error(
            "arxiv_probe_refused",
            probes_refused=block.probes_refused,
            next_probe_at=block.next_probe_at,
        )

    async def probe_inconclusive(self) -> None:
        """The probe got neither a 200 nor a 403: try again later, schedule unchanged."""
        block = await self.get()
        if block is not None:
            block.next_probe_at = time.time() + INCONCLUSIVE_RETRY_SECONDS
            await self._put(block)
        await self._client().delete(PROBE_LOCK_KEY)
        log.warning("arxiv_probe_inconclusive", retry_in_seconds=INCONCLUSIVE_RETRY_SECONDS)

    async def clear(self) -> None:
        """arXiv answered: remove the record so every caller may send again."""
        await self._client().delete(BLOCK_KEY, PROBE_LOCK_KEY)
        log.info("arxiv_block_cleared")

    async def start_cooldown(self, seconds: float) -> None:
        """A 429/503 was seen: hold id lookups and PDF downloads off for `seconds`.

        A later 429 restarts the full period; that is the point, since arXiv is still
        refusing. Best effort: a Redis failure is logged and the caller raises anyway.
        """
        try:
            await self._client().set(COOLDOWN_KEY, "1", ex=max(1, int(seconds)))
            log.warning("arxiv_cooldown_started", seconds=int(seconds))
        except (RedisError, OSError) as exc:
            log.error("arxiv_cooldown_record_failed", error=str(exc))

    async def cooldown_remaining(self) -> float:
        """Seconds left on the cooldown, 0 when none. Redis being unreachable reads as 0:
        `check()` has already refused to send in that case."""
        try:
            ttl = await self._client().ttl(COOLDOWN_KEY)
        except (RedisError, OSError) as exc:
            log.error("arxiv_cooldown_state_unavailable", error=str(exc))
            return 0.0
        return float(ttl) if ttl and ttl > 0 else 0.0
