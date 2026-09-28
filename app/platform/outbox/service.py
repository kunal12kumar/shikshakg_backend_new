import uuid
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.ids import uuid7
from app.platform.outbox.models import OutboxEvent
from app.platform.outbox.registry import route_for


async def publish_event(
    session: AsyncSession,
    *,
    event_type: str,
    aggregate_type: str,
    aggregate_id: str | uuid.UUID,
    payload: dict[str, Any] | None = None,
    available_at: datetime | None = None,
) -> uuid.UUID:
    """Stage an event in the caller's transaction. It becomes visible to the relay only when
    that transaction commits, so an event can never exist without its business change."""
    route_for(event_type)  # fail at the call site on a typo, not later in the relay
    event_id = uuid7()
    event = OutboxEvent(
        id=event_id,
        event_type=event_type,
        aggregate_type=aggregate_type,
        aggregate_id=str(aggregate_id),
        payload=payload or {},
    )
    if available_at is not None:
        event.available_at = available_at
    session.add(event)
    await session.flush()
    return event_id
