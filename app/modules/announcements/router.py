"""Staff announcements: write, schedule, send now, cancel. Administrators only, because a message
reaches students directly."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from starlette.requests import Request

from app.core.pagination import PageParams, page_params
from app.modules.announcements.models import AnnouncementStatus
from app.modules.announcements.service import AnnouncementIn, AnnouncementOut, AnnouncementService
from app.modules.identity.dependencies import AdminDep

admin_router = APIRouter(prefix="/admin/announcements", tags=["admin: announcements"])


def get_announcements(request: Request) -> AnnouncementService:
    service: AnnouncementService = request.app.state.announcements
    return service


AnnouncementsDep = Annotated[AnnouncementService, Depends(get_announcements)]


@admin_router.get("")
async def list_announcements(
    _admin: AdminDep,
    service: AnnouncementsDep,
    page: Annotated[PageParams, Depends(page_params)],
    status: Annotated[AnnouncementStatus | None, Query()] = None,
) -> dict[str, Any]:
    """Newest first; `status` filters. `read_count` is filled once an announcement is sent."""
    return await service.list_page(page, status.value if status else None)


@admin_router.post("", status_code=201)
async def create_announcement(
    data: AnnouncementIn, admin: AdminDep, service: AnnouncementsDep
) -> AnnouncementOut:
    """A draft, or a scheduled announcement when `send_at` is given (at least a minute ahead)."""
    return await service.create(admin.id, data)


@admin_router.patch("/{announcement_id}")
async def update_announcement(
    announcement_id: uuid.UUID, data: AnnouncementIn, admin: AdminDep, service: AnnouncementsDep
) -> AnnouncementOut:
    """Change a draft or scheduled announcement (the same body as creating one)."""
    return await service.update(admin.id, announcement_id, data)


@admin_router.post("/{announcement_id}/send")
async def send_announcement(
    announcement_id: uuid.UUID, admin: AdminDep, service: AnnouncementsDep
) -> AnnouncementOut:
    """Send now. The answer says `sending`; it becomes `sent` when every inbox row is written."""
    return await service.send_now(admin.id, announcement_id)


@admin_router.post("/{announcement_id}/cancel")
async def cancel_announcement(
    announcement_id: uuid.UUID, admin: AdminDep, service: AnnouncementsDep
) -> AnnouncementOut:
    """Cancel a draft or scheduled announcement. A sent or sending one cannot be recalled."""
    return await service.cancel(admin.id, announcement_id)
