"""Phase 7 hardening: the whole analytics layer can be wiped and replayed to the identical state,
a failing step leaves nothing half-written, concurrent processing neither deadlocks nor diverges,
and the sweep recovers attempts whose event never arrived."""

import asyncio
import random
import uuid
from collections.abc import Iterator
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.time import utcnow
from app.modules.analytics import pipeline
from app.modules.analytics.models import (
    AttemptAnswerSignal,
    MistakeBookEntry,
    QuestionStat,
    UserTopicMastery,
)
from app.modules.analytics.pipeline import AnalyticsConfig, process_attempt
from app.modules.analytics.stats import claim_dirty, refresh_question_stats
from app.modules.assessments.models import AnalyticsStatus, TestAttempt
from app.workers import runner
from app.workers.tasks.analytics import sweep_pending
from tests.assessment_helpers import CORRECT, answers, build_test, give_test_series_access, start
from tests.helpers import bearer

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")

PICKS = [
    {1: "A", 2: "A", 3: CORRECT, 4: "B"},
    {1: CORRECT, 2: "A", 3: "A", 4: CORRECT, 5: "C"},
    {1: CORRECT, 2: CORRECT, 3: CORRECT, 4: "A"},
    {1: "A", 5: CORRECT, 6: "D"},
]


@pytest.fixture
def worker_runtime(monkeypatch: pytest.MonkeyPatch, app_settings: Settings) -> Iterator[None]:
    monkeypatch.setattr(runner, "get_settings", lambda: app_settings)
    monkeypatch.setattr(runner, "_loop", None)
    monkeypatch.setattr(runner, "_resources", None)
    yield
    runner._dispose_on_shutdown()


@pytest.fixture
def config(app_settings: Settings) -> AnalyticsConfig:
    return AnalyticsConfig.from_settings(app_settings)


async def submit(
    client: AsyncClient, user: dict[str, Any], test_id: str, picks: dict[int, str]
) -> uuid.UUID:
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
    return uuid.UUID(started["attempt_id"])


@pytest.fixture
async def attempts(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], session_factory: Sessions
) -> list[uuid.UUID]:
    await give_test_series_access(client, staff, student)
    test = await build_test(client, staff, session_factory)
    return [await submit(client, student, test["id"], picks) for picks in PICKS]


async def run_all(sessions: Sessions, ids: list[uuid.UUID], config: AnalyticsConfig) -> None:
    for attempt_id in ids:
        async with sessions() as session, session.begin():
            await process_attempt(session, attempt_id, config)


async def snapshot(sessions: Sessions) -> dict[str, Any]:
    """Every derived row, minus bookkeeping timestamps."""
    async with sessions() as session:
        book = (await session.scalars(select(MistakeBookEntry))).all()
        mastery = (await session.scalars(select(UserTopicMastery))).all()
        sigs = (await session.scalars(select(AttemptAnswerSignal))).all()
        stats = (await session.scalars(select(QuestionStat))).all()
    return {
        "book": sorted(
            (
                str(r.question_id),
                r.status,
                r.wrong_count,
                r.correct_streak,
                r.step,
                r.next_review_at,
                r.resolved_at,
                str(r.last_attempt_id),
            )
            for r in book
        ),
        "mastery": sorted(
            (
                str(r.topic_id),
                r.weighted_right,
                r.weighted_total,
                r.attempted,
                r.correct,
                r.last_answered_at,
                r.half_life_days,
            )
            for r in mastery
        ),
        "signals": sorted(
            (
                str(r.attempt_id),
                str(r.question_id),
                r.signal,
                r.error_class,
                r.benchmark_ms,
                r.benchmark_source,
            )
            for r in sigs
        ),
        "stats": sorted(
            (
                str(r.question_id),
                r.attempts,
                r.correct,
                r.correct_rate,
                r.p50_time_ms,
                r.p90_time_ms,
                r.suspicious,
            )
            for r in stats
        ),
    }


