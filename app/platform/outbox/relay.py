"""Outbox relay: moves committed events to the broker, at least once.

Concurrent relays are safe: rows are claimed with `FOR UPDATE SKIP LOCKED`, so two relays never
dispatch the same pending event in the same pass. If the process dies after publishing but
before committing, the event is published again later; consumers deduplicate.

The claim transaction stays open while events are published. That is bounded (one batch,
broker publish with a short timeout) and only locks outbox rows, which other relays skip.
"""

import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.logging import get_logger
from app.platform.outbox.models import OutboxEvent, ProcessedMessage
from app.platform.outbox.registry import EventRoute, route_for

log = get_logger(__name__)

Dispatcher = Callable[[EventRoute, uuid.UUID], None]

_MAX_BACKOFF_SECONDS = 600
_PURGE_BATCH = 1000


def backoff_seconds(attempts: int) -> int:
    return int(min(5 * 2 ** max(attempts - 1, 0), _MAX_BACKOFF_SECONDS))


@dataclass(slots=True)
class RelayStats:
    claimed: int = 0
    dispatched: int = 0
    retried: int = 0
    failed: int = 0

    def as_dict(self) -> dict[str, int]:
        return asdict(self)


async def relay_once(
    session_factory: async_sessionmaker[AsyncSession],
    dispatch: Dispatcher,
    *,
    batch_size: int,
    max_attempts: int,
) -> RelayStats:
    stats = RelayStats()
    async with session_factory() as session, session.begin():
        events = (
            await session.scalars(
                select(OutboxEvent)
                .where(
                    OutboxEvent.dispatched_at.is_(None),
                    OutboxEvent.failed_at.is_(None),
                    OutboxEvent.available_at <= func.now(),
                )
                .order_by(OutboxEvent.available_at, OutboxEvent.id)
                .limit(batch_size)
                .with_for_update(skip_locked=True)
            )
        ).all()
        stats.claimed = len(events)
        for event in events:
            try:
                dispatch(route_for(event.event_type), event.id)
            except Exception as exc:
                event.attempts += 1
                event.last_error = f"{type(exc).__name__}: {exc}"[:2000]
                if event.attempts >= max_attempts:
                    event.failed_at = func.now()
                    stats.failed += 1
                    log.error(
                        "outbox.event_failed",
                        event_id=str(event.id),
                        event_type=event.event_type,
                        attempts=event.attempts,
                    )
                else:
                    event.available_at = func.now() + timedelta(
                        seconds=backoff_seconds(event.attempts)
                    )
                    stats.retried += 1
                    log.warning(
                        "outbox.dispatch_retry",
                        event_id=str(event.id),
                        event_type=event.event_type,
                        attempts=event.attempts,
                    )
            else:
                event.dispatched_at = func.now()
                stats.dispatched += 1
    return stats


async def purge_processed(
    session_factory: async_sessionmaker[AsyncSession], *, retention_days: int
) -> dict[str, Any]:
    """Delete dispatched events and consumer receipts older than the retention window, in
    small batches so no single statement holds locks for long."""
    cutoff = func.now() - timedelta(days=retention_days)
    purged_events = 0
    purged_receipts = 0
    while True:
        async with session_factory() as session, session.begin():
            batch = (
                select(OutboxEvent.id)
                .where(OutboxEvent.dispatched_at < cutoff)
                .limit(_PURGE_BATCH)
                .scalar_subquery()
            )
            # Count via RETURNING: rowcount is not reliable for every statement shape here.
            deleted = len(
                (
                    await session.execute(
                        delete(OutboxEvent)
                        .where(OutboxEvent.id.in_(batch))
                        .returning(OutboxEvent.id)
                    )
                ).all()
            )
        purged_events += deleted
        if deleted < _PURGE_BATCH:
            break
    async with session_factory() as session, session.begin():
        purged_receipts = len(
            (
                await session.execute(
                    delete(ProcessedMessage)
                    .where(ProcessedMessage.processed_at < cutoff)
                    .returning(ProcessedMessage.event_id)
                )
            ).all()
        )
    return {"events": purged_events, "receipts": purged_receipts}
