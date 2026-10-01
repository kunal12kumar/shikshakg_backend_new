"""Student analytics endpoints and one staff view."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from starlette.requests import Request

from app.core.rate_limit import RateLimitRule, enforce_rate_limit
from app.modules.analytics.models import MistakeStatus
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