async def wipe(sessions: Sessions) -> None:
    async with sessions() as session, session.begin():
        for table in (
            "mistake_book",
            "user_topic_mastery",
            "attempt_answer_signals",
            "question_stats",
            "question_stats_dirty",
        ):
            await session.execute(text(f"DELETE FROM {table}"))  # noqa: S608 - fixed names
        await session.execute(update(TestAttempt).values(analytics_status=AnalyticsStatus.PENDING))


async def refresh_stats(sessions: Sessions) -> None:
    async with sessions() as session, session.begin():
        ids = await claim_dirty(session, limit=1000)
        await refresh_question_stats(
            session,
            ids,
            min_attempts=3,
            suspicious_min_attempts=3,
            suspicious_max_correct_rate=Decimal("0.5"),
        )


async def test_wiping_everything_and_replaying_in_any_order_gives_identical_state(
    attempts: list[uuid.UUID], session_factory: Sessions, config: AnalyticsConfig
) -> None:
    await run_all(session_factory, attempts, config)
    await refresh_stats(session_factory)
    before = await snapshot(session_factory)
    assert before["book"]
    assert before["mastery"]
    assert before["signals"]
    assert before["stats"]

    for seed in (1, 2):
        await wipe(session_factory)
        order = attempts * 2  # every attempt twice, as a redelivery would
        random.Random(seed).shuffle(order)
        await run_all(session_factory, order, config)
        await refresh_stats(session_factory)
        assert await snapshot(session_factory) == before, f"replay with seed {seed} diverged"

    async with session_factory() as session:
        statuses = set(await session.scalars(select(TestAttempt.analytics_status)))
    assert statuses == {AnalyticsStatus.DONE}


async def test_a_failing_step_leaves_nothing_half_written_and_the_attempt_pending(
    attempts: list[uuid.UUID],
    session_factory: Sessions,
    config: AnalyticsConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def boom(*_: Any, **__: Any) -> int:
        raise RuntimeError("mastery exploded")

    monkeypatch.setattr(pipeline.mastery, "apply_attempt", boom)
    with pytest.raises(RuntimeError, match="mastery exploded"):
        async with session_factory() as session, session.begin():
            await process_attempt(session, attempts[0], config)

    snap = await snapshot(session_factory)
    assert not any(snap.values())  # the mistake book and signals written first were rolled back
    async with session_factory() as session:
        attempt = await session.get(TestAttempt, attempts[0])
    assert attempt is not None
    assert attempt.analytics_status == AnalyticsStatus.PENDING

    monkeypatch.undo()
    await run_all(session_factory, [attempts[0]], config)  # a retry then succeeds
    assert (await snapshot(session_factory))["book"]


async def test_concurrent_and_repeated_processing_neither_deadlocks_nor_diverges(
    attempts: list[uuid.UUID], session_factory: Sessions, config: AnalyticsConfig
) -> None:
    await run_all(session_factory, attempts, config)
    sequential = await snapshot(session_factory)
    await wipe(session_factory)

    async def one(attempt_id: uuid.UUID) -> None:
        async with session_factory() as session, session.begin():
            await process_attempt(session, attempt_id, config)

    await asyncio.gather(*(one(a) for a in attempts * 4))  # 16 overlapping runs, 4 per attempt
    assert await snapshot(session_factory) == sequential


async def test_the_sweep_recovers_old_pending_attempts_and_leaves_fresh_ones(
    attempts: list[uuid.UUID], session_factory: Sessions, worker_runtime: None
) -> None:
    old, fresh = attempts[:3], attempts[3]
    async with session_factory() as session, session.begin():
        await session.execute(
            update(TestAttempt)
            .where(TestAttempt.id.in_(old))
            .values(submitted_at=utcnow() - timedelta(hours=2))
        )
    result = await asyncio.to_thread(lambda: sweep_pending.apply().get())
    assert result == {"found": 3, "processed": 3, "failed": 0}

    async with session_factory() as session:
        status = {a.id: a.analytics_status for a in await session.scalars(select(TestAttempt))}
    assert [status[a] for a in old] == [AnalyticsStatus.DONE] * 3
    assert (
        status[fresh] == AnalyticsStatus.PENDING
    )  # inside the grace period: the event path owns it
    assert (await asyncio.to_thread(lambda: sweep_pending.apply().get()))["found"] == 0
