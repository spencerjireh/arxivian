"""Where each paper stands in Stage 2 scoring, and why it failed if it did."""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import Boolean, Date, Integer, String, Text, func
from sqlalchemy.dialects.postgresql import TIMESTAMP
from sqlalchemy.orm import Mapped, mapped_column

from src.database import Base

STATUS_PENDING = "pending"
STATUS_RETRYING = "retrying"
STATUS_SCORED = "scored"
STATUS_FAILED = "failed"


class ScoringStatus(Base):
    """One row per paper the scoring task was asked to score.

    Celery keeps a task's outcome for 24 hours and the worker's log goes with its
    container, so after the 2026-12-14 backfill the papers that failed scoring could only
    be listed by reading result keys out of Redis before they expired, and 223 from the
    run before could not be listed at all. Triage writes `pending` for each survivor with
    the week it triaged; the scoring task writes the outcome. `week` is null for a paper
    scored on demand.
    """

    __tablename__ = "scoring_status"

    arxiv_id: Mapped[str] = mapped_column(String(50), primary_key=True)
    # Monday of the triage week that kept the paper.
    week: Mapped[date | None] = mapped_column(Date, index=True)
    status: Mapped[str] = mapped_column(String(20), server_default=STATUS_PENDING)
    # True when a retry cannot change the outcome (`utils/failures.py`).
    permanent: Mapped[bool] = mapped_column(Boolean, server_default="false")
    attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    error_type: Mapped[str | None] = mapped_column(String(100))
    error: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self):
        return f"<ScoringStatus(arxiv_id='{self.arxiv_id}', status='{self.status}')>"
