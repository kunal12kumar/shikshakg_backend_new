"""The staff action log: what staff changed, who did it and when, with the values before and after.
Read only. Rows are written by `record_admin_action` in the same transaction as each change; this
only reads them, joined to the actor's email. Secret-looking values are hidden on the way out as
well as on the way in, so a row written before that rule existed is still safe to show."""

import uuid
from datetime import UTC, date, datetime, time, timedelta, timezone
from typing import Any, cast

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import BadRequestError
from app.core.pagination import PageParams, build_page, decode_cursor
from app.modules.identity.models import User
from app.platform.audit import AdminAuditLog
from app.platform.audit.redact import redact

IST = timezone(timedelta(hours=5, minutes=30))


class ActionLogEntryOut(BaseModel):
    id: uuid.UUID
    at: datetime
    actor_email: str | None  # null for something done by an operator command
    action: str
    entity_type: str
    entity_id: str
    before: dict[str, Any] | None
    after: dict[str, Any] | None


def _like(text: str, *, prefix: bool = False) -> str:
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"{escaped}%" if prefix else f"%{escaped}%"


def _day_start(day: date) -> datetime:
    """Midnight at the start of an India day, as an instant."""
    return datetime.combine(day, time.min, tzinfo=IST).astimezone(UTC)


class ActionLogService:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    async def entity_types(self) -> list[str]:
        """The kinds of thing the log has entries for, so a filter lists what really exists."""
        async with self._sessions() as session:
            rows = await session.scalars(
                select(AdminAuditLog.entity_type).distinct().order_by(AdminAuditLog.entity_type)
            )
            return list(rows.all())

    async def list_page(
        self,
        page: PageParams,
        *,
        actor_email: str | None,
        action_prefix: str | None,
        entity_type: str | None,
        entity_id: str | None,
        start: date | None,
        end: date | None,
    ) -> dict[str, Any]:
        if start is not None and end is not None and end < start:
            raise BadRequestError("The end of the range is before its start.", code="invalid_range")
        after = cast(uuid.UUID, decode_cursor(page.cursor, [uuid.UUID])[0]) if page.cursor else None
        query = (
            select(AdminAuditLog, User.email)
            .outerjoin(User, User.id == AdminAuditLog.actor_user_id)
            .order_by(AdminAuditLog.id.desc())
            .limit(page.limit + 1)
        )
        if actor_email and actor_email.strip():
            query = query.where(User.email.ilike(_like(actor_email.strip()), escape="\\"))
        if action_prefix and action_prefix.strip():
            query = query.where(
                AdminAuditLog.action.like(_like(action_prefix.strip(), prefix=True), escape="\\")
            )
        if entity_type:
            query = query.where(AdminAuditLog.entity_type == entity_type)
        if entity_id:
            query = query.where(AdminAuditLog.entity_id == entity_id)
        if start is not None:
            query = query.where(AdminAuditLog.created_at >= _day_start(start))
        if end is not None:  # the whole of the last day
            query = query.where(AdminAuditLog.created_at < _day_start(end + timedelta(days=1)))
        if after is not None:
            query = query.where(AdminAuditLog.id < after)
        async with self._sessions() as session:
            rows = (await session.execute(query)).all()
        items, next_cursor, has_more = build_page(
            rows, limit=page.limit, cursor_key=lambda r: (r[0].id,)
        )
        return {
            "items": [
                ActionLogEntryOut(
                    id=row.id,
                    at=row.created_at,
                    actor_email=email,
                    action=row.action,
                    entity_type=row.entity_type,
                    entity_id=row.entity_id,
                    before=redact(row.before),
                    after=redact(row.after),
                ).model_dump(mode="json")
                for row, email in items
            ],
            "next_cursor": next_cursor,
            "has_more": has_more,
        }
