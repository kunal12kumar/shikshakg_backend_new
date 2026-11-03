"""The numbers behind the alarms, read from a real database and Redis."""

import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.platform.metrics import Metric
from app.platform.outbox.models import OutboxEvent
from app.workers.handlers.metrics import collect_metrics, publish_metrics
from tests.assessment_helpers import build_test, start
from tests.helpers import Mailbox, register_and_activate, unique_email

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")


def by_name(metrics: list[Metric]) -> dict[str, float]:
    return {m.name + "".join(f":{v}" for v in m.dimensions.values()): m.value for m in metrics}


async def _event(
    session_factory: Sessions,
    *,
    age_seconds: int = 90,
    dispatched: bool = False,
    failed: bool = False,
) -> None:
    """An outbox event that became available `age_seconds` ago (negative = in the future)."""
    event_id = uuid.uuid4()
    async with session_factory() as session, session.begin():
        session.add(
            OutboxEvent(id=event_id, event_type="system.ping", aggregate_type="x", aggregate_id="1")
        )
        await session.flush()
        await session.execute(
            text(
                "UPDATE outbox_events SET available_at = now() - make_interval(secs => :age), "
                "dispatched_at = CASE WHEN :dispatched THEN now() END, "
                "failed_at = CASE WHEN :failed THEN now() END WHERE id = :id"
            ),
            {"age": age_seconds, "dispatched": dispatched, "failed": failed, "id": event_id},
        )


async def test_an_idle_system_reports_zeros_and_a_heartbeat(
    session_factory: Sessions, redis_client: Redis
) -> None:
    metrics = by_name(
        await collect_metrics(redis_client, session_factory, attempt_grace_seconds=15)
    )
    assert metrics == {
        "QueueDepth:critical": 0,
        "QueueDepth:default": 0,
        "QueueDepth:ai": 0,
        "QueueDepth:ingest": 0,
        "OutboxOldestAgeSeconds": 0,
        "OutboxFailed": 0,
        "ExpiredOpenAttempts": 0,
        "BeatHeartbeat": 1,
    }


async def test_queue_depth_counts_waiting_messages(
    session_factory: Sessions, redis_client: Redis
) -> None:
    await redis_client.rpush("critical", "a", "b", "c")
    await redis_client.rpush("ai", "x")
    metrics = by_name(
        await collect_metrics(redis_client, session_factory, attempt_grace_seconds=15)
    )
    assert (metrics["QueueDepth:critical"], metrics["QueueDepth:ai"]) == (3, 1)
    assert metrics["QueueDepth:default"] == 0


async def test_outbox_lag_is_the_oldest_due_pending_event_only(
    session_factory: Sessions, redis_client: Redis
) -> None:
    await _event(session_factory, age_seconds=90)  # pending and due
    await _event(session_factory, age_seconds=10)
    await _event(session_factory, age_seconds=-3600)  # waiting out a back-off: not lag
    await _event(session_factory, age_seconds=7200, dispatched=True)  # done
    await _event(session_factory, age_seconds=86400, failed=True)  # failed: counted separately
    metrics = by_name(
        await collect_metrics(redis_client, session_factory, attempt_grace_seconds=15)
    )
    assert 85 <= metrics["OutboxOldestAgeSeconds"] <= 120
    assert metrics["OutboxFailed"] == 1


async def test_attempts_left_open_past_their_deadline_are_counted(
    client: AsyncClient,
    mailbox: Mailbox,
    staff: dict[str, Any],
    session_factory: Sessions,
    redis_client: Redis,
) -> None:
    free = await build_test(client, staff, session_factory, free=True)
    students = [await register_and_activate(client, mailbox, unique_email("m")) for _ in range(3)]
    attempts = [await start(client, s, free["id"]) for s in students]
    async with session_factory() as session, session.begin():
        await session.execute(
            text(
                "UPDATE test_attempts SET started_at = now() - interval '2 hours', "
                "deadline_at = now() - interval '1 hour' WHERE id = :id"
            ),
            {"id": attempts[0]["attempt_id"]},
        )
        await session.execute(  # past the deadline but inside the grace period: not yet overdue
            text(
                "UPDATE test_attempts SET started_at = now() - interval '1 hour', "
                "deadline_at = now() - interval '2 seconds' WHERE id = :id"
            ),
            {"id": attempts[1]["attempt_id"]},
        )
    metrics = by_name(
        await collect_metrics(redis_client, session_factory, attempt_grace_seconds=15)
    )
    assert metrics["ExpiredOpenAttempts"] == 1


async def test_publishing_hands_every_metric_to_the_publisher(
    session_factory: Sessions, redis_client: Redis
) -> None:
    sent: list[Metric] = []

    class Capture:
        def publish(self, metrics: Any) -> None:
            sent.extend(metrics)

    published = await publish_metrics(
        redis_client, session_factory, Capture(), attempt_grace_seconds=15
    )
    assert sent == published
    assert {m.name for m in sent} == {
        "QueueDepth",
        "OutboxOldestAgeSeconds",
        "OutboxFailed",
        "ExpiredOpenAttempts",
        "BeatHeartbeat",
    }
