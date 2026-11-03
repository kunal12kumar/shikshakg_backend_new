"""Notification settings for the signed-in student: devices and opt-ins. Nothing is sent to a
student who has not turned a category on."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from starlette.requests import Request

from app.core.errors import BadRequestError
from app.core.pagination import PageParams, page_params
from app.core.rate_limit import RateLimitRule, enforce_rate_limit
from app.modules.identity.dependencies import CurrentUserDep
from app.modules.notifications.inbox import (
    InboxItemOut,
    InboxService,
    ReadAllOut,
    UnreadCountOut,
)
from app.modules.notifications.models import Category
from app.modules.notifications.service import (
    DeviceIn,
    DeviceOut,
    NotificationService,
    PreferenceIn,
    PreferencesOut,
)

router = APIRouter(prefix="/notifications", tags=["notifications"])
WRITE_RULE = RateLimitRule(limit=20, period_seconds=60)
READ_RULE = RateLimitRule(limit=60, period_seconds=60)


def get_notifications(request: Request) -> NotificationService:
    service: NotificationService = request.app.state.notifications
    return service


NotificationsDep = Annotated[NotificationService, Depends(get_notifications)]


@router.get("/preferences")
async def preferences(
    request: Request, response: Response, current: CurrentUserDep, service: NotificationsDep
) -> PreferencesOut:
    """What the student receives (everything is off until turned on), the quiet hours and the
    daily limit, and whether they have a device that can receive anything."""
    await enforce_rate_limit(request, "notifications.read", str(current.id), READ_RULE)
    response.headers["Cache-Control"] = "private, no-store"
    return await service.preferences(current.user)


@router.put("/preferences/{category}")
async def set_preference(
    category: Category,
    data: PreferenceIn,
    request: Request,
    response: Response,
    current: CurrentUserDep,
    service: NotificationsDep,
) -> PreferencesOut:
    await enforce_rate_limit(request, "notifications.write", str(current.id), WRITE_RULE)
    response.headers["Cache-Control"] = "private, no-store"
    return await service.set_preference(current.user, category, data.enabled)


@router.get("/devices")
async def list_devices(
    request: Request, response: Response, current: CurrentUserDep, service: NotificationsDep
) -> list[DeviceOut]:
    await enforce_rate_limit(request, "notifications.read", str(current.id), READ_RULE)
    response.headers["Cache-Control"] = "private, no-store"
    return await service.devices(current.id)


@router.post("/devices")
async def register_device(
    data: DeviceIn,
    request: Request,
    response: Response,
    current: CurrentUserDep,
    service: NotificationsDep,
) -> DeviceOut:
    """Register or refresh this device's push token (call it at sign-in and whenever the token
    changes). A token moves to the account that registers it last."""
    await enforce_rate_limit(request, "notifications.write", str(current.id), WRITE_RULE)
    response.headers["Cache-Control"] = "private, no-store"
    device = await service.register_device(current.id, data)
    if device is None:
        raise BadRequestError("That is not a valid push token.", code="invalid_push_token")
    return device


@router.delete("/devices/{device_id}", status_code=204)
async def unregister_device(
    device_id: uuid.UUID,
    request: Request,
    current: CurrentUserDep,
    service: NotificationsDep,
) -> Response:
    """Forget a device (call it at sign-out). Another student's device is a 404."""
    await enforce_rate_limit(request, "notifications.write", str(current.id), WRITE_RULE)
    await service.unregister_device(current.id, device_id)
    return Response(status_code=204)


# ── the in-app inbox ────────────────────────────────────────────────────────────────────────────


def get_inbox(request: Request) -> InboxService:
    service: InboxService = request.app.state.inbox
    return service


InboxDep = Annotated[InboxService, Depends(get_inbox)]


@router.get("/inbox")
async def list_inbox(
    request: Request,
    response: Response,
    current: CurrentUserDep,
    inbox: InboxDep,
    page: Annotated[PageParams, Depends(page_params)],
    unread_only: Annotated[bool, Query()] = False,
) -> dict:
    """The student's notifications, newest first. The inbox does not depend on push settings."""
    await enforce_rate_limit(request, "inbox.read", str(current.id), READ_RULE)
    response.headers["Cache-Control"] = "private, no-store"
    return await inbox.list(current.id, page, unread_only)


@router.get("/inbox/unread-count")
async def inbox_unread_count(
    request: Request, response: Response, current: CurrentUserDep, inbox: InboxDep
) -> UnreadCountOut:
    await enforce_rate_limit(request, "inbox.read", str(current.id), READ_RULE)
    response.headers["Cache-Control"] = "private, no-store"
    return await inbox.unread_count(current.id)


@router.post("/inbox/read-all")
async def inbox_read_all(
    request: Request, response: Response, current: CurrentUserDep, inbox: InboxDep
) -> ReadAllOut:
    await enforce_rate_limit(request, "inbox.write", str(current.id), WRITE_RULE)
    response.headers["Cache-Control"] = "private, no-store"
    return await inbox.mark_all_read(current.id)


@router.post("/inbox/{item_id}/read")
async def inbox_read(
    item_id: uuid.UUID,
    request: Request,
    response: Response,
    current: CurrentUserDep,
    inbox: InboxDep,
) -> InboxItemOut:
    await enforce_rate_limit(request, "inbox.write", str(current.id), WRITE_RULE)
    response.headers["Cache-Control"] = "private, no-store"
    return await inbox.mark_read(current.id, item_id)


@router.delete("/inbox/{item_id}", status_code=204)
async def inbox_delete(
    item_id: uuid.UUID, request: Request, current: CurrentUserDep, inbox: InboxDep
) -> Response:
    await enforce_rate_limit(request, "inbox.write", str(current.id), WRITE_RULE)
    await inbox.delete(current.id, item_id)
    return Response(status_code=204)
