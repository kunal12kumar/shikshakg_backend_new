"""Staff operations: people and roles, the action log, the home screen numbers. Administrators only,
except the numbers, which editors see without the money."""

import uuid
from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Response
from starlette.requests import Request

from app.core.pagination import PageParams, page_params
from app.modules.identity.dependencies import AdminDep, StaffDep
from app.modules.identity.models import Role, UserStatus
from app.modules.staffops.actionlog import ActionLogService
from app.modules.staffops.dashboard import DashboardOut, DashboardService
from app.modules.staffops.users import (
    RoleChangeIn,
    StaffInviteIn,
    StaffUsersService,
    StatusChangeIn,
    UserAdminOut,
)

admin_router = APIRouter(prefix="/admin", tags=["admin: staff operations"])


def get_staff_users(request: Request) -> StaffUsersService:
    service: StaffUsersService = request.app.state.staff_users
    return service


def get_action_log(request: Request) -> ActionLogService:
    service: ActionLogService = request.app.state.action_log
    return service


def get_dashboard(request: Request) -> DashboardService:
    service: DashboardService = request.app.state.dashboard
    return service


UsersDep = Annotated[StaffUsersService, Depends(get_staff_users)]
LogDep = Annotated[ActionLogService, Depends(get_action_log)]
DashboardDep = Annotated[DashboardService, Depends(get_dashboard)]


@admin_router.get("/users")
async def list_users(
    _admin: AdminDep,
    service: UsersDep,
    page: Annotated[PageParams, Depends(page_params)],
    q: Annotated[str | None, Query(max_length=120)] = None,
    role: Annotated[Role | None, Query()] = None,
    status: Annotated[UserStatus | None, Query()] = None,
) -> dict[str, Any]:
    """Find accounts by part of a name or email, optionally by role or state. Newest first."""
    return await service.list_page(page, q=q, role=role, status=status)


@admin_router.post("/users/{user_id}/role")
async def change_role(
    user_id: uuid.UUID, data: RoleChangeIn, admin: AdminDep, service: UsersDep
) -> UserAdminOut:
    """Change a role. Not your own, and never the last active administrator's."""
    return await service.change_role(admin.id, user_id, data)


@admin_router.post("/users/{user_id}/status")
async def change_status(
    user_id: uuid.UUID, data: StatusChangeIn, admin: AdminDep, service: UsersDep
) -> UserAdminOut:
    """Suspend an active account or restore a suspended one (`active` or `suspended`)."""
    return await service.change_status(admin.id, user_id, data)


@admin_router.post("/staff", status_code=201)
async def invite_staff(data: StaffInviteIn, admin: AdminDep, service: UsersDep) -> UserAdminOut:
    """Create a staff account; its owner gets an email to set a password."""
    return await service.invite_staff(admin.id, data)


@admin_router.get("/action-log")
async def action_log(
    _admin: AdminDep,
    service: LogDep,
    page: Annotated[PageParams, Depends(page_params)],
    actor_email: Annotated[str | None, Query(max_length=320)] = None,
    action_prefix: Annotated[str | None, Query(max_length=60)] = None,
    entity_type: Annotated[str | None, Query(max_length=40)] = None,
    entity_id: Annotated[str | None, Query(max_length=64)] = None,
    start: Annotated[date | None, Query(alias="from")] = None,
    end: Annotated[date | None, Query(alias="to")] = None,
) -> dict[str, Any]:
    """What staff changed, newest first. `from` and `to` are India dates, both included."""
    return await service.list_page(
        page,
        actor_email=actor_email,
        action_prefix=action_prefix,
        entity_type=entity_type,
        entity_id=entity_id,
        start=start,
        end=end,
    )


@admin_router.get("/action-log/entity-types")
async def action_log_entity_types(_admin: AdminDep, service: LogDep) -> list[str]:
    """The kinds of thing the log has entries for, alphabetically."""
    return await service.entity_types()


@admin_router.get("/dashboard/stats")
async def dashboard_stats(
    staff: StaffDep, service: DashboardDep, response: Response
) -> DashboardOut:
    """Counts for the staff home screen. Money appears for administrators only."""
    response.headers["Cache-Control"] = "private, no-store"
    return await service.stats(include_commerce=staff.user.role == Role.ADMIN.value)
