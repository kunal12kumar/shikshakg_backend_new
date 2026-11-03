"""The daily quiz: staff schedule it, students open today's."""

import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, ConfigDict
from starlette.requests import Request

from app.core.rate_limit import RateLimitRule, enforce_rate_limit
from app.modules.dailyquiz.service import DailyQuizService, QuizDayOut, TodaysQuizOut
from app.modules.identity.dependencies import CurrentUserDep, StaffDep

router = APIRouter(tags=["daily quiz"])
admin_router = APIRouter(prefix="/admin", tags=["admin: daily quiz"])
READ_RULE = RateLimitRule(limit=60, period_seconds=60)


def get_daily_quiz(request: Request) -> DailyQuizService:
    service: DailyQuizService = request.app.state.daily_quiz
    return service


DailyQuizDep = Annotated[DailyQuizService, Depends(get_daily_quiz)]


class ScheduleIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    test_id: uuid.UUID


@router.get("/exams/{exam_slug}/daily-quiz")
async def todays_quiz(
    exam_slug: str,
    request: Request,
    response: Response,
    current: CurrentUserDep,
    service: DailyQuizDep,
) -> TodaysQuizOut:
    """Today's quiz (India date) for the exam, and whether the student has finished it. The attempt
    itself runs through the normal test routes with `test_id`. 404 `no_daily_quiz` when none is set."""
    await enforce_rate_limit(request, "daily_quiz.read", str(current.id), READ_RULE)
    response.headers["Cache-Control"] = "private, no-store"
    return await service.today(current.id, exam_slug)


@admin_router.get("/exams/{exam_slug}/daily-quizzes")
async def list_days(
    exam_slug: str,
    _staff: StaffDep,
    service: DailyQuizDep,
    start: Annotated[date, Query(alias="from")],
    end: Annotated[date, Query(alias="to")],
) -> list[QuizDayOut]:
    """The days in the range (at most 120) that have a quiz."""
    return await service.list_days(exam_slug, start, end)


@admin_router.put("/exams/{exam_slug}/daily-quizzes/{day}")
async def set_day(
    exam_slug: str, day: date, data: ScheduleIn, staff: StaffDep, service: DailyQuizDep
) -> QuizDayOut:
    """Set, or replace, the quiz of a day (today or later)."""
    return await service.schedule(staff.id, exam_slug, day, data.test_id)


@admin_router.delete("/exams/{exam_slug}/daily-quizzes/{day}", status_code=204)
async def clear_day(exam_slug: str, day: date, staff: StaffDep, service: DailyQuizDep) -> Response:
    """Remove a future day's quiz."""
    await service.clear(staff.id, exam_slug, day)
    return Response(status_code=204)
