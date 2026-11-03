"""Staff tools for people: find an account, change its role, suspend or restore it, and add staff.

Every rule here exists to stop an administrator locking everyone out or acting on themselves by
accident: you cannot change your own role or suspend yourself, and the last active administrator
cannot be demoted or suspended. Each change takes the administrator rows under a lock, so two
administrators acting at once cannot together remove the last one.
"""

import uuid
from datetime import datetime
from typing import Any, cast

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator
from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import ConflictError, NotFoundError
from app.core.ids import uuid7
from app.core.pagination import PageParams, build_page, decode_cursor
from app.core.time import utcnow
from app.db.errors import UNIQUE_VIOLATION, violation
from app.modules.identity.models import AuthSession, RevokeReason, Role, User, UserStatus
from app.platform.audit import record_admin_action
from app.platform.outbox import publish_event


def _clean_reason(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("Say why. It is kept in the action log.")
    return value


class RoleChangeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Role
    reason: str = Field(min_length=1, max_length=200)

    @field_validator("reason")
    @classmethod
    def _reason(cls, value: str) -> str:
        return _clean_reason(value)


class StatusChangeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: UserStatus
    reason: str = Field(min_length=1, max_length=200)

    @field_validator("reason")
    @classmethod
    def _reason(cls, value: str) -> str:
        return _clean_reason(value)


class StaffInviteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: EmailStr
    full_name: str = Field(min_length=1, max_length=120)
    role: Role

    @field_validator("full_name")
    @classmethod
    def _name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Enter a name.")
        return value

    @field_validator("role")
    @classmethod
    def _staff_role(cls, value: Role) -> Role:
        if value is Role.STUDENT:
            raise ValueError("Staff are content editors or administrators.")
        return value


class UserAdminOut(BaseModel):
    id: uuid.UUID
    email: str
    full_name: str
    role: str
    status: str
    email_verified: bool
    created_at: datetime
    last_login_at: datetime | None


def _out(user: User) -> UserAdminOut:
    return UserAdminOut(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        role=user.role,
        status=user.status,
        email_verified=user.email_verified_at is not None,
        created_at=user.created_at,
        last_login_at=user.last_login_at,
    )


def _like(text: str) -> str:
    """A substring pattern for ILIKE with the user's own % and _ taken literally."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


class StaffUsersService:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    async def list_page(
        self, page: PageParams, *, q: str | None, role: Role | None, status: UserStatus | None
    ) -> dict[str, Any]:
        after = cast(uuid.UUID, decode_cursor(page.cursor, [uuid.UUID])[0]) if page.cursor else None
        query = select(User).order_by(User.id.desc()).limit(page.limit + 1)
        if q and q.strip():
            pattern = _like(q.strip())
            query = query.where(
                or_(User.email.ilike(pattern, escape="\\"), User.full_name.ilike(pattern, escape="\\"))
            )
        if role is not None:
            query = query.where(User.role == role.value)
        if status is not None:
            query = query.where(User.status == status.value)
        if after is not None:
            query = query.where(User.id < after)
        async with self._sessions() as session:
            rows = (await session.scalars(query)).all()
        items, next_cursor, has_more = build_page(rows, limit=page.limit, cursor_key=lambda u: (u.id,))
        return {
            "items": [_out(u).model_dump(mode="json") for u in items],
            "next_cursor": next_cursor,
            "has_more": has_more,
        }

    async def change_role(
        self, actor: uuid.UUID, user_id: uuid.UUID, data: RoleChangeIn
    ) -> UserAdminOut:
        async with self._sessions() as session, session.begin():
            admins = await _lock_active_admins(session)
            user = await _target(session, user_id)
            if user.id == actor:
                raise ConflictError(
                    "You cannot change your own role. Ask another administrator.",
                    code="cannot_change_own_role",
                )
            if user.status == UserStatus.ANONYMIZED.value:
                raise ConflictError("This account has been anonymised.", code="account_anonymized")
            if user.role == data.role.value:
                raise ConflictError("That is already their role.", code="role_unchanged")
            if _is_last_active_admin(user, admins) and data.role is not Role.ADMIN:
                raise ConflictError(
                    "This is the last active administrator.", code="last_admin"
                )
            before = user.role
            user.role = data.role.value
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="users.role_changed",
                entity_type="user",
                entity_id=user.id,
                before={"role": before},
                after={"role": user.role, "reason": data.reason},
            )
            return _out(user)

    async def change_status(
        self, actor: uuid.UUID, user_id: uuid.UUID, data: StatusChangeIn
    ) -> UserAdminOut:
        """Suspend an active account or restore a suspended one. Nothing else is a staff decision:
        a pending account becomes active by its owner proving their email, and an anonymised one
        stays that way."""
        if data.status not in (UserStatus.ACTIVE, UserStatus.SUSPENDED):
            raise ConflictError(
                "Staff can only suspend an account or restore a suspended one.",
                code="status_not_changeable",
            )
        async with self._sessions() as session, session.begin():
            admins = await _lock_active_admins(session)
            user = await _target(session, user_id)
            if user.id == actor:
                raise ConflictError(
                    "You cannot suspend your own account.", code="cannot_suspend_self"
                )
            if user.status not in (UserStatus.ACTIVE.value, UserStatus.SUSPENDED.value):
                raise ConflictError(
                    "Only an active or suspended account can be changed here.",
                    code="status_not_changeable",
                )
            if user.status == data.status.value:
                raise ConflictError("It is already in that state.", code="status_unchanged")
            if data.status is UserStatus.SUSPENDED and _is_last_active_admin(user, admins):
                raise ConflictError("This is the last active administrator.", code="last_admin")
            before = user.status
            user.status = data.status.value
            if data.status is UserStatus.SUSPENDED:
                # The account is refused on its next request anyway; ending the sessions as well
                # means a refresh token cannot be used if the account is restored later.
                await session.execute(
                    update(AuthSession)
                    .where(AuthSession.user_id == user.id, AuthSession.revoked_at.is_(None))
                    .values(revoked_at=utcnow(), revoke_reason=RevokeReason.LOGOUT_ALL.value)
                )
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="users.suspended" if data.status is UserStatus.SUSPENDED else "users.reactivated",
                entity_type="user",
                entity_id=user.id,
                before={"status": before},
                after={"status": user.status, "reason": data.reason},
            )
            return _out(user)

    async def invite_staff(self, actor: uuid.UUID, data: StaffInviteIn) -> UserAdminOut:
        """Create a staff account and email its owner a link to set a password. Someone who already
        has an account is promoted with the role route instead, so a staff invitation never
        changes an existing person."""
        email = str(data.email).strip().lower()
        try:
            async with self._sessions() as session, session.begin():
                if await session.scalar(select(User.id).where(User.email == email)):
                    raise ConflictError(
                        "An account with this email already exists. Change its role instead.",
                        code="email_taken",
                    )
                user = User(id=uuid7(), email=email, full_name=data.full_name, role=data.role.value)
                session.add(user)
                await session.flush()
                await publish_event(
                    session,
                    event_type="identity.verification_email_requested",
                    aggregate_type="user",
                    aggregate_id=user.id,
                    payload={"user_id": str(user.id)},
                )
                await record_admin_action(
                    session,
                    actor_user_id=actor,
                    action="users.staff_invited",
                    entity_type="user",
                    entity_id=user.id,
                    after={"role": user.role},
                )
                return _out(user)
        except IntegrityError as exc:  # the same address invited twice at once
            if violation(exc).sqlstate == UNIQUE_VIOLATION:
                raise ConflictError(
                    "An account with this email already exists. Change its role instead.",
                    code="email_taken",
                ) from exc
            raise


async def _target(session: AsyncSession, user_id: uuid.UUID) -> User:
    user = await session.scalar(select(User).where(User.id == user_id).with_for_update())
    if user is None:
        raise NotFoundError("User not found.", code="user_not_found")
    return user


async def _lock_active_admins(session: AsyncSession) -> set[uuid.UUID]:
    """The active administrators, locked until the transaction ends, so two changes cannot both
    see "another administrator exists" and each remove one."""
    rows = await session.scalars(
        select(User.id)
        .where(User.role == Role.ADMIN.value, User.status == UserStatus.ACTIVE.value)
        .order_by(User.id)
        .with_for_update()
    )
    return set(rows.all())


def _is_last_active_admin(user: User, admins: set[uuid.UUID]) -> bool:
    return user.id in admins and len(admins) <= 1

