"""Streak and daily goal (Phase 16) over HTTP and against real attempts: the goal's range and
default, what counts toward a day (submitted and auto-submitted tests, the student's own, India
days), and that a streak is worked out from what happened rather than stored."""

import uuid
from datetime import UTC, date, datetime, time, timedelta, timezone
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.time import utcnow
from app.modules.assessments.models import TestAttempt
from app.modules.examevents.service import today_ist
from app.modules.identity.models import User
from tests.assessment_helpers import answers, build_test, give_test_series_access, start
from tests.helpers import bearer

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")

STREAK = "/api/v1/users/me/streak"
GOAL = "/api/v1/users/me/daily-goal"
IST = timezone(timedelta(hours=5, minutes=30))


async def user_id(sessions: Sessions, user: dict[str, Any]) -> uuid.UUID:
    async with sessions() as session:
        found = await session.scalar(select(User.id).where(User.email == user["user"]["email"]))
    assert found is not None
    return found


@pytest.fixture
async def learner(client: AsyncClient, staff: dict[str, Any], student: dict[str, Any]) -> dict[str, Any]:
    await give_test_series_access(client, staff, student)
    return student


async def submitted_attempt(
    client: AsyncClient, learner: dict[str, Any], test_id: str, answered: int
) -> dict[str, Any]:
    attempt = await start(client, learner, test_id)
    picks = {n: "A" for n in range(1, answered + 1)}
    saved = await client.put(
        f"/api/v1/attempts/{attempt['attempt_id']}/answers",
        headers=bearer(learner),
        json=answers(attempt, picks),
    )
    assert saved.status_code == 200, saved.text
    done = await client.post(f"/api/v1/attempts/{attempt['attempt_id']}/submit", headers=bearer(learner))
    assert done.status_code == 200, done.text
    return attempt


async def clone_attempt(
    sessions: Sessions, attempt_id: str, *, number: int, submitted_at: datetime, status: str = "submitted"
) -> None:
    """Another finished attempt of the same test, submitted at a chosen moment."""
    async with sessions() as session, session.begin():
        source = await session.get(TestAttempt, uuid.UUID(attempt_id))
        assert source is not None
        values = {c.key: getattr(source, c.key) for c in TestAttempt.__table__.columns}
        values.update(
            id=uuid.uuid4(),
            attempt_no=number,
            submitted_at=submitted_at,
            status=status,
            started_at=submitted_at - timedelta(minutes=30),
            deadline_at=submitted_at + timedelta(minutes=30),
        )
        session.add(TestAttempt(**values))


# ── the goal ────────────────────────────────────────────────────────────────────────────────────


async def test_the_goal_defaults_to_ten_and_can_be_changed_within_range(
    client: AsyncClient, student: dict[str, Any]
) -> None:
    first = (await client.get(GOAL, headers=bearer(student))).json()
    assert first == {"target": 10, "unit": "questions", "is_default": True}

    saved = await client.put(GOAL, headers=bearer(student), json={"target": 25, "unit": "questions"})
    assert saved.status_code == 200 and saved.json() == {"target": 25, "unit": "questions", "is_default": False}
    assert (await client.get(GOAL, headers=bearer(student))).json()["target"] == 25
    again = await client.put(GOAL, headers=bearer(student), json={"target": 1})  # unit defaults
    assert again.json()["target"] == 1

    for bad in ({"target": 0}, {"target": 501}, {"target": 5, "unit": "minutes"}, {}, {"target": "ten"}):
        refused = await client.put(GOAL, headers=bearer(student), json=bad)
        assert refused.status_code == 422, bad
    assert (await client.get(GOAL, headers=bearer(student))).json()["target"] == 1


async def test_each_students_goal_is_their_own(
    client: AsyncClient, student: dict[str, Any], staff: dict[str, Any]
) -> None:
    await client.put(GOAL, headers=bearer(student), json={"target": 40})
    assert (await client.get(GOAL, headers=bearer(staff))).json()["target"] == 10


async def test_streak_and_goal_routes_need_a_signed_in_user_and_are_never_cached(
    client: AsyncClient, student: dict[str, Any]
) -> None:
    for method, path in (("GET", STREAK), ("GET", GOAL), ("PUT", GOAL)):
        assert (await client.request(method, path, json={"target": 5})).status_code == 401
    for path in (STREAK, GOAL):
        assert (await client.get(path, headers=bearer(student))).headers["Cache-Control"] == "private, no-store"


# ── the streak ──────────────────────────────────────────────────────────────────────────────────


async def test_a_student_with_no_tests_has_an_empty_week(client: AsyncClient, student: dict[str, Any]) -> None:
    body = (await client.get(STREAK, headers=bearer(student))).json()
    assert (body["current_streak"], body["longest_streak"]) == (0, 0)
    assert body["today"] == {"done": 0, "target": 10, "unit": "questions"}
    assert len(body["last_7_days"]) == 7
    assert body["last_7_days"][-1]["date"] == today_ist().isoformat()
    assert all(d["active"] is False and d["count"] == 0 for d in body["last_7_days"])


