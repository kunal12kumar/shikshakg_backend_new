import uuid
from typing import Any

from app.core.logging import get_logger
from app.platform.outbox.registry import EventRoute
from app.platform.outbox.relay import purge_processed, relay_once
from app.workers.celery_app import celery_app
from app.workers.runner import WorkerResources, run_async

log = get_logger(__name__)


def _dispatch_to_celery(route: EventRoute, event_id: uuid.UUID) -> None:
    celery_app.send_task(route.task, args=[str(event_id)], queue=route.queue, retry=True)


@celery_app.task(name="outbox.relay", ignore_result=True)
def relay_outbox() -> dict[str, int]:
    async def job(resources: WorkerResources) -> dict[str, int]:
        stats = await relay_once(
            resources.session_factory,
            _dispatch_to_celery,
            batch_size=resources.settings.OUTBOX_RELAY_BATCH_SIZE,
            max_attempts=resources.settings.OUTBOX_MAX_ATTEMPTS,
        )
        if stats.claimed:
            log.info("outbox.relay", **stats.as_dict())
        return stats.as_dict()

    return run_async(job)


@celery_app.task(name="outbox.purge", ignore_result=True)
def purge_outbox() -> dict[str, Any]:
    async def job(resources: WorkerResources) -> dict[str, Any]:
        result = await purge_processed(
            resources.session_factory, retention_days=resources.settings.OUTBOX_RETENTION_DAYS
        )
        log.info("outbox.purge", **result)
        return result

    return run_async(job)
