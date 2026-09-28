"""Async engine and session factories.

Pools are sized per process role (plan §7.5). Every connection sets a statement timeout, an
idle-in-transaction timeout and UTC as its session time zone.
"""

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from starlette.requests import Request

from app.core.config import ProcessRole, Settings


def create_engine(settings: Settings, role: ProcessRole | None = None) -> AsyncEngine:
    role = role or settings.PROCESS_ROLE
    if role is ProcessRole.WORKER:
        pool_size = settings.WORKER_DB_POOL_SIZE
        max_overflow = settings.WORKER_DB_MAX_OVERFLOW
        statement_timeout = settings.WORKER_DB_STATEMENT_TIMEOUT_MS
    else:
        pool_size = settings.API_DB_POOL_SIZE
        max_overflow = settings.API_DB_MAX_OVERFLOW
        statement_timeout = settings.API_DB_STATEMENT_TIMEOUT_MS
    options = (
        f"-c statement_timeout={statement_timeout} "
        f"-c idle_in_transaction_session_timeout={settings.DB_IDLE_IN_TRANSACTION_TIMEOUT_MS} "
        "-c timezone=UTC"
    )
    return create_async_engine(
        settings.DATABASE_URL.get_secret_value(),
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_timeout=settings.DB_POOL_TIMEOUT_SECONDS,
        pool_recycle=settings.DB_POOL_RECYCLE_SECONDS,
        pool_pre_ping=True,
        connect_args={"options": options, "application_name": f"shikshag-{role.value}"},
    )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    """Request-scoped session. Services own the transaction boundary: `async with session.begin()`."""
    factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with factory() as session:
        yield session


SessionDep = Annotated[AsyncSession, Depends(get_session)]
