"""The /api/v1 router. Domain routers are mounted here as each phase lands (plan §10)."""

from fastapi import APIRouter

from app.modules.catalog.router import admin_router as catalog_admin_router
from app.modules.catalog.router import public_router as catalog_public_router
from app.modules.identity.router import auth_router, users_router

api_v1 = APIRouter(prefix="/api/v1")
api_v1.include_router(auth_router)
api_v1.include_router(users_router)
api_v1.include_router(catalog_public_router)
api_v1.include_router(catalog_admin_router)
