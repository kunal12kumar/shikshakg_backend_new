"""The signed-in student's streak and daily goal."""

from typing import Annotated

from fastapi import APIRouter, Depends, Response
from starlette.requests import Request

from app.core.rate_limit import RateLimitRule, enforce_rate_limit
from app.modules.engagement.service import EngagementService, GoalIn, GoalOut, StreakOut
from app.modules.identity.dependencies import CurrentUserDep

router = APIRouter(prefix="/users/me", tags=["engagement"])
READ_RULE = RateLimitRule(limit=60, period_seconds=60)
WRITE_RULE = RateLimitRule(limit=20, period_seconds=60)


def get_engagement(request: Request) -> EngagementService:
    service: EngagementService = request.app.state.engagement
    return service


EngagementDep = Annotated[EngagementService, Depends(get_engagement)]


@router.get("/streak")
async def get_streak(
    request: Request, response: Response, current: CurrentUserDep, service: EngagementDep
) -> StreakOut:
    """Days in a row the student reached their daily goal (India days), the last seven days, and
    today's progress. Worked out from submitted tests."""
    await enforce_rate_limit(request, "engagement.read", str(current.id), READ_RULE)
    response.headers["Cache-Control"] = "private, no-store"
    return await service.streak(current.id)


@router.get("/daily-goal")
async def get_daily_goal(
    request: Request, response: Response, current: CurrentUserDep, service: EngagementDep
) -> GoalOut:
    await enforce_rate_limit(request, "engagement.read", str(current.id), READ_RULE)
    response.headers["Cache-Control"] = "private, no-store"
    return await service.goal(current.id)


@router.put("/daily-goal")
async def set_daily_goal(
    data: GoalIn,
    request: Request,
    response: Response,
    current: CurrentUserDep,
    service: EngagementDep,
) -> GoalOut:
    await enforce_rate_limit(request, "engagement.write", str(current.id), WRITE_RULE)
    response.headers["Cache-Control"] = "private, no-store"
    return await service.set_goal(current.id, data)
