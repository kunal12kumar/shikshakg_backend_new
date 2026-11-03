"""Recommendation endpoints."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.requests import Request

from app.core.rate_limit import RateLimitRule, enforce_rate_limit
from app.modules.identity.dependencies import CurrentUserDep
from app.modules.recommendations.models import Outcome
from app.modules.recommendations.rules import DEFAULT_LIMIT
from app.modules.recommendations.service import (
    FeedbackOut,
    RecommendationService,
    RecommendationsOut,
)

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


class FeedbackIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    batch_id: uuid.UUID
    key: str = Field(min_length=1, max_length=120)
    outcome: Outcome


@router.post("/feedback")
async def feedback(
    request: Request,
    response: Response,
    data: FeedbackIn,
    current: CurrentUserDep,
    service: RecommendationsDep,
) -> FeedbackOut:
    """Tell us what you did with a recommendation: `clicked`, or `dismissed` (hidden for a week).
    Send back the `batch_id` and the item's `key` from the list. The first answer stands."""
    await enforce_rate_limit(request, "recommendations.feedback", str(current.id), READ_RULE)
    response.headers["Cache-Control"] = "private, no-store"
    return await service.feedback(current.user, data.batch_id, data.key, data.outcome)
