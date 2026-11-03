"""The in-app inbox: what the bell shows. Read, mark read and delete are scoped to the owner; a row
that is not yours is a 404, never a 403, so ids reveal nothing."""

import uuid
from datetime import datetime
from typing import Any, cast

from pydantic import BaseModel
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import NotFoundError
from app.core.pagination import PageParams, build_page, decode_cursor
from app.modules.notifications.models import InboxItem


class InboxItemOut(BaseModel):
    id: uuid.UUID
    category: str
    title: str
    body: str
    deep_link: str | None
    created_at: datetime
    read_at: datetime | None


class UnreadCountOut(BaseModel):
    count: int


class ReadAllOut(BaseModel):
    marked: int


def _out(row: InboxItem) -> InboxItemOut:
    return InboxItemOut(
        id=row.id,
        category=row.category,
        title=row.title,
        body=row.body,
        deep_link=row.deep_link,
        created_at=row.created_at,
        read_at=row.read_at,
    )


class InboxService:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    async def list(self, user_id: uuid.UUID, page: PageParams, unread_only: bool) -> dict[str, Any]:
        after = cast(uuid.UUID, decode_cursor(page.cursor, [uuid.UUID])[0]) if page.cursor else None
        query = (
            select(InboxItem)
            .where(InboxItem.user_id == user_id)
            .order_by(InboxItem.id.desc())
            .limit(page.limit + 1)
        )
        if unread_only:
            query = query.where(InboxItem.read_at.is_(None))
        if after is not None:
            query = query.where(InboxItem.id < after)
        async with self._sessions() as session:
            rows = (await session.scalars(query)).all()
        items, next_cursor, has_more = build_page(
            rows, limit=page.limit, cursor_key=lambda r: (r.id,)
        )
        return {
            "items": [_out(r).model_dump(mode="json") for r in items],
            "next_cursor": next_cursor,
            "has_more": has_more,
        }

    async def unread_count(self, user_id: uuid.UUID) -> UnreadCountOut:
        async with self._sessions() as session:
            count = await session.scalar(
                select(func.count()).where(
                    InboxItem.user_id == user_id, InboxItem.read_at.is_(None)
                )
            )
        return UnreadCountOut(count=int(count or 0))

    async def mark_read(self, user_id: uuid.UUID, item_id: uuid.UUID) -> InboxItemOut:
        """Idempotent: reading an already-read item keeps its first read time."""
        async with self._sessions() as session, session.begin():
            row = await session.scalar(
                select(InboxItem)
                .where(InboxItem.id == item_id, InboxItem.user_id == user_id)
                .with_for_update()
            )
            if row is None:
                raise NotFoundError("Notification not found.", code="notification_not_found")
            if row.read_at is None:
                row.read_at = func.now()
                await session.flush()
                await session.refresh(row)
            return _out(row)

    async def mark_all_read(self, user_id: uuid.UUID) -> ReadAllOut:
        async with self._sessions() as session, session.begin():
            result = await session.execute(
                update(InboxItem)
                .where(InboxItem.user_id == user_id, InboxItem.read_at.is_(None))
                .values(read_at=func.now())
            )
            return ReadAllOut(marked=int(getattr(result, "rowcount", 0) or 0))

    async def delete(self, user_id: uuid.UUID, item_id: uuid.UUID) -> None:
        async with self._sessions() as session, session.begin():
            result = await session.execute(
                delete(InboxItem).where(InboxItem.id == item_id, InboxItem.user_id == user_id)
            )
            if not getattr(result, "rowcount", 0):
                raise NotFoundError("Notification not found.", code="notification_not_found")
