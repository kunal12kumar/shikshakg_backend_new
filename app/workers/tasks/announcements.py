"""Announcement delivery. `announcements.send_requested` (staged by "send now") delivers one
announcement; a beat sweep every minute sends the scheduled ones whose time has come and finishes
any that were left half done. Delivery is idempotent, so a duplicate event or an overlapping sweep
is harmless: one worker takes the lease and the rest skip."""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.logging import get_logger
from app.modules.announcements.service import AnnouncementService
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


async def process_send_requested(
    session_factory: async_sessionmaker[AsyncSession], event_id: uuid.UUID
) -> dict[str, int]:
    """The work for one `announcements.send_requested` event (kept out of the Celery task so it can
    be tested directly)."""
    async with session_factory() as session:
        event = await load_event(session, event_id)
    if event is None:
        log.warning("announcements.event_missing", event_id=str(event_id))
        return {"skipped": 1}
    service = AnnouncementService(session_factory)
    return await service.deliver(uuid.UUID(str(event.payload["announcement_id"])))


async def sweep_due(session_factory: async_sessionmaker[AsyncSession]) -> dict[str, int]:
    """Send what is scheduled and due, and finish what was left half done."""
    service = AnnouncementService(session_factory)
    totals = {"sent": 0, "skipped": 0}
    for announcement_id in await service.claim_due():
        result = await service.deliver(announcement_id)
        totals["skipped" if result.get("skipped") else "sent"] += 1
    return totals


@celery_app.task(name="announcements.handle_send_requested", **_RETRY)
def handle_send_requested(event_id: str) -> dict[str, int]:
    async def job(resources: WorkerResources) -> dict[str, int]:
        result = await process_send_requested(resources.session_factory, uuid.UUID(event_id))
        log.info("announcements.delivered", **result)
        return result

    return run_async(job)


@celery_app.task(name="announcements.send_due", ignore_result=True)
def send_due() -> dict[str, int]:
    async def job(resources: WorkerResources) -> dict[str, int]:
        return await sweep_due(resources.session_factory)

    result = run_async(job)
    if result["sent"] or result["skipped"]:
        log.info("announcements.sweep", **result)
    return result
