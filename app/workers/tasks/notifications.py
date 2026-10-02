"""Notification worker tasks: queue a notification when an exam date is published or corrected,
queue the daily "7 days to go" and "tomorrow" reminders, and send what is due.

Queueing only inserts delivery rows (idempotent), so a duplicate event or a re-run job notifies no
one twice. Sending is a separate, frequent beat task, so quiet-hours deferrals and retries after a
provider error are picked up without any producer being involved.
"""

import uuid

from app.core.logging import get_logger
from app.modules.notifications.dispatch import (
    enqueue_for_exam_event,
    process_due,
    schedule_reminders,
)
from app.platform.outbox import load_event
from app.workers.celery_app import celery_app
from app.workers.runner import WorkerResources, run_async

log = get_logger(__name__)

_RETRY = {
    "ignore_result": True,
    "autoretry_for": (Exception,),
    "retry_backoff": True,
    "retry_backoff_max": 300,
    "max_retries": 5,
}


@celery_app.task(name="notifications.handle_exam_event_published", **_RETRY)
def handle_exam_event_published(event_id: str) -> dict[str, int]:
    async def job(resources: WorkerResources) -> dict[str, int]:
        async with resources.session_factory() as session:
            event = await load_event(session, uuid.UUID(event_id))
        if event is None:
            log.warning("notifications.event_missing", event_id=event_id)
            return {"queued": 0}
        queued = await enqueue_for_exam_event(
            resources.session_factory,
            dedupe_key=event.id,
            exam_event_id=uuid.UUID(str(event.payload["exam_event_id"])),
            variant="changed" if event.payload.get("revision") else "new",
        )
        return {"queued": queued}

    return run_async(job)


@celery_app.task(name="notifications.schedule_reminders", ignore_result=True)
def schedule_reminders_task() -> dict[str, int]:
    async def job(resources: WorkerResources) -> dict[str, int]:
        return await schedule_reminders(resources.session_factory)

    result = run_async(job)
    if result:
        log.info("notifications.reminders_queued", **result)
    return result


@celery_app.task(name="notifications.send_due", ignore_result=True)
def send_due() -> dict[str, int]:
    async def job(resources: WorkerResources) -> dict[str, int]:
        return await process_due(
            resources.session_factory, resources.push_sender, resources.settings
        )

    result = run_async(job)
    if result:
        log.info("notifications.send_tick", **result)
    return result
