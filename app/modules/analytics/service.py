"""Read side of the mistake book (the write side is `mistakes.apply_attempt`)."""

import uuid
from datetime import datetime

from pydantic import BaseModel
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import NotFoundError
from app.core.time import utcnow
from app.modules.analytics.models import MistakeBookEntry, MistakeStatus
from app.modules.catalog.models import Exam, Topic

MAX_LIMIT = 100


class MistakeOut(BaseModel):
    question_id: uuid.UUID
    topic_id: uuid.UUID | None
    topic_name: str | None
    status: str
    wrong_count: int
    correct_streak: int
    step: int
    last_wrong_at: datetime
    next_review_at: datetime | None
    due: bool


class MistakeBookOut(BaseModel):
    exam_slug: str
    open_count: int
    due_count: int
    resolved_count: int
    items: list[MistakeOut]


class AnalyticsService:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    async def mistake_book(
        self,
        user_id: uuid.UUID,
        exam_slug: str,
        *,
        status: MistakeStatus | None,
        due_only: bool,
        limit: int,
    ) -> MistakeBookOut:
        now = utcnow()
        async with self._sessions() as session:
            exam_id = await session.scalar(select(Exam.id).where(Exam.slug == exam_slug))
            if exam_id is None:
                raise NotFoundError("Exam not found.", code="exam_not_found")
            mine = (MistakeBookEntry.user_id == user_id, MistakeBookEntry.exam_id == exam_id)
            is_due = (
                MistakeBookEntry.status == MistakeStatus.OPEN,
                MistakeBookEntry.next_review_at <= now,
            )
            counts = (
                await session.execute(
                    select(
                        func.count().filter(MistakeBookEntry.status == MistakeStatus.OPEN),
                        func.count().filter(*is_due),
                        func.count().filter(MistakeBookEntry.status == MistakeStatus.RESOLVED),
                    ).where(*mine)
                )
            ).one()
            query = (
                select(MistakeBookEntry, Topic.name)
                .join(Topic, Topic.id == MistakeBookEntry.topic_id, isouter=True)
                .where(*mine)
                .order_by(
                    case((MistakeBookEntry.status == MistakeStatus.OPEN, 0), else_=1),
                    MistakeBookEntry.next_review_at.asc().nulls_last(),
                    MistakeBookEntry.question_id,
                )
                .limit(min(limit, MAX_LIMIT))
            )
            if status is not None:
                query = query.where(MistakeBookEntry.status == status)
            if due_only:
                query = query.where(*is_due)
            rows = (await session.execute(query)).all()
        return MistakeBookOut(
            exam_slug=exam_slug,
            open_count=counts[0],
            due_count=counts[1],
            resolved_count=counts[2],
            items=[
                MistakeOut(
                    question_id=e.question_id,
                    topic_id=e.topic_id,
                    topic_name=name,
                    status=e.status,
                    wrong_count=e.wrong_count,
                    correct_streak=e.correct_streak,
                    step=e.step,
                    last_wrong_at=e.last_wrong_at,
                    next_review_at=e.next_review_at,
                    due=e.status == MistakeStatus.OPEN
                    and e.next_review_at is not None
                    and e.next_review_at <= now,
                )
                for e, name in rows
            ],
        )
