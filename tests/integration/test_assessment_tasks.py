"""The test-engine Celery tasks run for real (eagerly, through the worker's async runner): the
auto-submit sweeper and the attempt-submitted outbox consumer."""

import asyncio
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.modules.analytics.mistakes import apply_attempt
from app.modules.analytics.models import MistakeBookEntry
from app.modules.assessments.models import AnalyticsStatus, AttemptStatus, TestAttempt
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
    assert await _run(handle_attempt_submitted, str(event_id)) == "applied"
    assert await _run(handle_attempt_submitted, str(event_id)) == "duplicate"


async def _submit(
    client: AsyncClient, user: dict[str, Any], test_id: str, picks: dict[int, str]
) -> str:
    started = await start(client, user, test_id)
    await client.put(
        f"/api/v1/attempts/{started['attempt_id']}/answers",
        headers=bearer(user),
        json=answers(started, picks),
    )
    done = await client.post(
        f"/api/v1/attempts/{started['attempt_id']}/submit", headers=bearer(user)
    )
    assert done.status_code == 200, done.text
    return str(started["attempt_id"])


async def _event_for(session_factory: Sessions, attempt_id: str) -> str:
    async with session_factory() as session:
        event_id = await session.scalar(
            select(OutboxEvent.id).where(
                OutboxEvent.event_type == "assessments.attempt_submitted",
                OutboxEvent.aggregate_id == attempt_id,
            )
        )
    assert event_id is not None
    return str(event_id)


async def _mistakes(session_factory: Sessions) -> dict[str, tuple[Any, ...]]:
    async with session_factory() as session:
        rows = (await session.scalars(select(MistakeBookEntry))).all()
    return {
        str(r.question_id): (r.status, r.wrong_count, r.correct_streak, r.step, r.next_review_at)
        for r in rows
    }


@pytest.mark.usefixtures("worker_runtime")
async def test_wrong_answers_enter_the_mistake_book_and_revision_advances(
    client: AsyncClient,
    staff: dict[str, Any],
    student: dict[str, Any],
    session_factory: Sessions,
) -> None:
    await give_test_series_access(client, staff, student)
    test = await build_test(client, staff, session_factory)
    first = await _submit(client, student, test["id"], {1: CORRECT, 2: "A", 3: ""})
    assert (
        await _run(handle_attempt_submitted, await _event_for(session_factory, first)) == "applied"
    )

    book = await _mistakes(session_factory)
    assert len(book) == 1  # only the wrong answer; the correct and the skipped are not mistakes
    ((status, wrong, streak, step, due),) = book.values()
    assert (status, wrong, streak, step) == ("open", 1, 0, 0)
    assert due is not None
    async with session_factory() as session:
        attempt = await session.get(TestAttempt, uuid.UUID(first))
    assert attempt is not None
    assert attempt.analytics_status == AnalyticsStatus.DONE

    second = await _submit(client, student, test["id"], {1: CORRECT, 2: CORRECT})
    await _run(handle_attempt_submitted, await _event_for(session_factory, second))
    ((status, wrong, streak, step, _),) = (await _mistakes(session_factory)).values()
    assert (status, wrong, streak, step) == ("open", 1, 1, 1)


@pytest.mark.usefixtures("worker_runtime")
async def test_replaying_analytics_in_any_order_gives_identical_state(
    client: AsyncClient,
    staff: dict[str, Any],
    student: dict[str, Any],
    session_factory: Sessions,
) -> None:
    await give_test_series_access(client, staff, student)
    test = await build_test(client, staff, session_factory)
    attempts = [
        await _submit(client, student, test["id"], {1: "A", 2: "A"}),
        await _submit(client, student, test["id"], {1: CORRECT, 2: "A"}),
        await _submit(client, student, test["id"], {1: CORRECT, 2: CORRECT}),
    ]
    for attempt_id in attempts:
        await _run(handle_attempt_submitted, await _event_for(session_factory, attempt_id))
    before = await _mistakes(session_factory)
    assert len(before) == 2

    async with session_factory() as session, session.begin():
        await session.execute(text("DELETE FROM mistake_book"))
    for attempt_id in reversed(attempts):  # rebuilt from nothing, newest event first
        async with session_factory() as session, session.begin():
            await apply_attempt(session, uuid.UUID(attempt_id))
    assert await _mistakes(session_factory) == before


@pytest.mark.usefixtures("worker_runtime")
async def test_the_nightly_stats_task_builds_stats_and_the_consumer_writes_signals(
    client: AsyncClient,
    staff: dict[str, Any],
    student: dict[str, Any],
    session_factory: Sessions,
) -> None:
    from app.modules.analytics.models import AttemptAnswerSignal, QuestionStat
    from app.workers.tasks.analytics import refresh_question_stats_task

    await give_test_series_access(client, staff, student)
    test = await build_test(client, staff, session_factory)
    attempt_id = await _submit(client, student, test["id"], {1: CORRECT, 2: "A"})
    await _run(handle_attempt_submitted, await _event_for(session_factory, attempt_id))

    result = await _run(refresh_question_stats_task)
    assert result["refreshed"] == 2
    async with session_factory() as session:
        stats = (await session.scalars(select(QuestionStat))).all()
        signals = (await session.scalars(select(AttemptAnswerSignal))).all()
    assert len(stats) == 2
    assert {s.signal for s in signals} <= {
        "fast_correct",
        "slow_correct",
        "fast_wrong",
        "slow_wrong",
    }
    assert len(signals) == 2
