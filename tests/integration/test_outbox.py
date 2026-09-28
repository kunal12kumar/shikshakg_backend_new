"""Transactional outbox: atomic publish, relay semantics, retries, concurrency, idempotent
consumers (plan §8 rows 12 and 16)."""

import asyncio
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.platform.outbox import UnknownEventTypeError, claim_message, publish_event
from app.platform.outbox.models import OutboxEvent, ProcessedMessage
from app.platform.outbox.registry import EventRoute
from app.platform.outbox.relay import backoff_seconds, purge_processed, relay_once
from app.workers.handlers.system import handle_ping

Sessions = async_sessionmaker[AsyncSession]


class RecordingDispatcher:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.dispatched: list[uuid.UUID] = []

    def __call__(self, route: EventRoute, event_id: uuid.UUID) -> None:
        if self.fail:
            raise ConnectionError("broker unavailable")
        assert route.task == "system.handle_ping"
        self.dispatched.append(event_id)


async def _publish_pings(session_factory: Sessions, count: int) -> list[uuid.UUID]:
    async with session_factory() as session, session.begin():
        return [
            await publish_event(
                session,
                event_type="system.ping",
                aggregate_type="system",
                aggregate_id=str(i),
                payload={"n": i},
            )
            for i in range(count)
        ]


async def _count(
    session_factory: Sessions, model: type[OutboxEvent] | type[ProcessedMessage]
) -> int:
    async with session_factory() as session:
        return int(await session.scalar(select(func.count()).select_from(model)) or 0)


async def test_event_rolls_back_with_its_business_change(session_factory: Sessions) -> None:
    async def failing_business_transaction() -> None:
        async with session_factory() as session, session.begin():
            await publish_event(
                session, event_type="system.ping", aggregate_type="system", aggregate_id="1"
            )
            raise RuntimeError("business rule failed")

    with pytest.raises(RuntimeError, match="business rule failed"):
        await failing_business_transaction()
    assert await _count(session_factory, OutboxEvent) == 0


async def test_unknown_event_types_fail_at_publish_time(session_factory: Sessions) -> None:
    async with session_factory() as session, session.begin():
        with pytest.raises(UnknownEventTypeError):
            await publish_event(
                session, event_type="system.pnig", aggregate_type="system", aggregate_id="1"
            )


async def test_relay_dispatches_in_order_and_only_once(session_factory: Sessions) -> None:
    ids = await _publish_pings(session_factory, 5)
    dispatcher = RecordingDispatcher()

    first = await relay_once(session_factory, dispatcher, batch_size=100, max_attempts=3)
    second = await relay_once(session_factory, dispatcher, batch_size=100, max_attempts=3)

    assert (first.claimed, first.dispatched) == (5, 5)
    assert second.claimed == 0
    assert dispatcher.dispatched == ids


async def test_relay_skips_events_that_are_not_yet_available(session_factory: Sessions) -> None:
    async with session_factory() as session, session.begin():
        now = await session.scalar(select(func.now()))
        assert now is not None
        await publish_event(
            session,
            event_type="system.ping",
            aggregate_type="system",
            aggregate_id="later",
            available_at=now + timedelta(minutes=5),
        )
    stats = await relay_once(session_factory, RecordingDispatcher(), batch_size=10, max_attempts=3)
    assert stats.claimed == 0


async def test_failed_dispatch_backs_off_and_records_the_error(session_factory: Sessions) -> None:
    [event_id] = await _publish_pings(session_factory, 1)
    stats = await relay_once(
        session_factory, RecordingDispatcher(fail=True), batch_size=10, max_attempts=3
    )
    assert (stats.retried, stats.dispatched) == (1, 0)
    async with session_factory() as session:
        event = await session.get(OutboxEvent, event_id)
        delay = await session.scalar(
            select(OutboxEvent.available_at - func.now()).where(OutboxEvent.id == event_id)
        )
    assert event is not None
    assert event.attempts == 1
    assert event.dispatched_at is None
    assert event.last_error == "ConnectionError: broker unavailable"
    assert delay is not None
    assert (
        timedelta(seconds=backoff_seconds(1) - 1) < delay <= timedelta(seconds=backoff_seconds(1))
    )


async def test_event_is_marked_failed_after_max_attempts(session_factory: Sessions) -> None:
    [event_id] = await _publish_pings(session_factory, 1)
    for _ in range(3):
        # make the event due again immediately instead of waiting out the backoff
        async with session_factory() as session, session.begin():
            await session.execute(update(OutboxEvent).values(available_at=func.now()))
        await relay_once(
            session_factory, RecordingDispatcher(fail=True), batch_size=10, max_attempts=3
        )
    async with session_factory() as session:
        event = await session.get(OutboxEvent, event_id)
    assert event is not None
    assert event.attempts == 3
    assert event.failed_at is not None
    # A failed event is never picked up again.
    again = await relay_once(session_factory, RecordingDispatcher(), batch_size=10, max_attempts=3)
    assert again.claimed == 0


async def test_concurrent_relays_never_dispatch_an_event_twice(session_factory: Sessions) -> None:
    ids = await _publish_pings(session_factory, 200)
    dispatcher = RecordingDispatcher()

    async def drain() -> None:
        while True:
            stats = await relay_once(session_factory, dispatcher, batch_size=25, max_attempts=3)
            if not stats.claimed:
                return

    await asyncio.gather(*(drain() for _ in range(4)))

    assert len(dispatcher.dispatched) == 200
    assert set(dispatcher.dispatched) == set(ids)


async def test_purge_removes_only_old_dispatched_events(session_factory: Sessions) -> None:
    old, recent, pending = await _publish_pings(session_factory, 3)
    async with session_factory() as session, session.begin():
        await session.execute(
            update(OutboxEvent)
            .where(OutboxEvent.id == old)
            .values(dispatched_at=func.now() - timedelta(days=20))
        )
        await session.execute(
            update(OutboxEvent).where(OutboxEvent.id == recent).values(dispatched_at=func.now())
        )
    result = await purge_processed(session_factory, retention_days=14)
    assert result["events"] == 1
    async with session_factory() as session:
        remaining = set((await session.scalars(select(OutboxEvent.id))).all())
    assert remaining == {recent, pending}


async def test_claim_message_is_idempotent_and_transactional(session_factory: Sessions) -> None:
    event_id = uuid.uuid4()

    async def failing_consumer() -> None:
        async with session_factory() as session, session.begin():
            assert await claim_message(session, consumer="c", event_id=event_id) is True
            raise RuntimeError("consumer failed")  # the receipt must roll back with it

    with pytest.raises(RuntimeError, match="consumer failed"):
        await failing_consumer()
    async with session_factory() as session, session.begin():
        assert await claim_message(session, consumer="c", event_id=event_id) is True
    async with session_factory() as session, session.begin():
        assert await claim_message(session, consumer="c", event_id=event_id) is False
        # A different consumer of the same event is independent.
        assert await claim_message(session, consumer="other", event_id=event_id) is True


async def test_redelivered_event_is_consumed_exactly_once_under_concurrency(
    session_factory: Sessions,
) -> None:
    [event_id] = await _publish_pings(session_factory, 1)
    results = await asyncio.gather(*(handle_ping(session_factory, event_id) for _ in range(20)))
    assert results.count(True) == 1
    async with session_factory() as session:
        receipts = await session.scalar(
            text("SELECT count(*) FROM processed_messages WHERE event_id = :id"), {"id": event_id}
        )
    assert receipts == 1
