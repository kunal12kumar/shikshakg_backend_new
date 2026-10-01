"""Read side of the analytics tables (the write side is `mistakes`, `signals` and `stats`)."""

import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import ConflictError, NotFoundError
from app.core.time import utcnow
from app.modules.analytics.models import (
    AttemptAnswerSignal,
    MistakeBookEntry,
    MistakeStatus,
    QuestionStat,
    TimeSignal,
)
from app.modules.assessments.models import AnalyticsStatus, AttemptStatus, TestAttempt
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


class SignalOut(BaseModel):
    question_id: uuid.UUID
    signal: str
    time_spent_ms: int
    benchmark_ms: int
    benchmark_source: str


class AttemptSignalsOut(BaseModel):
    attempt_id: uuid.UUID
    ready: bool  # false until the analytics consumer has processed the attempt
    counts: dict[str, int]
    items: list[SignalOut]


class SuspiciousQuestionOut(BaseModel):
    question_id: uuid.UUID
    attempts: int
    correct: int
    correct_rate: Decimal
    p50_time_ms: int | None
    computed_at: datetime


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

    async def attempt_signals(self, user_id: uuid.UUID, attempt_id: uuid.UUID) -> AttemptSignalsOut:
        """Time quadrants of one of the caller's own closed attempts. Anyone else's attempt is
        a 404, so ids cannot be probed."""
        async with self._sessions() as session:
            attempt = await session.get(TestAttempt, attempt_id)
            if attempt is None or attempt.user_id != user_id:
                raise NotFoundError("Attempt not found.", code="attempt_not_found")
            if attempt.status == AttemptStatus.IN_PROGRESS:
                raise ConflictError(
                    "Signals are available after you submit.", code="attempt_in_progress"
                )
            rows = (
                await session.scalars(
                    select(AttemptAnswerSignal)
                    .where(AttemptAnswerSignal.attempt_id == attempt_id)
                    .order_by(AttemptAnswerSignal.question_id)
                )
            ).all()
            ready = attempt.analytics_status == AnalyticsStatus.DONE
        counts = {signal.value: 0 for signal in TimeSignal}
        for row in rows:
            counts[row.signal] += 1
        return AttemptSignalsOut(
            attempt_id=attempt_id,
            ready=ready,
            counts=counts,
            items=[
                SignalOut(
                    question_id=r.question_id,
                    signal=r.signal,
                    time_spent_ms=r.time_spent_ms,
                    benchmark_ms=r.benchmark_ms,
                    benchmark_source=r.benchmark_source,
                )
                for r in rows
            ],
        )

    async def suspicious_questions(self, *, limit: int) -> list[SuspiciousQuestionOut]:
        """Staff: questions almost nobody answers correctly, worst first. A prompt to re-check the
        key, not a verdict: a genuinely hard question looks the same."""
        async with self._sessions() as session:
            rows = (
                await session.scalars(
                    select(QuestionStat)
                    .where(QuestionStat.suspicious)
                    .order_by(QuestionStat.correct_rate, QuestionStat.question_id)
                    .limit(min(limit, MAX_LIMIT))
                )
            ).all()
        return [
            SuspiciousQuestionOut(
                question_id=r.question_id,
                attempts=r.attempts,
                correct=r.correct,
                correct_rate=r.correct_rate,
                p50_time_ms=r.p50_time_ms,
                computed_at=r.computed_at,
            )
            for r in rows
        ]
