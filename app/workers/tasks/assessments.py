"""Test engine worker tasks: the auto-submit sweeper (beat) and the attempt-submitted consumer.

The sweeper closes attempts left open past deadline + grace, oldest first. It calls the same
`finalize_attempt` a user's submit does, so the two can race harmlessly: exactly one scores.
"""

import uuid

from sqlalchemy import update

from app.core.logging import get_logger
from app.modules.analytics import mastery, mistakes, signals
from app.modules.assessments.models import AnalyticsStatus, SubmitSource, TestAttempt
from app.modules.assessments.submission import expired_attempt_ids, finalize_attempt
from app.platform.outbox import claim_message, load_event
from app.workers.celery_app import celery_app
from app.workers.runner import WorkerResources, run_async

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
        settings = resources.settings
        async with resources.session_factory() as session, session.begin():
            if not await claim_message(session, consumer=_CONSUMER, event_id=uuid.UUID(event_id)):
                return "duplicate"
            written = await mistakes.apply_attempt(
                session,
                attempt_id,
                ladder_days=settings.analytics_ladder_days,
                resolve_streak=settings.ANALYTICS_RESOLVE_STREAK,
            )
            marked = await signals.apply_attempt(
                session, attempt_id, min_attempts=settings.ANALYTICS_MIN_BENCHMARK_ATTEMPTS
            )
            topics = await mastery.apply_attempt(
                session,
                attempt_id,
                mastery.MasteryParams(
                    half_life_days=settings.ANALYTICS_MASTERY_HALF_LIFE_DAYS,
                    prior_right=settings.ANALYTICS_MASTERY_PRIOR_RIGHT,
                    prior_wrong=settings.ANALYTICS_MASTERY_PRIOR_WRONG,
                    confidence_k=settings.ANALYTICS_MASTERY_CONFIDENCE_K,
                    ai_weight=settings.ANALYTICS_MASTERY_AI_WEIGHT,
                ),
            )
            await session.execute(
                update(TestAttempt)
                .where(TestAttempt.id == attempt_id)
                .values(analytics_status=AnalyticsStatus.DONE)
            )
        log.info(
            "analytics.attempt_applied",
            attempt_id=str(attempt_id),
            mistakes=written,
            signals=marked,
            topics=topics,
        )
        return "applied"

    return run_async(job)
