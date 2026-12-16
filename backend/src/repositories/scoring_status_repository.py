"""Repository for the per-paper Stage 2 scoring status."""

from collections.abc import Sequence
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.scoring_status import (
    STATUS_FAILED,
    STATUS_PENDING,
    ScoringStatus,
)

# Longest error text stored; the full chain is in the worker log.
MAX_ERROR_CHARS = 2000


class ScoringStatusRepository:
    """Writes are upserts keyed on `arxiv_id`. Flushes, never commits."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def mark_pending(self, arxiv_ids: Sequence[str], week: date) -> int:
        """Record that `week`'s triage enqueued these papers; clears any earlier outcome."""
        if not arxiv_ids:
            return 0
        stmt = insert(ScoringStatus).values(
            [{"arxiv_id": a, "week": week, "status": STATUS_PENDING} for a in arxiv_ids]
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[ScoringStatus.arxiv_id],
            set_={
                "week": stmt.excluded.week,
                "status": STATUS_PENDING,
                "permanent": False,
                "attempts": 0,
                "error_type": None,
                "error": None,
                "updated_at": func.now(),
            },
        )
        await self.session.execute(stmt)
        await self.session.flush()
        return len(arxiv_ids)

    async def record(
        self,
        arxiv_id: str,
        status: str,
        *,
        attempts: int,
        error_type: str | None = None,
        error: str | None = None,
        permanent: bool = False,
    ) -> None:
        """Record one attempt's outcome. `week` is left as it is (null for a new row)."""
        values = {
            "status": status,
            "attempts": attempts,
            "error_type": error_type[:100] if error_type else None,
            "error": error[:MAX_ERROR_CHARS] if error else None,
            "permanent": permanent,
        }
        stmt = insert(ScoringStatus).values(arxiv_id=arxiv_id, **values)
        stmt = stmt.on_conflict_do_update(
            index_elements=[ScoringStatus.arxiv_id],
            set_={**values, "updated_at": func.now()},
        )
        await self.session.execute(stmt)
        await self.session.flush()

    async def list_failed(self, week: date, include_permanent: bool = False) -> list[str]:
        """arXiv ids of `week`'s papers whose scoring failed, oldest failure first."""
        stmt = select(ScoringStatus.arxiv_id).where(
            ScoringStatus.week == week, ScoringStatus.status == STATUS_FAILED
        )
        if not include_permanent:
            stmt = stmt.where(ScoringStatus.permanent.is_(False))
        result = await self.session.execute(stmt.order_by(ScoringStatus.updated_at))
        return list(result.scalars().all())

    async def counts_for_week(self, week: date) -> dict[str, int]:
        """How many of `week`'s papers are in each status."""
        result = await self.session.execute(
            select(ScoringStatus.status, func.count())
            .where(ScoringStatus.week == week)
            .group_by(ScoringStatus.status)
        )
        return {status: count for status, count in result.all()}
