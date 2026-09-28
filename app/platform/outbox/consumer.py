import uuid

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.platform.outbox.models import OutboxEvent, ProcessedMessage


async def claim_message(session: AsyncSession, *, consumer: str, event_id: uuid.UUID) -> bool:
    """Record that `consumer` is applying `event_id`, inside the consumer's transaction.

    Returns False when the event was already applied, so the caller skips its side effects.
    If the consumer's transaction rolls back, the receipt rolls back with it and a redelivery
    will try again.
    """
    stmt = (
        insert(ProcessedMessage)
        .values(consumer=consumer, event_id=event_id)
        .on_conflict_do_nothing(
            index_elements=[ProcessedMessage.consumer, ProcessedMessage.event_id]
        )
        .returning(ProcessedMessage.event_id)
    )
    return (await session.execute(stmt)).scalar_one_or_none() is not None


async def load_event(session: AsyncSession, event_id: uuid.UUID) -> OutboxEvent | None:
    return await session.get(OutboxEvent, event_id)
