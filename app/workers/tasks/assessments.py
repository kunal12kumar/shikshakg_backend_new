"""Test engine worker tasks: the auto-submit sweeper (beat) and the attempt-submitted consumer.

The sweeper closes attempts left open past deadline + grace, oldest first. It calls the same
`finalize_attempt` a user's submit does, so the two can race harmlessly: exactly one scores.
"""

import uuid

from app.core.logging import get_logger
from app.modules.analytics.pipeline import AnalyticsConfig, process_attempt
from app.modules.assessments.models import SubmitSource
from app.modules.assessments.submission import expired_attempt_ids, finalize_attempt
from app.platform.outbox import claim_message, load_event
from app.workers.celery_app import celery_app
from app.workers.runner import WorkerResources, run_async
from app.workers.tasks.recommendations import bump_recommendations

log = get_logger(__name__)

_CONSUMER = "analytics.attempt_submitted"


@celery_app.task(name="assessments.auto_submit_expired", ignore_result=True)
def auto_submit_expired() -> dict[str, int]:
    async def job(resources: WorkerResources) -> dict[str, int]:
        async with resources.session_factory() as session:
            ids = await expired_attempt_ids(
                session,
                grace_seconds=resources.settings.ATTEMPT_SAVE_GRACE_SECONDS,
                limit=resources.settings.ATTEMPT_SWEEP_BATCH,
            )
        closed = 0
        for attempt_id in ids:
            result = await finalize_attempt(
                resources.session_factory, attempt_id, user_id=None, source=SubmitSource.TIMEOUT
            )
            closed += int(result.scored_now)
        return {"found": len(ids), "closed": closed}

    result = run_async(job)
    if result["found"]:
        log.info("assessments.auto_submit_tick", **result)
    return result


@celery_app.task(
    name="assessments.handle_attempt_submitted",
    ignore_result=True,
    autoretry_for=(Exception,),
    retry_backoff=True,
    max_retries=8,
)
def handle_attempt_submitted(event_id: str) -> str:
    """Per-attempt analytics. Everything it writes is refolded from the answer history, so a
    redelivery, a replay or a race with another attempt of the same user lands on the same state;
    the receipt only saves the work."""

    async def job(resources: WorkerResources) -> str:
        async with resources.session_factory() as session:
            event = await load_event(session, uuid.UUID(event_id))
        if event is None:
            log.warning("analytics.attempt_event_missing", event_id=event_id)
            return "missing"
        attempt_id = uuid.UUID(str(event.payload["attempt_id"]))
        config = AnalyticsConfig.from_settings(resources.settings)
        async with resources.session_factory() as session, session.begin():
            if not await claim_message(session, consumer=_CONSUMER, event_id=uuid.UUID(event_id)):
                return "duplicate"
            done = await process_attempt(session, attempt_id, config)
        user_id = uuid.UUID(str(event.payload["user_id"]))
        await bump_recommendations(resources.settings, user_id)  # after the commit
        log.info(
            "analytics.attempt_applied",
            attempt_id=str(attempt_id),
            mistakes=done.mistakes,
            signals=done.signals,
            topics=done.topics,
        )
        return "applied"

    return run_async(job)
