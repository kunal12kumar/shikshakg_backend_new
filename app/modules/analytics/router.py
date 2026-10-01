"""Student analytics endpoints."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from starlette.requests import Request

from app.core.rate_limit import RateLimitRule, enforce_rate_limit
from app.modules.analytics.models import MistakeStatus
from app.modules.analytics.service import AnalyticsService, MistakeBookOut
from app.modules.identity.dependencies import CurrentUserDep

router = APIRouter(prefix="/analytics", tags=["analytics"])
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
