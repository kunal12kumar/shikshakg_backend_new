"""Authentication and role dependencies for every protected route (plan §9).

`get_current_user` verifies the access token, rejects revoked sessions, and reloads the user
from PostgreSQL so a suspended account or a changed role takes effect immediately. It uses its
own short-lived database session: route handlers never hold a connection open for the whole
request just because they are authenticated.
"""

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated

import structlog
from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.requests import Request

from app.core.errors import AuthenticationError, PermissionDeniedError
from app.core.security import InvalidAccessTokenError
from app.modules.identity.models import Role, User, UserStatus
from app.modules.identity.service import IdentityService

_bearer = HTTPBearer(auto_error=False)
_UNAUTHENTICATED_HEADERS = {"WWW-Authenticate": "Bearer"}


@dataclass(frozen=True, slots=True)
class CurrentUser:
    user: User
    session_id: uuid.UUID

    @property
    def id(self) -> uuid.UUID:
        return self.user.id


def get_identity_service(request: Request) -> IdentityService:
    service: IdentityService = request.app.state.identity
    return service


IdentityDep = Annotated[IdentityService, Depends(get_identity_service)]


async def get_current_user(
    request: Request,
    identity: IdentityDep,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> CurrentUser:
    if credentials is None:
        raise AuthenticationError(headers=_UNAUTHENTICATED_HEADERS)
    try:
        claims = identity.access_tokens.decode(credentials.credentials)
    except InvalidAccessTokenError as exc:
        raise AuthenticationError(
            "Your session has expired. Sign in again.",
            code="invalid_access_token",
            headers=_UNAUTHENTICATED_HEADERS,
        ) from exc
    if await identity.revocations.is_revoked(claims.session_id):
        raise AuthenticationError(
            "You've been signed out. Sign in again.",
            code="session_revoked",
            headers=_UNAUTHENTICATED_HEADERS,
        )
    async with request.app.state.session_factory() as session:
        user = await session.get(User, claims.user_id)
    if user is None or user.status != UserStatus.ACTIVE:
        raise AuthenticationError(
            "This account isn't available.",
            code="account_unavailable",
            headers=_UNAUTHENTICATED_HEADERS,
        )
    structlog.contextvars.bind_contextvars(user_id=str(user.id))
    return CurrentUser(user=user, session_id=claims.session_id)


CurrentUserDep = Annotated[CurrentUser, Depends(get_current_user)]


def require_roles(*roles: Role) -> Callable[[CurrentUser], Awaitable[CurrentUser]]:
    allowed = {role.value for role in roles}

    async def dependency(current: CurrentUserDep) -> CurrentUser:
        # The role comes from the database row loaded above, never from the token claim.
        if current.user.role not in allowed:
            raise PermissionDeniedError()
        return current

    return dependency


StaffDep = Annotated[CurrentUser, Depends(require_roles(Role.ADMIN, Role.CONTENT_EDITOR))]
AdminDep = Annotated[CurrentUser, Depends(require_roles(Role.ADMIN))]
