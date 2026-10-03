"""Study-plan endpoints."""

import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field
from starlette.requests import Request

from app.core.errors import BadRequestError
from app.core.rate_limit import RateLimitRule, enforce_rate_limit
from app.modules.identity.dependencies import CurrentUserDep
from app.modules.studyplan.service import (
    ExamDateSuggestionOut,
    PlanOut,
    StudyPlanService,
    TickOut,
    VerifyOut,
)

router = APIRouter(prefix="/study-plans", tags=["study-plans"])
READ_RULE = RateLimitRule(limit=60, period_seconds=60)
WRITE_RULE = RateLimitRule(limit=10, period_seconds=60)


def get_study_plans(request: Request) -> StudyPlanService:
    service: StudyPlanService = request.app.state.study_plans
    return service


StudyPlansDep = Annotated[StudyPlanService, Depends(get_study_plans)]


class StudyPlanIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exam_slug: str = Field(min_length=1, max_length=64)
    exam_date: date | None = None  # omitted: the exam's next official exam date
    daily_minutes: int | None = Field(default=None, ge=15, le=720)


class TickIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    done: bool


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_plan(
    request: Request,
    response: Response,
    data: StudyPlanIn,
    current: CurrentUserDep,
    service: StudyPlansDep,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", max_length=128)] = None,
) -> PlanOut:
    """Build a day-by-day plan toward `exam_date` from the caller's mastery, the exam's syllabus
    weights, topic prerequisites and open mistakes. Replaces any earlier active plan for the exam.
    Leave `exam_date` out to use the exam's next published exam date (400 `exam_date_required`
    if none is published); the plan records which one it used. A date you send is always used.
    `daily_minutes` defaults to the profile's daily study minutes, else 90. Needs an
    `Idempotency-Key` header; a retry returns the same plan."""
    if not idempotency_key or not idempotency_key.strip():
        raise BadRequestError(
            "Send an Idempotency-Key header so a retry never makes a second plan.",
            code="idempotency_key_required",
        )
    await enforce_rate_limit(request, "studyplan.write", str(current.id), WRITE_RULE)
    response.headers["Cache-Control"] = "private, no-store"
    plan = await service.create(
        current.user, data.exam_slug, data.exam_date, data.daily_minutes, idempotency_key.strip()
    )
    if plan.reused:
        response.status_code = status.HTTP_200_OK
    return plan


@router.get("/exam-date")
async def suggested_exam_date(
    request: Request,
    response: Response,
    current: CurrentUserDep,
    service: StudyPlansDep,
    exam_slug: Annotated[str, Query(min_length=1, max_length=64)],
) -> ExamDateSuggestionOut:
    """The exam date a plan would use if none is sent, with its source and how certain it is."""
    await enforce_rate_limit(request, "studyplan.read", str(current.id), READ_RULE)
    response.headers["Cache-Control"] = "private, no-store"
    return await service.suggested_exam_date(current.user, exam_slug)


@router.get("/current")
async def current_plan(
    request: Request,
    response: Response,
    current: CurrentUserDep,
    service: StudyPlansDep,
    exam_slug: Annotated[str, Query(min_length=1, max_length=64)],
) -> PlanOut:
    await enforce_rate_limit(request, "studyplan.read", str(current.id), READ_RULE)
    response.headers["Cache-Control"] = "private, no-store"
    return await service.current(current.user, exam_slug)


@router.get("/{plan_id}")
async def get_plan(
    plan_id: uuid.UUID,
    request: Request,
    response: Response,
    current: CurrentUserDep,
    service: StudyPlansDep,
) -> PlanOut:
    await enforce_rate_limit(request, "studyplan.read", str(current.id), READ_RULE)
    response.headers["Cache-Control"] = "private, no-store"
    return await service.get(current.user, plan_id)


@router.put("/{plan_id}/tasks/{task_key}")
async def tick_task(
    plan_id: uuid.UUID,
    task_key: Annotated[str, Field(min_length=1, max_length=40)],
    data: TickIn,
    request: Request,
    response: Response,
    current: CurrentUserDep,
    service: StudyPlansDep,
) -> TickOut:
    """Mark a task done or not done. Idempotent."""
    await enforce_rate_limit(request, "studyplan.read", str(current.id), READ_RULE)
    response.headers["Cache-Control"] = "private, no-store"
    return await service.tick(current.user, plan_id, task_key, data.done)


@router.get("/{plan_id}/verify")
async def verify_plan(
    plan_id: uuid.UUID,
    request: Request,
    response: Response,
    current: CurrentUserDep,
    service: StudyPlansDep,
) -> VerifyOut:
    """Re-run the planner on the plan's stored inputs and say whether it gives the stored plan."""
    await enforce_rate_limit(request, "studyplan.read", str(current.id), READ_RULE)
    response.headers["Cache-Control"] = "private, no-store"
    return await service.verify(current.user, plan_id)
