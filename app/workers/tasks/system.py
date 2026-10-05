import uuid

from app.core.logging import get_logger
from app.core.redis import create_redis
from app.platform.metrics import create_metrics_publisher
from app.workers.celery_app import celery_app
from app.workers.handlers.metrics import publish_metrics
from app.workers.handlers.system import handle_ping
from app.workers.runner import WorkerResources, run_async


@celery_app.task(
    name="system.handle_ping",
    ignore_result=True,
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_backoff_max=300,
    max_retries=5,
)
def handle_ping_task(event_id: str) -> bool:
    async def job(resources: WorkerResources) -> bool:
        return await handle_ping(resources.session_factory, uuid.UUID(event_id))

    return run_async(job)


log = get_logger(__name__)


@celery_app.task(name="system.publish_metrics", ignore_result=True)
def publish_metrics_task() -> int:
    """Queue depths, outbox lag and friends, once a minute, for alarms and autoscaling."""

    async def job(resources: WorkerResources) -> int:
        settings = resources.settings
        redis = create_redis(settings.REDIS_URL.get_secret_value())
        try:
            metrics = await publish_metrics(
                redis,
                resources.session_factory,
                create_metrics_publisher(settings),
                attempt_grace_seconds=settings.ATTEMPT_SAVE_GRACE_SECONDS,
            )
        finally:
            await redis.aclose()
        return len(metrics)

    try:
        return run_async(job)
    except Exception:
        # No heartbeat is the alarm; the reason belongs in the log.
        log.exception("system.publish_metrics_failed")
        raise
