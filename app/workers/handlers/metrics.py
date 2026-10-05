"""The system-wide numbers the alarms and autoscaling policies read (plan change C5).

One snapshot per minute, taken by the beat-scheduled task `system.publish_metrics`:

    QueueDepth{Queue}         messages waiting in each Celery queue (autoscaling backlog per task)
    OutboxOldestAgeSeconds    age of the oldest event not yet handed to Celery (relay lag)
    OutboxFailed              events that exhausted their attempts (need an operator)
    ExpiredOpenAttempts       attempts past deadline + grace still open (auto-submit backlog)
    BeatHeartbeat             1 each tick; missing for 3 minutes means beat or the worker is down

The heartbeat is emitted last, so a tick that failed to collect is a missing heartbeat as well.
"""

import asyncio
from collections.abc import Awaitable
from typing import cast

from redis.asyncio import Redis
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.logging import get_logger
from app.modules.assessments.models import AttemptStatus, TestAttempt
from app.platform.metrics import Metric, MetricsPublisher
from app.platform.outbox.models import OutboxEvent

log = get_logger(__name__)

QUEUES = ("critical", "default", "ai", "ingest")
_COUNT_CAP = 10_000  # a backlog above this is "a lot"; counting further only costs time


async def queue_depths(redis: Redis) -> dict[str, int]:
    # The Redis transport keeps each queue as a list named after the queue.
    depths = {name: await cast(Awaitable[int], redis.llen(name)) for name in QUEUES}
    return {name: int(depth) for name, depth in depths.items()}


async def outbox_oldest_age_seconds(session: AsyncSession) -> float:
    """Age of the oldest pending event that is already due (served by ix_outbox_events_pending).
    An event waiting out a retry back-off is not lag, so only due events count."""
    age = await session.scalar(
        select(func.extract("epoch", func.now() - func.min(OutboxEvent.available_at))).where(
            OutboxEvent.dispatched_at.is_(None),
            OutboxEvent.failed_at.is_(None),
            OutboxEvent.available_at <= func.now(),
        )
    )
    return max(0.0, float(age)) if age is not None else 0.0


async def outbox_failed_count(session: AsyncSession) -> int:
    return int(
        await session.scalar(
            text(
                "SELECT count(*) FROM (SELECT 1 FROM outbox_events "
                "WHERE failed_at IS NOT NULL LIMIT :cap) AS f"
            ),
            {"cap": _COUNT_CAP},
        )
        or 0
    )


async def expired_open_attempts(session: AsyncSession, *, grace_seconds: int) -> int:
    expired = (
        select(TestAttempt.id)
        .where(
            TestAttempt.status == AttemptStatus.IN_PROGRESS,
            TestAttempt.deadline_at
            < func.now() - func.make_interval(0, 0, 0, 0, 0, 0, grace_seconds),
        )
        .limit(_COUNT_CAP)
        .subquery()
    )
    return int(await session.scalar(select(func.count()).select_from(expired)) or 0)


async def collect_metrics(
    redis: Redis,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    attempt_grace_seconds: int,
) -> list[Metric]:
    depths = await queue_depths(redis)
    async with session_factory() as session:
        oldest = await outbox_oldest_age_seconds(session)
        failed = await outbox_failed_count(session)
        expired = await expired_open_attempts(session, grace_seconds=attempt_grace_seconds)
    return [
        *(
            Metric("QueueDepth", float(depth), "Count", {"Queue": queue})
            for queue, depth in depths.items()
        ),
        Metric("OutboxOldestAgeSeconds", oldest, "Seconds"),
        Metric("OutboxFailed", float(failed), "Count"),
        Metric("ExpiredOpenAttempts", float(expired), "Count"),
        Metric("BeatHeartbeat", 1.0, "Count"),
    ]


async def publish_metrics(
    redis: Redis,
    session_factory: async_sessionmaker[AsyncSession],
    publisher: MetricsPublisher,
    *,
    attempt_grace_seconds: int,
) -> list[Metric]:
    metrics = await collect_metrics(
        redis, session_factory, attempt_grace_seconds=attempt_grace_seconds
    )
    await asyncio.to_thread(publisher.publish, metrics)  # boto3 is blocking
    return metrics
