"""Student analytics endpoints and one staff view."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field
from starlette.requests import Request

from app.core.errors import BadRequestError
from app.core.rate_limit import RateLimitRule, enforce_rate_limit
from app.modules.analytics.adaptive import AdaptivePracticeOut, AdaptivePracticeService
from app.modules.analytics.models import MistakeStatus
from app.modules.analytics.practice import (
    MAX_QUESTIONS,
    Language,
    MistakePracticeOut,
    MistakePracticeService,
)
from app.modules.analytics.service import (
    AnalyticsService,
    AttemptSignalsOut,
    MasteryOut,
    MistakeBookOut,
    SuspiciousQuestionOut,
)
from app.modules.identity.dependencies import AdminDep, CurrentUserDep

router = APIRouter(prefix="/analytics", tags=["analytics"])
admin_router = APIRouter(prefix="/admin/analytics", tags=["analytics-admin"])
READ_RULE = RateLimitRule(limit=60, period_seconds=60)
PRACTICE_RULE = RateLimitRule(limit=10, period_seconds=60)


class MistakePracticeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exam_slug: str = Field(min_length=1, max_length=64)
    count: int = Field(default=20, ge=1, le=MAX_QUESTIONS)
    language: Language = "hi"
    topic_slug: str | None = Field(default=None, min_length=1, max_length=64)


def get_mistake_practice(request: Request) -> MistakePracticeService:
    service: MistakePracticeService = request.app.state.mistake_practice
    return service


MistakePracticeDep = Annotated[MistakePracticeService, Depends(get_mistake_practice)]


class AdaptivePracticeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exam_slug: str = Field(min_length=1, max_length=64)
    count: int = Field(default=20, ge=1, le=100)
    language: Language = "hi"


def get_adaptive_practice(request: Request) -> AdaptivePracticeService:
    service: AdaptivePracticeService = request.app.state.adaptive_practice
    return service


AdaptivePracticeDep = Annotated[AdaptivePracticeService, Depends(get_adaptive_practice)]


def get_analytics(request: Request) -> AnalyticsService:
    service: AnalyticsService = request.app.state.analytics
    return service


AnalyticsDep = Annotated[AnalyticsService, Depends(get_analytics)]


@router.get("/mistakes")
async def mistake_book(
    request: Request,
    response: Response,
    current: CurrentUserDep,
    analytics: AnalyticsDep,
    exam_slug: Annotated[str, Query(min_length=1, max_length=64)],
    status: Annotated[MistakeStatus | None, Query()] = None,
    due_only: bool = False,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> MistakeBookOut:
    """The caller's wrongly answered questions for an exam, due revisions first."""
    await enforce_rate_limit(request, "analytics.read", str(current.id), READ_RULE)
    response.headers["Cache-Control"] = "private, no-store"
    return await analytics.mistake_book(
        current.id, exam_slug, status=status, due_only=due_only, limit=limit
    )


@router.post("/practice/mistakes", status_code=status.HTTP_201_CREATED)
async def practise_my_mistakes(
    request: Request,
    response: Response,
    data: MistakePracticeIn,
    current: CurrentUserDep,
    practice: MistakePracticeDep,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", max_length=128)] = None,
) -> MistakePracticeOut:
    """Build a test from the caller's open mistakes (due first). Needs an `Idempotency-Key`
    header; a retry returns the same test. Attempt it with `POST /tests/{test_id}/attempts`."""
    if not idempotency_key or not idempotency_key.strip():
        raise BadRequestError(
            "Send an Idempotency-Key header so a retry never makes a second test.",
            code="idempotency_key_required",
        )
    await enforce_rate_limit(request, "analytics.practice", str(current.id), PRACTICE_RULE)
    response.headers["Cache-Control"] = "private, no-store"
    result = await practice.create(
        current.user,
        exam_slug=data.exam_slug,
        count=data.count,
        language=data.language,
        topic_slug=data.topic_slug,
        idempotency_key=idempotency_key.strip(),
    )
    if result.reused:
        response.status_code = status.HTTP_200_OK
    return result


@router.post("/practice/adaptive", status_code=status.HTTP_201_CREATED)
async def adaptive_practice(
    request: Request,
    response: Response,
    data: AdaptivePracticeIn,
    current: CurrentUserDep,
    practice: AdaptivePracticeDep,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", max_length=128)] = None,
) -> AdaptivePracticeOut:
    """An AI practice test aimed at the caller's weakest, most examined topics, plus overdue
    mistakes. Uses the same quota unit as an AI practice request. Needs an `Idempotency-Key`
    header; a retry returns the same test and charges nothing more."""
    if not idempotency_key or not idempotency_key.strip():
        raise BadRequestError(
            "Send an Idempotency-Key header so a retry never uses your quota twice.",
            code="idempotency_key_required",
        )
    await enforce_rate_limit(request, "analytics.practice", str(current.id), PRACTICE_RULE)
    response.headers["Cache-Control"] = "private, no-store"
    result = await practice.create(
        current.user,
        exam_slug=data.exam_slug,
        count=data.count,
        language=data.language,
        idempotency_key=idempotency_key.strip(),
    )
    if result.reused:
        response.status_code = status.HTTP_200_OK
    return result


@router.get("/mastery")
async def topic_mastery(
    request: Request,
    response: Response,
    current: CurrentUserDep,
    analytics: AnalyticsDep,
    exam_slug: Annotated[str, Query(min_length=1, max_length=64)],
) -> MasteryOut:
    """The caller's mastery of each practised topic, weakest first, with how much evidence backs it."""
    await enforce_rate_limit(request, "analytics.read", str(current.id), READ_RULE)
    response.headers["Cache-Control"] = "private, no-store"
    return await analytics.mastery(current.id, exam_slug)


@router.get("/attempts/{attempt_id}/signals")
async def attempt_signals(
    attempt_id: uuid.UUID,
    request: Request,
    response: Response,
    current: CurrentUserDep,
    analytics: AnalyticsDep,
) -> AttemptSignalsOut:
    """Fast or slow, right or wrong, for each answered question of the caller's own attempt."""
    await enforce_rate_limit(request, "analytics.read", str(current.id), READ_RULE)
    response.headers["Cache-Control"] = "private, no-store"
    return await analytics.attempt_signals(current.id, attempt_id)


@admin_router.get("/suspicious-questions")
async def suspicious_questions(
    _admin: AdminDep,
    analytics: AnalyticsDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> list[SuspiciousQuestionOut]:
    return await analytics.suspicious_questions(limit=limit)
