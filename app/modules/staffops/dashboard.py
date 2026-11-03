"""The numbers on the staff home screen. Plain counts, each from an indexed table, so the screen can
poll it. Money is shown to administrators only: a content editor gets `commerce: null`."""

from datetime import date, datetime, timedelta
from decimal import Decimal

from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.time import utcnow
from app.modules.commerce.models import Order, OrderStatus, Refund, RefundStatus
from app.modules.examevents.models import EventStatus, ExamEvent
from app.modules.examevents.service import today_ist
from app.modules.identity.models import Role, User, UserStatus
from app.modules.questions.models import Question, QuestionReport, QuestionStatus, ReportStatus

WINDOW_DAYS = 7
# Same defaults as the stale-dates queue on the exam dates screen.
STALE_AFTER_DAYS = 30
STALE_WITHIN_DAYS = 60
_REVENUE_STATUSES = (OrderStatus.PAID.value, OrderStatus.PARTIALLY_REFUNDED.value)


class StudentsOut(BaseModel):
    active: int
    joined_this_week: int
    seen_this_week: int


class ContentOut(BaseModel):
    questions_in_review: int
    open_reports: int
    stale_exam_dates: int


class CommerceOut(BaseModel):
    orders_this_week: int
    revenue_this_week: Decimal
    refunds_waiting: int


class DashboardOut(BaseModel):
    generated_at: datetime
    window_days: int
    students: StudentsOut
    content: ContentOut
    commerce: CommerceOut | None


class DashboardService:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    async def stats(self, *, include_commerce: bool) -> DashboardOut:
        now = utcnow()
        since = now - timedelta(days=WINDOW_DAYS)
        async with self._sessions() as session:
            students = await self._students(session, since)
            content = await self._content(session, today_ist())
            commerce = await self._commerce(session, since) if include_commerce else None
        return DashboardOut(
            generated_at=now,
            window_days=WINDOW_DAYS,
            students=students,
            content=content,
            commerce=commerce,
        )

    @staticmethod
    async def _count(session: AsyncSession, *where: object) -> int:
        return int(await session.scalar(select(func.count()).where(*where)) or 0)  # type: ignore[arg-type]

    async def _students(self, session: AsyncSession, since: datetime) -> StudentsOut:
        mine = (User.role == Role.STUDENT.value, User.anonymized_at.is_(None))
        active = (*mine, User.status == UserStatus.ACTIVE.value)
        return StudentsOut(
            active=await self._count(session, *active),
            joined_this_week=await self._count(session, *mine, User.created_at >= since),
            seen_this_week=await self._count(session, *active, User.last_login_at >= since),
        )

    async def _content(self, session: AsyncSession, today: date) -> ContentOut:
        stale = await self._count(
            session,
            ExamEvent.status == EventStatus.PUBLISHED.value,
            ExamEvent.source_checked_at < utcnow() - timedelta(days=STALE_AFTER_DAYS),
            func.coalesce(ExamEvent.ends_on, ExamEvent.starts_on) >= today,
            ExamEvent.starts_on <= today + timedelta(days=STALE_WITHIN_DAYS),
        )
        return ContentOut(
            questions_in_review=await self._count(
                session, Question.status == QuestionStatus.IN_REVIEW.value
            ),
            open_reports=await self._count(session, QuestionReport.status == ReportStatus.OPEN.value),
            stale_exam_dates=stale,
        )

    async def _commerce(self, session: AsyncSession, since: datetime) -> CommerceOut:
        paid = (Order.status.in_(_REVENUE_STATUSES), Order.paid_at >= since)
        revenue = await session.scalar(select(func.coalesce(func.sum(Order.total_amount), 0)).where(*paid))
        return CommerceOut(
            orders_this_week=await self._count(session, *paid),
            revenue_this_week=Decimal(revenue or 0).quantize(Decimal("0.01")),
            refunds_waiting=await self._count(session, Refund.status == RefundStatus.REQUESTED.value),
        )
