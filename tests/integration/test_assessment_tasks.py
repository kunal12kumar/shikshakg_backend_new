"""The test-engine Celery tasks run for real (eagerly, through the worker's async runner): the
auto-submit sweeper and the attempt-submitted outbox consumer."""

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.modules.assessments.models import AttemptStatus, TestAttempt
from app.platform.outbox.models import OutboxEvent
from app.workers import runner
from app.workers.tasks.assessments import auto_submit_expired, handle_attempt_submitted
from tests.assessment_helpers import CORRECT, answers, build_test, give_test_series_access, start
from tests.helpers import bearer

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")


@pytest.fixture
def worker_runtime(monkeypatch: pytest.MonkeyPatch, app_settings: Settings) -> Iterator[None]:
    monkeypatch.setattr(runner, "get_settings", lambda: app_settings)
    monkeypatch.setattr(runner, "_loop", None)
    monkeypatch.setattr(runner, "_resources", None)
    yield
    runner._dispose_on_shutdown()


async def _run(task: object, *args: str) -> Any:
    return await asyncio.to_thread(lambda: task.apply(args=list(args)).get())  # type: ignore[attr-defined]


@pytest.mark.usefixtures("worker_runtime")
async def test_the_sweeper_task_auto_submits_only_expired_attempts(
    client: AsyncClient,
    staff: dict[str, Any],
    student: dict[str, Any],
    session_factory: Sessions,
) -> None:
    await give_test_series_access(client, staff, student)
    test = await build_test(client, staff, session_factory)
    attempt = await start(client, student, test["id"])
    await client.put(
        f"/api/v1/attempts/{attempt['attempt_id']}/answers",
        headers=bearer(student),
        json=answers(attempt, {1: CORRECT}),
    )

    assert await _run(auto_submit_expired) == {"found": 0, "closed": 0}

    async with session_factory() as session, session.begin():
        await session.execute(
            text(
                "UPDATE test_attempts SET started_at = now() - interval '2 hours', "
                "deadline_at = now() - interval '1 hour'"
            )
        )
    assert await _run(auto_submit_expired) == {"found": 1, "closed": 1}
    assert await _run(auto_submit_expired) == {"found": 0, "closed": 0}

    async with session_factory() as session:
        row = await session.scalar(select(TestAttempt))
    assert row is not None
    assert row.status == AttemptStatus.AUTO_SUBMITTED
    assert row.correct == 1


@pytest.mark.usefixtures("worker_runtime")
async def test_the_attempt_submitted_consumer_is_idempotent(
    client: AsyncClient,
    staff: dict[str, Any],
    student: dict[str, Any],
    session_factory: Sessions,
) -> None:
    await give_test_series_access(client, staff, student)
    test = await build_test(client, staff, session_factory)
    attempt = await start(client, student, test["id"])
    await client.post(f"/api/v1/attempts/{attempt['attempt_id']}/submit", headers=bearer(student))
    async with session_factory() as session:
        event_id = await session.scalar(
            select(OutboxEvent.id).where(OutboxEvent.event_type == "assessments.attempt_submitted")
        )
    assert event_id is not None
    assert await _run(handle_attempt_submitted, str(event_id)) == "recorded"
    assert await _run(handle_attempt_submitted, str(event_id)) == "duplicate"
