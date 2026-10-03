"""Notification worker tasks: queue the daily "7 days to go" and "tomorrow" reminders, and send what is due.

Queueing only inserts delivery rows (idempotent), so a duplicate event or a re-run job notifies no
one twice. Sending is a separate, frequent beat task, so quiet-hours deferrals and retries after a
provider error are picked up without any producer being involved.
"""

from app.core.logging import get_logger
from app.modules.notifications.dispatch import process_due, schedule_reminders
from app.workers.celery_app import celery_app
from app.workers.runner import WorkerResources, run_async

log = get_logger(__name__)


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
