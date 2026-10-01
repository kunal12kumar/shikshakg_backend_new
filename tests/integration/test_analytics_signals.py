"""Time quadrants and nightly question stats against real PostgreSQL."""

import uuid
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.analytics import signals
from app.modules.analytics.models import AttemptAnswerSignal, QuestionStat, QuestionStatsDirty
from app.modules.analytics.stats import claim_dirty, mark_dirty, refresh_question_stats
from app.modules.assessments.models import AttemptAnswer
from tests.assessment_helpers import CORRECT, answers, build_test, give_test_series_access, start
from tests.helpers import bearer

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")


async def submit(
    client: AsyncClient, user: dict[str, Any], test_id: str, picks: dict[int, str]
) -> tuple[uuid.UUID, dict[int, uuid.UUID]]:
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
    by_position = {q["position"]: uuid.UUID(q["question_id"]) for q in started["questions"]}
    return uuid.UUID(started["attempt_id"]), by_position


async def set_times(sessions: Sessions, attempt_id: uuid.UUID, times: dict[uuid.UUID, int]) -> None:
    async with sessions() as session, session.begin():
        for question_id, ms in times.items():
            await session.execute(
                update(AttemptAnswer)
                .where(
                    AttemptAnswer.attempt_id == attempt_id, AttemptAnswer.question_id == question_id
                )
                .values(time_spent_ms=ms)
            )


async def apply(sessions: Sessions, attempt_id: uuid.UUID) -> int:
    async with sessions() as session, session.begin():
        return await signals.apply_attempt(session, attempt_id, min_attempts=30)


async def signal_rows(
    sessions: Sessions, attempt_id: uuid.UUID
) -> dict[uuid.UUID, AttemptAnswerSignal]:
    async with sessions() as session:
        rows = await session.scalars(
            select(AttemptAnswerSignal).where(AttemptAnswerSignal.attempt_id == attempt_id)
        )
    return {r.question_id: r for r in rows}


@pytest.fixture
async def scene(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], session_factory: Sessions
) -> dict[str, Any]:
    await give_test_series_access(client, staff, student)
    test = await build_test(client, staff, session_factory)
    return {"test_id": test["id"], "student": student, "staff": staff}


async def test_quadrants_are_written_against_the_blueprint_time_and_skipped_answers_get_none(
    client: AsyncClient, scene: dict[str, Any], session_factory: Sessions
) -> None:
    attempt_id, q = await submit(
        client, scene["student"], scene["test_id"], {1: CORRECT, 2: "A", 3: ""}
    )
    await set_times(session_factory, attempt_id, {q[1]: 1, q[2]: 10_000_000})
    assert await apply(session_factory, attempt_id) == 2
    rows = await signal_rows(session_factory, attempt_id)
    assert set(rows) == {q[1], q[2]}  # the skipped question has no signal
    assert rows[q[1]].signal == "fast_correct"
    assert rows[q[2]].signal == "slow_wrong"
    assert rows[q[1]].benchmark_source == "blueprint"
    assert rows[q[1]].benchmark_ms > 0


async def test_a_replay_changes_nothing_even_after_the_statistics_move(
    client: AsyncClient, scene: dict[str, Any], session_factory: Sessions
) -> None:
    attempt_id, q = await submit(client, scene["student"], scene["test_id"], {1: CORRECT})
    await set_times(session_factory, attempt_id, {q[1]: 5_000})
    await apply(session_factory, attempt_id)
    before = (await signal_rows(session_factory, attempt_id))[q[1]]

    async with session_factory() as session, session.begin():  # now everyone else is much faster
        session.add(
            QuestionStat(
                question_id=q[1],
                attempts=100,
                correct=90,
                correct_rate=Decimal("0.9"),
                p50_time_ms=100,
            )
        )
    assert await apply(session_factory, attempt_id) == 0
    after = (await signal_rows(session_factory, attempt_id))[q[1]]
    assert (after.signal, after.benchmark_ms, after.benchmark_source) == (
        before.signal,
        before.benchmark_ms,
        before.benchmark_source,
    )


async def test_the_population_median_is_the_benchmark_once_there_is_enough_data(
    client: AsyncClient, scene: dict[str, Any], session_factory: Sessions
) -> None:
    attempt_id, q = await submit(client, scene["student"], scene["test_id"], {1: CORRECT})
    await set_times(session_factory, attempt_id, {q[1]: 5_000})
    async with session_factory() as session, session.begin():
        session.add(
            QuestionStat(
                question_id=q[1],
                attempts=40,
                correct=30,
                correct_rate=Decimal("0.75"),
                p50_time_ms=2_000,
            )
        )
    await apply(session_factory, attempt_id)
    row = (await signal_rows(session_factory, attempt_id))[q[1]]
    assert (row.benchmark_source, row.benchmark_ms, row.signal) == (
        "population",
        2_000,
        "slow_correct",
    )


