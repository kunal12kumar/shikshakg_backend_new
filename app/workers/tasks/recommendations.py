"""Recommendation worker tasks: keep the cached lists honest, and trim the impression log.

Two outbox events retire a student's cached recommendations: a lecture completed and an
entitlement changed (a purchase, an admin grant or a revoke). The attempt-analytics consumer calls
`bump_recommendations` directly after its transaction commits. Bumping is cheap and idempotent, so
a duplicate event is harmless; a failed bump is logged and the cache's short TTL is the backstop.
"""

import uuid
from datetime import timedelta

from sqlalchemy import delete, select

from app.core.config import Settings
from app.core.logging import get_logger
from app.core.redis import create_redis
from app.core.time import utcnow
from app.modules.recommendations.cache import RecommendationCache
from app.modules.recommendations.models import RecommendationImpression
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
_PURGE_BATCH = 5000
_PURGE_MAX_BATCHES = 200


async def bump_recommendations(settings: Settings, user_id: uuid.UUID) -> None:
    """Retire every cached recommendation list of this student. Never raises."""
    redis = create_redis(settings.REDIS_URL.get_secret_value())
    try:
        await RecommendationCache(redis).invalidate(user_id)
    except Exception:  # a cache problem must never fail the work that triggered it
        log.warning("recommendations.bump_failed", user_id=str(user_id))
    finally:
        await redis.aclose()


async def _bump_for_event(resources: WorkerResources, event_id: str) -> str:
    async with resources.session_factory() as session:
        event = await load_event(session, uuid.UUID(event_id))
    if event is None:
        log.warning("recommendations.event_missing", event_id=event_id)
        return "missing"
    await bump_recommendations(resources.settings, uuid.UUID(str(event.payload["user_id"])))
    return "bumped"


@celery_app.task(name="recommendations.handle_lecture_completed", **_RETRY)
def handle_lecture_completed(event_id: str) -> str:
    return run_async(lambda resources: _bump_for_event(resources, event_id))


@celery_app.task(name="recommendations.handle_entitlement_changed", **_RETRY)
def handle_entitlement_changed(event_id: str) -> str:
    return run_async(lambda resources: _bump_for_event(resources, event_id))


@celery_app.task(name="recommendations.purge_impressions", ignore_result=True)
def purge_impressions() -> dict[str, int]:
    """Delete impressions older than the retention period, oldest first, in bounded batches."""

    async def job(resources: WorkerResources) -> dict[str, int]:
        cutoff = utcnow() - timedelta(
            days=resources.settings.RECOMMENDATION_IMPRESSION_RETENTION_DAYS
        )
        deleted = 0
        for _ in range(_PURGE_MAX_BATCHES):
            async with resources.session_factory() as session, session.begin():
                ids = list(
                    await session.scalars(
                        select(RecommendationImpression.id)
                        .where(RecommendationImpression.served_at < cutoff)
                        .order_by(RecommendationImpression.served_at)
                        .limit(_PURGE_BATCH)
                    )
                )
                if not ids:
                    break
                await session.execute(
                    delete(RecommendationImpression).where(RecommendationImpression.id.in_(ids))
                )
                deleted += len(ids)
        return {"deleted": deleted}

    result = run_async(job)
    if result["deleted"]:
        log.info("recommendations.impressions_purged", **result)
    return result
