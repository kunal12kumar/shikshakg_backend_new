"""Liveness and readiness probes.

`/health/live` answers as long as the process serves requests (container health check).
`/health/ready` also checks PostgreSQL and Redis and returns 503 when either is down (load
balancer target health). Failure details go to logs, never to the response.
"""

import asyncio
from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import text

from app.core.logging import get_logger

log = get_logger(__name__)

router = APIRouter(prefix="/health", tags=["health"])

_CHECK_TIMEOUT_SECONDS = 2.0

CheckStatus = Literal["ok", "error"]


class LiveResponse(BaseModel):
    status: Literal["ok"] = "ok"


class ReadyResponse(BaseModel):
    status: Literal["ok", "degraded"]
    checks: dict[str, CheckStatus]


@router.get("/live", response_model=LiveResponse)
async def live() -> LiveResponse:
    return LiveResponse()


async def _check_database(request: Request) -> CheckStatus:
    try:
        async with asyncio.timeout(_CHECK_TIMEOUT_SECONDS):
            async with request.app.state.engine.connect() as connection:
                await connection.execute(text("SELECT 1"))
    except Exception as exc:
        log.warning("health.database_unavailable", error_type=type(exc).__name__)
        return "error"
    return "ok"


async def _check_redis(request: Request) -> CheckStatus:
    try:
        async with asyncio.timeout(_CHECK_TIMEOUT_SECONDS):
            await request.app.state.redis.ping()
    except Exception as exc:
        log.warning("health.redis_unavailable", error_type=type(exc).__name__)
        return "error"
    return "ok"


@router.get("/ready", response_model=ReadyResponse, responses={503: {"model": ReadyResponse}})
async def ready(request: Request) -> JSONResponse:
    database, redis = await asyncio.gather(_check_database(request), _check_redis(request))
    checks: dict[str, CheckStatus] = {"database": database, "redis": redis}
    healthy = all(value == "ok" for value in checks.values())
    body = ReadyResponse(status="ok" if healthy else "degraded", checks=checks)
    return JSONResponse(body.model_dump(), status_code=200 if healthy else 503)
