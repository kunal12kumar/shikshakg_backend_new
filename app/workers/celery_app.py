"""Celery application: queues, reliability settings and the beat schedule.

Queues are separate so AI jobs can never starve payment fulfillment (plan §6.4):
  critical: outbox relay, payments, emails
  default:  analytics, embeddings, platform housekeeping
  ai:       generation and validation
  ingest:   JSON/PDF imports, OCR

There is no result backend: job state lives in PostgreSQL (plan A15). Tasks are acked late
and must be idempotent, because the broker may deliver a message more than once.
"""

import ssl

from celery import Celery
from celery.schedules import crontab
from celery.signals import setup_logging
from kombu import Queue

from app.core.config import get_settings
from app.core.logging import configure_logging

settings = get_settings()


def broker_ssl_options(url: str) -> dict[str, int] | None:
    """TLS options for a `rediss://` broker (ElastiCache with in-transit encryption). Celery
    refuses such a URL unless it is told how to verify the server: here always, against the
    system CA bundle, which includes the Amazon roots ElastiCache certificates chain to."""
    return {"ssl_cert_reqs": ssl.CERT_REQUIRED} if url.startswith("rediss://") else None


celery_app = Celery(
    "shikshag",
    broker=settings.celery_broker_url,
    include=[
        "app.workers.tasks.outbox",
        "app.workers.tasks.system",
        "app.workers.tasks.identity",
        "app.workers.tasks.questions",
        "app.workers.tasks.pdf",
        "app.workers.tasks.commerce",
        "app.workers.tasks.assessments",
        "app.workers.tasks.ai",
        "app.workers.tasks.analytics",
        "app.workers.tasks.recommendations",
        "app.workers.tasks.notifications",
        "app.workers.tasks.examevents",
        "app.workers.tasks.announcements",
    ],
)

celery_app.conf.update(
    task_ignore_result=True,
    result_backend=None,
    task_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_default_queue="default",
    task_queues=[Queue("critical"), Queue("default"), Queue("ai"), Queue("ingest")],
    task_routes={
        "outbox.relay": {"queue": "critical"},
        "outbox.purge": {"queue": "default"},
        # Exact names win over patterns: the heartbeat rides `critical`, so a stuck default
        # queue cannot hide a dead beat, and a missing heartbeat means the critical path is down.
        "system.publish_metrics": {"queue": "critical"},
        "system.*": {"queue": "default"},
        "identity.*": {"queue": "critical"},
        "questions.sweep_imports": {"queue": "default"},
        "questions.*": {"queue": "ingest"},
        "pdf.sweep_documents": {"queue": "default"},
        "pdf.*": {"queue": "ingest"},
        "commerce.*": {"queue": "critical"},
        "assessments.*": {"queue": "default"},
        "notifications.*": {"queue": "default"},
        "examevents.*": {"queue": "default"},
        "announcements.*": {"queue": "default"},
        "ai.sweep_embeddings": {"queue": "default"},
        "ai.sweep_practice_jobs": {"queue": "default"},
        "ai.*": {"queue": "ai"},
    },
    task_soft_time_limit=settings.CELERY_TASK_SOFT_TIME_LIMIT_SECONDS,
    task_time_limit=settings.CELERY_TASK_TIME_LIMIT_SECONDS,
    worker_max_tasks_per_child=settings.CELERY_WORKER_MAX_TASKS_PER_CHILD,
    broker_transport_options={"visibility_timeout": settings.CELERY_VISIBILITY_TIMEOUT_SECONDS},
    broker_connection_retry_on_startup=True,
    broker_use_ssl=broker_ssl_options(settings.celery_broker_url),
    # Publishing from the relay must fail fast instead of hanging while it holds row locks.
    task_publish_retry_policy={"max_retries": 2, "interval_start": 0, "interval_step": 0.2},
    worker_hijack_root_logger=False,
    beat_schedule={
        "outbox-relay": {
            "task": "outbox.relay",
            "schedule": settings.OUTBOX_RELAY_INTERVAL_SECONDS,
            "options": {"expires": 10},  # drop stale relay ticks if workers fall behind
        },
        "outbox-purge": {
            "task": "outbox.purge",
            "schedule": crontab(hour=3, minute=15),
        },
        "question-import-sweep": {
            "task": "questions.sweep_imports",
            "schedule": 300.0,
            "options": {"expires": 240},
        },
        "pdf-document-sweep": {
            "task": "pdf.sweep_documents",
            "schedule": 300.0,
            "options": {"expires": 240},
        },
        "assessments-auto-submit": {
            "task": "assessments.auto_submit_expired",
            "schedule": settings.ATTEMPT_SWEEP_INTERVAL_SECONDS,
            "options": {"expires": 50},
        },
        "analytics-question-stats": {
            "task": "analytics.refresh_question_stats",
            "schedule": crontab(hour=21, minute=0),  # 02:30 IST, the quietest hour
            "options": {"expires": 3600},
        },
        "recommendations-purge-impressions": {
            "task": "recommendations.purge_impressions",
            "schedule": crontab(hour=22, minute=15),  # 03:45 IST
            "options": {"expires": 3600},
        },
        "analytics-pending-sweep": {
            "task": "analytics.sweep_pending",
            "schedule": 300.0,
            "options": {"expires": 240},
        },
        "ai-practice-sweep": {
            "task": "ai.sweep_practice_jobs",
            "schedule": 60.0,
            "options": {"expires": 55},
        },
        "ai-embedding-sweep": {
            "task": "ai.sweep_embeddings",
            "schedule": 600.0,
            "options": {"expires": 540},
        },
        "notifications-send-due": {
            "task": "notifications.send_due",
            "schedule": 60.0,
            "options": {"expires": 55},
        },
        "notifications-reminders": {
            "task": "notifications.schedule_reminders",
            "schedule": crontab(hour=2, minute=30),  # 08:00 IST, after quiet hours
            "options": {"expires": 3600},
        },
        "announcements-send-due": {
            "task": "announcements.send_due",
            "schedule": 60.0,
            "options": {"expires": 55},
        },
        "system-publish-metrics": {
            "task": "system.publish_metrics",
            "schedule": 60.0,
            "options": {"expires": 55},
        },
        "commerce-reconcile-orders": {
            "task": "commerce.reconcile_orders",
            "schedule": settings.ORDER_RECONCILE_INTERVAL_SECONDS,
            "options": {"expires": 240},
        },
    },
)


@setup_logging.connect
def _use_app_logging(**_kwargs: object) -> None:
    configure_logging(get_settings())