async def test_question_stats_are_recomputed_idempotently_and_flag_hard_questions(
    client: AsyncClient, scene: dict[str, Any], session_factory: Sessions
) -> None:
    attempts = []
    for picks in ({1: "A", 2: CORRECT}, {1: "B", 2: CORRECT}, {1: CORRECT, 2: "A"}):
        attempt_id, q = await submit(client, scene["student"], scene["test_id"], picks)
        await set_times(session_factory, attempt_id, {q[1]: 4_000, q[2]: 2_000})
        attempts.append((attempt_id, q))
    q1, q2 = attempts[0][1][1], attempts[0][1][2]
    kw = {
        "min_attempts": 3,
        "suspicious_min_attempts": 3,
        "suspicious_max_correct_rate": Decimal("0.5"),
    }

    for _ in range(2):  # twice: the second pass must land on the same rows
        for attempt_id, _q in attempts:  # the analytics consumer marks what it graded
            async with session_factory() as session, session.begin():
                await mark_dirty(session, attempt_id)
        async with session_factory() as session, session.begin():
            claimed = await claim_dirty(session, limit=100)
            assert {q1, q2} <= set(claimed)
            await refresh_question_stats(session, claimed, **kw)
        async with session_factory() as session:
            stats = {s.question_id: s for s in await session.scalars(select(QuestionStat))}
            assert not (await session.scalars(select(QuestionStatsDirty))).all()  # drained
        assert (stats[q1].attempts, stats[q1].correct, stats[q1].correct_rate) == (
            3,
            1,
            Decimal("0.3333"),
        )
        assert stats[q1].p50_time_ms == 4_000
        assert stats[q1].empirical_difficulty == Decimal("0.6667")
        assert stats[q1].suspicious  # 1 of 3 is under the 0.5 bar used here
        assert (stats[q2].correct, stats[q2].suspicious) == (2, False)


async def test_a_failed_pass_puts_its_claimed_questions_back_and_workers_do_not_overlap(
    client: AsyncClient, scene: dict[str, Any], session_factory: Sessions
) -> None:
    attempt_id, q = await submit(client, scene["student"], scene["test_id"], {1: CORRECT, 2: "A"})
    async with session_factory() as session, session.begin():
        assert await mark_dirty(session, attempt_id) == 2
        assert await mark_dirty(session, attempt_id) == 0  # idempotent

    async def crashing_pass() -> None:
        async with session_factory() as session, session.begin():
            assert len(await claim_dirty(session, limit=10)) == 2
            raise RuntimeError("crash mid-pass")

    with pytest.raises(RuntimeError, match="crash"):
        await crashing_pass()
    async with session_factory() as session:
        assert len((await session.scalars(select(QuestionStatsDirty))).all()) == 2

    # Two workers claiming at once split the work: SKIP LOCKED means no id goes to both.
    async with session_factory() as first, first.begin():
        mine = await claim_dirty(first, limit=1)
        async with session_factory() as second, second.begin():
            theirs = await claim_dirty(second, limit=10)
    assert len(mine) == 1
    assert len(theirs) == 1
    assert set(mine).isdisjoint(theirs)
    assert set(mine) | set(theirs) == {q[1], q[2]}


async def test_signals_endpoint_is_private_and_waits_for_a_submitted_attempt(
    client: AsyncClient, scene: dict[str, Any], session_factory: Sessions
) -> None:
    student, staff = scene["student"], scene["staff"]
    started = await start(client, student, scene["test_id"])
    url = f"/api/v1/analytics/attempts/{started['attempt_id']}/signals"
    assert (await client.get(url)).status_code == 401
    running = await client.get(url, headers=bearer(student))
    assert (running.status_code, running.json()["error"]["code"]) == (409, "attempt_in_progress")

    await client.post(f"/api/v1/attempts/{started['attempt_id']}/submit", headers=bearer(student))
    pending = (await client.get(url, headers=bearer(student))).json()
    assert pending["ready"] is False

    await apply(session_factory, uuid.UUID(started["attempt_id"]))
    assert (await client.get(url, headers=bearer(staff))).status_code == 404  # not their attempt
    stranger = f"/api/v1/analytics/attempts/{uuid.uuid4()}/signals"
    assert (await client.get(stranger, headers=bearer(student))).status_code == 404


async def test_suspicious_questions_are_staff_only(
    client: AsyncClient, scene: dict[str, Any]
) -> None:
    url = "/api/v1/admin/analytics/suspicious-questions"
    assert (await client.get(url, headers=bearer(scene["student"]))).status_code == 403
    assert (await client.get(url, headers=bearer(scene["staff"]))).json() == []
