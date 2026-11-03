"""Current affairs: students read the feed of their exam; editors write and send for review;
administrators publish and retire."""

import uuid
from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Response
from starlette.requests import Request

from app.core.pagination import PageParams, page_params
from app.core.rate_limit import RateLimitRule, enforce_rate_limit
from app.modules.currentaffairs.models import ItemStatus
from app.modules.currentaffairs.service import (
    AdminItemOut,
    CurrentAffairsService,
    ItemIn,
    StatusIn,
)
from app.modules.identity.dependencies import CurrentUserDep, StaffDep

router = APIRouter(tags=["current affairs"])
admin_router = APIRouter(prefix="/admin/current-affairs", tags=["admin: current affairs"])
READ_RULE = RateLimitRule(limit=60, period_seconds=60)


def get_current_affairs(request: Request) -> CurrentAffairsService:
    service: CurrentAffairsService = request.app.state.current_affairs
    return service


CurrentAffairsDep = Annotated[CurrentAffairsService, Depends(get_current_affairs)]


@router.get("/current-affairs")
async def feed(
    request: Request,
    response: Response,
    current: CurrentUserDep,
    service: CurrentAffairsDep,
    page: Annotated[PageParams, Depends(page_params)],
    exam_slug: Annotated[str, Query(max_length=64)],
    start: Annotated[date | None, Query(alias="from")] = None,
    topic_id: Annotated[uuid.UUID | None, Query()] = None,
    importance: Annotated[int | None, Query(ge=1, le=3)] = None,
) -> dict[str, Any]:
    """Published items for an exam, newest news first, in the student's language where the item has
    it. `from` is an India date; `importance` is exactly 1, 2 or 3."""
    await enforce_rate_limit(request, "current_affairs.read", str(current.id), READ_RULE)
    response.headers["Cache-Control"] = "private, max-age=60"
    return await service.feed(
        current.user, exam_slug, page, start=start, topic_id=topic_id, importance=importance
    )


@admin_router.get("")
async def list_items(
    _staff: StaffDep,
    service: CurrentAffairsDep,
    page: Annotated[PageParams, Depends(page_params)],
    exam_slug: Annotated[str | None, Query(max_length=64)] = None,
    status: Annotated[ItemStatus | None, Query()] = None,
) -> dict[str, Any]:
    """Newest first. Staff see every state."""
    return await service.list_page(page, exam_slug=exam_slug, status=status)


@admin_router.post("", status_code=201)
async def create_item(data: ItemIn, staff: StaffDep, service: CurrentAffairsDep) -> AdminItemOut:
    """A new item, as a draft."""
    return await service.create(staff.id, data)


@admin_router.get("/{item_id}")
async def get_item(item_id: uuid.UUID, _staff: StaffDep, service: CurrentAffairsDep) -> AdminItemOut:
    return await service.get(item_id)


@admin_router.patch("/{item_id}")
async def update_item(
    item_id: uuid.UUID, data: ItemIn, staff: StaffDep, service: CurrentAffairsDep
) -> AdminItemOut:
    """Change a draft or an item in review (the same body as creating one)."""
    return await service.update(staff.id, item_id, data)


@admin_router.post("/{item_id}/status")
async def set_item_status(
    item_id: uuid.UUID, data: StatusIn, staff: StaffDep, service: CurrentAffairsDep
) -> AdminItemOut:
    """Move an item: draft to review, review to published or back to draft, published to retired,
    retired back to draft. Publishing and retiring are for administrators."""
    return await service.set_status(staff.user, item_id, data)
