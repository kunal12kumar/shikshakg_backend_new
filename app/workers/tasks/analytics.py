"""Analytics worker tasks: the nightly question-statistics pass (beat)."""

from datetime import timedelta

from sqlalchemy import select

from app.core.logging import get_logger
from app.core.time import utcnow
from app.modules.analytics.pipeline import AnalyticsConfig, pending_attempt_ids, process_attempt
from app.modules.analytics.stats import claim_dirty, refresh_question_stats
from app.modules.assessments.models import TestAttempt
from app.workers.celery_app import celery_app
from app.workers.runner import WorkerResources, run_async
from app.workers.tasks.recommendations import bump_recommendations

log = get_logger(__name__)

_MAX_BATCHES = 200  # a runaway guard: 200 x ANALYTICS_STATS_BATCH questions per pass


@celery_app.task(name="analytics.refresh_question_stats", ignore_result=True)
def refresh_question_stats_task() -> dict[str, int]:
    """Recompute stats for every question answered since its stats were last computed. Idempotent:
    a crash or a second run converges on the same rows."""

    async def job(resources: WorkerResources) -> dict[str, int]:
        settings = resources.settings
        refreshed = batches = 0
        for _ in range(_MAX_BATCHES):
            # Claim and recompute in ONE transaction: a failure puts the ids back.
            async with resources.session_factory() as session, session.begin():
                ids = await claim_dirty(session, limit=settings.ANALYTICS_STATS_BATCH)
                if not ids:
                    break
                refreshed += await refresh_question_stats(
                    session,
                    ids,
                    min_attempts=settings.ANALYTICS_MIN_BENCHMARK_ATTEMPTS,
                    suspicious_min_attempts=settings.ANALYTICS_SUSPICIOUS_MIN_ATTEMPTS,
                    suspicious_max_correct_rate=settings.ANALYTICS_SUSPICIOUS_MAX_CORRECT_RATE,
                )
            batches += 1
        return {"refreshed": refreshed, "batches": batches}

    result = run_async(job)
    log.info("analytics.question_stats_pass", **result)
    return result


@celery_app.task(name="analytics.sweep_pending", ignore_result=True)
def sweep_pending() -> dict[str, int]:
    """Process closed attempts whose analytics never ran: a lost or failed event, or an attempt
    submitted before analytics existed (the backfill). Each attempt gets its own transaction, so
    one bad attempt is logged and left pending without blocking the rest."""

    async def job(resources: WorkerResources) -> dict[str, int]:
        settings = resources.settings
        config = AnalyticsConfig.from_settings(settings)
        async with resources.session_factory() as session:
            ids = await pending_attempt_ids(
                session,
                now=utcnow(),
                older_than=timedelta(minutes=settings.ANALYTICS_SWEEP_GRACE_MINUTES),
                limit=settings.ANALYTICS_SWEEP_BATCH,
            )
        done = failed = 0
        for attempt_id in ids:
            try:
                async with resources.session_factory() as session, session.begin():
                    await process_attempt(session, attempt_id, config)
                    owner = await session.scalar(
                        select(TestAttempt.user_id).where(TestAttempt.id == attempt_id)
                    )
                if owner is not None:
                    await bump_recommendations(settings, owner)
                done += 1
            except Exception:
                failed += 1
                log.exception("analytics.sweep_attempt_failed", attempt_id=str(attempt_id))
        return {"found": len(ids), "processed": done, "failed": failed}

    result = run_async(job)
    if result["found"]:
        log.info("analytics.sweep_tick", **result)
    return result
