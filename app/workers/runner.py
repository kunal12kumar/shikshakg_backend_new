"""Runs async service code inside Celery's synchronous tasks (plan A5).

Each worker process owns one event loop and one async engine, both created lazily after the
prefork fork (connections must never be shared across processes) and reused for every task
the process runs.
"""

import asyncio
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from celery.signals import worker_process_init, worker_process_shutdown
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import ProcessRole, Settings, get_settings
from app.db.session import create_engine, create_session_factory
from app.platform.email import EmailSender, create_email_sender
from app.platform.push import PushSender, create_push_sender_safely


@dataclass(frozen=True, slots=True)
class WorkerResources:
    settings: Settings
    engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]
    email_sender: EmailSender
    push_sender: PushSender


_loop: asyncio.AbstractEventLoop | None = None
_resources: WorkerResources | None = None


def _get_loop() -> asyncio.AbstractEventLoop:
    global _loop
    if _loop is None or _loop.is_closed():
        # psycopg's async mode needs a selector loop; Windows defaults to Proactor. Workers run
        # on Linux in practice, but tests exercise tasks on developer machines too.
        _loop = asyncio.SelectorEventLoop() if sys.platform == "win32" else asyncio.new_event_loop()
        asyncio.set_event_loop(_loop)
    return _loop


def _get_resources() -> WorkerResources:
    global _resources
    if _resources is None:
        settings = get_settings()
        engine = create_engine(settings, role=ProcessRole.WORKER)
        _resources = WorkerResources(
            settings,
            engine,
            create_session_factory(engine),
            create_email_sender(settings),
            create_push_sender_safely(settings),
        )
    return _resources


def run_async[T](job: Callable[[WorkerResources], Awaitable[T]]) -> T:
    loop = _get_loop()
    resources = _get_resources()
    return loop.run_until_complete(job(resources))


@worker_process_init.connect
def _reset_after_fork(**_kwargs: object) -> None:
    global _loop, _resources
    _loop = None
    _resources = None


@worker_process_shutdown.connect
def _dispose_on_shutdown(**_kwargs: object) -> None:
    global _resources
    if _resources is not None and _loop is not None and not _loop.is_closed():
        _loop.run_until_complete(_resources.engine.dispose())
        _loop.close()
    _resources = None
