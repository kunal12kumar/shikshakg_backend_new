import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.pagination import build_page, decode_cursor, keyset_after
from app.platform.outbox import publish_event
from app.platform.outbox.models import OutboxEvent


async def test_keyset_pages_cover_every_row_once_in_order(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session, session.begin():
        created = [
            await publish_event(
                session, event_type="system.ping", aggregate_type="system", aggregate_id=str(i)
            )
            for i in range(55)
        ]

    seen: list[uuid.UUID] = []
    cursor: str | None = None
    pages = 0
    while True:
        query = select(OutboxEvent.id).order_by(OutboxEvent.id.desc()).limit(21)
        if cursor is not None:
            (last_id,) = decode_cursor(cursor, [uuid.UUID])
            query = query.where(keyset_after([OutboxEvent.id], [last_id]))
        async with session_factory() as session:
            rows = list((await session.scalars(query)).all())
        page, cursor, has_more = build_page(rows, limit=20, cursor_key=lambda row: [row])
        seen.extend(page)
        pages += 1
        if not has_more:
            break

    assert pages == 3
    assert seen == sorted(created, reverse=True)
    assert len(set(seen)) == 55
