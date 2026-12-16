"""Add scoring_status: where each paper stands in Stage 2 scoring.

Revision ID: 027_scoring_status
Revises: 026_drop_task_executions
Create Date: 2026-12-16

Celery keeps a task's outcome for 24 hours and the worker's log goes with its container.
After the 2026-12-14 backfill, the 277 papers that failed scoring could only be listed by
reading result keys out of Redis before they expired, and 223 from the run before could
not be listed at all. Triage writes one `pending` row per survivor and the scoring task
writes the outcome and its cause, so a week's failures can be listed and re-scored.

Unlike `task_executions` (dropped in 026), the tasks themselves write these rows.
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "027_scoring_status"
down_revision: str | None = "026_drop_task_executions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "scoring_status",
        sa.Column("arxiv_id", sa.String(50), primary_key=True),
        sa.Column("week", sa.Date(), nullable=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("permanent", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error_type", sa.String(100), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index("ix_scoring_status_week", "scoring_status", ["week"])


def downgrade() -> None:
    op.drop_index("ix_scoring_status_week", table_name="scoring_status")
    op.drop_table("scoring_status")
