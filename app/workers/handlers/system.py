import uuid

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.logging import get_logger
from app.platform.outbox import claim_message, load_event

log = get_logger(__name__)

PING_CONSUMER = "system.ping"


async def handle_ping(
    session_factory: async_sessionmaker[AsyncSession], event_id: uuid.UUID
) -> bool:
    """Consume a `system.ping` event exactly once. Returns False for a duplicate delivery."""
    async with session_factory() as session, session.begin():
        if not await claim_message(session, consumer=PING_CONSUMER, event_id=event_id):
            log.info("system.ping.duplicate_skipped", event_id=str(event_id))
            return False
        event = await load_event(session, event_id)
        log.info(
            "system.ping.handled",
            event_id=str(event_id),
            payload=event.payload if event is not None else None,
        )
        return True
