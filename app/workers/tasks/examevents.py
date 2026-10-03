"""What happens when an admin publishes or corrects an exam date (outbox event
`examevents.published`):

1. Study plans built from the official date are rebuilt if the date for the student's stage moved.
2. Students who follow the exam and opted in are queued a "new date" or "date changed" push.
3. Students whose plan was just rebuilt are queued a "your plan was updated" push.

Every step is idempotent (a plan is rebuilt once; notifications are keyed), so the task is safe to
retry or to receive twice. The queued pushes are sent by the `notifications.send_due` beat task.
"""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.logging import get_logger
from app.modules.notifications.dispatch import enqueue_for_exam_event, plan_rebuilt_key
from app.modules.studyplan.service import StudyPlanService
from app.platform.outbox import load_event
from app.workers.celery_app import celery_app
from app.workers.runner import run_async

log = get_logger(__name__)

_RETRY = {
    "ignore_result": True,
    "autoretry_for": (Exception,),
    "retry_backoff": True,
    "retry_backoff_max": 300,
    "max_retries": 5,
}


async def process_published(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings, event_id: uuid.UUID
) -> dict[str, int]:
    """The work for one `examevents.published` outbox event (kept out of the Celery task so it
    can be tested directly)."""
    async with session_factory() as session:
        event = await load_event(session, event_id)
    if event is None:
        log.warning("examevents.event_missing", event_id=str(event_id))
        return {"queued": 0}
    exam_event_id = uuid.UUID(str(event.payload["exam_event_id"]))
    exam_id = uuid.UUID(str(event.payload["exam_id"]))

    plans = StudyPlanService.from_settings(session_factory, settings)
    rebuilt = await plans.rebuild_for_exam(exam_id)
    if rebuilt.failed:
        # Retry the whole task: the plans already rebuilt are skipped, the failed ones retried.
        raise RuntimeError(f"{rebuilt.failed} study plans could not be rebuilt")

    queued = await enqueue_for_exam_event(
        session_factory,
        dedupe_key=event.id,
        exam_event_id=exam_event_id,
        variant="changed" if event.payload.get("revision") else "new",
    )
    plan_pushes = 0
    for item in rebuilt.rebuilt:
        plan_pushes += await enqueue_for_exam_event(
            session_factory,
            dedupe_key=plan_rebuilt_key(item.plan_id),
            exam_event_id=item.event_id,
            variant="plan",
            user_ids=[item.user_id],
        )
    result = {"plans_rebuilt": len(rebuilt.rebuilt), "queued": queued, "plan_pushes": plan_pushes}
    log.info("examevents.published_handled", **result)
    return result


@celery_app.task(name="examevents.handle_published", **_RETRY)
def handle_published(event_id: str) -> dict[str, int]:
    return run_async(
        lambda resources: process_published(
            resources.session_factory, resources.settings, uuid.UUID(event_id)
        )
    )
