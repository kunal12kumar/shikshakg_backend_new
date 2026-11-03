"""Readiness endpoints. Component breakdown only; no selection-probability claims (plan §10)."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from starlette.requests import Request

from app.core.rate_limit import RateLimitRule, enforce_rate_limit
from app.modules.identity.dependencies import CurrentUserDep
from app.modules.readiness.service import HistoryItem, ReadinessOut, ReadinessService, VerifyOut

router = APIRouter(prefix="/readiness", tags=["readiness"])
READ_RULE = RateLimitRule(limit=30, period_seconds=60)


def get_readiness(request: Request) -> ReadinessService:
    service: ReadinessService = request.app.state.readiness
    return service


ReadinessDep = Annotated[ReadinessService, Depends(get_readiness)]


@router.get("")
async def readiness(
    request: Request,
    response: Response,
    current: CurrentUserDep,
    service: ReadinessDep,
    exam_slug: Annotated[str, Query(min_length=1, max_length=64)],
) -> ReadinessOut:
    """Where the student stands, as eight separate components with the numbers behind each. A
    component without enough evidence says what it lacks. There is no overall score, and none of
    this is a prediction."""
    await enforce_rate_limit(request, "readiness.read", str(current.id), READ_RULE)
    response.headers["Cache-Control"] = "private, no-store"
    return await service.current(current.user, exam_slug)


@router.get("/history")
async def history(
    request: Request,
    response: Response,
    current: CurrentUserDep,
    service: ReadinessDep,
    exam_slug: Annotated[str, Query(min_length=1, max_length=64)],
    limit: Annotated[int, Query(ge=1, le=90)] = 30,
) -> list[HistoryItem]:
    """One snapshot per day, newest first."""
    await enforce_rate_limit(request, "readiness.read", str(current.id), READ_RULE)
    response.headers["Cache-Control"] = "private, no-store"
    return await service.history(current.user, exam_slug, limit)


@router.get("/snapshots/{snapshot_id}/verify")
async def verify(
    snapshot_id: uuid.UUID,
    request: Request,
    response: Response,
    current: CurrentUserDep,
    service: ReadinessDep,
) -> VerifyOut:
    """Re-run the model on a stored snapshot's inputs and say whether it reproduces its result."""
    await enforce_rate_limit(request, "readiness.read", str(current.id), READ_RULE)
    response.headers["Cache-Control"] = "private, no-store"
    return await service.verify(current.user, snapshot_id)