async def test_answers_in_a_submitted_test_count_toward_today(
    client: AsyncClient, staff: dict[str, Any], learner: dict[str, Any], session_factory: Sessions
) -> None:
    test_row = await build_test(client, staff, session_factory)
    await client.put(GOAL, headers=bearer(learner), json={"target": 3})
    assert (await client.get(STREAK, headers=bearer(learner))).json()["today"]["done"] == 0

    await submitted_attempt(client, learner, test_row["id"], answered=4)
    body = (await client.get(STREAK, headers=bearer(learner))).json()
    assert body["today"] == {"done": 4, "target": 3, "unit": "questions"}
    assert (body["current_streak"], body["longest_streak"]) == (1, 1)
    assert body["last_7_days"][-1] == {"date": today_ist().isoformat(), "active": True, "count": 4}

    # A higher goal makes the same day fall short, with no stored streak to correct.
    await client.put(GOAL, headers=bearer(learner), json={"target": 5})
    again = (await client.get(STREAK, headers=bearer(learner))).json()
    assert (again["current_streak"], again["today"]["done"]) == (0, 4)


async def test_a_run_of_days_builds_the_streak_and_a_gap_ends_it(
    client: AsyncClient,
    app: FastAPI,
    staff: dict[str, Any],
    learner: dict[str, Any],
    session_factory: Sessions,
) -> None:
    test_row = await build_test(client, staff, session_factory)
    first = await submitted_attempt(client, learner, test_row["id"], answered=4)
    await client.put(GOAL, headers=bearer(learner), json={"target": 4})
    today = today_ist()

    def noon(offset: int) -> datetime:
        return datetime.combine(today - timedelta(days=offset), time(12, 0), tzinfo=IST).astimezone(UTC)

    # The first attempt moves to three days ago; clones fill yesterday and the day before, skip the
    # day before that, and add one more far back.
    async with session_factory() as session, session.begin():
        await session.execute(
            update(TestAttempt).where(TestAttempt.id == uuid.UUID(first["attempt_id"])).values(submitted_at=noon(3))
        )
    await clone_attempt(session_factory, first["attempt_id"], number=2, submitted_at=noon(1))
    await clone_attempt(session_factory, first["attempt_id"], number=3, submitted_at=noon(2))
    for number, back in ((4, 5), (5, 6), (6, 7), (7, 8)):  # an older run of four, split from the recent one by day 4
        await clone_attempt(session_factory, first["attempt_id"], number=number, submitted_at=noon(back))

    body = (await client.get(STREAK, headers=bearer(learner))).json()
    # Today has nothing yet, which does not break the run: yesterday, 2 and 3 days ago, then a gap.
    # The older run of four is longer than the current run of three.
    assert body["current_streak"] == 3
    assert body["longest_streak"] == 4
    days = {d["date"]: d for d in body["last_7_days"]}
    assert days[(today - timedelta(days=4)).isoformat()]["active"] is False
    assert days[(today - timedelta(days=3)).isoformat()]["active"] is True
    assert days[today.isoformat()]["count"] == 0


async def test_only_finished_attempts_of_this_student_count(
    client: AsyncClient,
    staff: dict[str, Any],
    learner: dict[str, Any],
    session_factory: Sessions,
) -> None:
    test_row = await build_test(client, staff, session_factory)
    first = await submitted_attempt(client, learner, test_row["id"], answered=4)
    now = utcnow()
    await clone_attempt(session_factory, first["attempt_id"], number=2, submitted_at=now, status="auto_submitted")
    await clone_attempt(session_factory, first["attempt_id"], number=3, submitted_at=now, status="abandoned")
    body = (await client.get(STREAK, headers=bearer(learner))).json()
    assert body["today"]["done"] == 8  # submitted + auto-submitted; the abandoned one does not count

    other = await client.get(STREAK, headers=bearer(staff))
    assert other.json()["today"]["done"] == 0  # someone else's answers are not mine


async def test_the_day_ends_at_midnight_india_time(
    client: AsyncClient,
    app: FastAPI,
    staff: dict[str, Any],
    learner: dict[str, Any],
    session_factory: Sessions,
) -> None:
    test_row = await build_test(client, staff, session_factory)
    first = await submitted_attempt(client, learner, test_row["id"], answered=4)
    uid = await user_id(session_factory, learner)
    day = date(2026, 3, 10)
    # 18:40 UTC on the 9th is 00:10 on the 10th in India; 18:20 UTC is 23:50 on the 9th.
    async with session_factory() as session, session.begin():
        await session.execute(
            update(TestAttempt)
            .where(TestAttempt.id == uuid.UUID(first["attempt_id"]))
            .values(submitted_at=datetime(2026, 3, 9, 18, 40, tzinfo=UTC))
        )
    await clone_attempt(session_factory, first["attempt_id"], number=2, submitted_at=datetime(2026, 3, 9, 18, 20, tzinfo=UTC))

    service = app.state.engagement
    on_the_10th = await service.streak(uid, today=day)
    assert on_the_10th.today.done == 4  # only the 00:10 attempt
    on_the_9th = await service.streak(uid, today=day - timedelta(days=1))
    assert on_the_9th.today.done == 4  # only the 23:50 attempt
