"""The real Celery task functions, run eagerly through the per-process async runner (the thin
wiring that Phase 0 only verified in Docker). Tasks run in a thread because the runner owns its
own event loop, exactly as it does inside a worker process."""

import asyncio
from collections.abc import Iterator

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.modules.identity.models import AuthToken
from app.platform.outbox import publish_event
from app.platform.outbox.models import OutboxEvent
from app.workers import runner
from app.workers.tasks import outbox as outbox_tasks
from app.workers.tasks.identity import send_verification_email
from app.workers.tasks.system import handle_ping_task
from tests.helpers import unique_email

Sessions = async_sessionmaker[AsyncSession]


@pytest.fixture
def worker_runtime(monkeypatch: pytest.MonkeyPatch, app_settings: Settings) -> Iterator[None]:
    monkeypatch.setattr(runner, "get_settings", lambda: app_settings)
    monkeypatch.setattr(runner, "_loop", None)
    monkeypatch.setattr(runner, "_resources", None)
    yield
    runner._dispose_on_shutdown()


async def _run(task: object, *args: str) -> object:
    return await asyncio.to_thread(lambda: task.apply(args=list(args)).get())  # type: ignore[attr-defined]


@pytest.mark.usefixtures("worker_runtime")
async def test_verification_email_task_runs_once_per_event(
    client: AsyncClient, session_factory: Sessions
) -> None:
    await client.post(
        "/api/v1/auth/register", json={"email": unique_email(), "full_name": "Worker Test"}
    )
    async with session_factory() as session:
        event_id = await session.scalar(
            select(OutboxEvent.id).where(
                OutboxEvent.event_type == "identity.verification_email_requested"
            )
        )
    assert event_id is not None

    assert await _run(send_verification_email, str(event_id)) == "sent"
    assert await _run(send_verification_email, str(event_id)) == "duplicate"  # redelivery
    async with session_factory() as session:
        tokens = await session.scalar(select(func.count()).select_from(AuthToken))
    assert tokens == 1


@pytest.mark.usefixtures("worker_runtime")
async def test_ping_task(session_factory: Sessions) -> None:
    async with session_factory() as session, session.begin():
        event_id = await publish_event(
            session, event_type="system.ping", aggregate_type="system", aggregate_id="t"
        )
    assert await _run(handle_ping_task, str(event_id)) is True
    assert await _run(handle_ping_task, str(event_id)) is False


@pytest.mark.usefixtures("worker_runtime")
async def test_relay_and_purge_tasks(
    monkeypatch: pytest.MonkeyPatch, session_factory: Sessions
) -> None:
    dispatched: list[str] = []
    # Record instead of publishing, so the test never touches the dev stack's broker.
    monkeypatch.setattr(
        outbox_tasks, "_dispatch_to_celery", lambda route, event_id: dispatched.append(route.task)
    )
    async with session_factory() as session, session.begin():
        await publish_event(
            session, event_type="system.ping", aggregate_type="system", aggregate_id="r"
        )
    stats = await _run(outbox_tasks.relay_outbox)
    assert stats == {"claimed": 1, "dispatched": 1, "retried": 0, "failed": 0}
    assert dispatched == ["system.handle_ping"]
    assert await _run(outbox_tasks.purge_outbox) == {"events": 0, "receipts": 0}
