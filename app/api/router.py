"""The /api/v1 router. Domain routers are mounted here as each phase lands (plan §10)."""

from fastapi import APIRouter

api_v1 = APIRouter(prefix="/api/v1")
