"""Streak and daily goal for the signed-in student."""

import uuid
from datetime import date, datetime, timedelta

from pydantic import BaseModel, Field
from sqlalchemy import Date, cast, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.time import utcnow
from app.modules.assessments.models import AttemptStatus, TestAttempt
from app.modules.engagement.models import UserDailyGoal
from app.modules.engagement.streak import compute_streak
from app.modules.examevents.service import today_ist

DEFAULT_GOAL = 10
HISTORY_DAYS = 800  # how far back the longest streak looks
_IST = "Asia/Kolkata"


class DayActivityOut(BaseModel):
    date: date
    active: bool
    count: int


class TodayOut(BaseModel):
    done: int
    target: int
    unit: str = "questions"


class StreakOut(BaseModel):
    current_streak: int
    longest_streak: int
    last_7_days: list[DayActivityOut]
    today: TodayOut


class GoalIn(BaseModel):
    target: int = Field(ge=1, le=500)
    unit: str = Field(default="questions", pattern="^questions$")


class GoalOut(BaseModel):
    target: int
    unit: str
    is_default: bool


class EngagementService:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    async def goal(self, user_id: uuid.UUID) -> GoalOut:
        async with self._sessions() as session:
            return await self._goal(session, user_id)

    @staticmethod
    async def _goal(session: AsyncSession, user_id: uuid.UUID) -> GoalOut:
        target = await session.scalar(
            select(UserDailyGoal.target).where(UserDailyGoal.user_id == user_id)
        )
        return GoalOut(
            target=target or DEFAULT_GOAL, unit="questions", is_default=target is None
        )

    async def set_goal(self, user_id: uuid.UUID, data: GoalIn) -> GoalOut:
        async with self._sessions() as session, session.begin():
            await session.execute(
                insert(UserDailyGoal)
                .values(user_id=user_id, target=data.target, unit=data.unit, updated_at=utcnow())
                .on_conflict_do_update(
                    index_elements=[UserDailyGoal.user_id],
                    set_={"target": data.target, "unit": data.unit, "updated_at": utcnow()},
                )
            )
            return await self._goal(session, user_id)

    async def streak(self, user_id: uuid.UUID, *, today: date | None = None) -> StreakOut:
        today = today or today_ist()
        since: datetime = utcnow() - timedelta(days=HISTORY_DAYS)
        day = cast(func.timezone(_IST, TestAttempt.submitted_at), Date)
        async with self._sessions() as session:
            goal = await self._goal(session, user_id)
            rows = (
                await session.execute(
                    select(day.label("day"), func.sum(TestAttempt.attempted))
                    .where(
                        TestAttempt.user_id == user_id,
                        TestAttempt.status.in_([AttemptStatus.SUBMITTED, AttemptStatus.AUTO_SUBMITTED]),
                        TestAttempt.submitted_at >= since,
                    )
                    .group_by(day)
                )
            ).all()
        facts = compute_streak({d: int(n or 0) for d, n in rows}, goal.target, today)
        return StreakOut(
            current_streak=facts.current_streak,
            longest_streak=facts.longest_streak,
            last_7_days=[DayActivityOut(date=d.date, active=d.active, count=d.count) for d in facts.last_7_days],
            today=TodayOut(done=facts.today_done, target=facts.target),
        )
