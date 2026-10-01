"""Recommendation endpoints."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from starlette.requests import Request

from app.core.rate_limit import RateLimitRule, enforce_rate_limit
from app.modules.identity.dependencies import CurrentUserDep
from app.modules.recommendations.rules import DEFAULT_LIMIT
from app.modules.recommendations.service import RecommendationService, RecommendationsOut

router = APIRouter(prefix="/recommendations", tags=["recommendations"])
READ_RULE = RateLimitRule(limit=60, period_seconds=60)


def get_recommendations(request: Request) -> RecommendationService:
    service: RecommendationService = request.app.state.recommendations
    return service


RecommendationsDep = Annotated[RecommendationService, Depends(get_recommendations)]


@router.get("")
async def recommendations(
    request: Request,
    response: Response,
    current: CurrentUserDep,
    service: RecommendationsDep,
    exam_slug: Annotated[str, Query(min_length=1, max_length=64)],
    limit: Annotated[int, Query(ge=1, le=20)] = DEFAULT_LIMIT,
) -> RecommendationsOut:
    """What to do next for this exam, best first, each with the reason and the call to make."""
    await enforce_rate_limit(request, "recommendations.read", str(current.id), READ_RULE)
    response.headers["Cache-Control"] = "private, no-store"
    return await service.recommend(current.user, exam_slug, limit=limit)
