"""Everything the analytics side does for one closed attempt, as a single transaction.

Used by the attempt-submitted consumer and by the sweep that picks up attempts whose event was
lost (or that were submitted before analytics existed). Every step refolds its state from the
answer history, so running this twice, concurrently, or out of order lands on the same rows; the
`analytics_status` flip is the only thing that says "done", and it commits with the data it
describes or not at all.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import Select, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.modules.analytics import mastery, mistakes, signals, stats
from app.modules.assessments.models import AnalyticsStatus, AttemptStatus, TestAttempt


@dataclass(frozen=True, slots=True)
class AnalyticsConfig:
    ladder_days: tuple[int, ...]
    resolve_streak: int
    min_benchmark_attempts: int
    mastery: mastery.MasteryParams

    @classmethod
    def from_settings(cls, settings: Settings) -> "AnalyticsConfig":
        return cls(
            ladder_days=settings.analytics_ladder_days,
            resolve_streak=settings.ANALYTICS_RESOLVE_STREAK,
            min_benchmark_attempts=settings.ANALYTICS_MIN_BENCHMARK_ATTEMPTS,
            mastery=mastery.MasteryParams(
                half_life_days=settings.ANALYTICS_MASTERY_HALF_LIFE_DAYS,
                prior_right=settings.ANALYTICS_MASTERY_PRIOR_RIGHT,
                prior_wrong=settings.ANALYTICS_MASTERY_PRIOR_WRONG,
                confidence_k=settings.ANALYTICS_MASTERY_CONFIDENCE_K,
                ai_weight=settings.ANALYTICS_MASTERY_AI_WEIGHT,
            ),
        )


@dataclass(frozen=True, slots=True)
class AttemptAnalytics:
    mistakes: int
    signals: int
    topics: int


async def process_attempt(
    session: AsyncSession, attempt_id: uuid.UUID, config: AnalyticsConfig
) -> AttemptAnalytics:
    """Run all analytics for a closed attempt inside the caller's transaction."""
    result = AttemptAnalytics(
        mistakes=await mistakes.apply_attempt(
            session,
            attempt_id,
            ladder_days=config.ladder_days,
            resolve_streak=config.resolve_streak,
        ),
        signals=await signals.apply_attempt(
            session, attempt_id, min_attempts=config.min_benchmark_attempts
        ),
        topics=await mastery.apply_attempt(session, attempt_id, config.mastery),
    )
    await stats.mark_dirty(session, attempt_id)
    await session.execute(
        update(TestAttempt)
        .where(TestAttempt.id == attempt_id, TestAttempt.status != AttemptStatus.IN_PROGRESS)
        .values(analytics_status=AnalyticsStatus.DONE)
    )
    return result


def pending_attempts_stmt(*, now: datetime, older_than: timedelta, limit: int) -> Select[uuid.UUID]:
    """Closed attempts still waiting for analytics after a grace period, oldest first. The grace
    leaves the normal event path time to win; the partial index serves exactly this query."""
    return (
        select(TestAttempt.id)
        .where(
            TestAttempt.status != AttemptStatus.IN_PROGRESS,
            TestAttempt.analytics_status == AnalyticsStatus.PENDING,
            TestAttempt.submitted_at < now - older_than,
        )
        .order_by(TestAttempt.submitted_at, TestAttempt.id)
        .limit(limit)
    )


async def pending_attempt_ids(
    session: AsyncSession, *, now: datetime, older_than: timedelta, limit: int
) -> list[uuid.UUID]:
    return list(
        await session.scalars(pending_attempts_stmt(now=now, older_than=older_than, limit=limit))
    )
