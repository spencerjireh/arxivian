"""Celery application configuration for background task processing."""

from celery import Celery
from celery.schedules import crontab

from src.config import get_settings

settings = get_settings()


def parse_cron(cron_expr: str) -> dict:
    """Parse cron expression to celery crontab kwargs.

    Expected format: "minute hour day_of_month month day_of_week"
    Example: "0 2 * * *" -> minute=0, hour=2
    """
    parts = cron_expr.split()
    if len(parts) != 5:
        raise ValueError(f"Invalid cron expression: {cron_expr}")

    minute, hour, day_of_month, month_of_year, day_of_week = parts

    return {
        "minute": minute,
        "hour": hour,
        "day_of_month": day_of_month,
        "month_of_year": month_of_year,
        "day_of_week": day_of_week,
    }


celery_app = Celery(
    "arxivian",
    broker=settings.celery_broker_url,
    backend=settings.celery_result_backend,
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    task_track_started=True,
    task_time_limit=settings.celery_task_timeout,
    worker_prefetch_multiplier=1,  # Fair task distribution
    task_acks_late=True,  # Re-queue on worker crash
    # A countdown task is held unacked until it runs, so it must fit inside this or Redis
    # delivers it a second time (see `celery_broker_visibility_timeout`).
    broker_transport_options={"visibility_timeout": settings.celery_broker_visibility_timeout},
    result_expires=86400,  # Results expire after 24 hours
    beat_scheduler="redbeat.RedBeatScheduler",
    redbeat_redis_url=settings.celery_broker_url,
)

# Auto-discover tasks from src.tasks module
celery_app.autodiscover_tasks(["src.tasks"])

import src.tasks.signals  # noqa: E402, F401

# Configure beat schedule from settings
celery_app.conf.beat_schedule = {
    "daily-ingest": {
        "task": "src.tasks.scheduled_tasks.daily_ingest_task",
        "schedule": crontab(**parse_cron(settings.ingest_schedule_cron)),
    },
    "daily-cleanup": {
        "task": "src.tasks.cleanup_tasks.cleanup_task",
        "schedule": crontab(**parse_cron(settings.cleanup_schedule_cron)),
    },
    "weekly-triage": {
        "task": "src.tasks.triage_tasks.triage_new_papers_task",
        "schedule": crontab(**parse_cron(settings.triage_schedule_cron)),
    },
    # A no-op unless arXiv has answered 403 and a probe is due (`clients/arxiv_block.py`).
    "arxiv-block-probe": {
        "task": "src.tasks.triage_tasks.arxiv_block_probe_task",
        "schedule": crontab(**parse_cron(settings.arxiv_probe_schedule_cron)),
    },
    # Nightly, not weekly: the feed reads nothing but digest.ranking, so a weekly build hid
    # everything Stage 2 finished after it (ARX-67). The upsert makes re-running it safe.
    "daily-digest": {
        "task": "src.tasks.digest_tasks.build_digest_task",
        "schedule": crontab(**parse_cron(settings.digest_schedule_cron)),
    },
}
