"""Study plans over HTTP against real PostgreSQL: validation, personalisation from mastery,
prerequisites and open mistakes, supersession and idempotency, task ticking, privacy, and the
property that a stored plan re-derives from its stored inputs."""

import asyncio
import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.time import utcnow
from app.modules.ai.quota import IST
from app.modules.analytics import mistakes
from app.modules.analytics.models import UserTopicMastery
from app.modules.catalog.models import Exam, ExamStage, ExamSyllabusTopic, Topic
from app.modules.identity.models import User
from app.modules.studyplan.models import ACTIVE, StudyPlan
from tests.assessment_helpers import CORRECT, answers, build_test, give_test_series_access, start
from tests.helpers import bearer

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")

PLANS = "/api/v1/study-plans"


def exam_date(days: int) -> str:
    return (utcnow().astimezone(IST).date() + timedelta(days=days)).isoformat()


@pytest.fixture
async def ctx(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], session_factory: Sessions
) -> dict[str, Any]:
    async with session_factory() as session:
        user_id = await session.scalar(
            select(User.id).where(User.email == student["user"]["email"])
        )
        exam_id = await session.scalar(select(Exam.id).where(Exam.slug == "ssc-cgl"))
        syllabus = (
            await session.execute(
                select(Topic.id, Topic.subject_id)
                .join(ExamSyllabusTopic, ExamSyllabusTopic.topic_id == Topic.id)
                .join(ExamStage, ExamStage.id == ExamSyllabusTopic.exam_stage_id)
                .where(ExamStage.exam_id == exam_id)
                .order_by(Topic.id)
                .distinct()
            )
        ).all()
    return {
        "student": student,
        "staff": staff,
        "user_id": user_id,
        "exam_id": exam_id,
        "syllabus": [(str(t), s) for t, s in syllabus],
        "sessions": session_factory,
    }


def create(
    client: AsyncClient,
    user: dict[str, Any],
    key: str | None = "k1",
    *,
    days: int = 30,
    **extra: Any,
) -> Any:
    headers = bearer(user) | ({"Idempotency-Key": key} if key else {})
    return client.post(
        PLANS, headers=headers, json={"exam_slug": "ssc-cgl", "exam_date": exam_date(days), **extra}
    )


async def set_mastery(
    ctx: dict[str, Any], index: int, right: str, total: str, attempted: int
) -> str:
    topic_id, subject_id = ctx["syllabus"][index]
    async with ctx["sessions"]() as session, session.begin():
        session.add(
            UserTopicMastery(
                user_id=ctx["user_id"],
                exam_id=ctx["exam_id"],
                topic_id=uuid.UUID(topic_id),
                subject_id=subject_id,
                weighted_right=Decimal(right),
                weighted_total=Decimal(total),
                attempted=attempted,
                correct=int(Decimal(right)),
                last_answered_at=utcnow(),
                half_life_days=Decimal(30),
            )
        )
    return topic_id


def planned_topics(plan: dict[str, Any]) -> list[str]:
    return [t["topic_id"] for t in plan["summary"]["topics"]]


async def test_validation_and_access(client: AsyncClient, ctx: dict[str, Any]) -> None:
    student = ctx["student"]
    assert (
        await client.post(PLANS, json={"exam_slug": "ssc-cgl", "exam_date": exam_date(30)})
    ).status_code == 401
    assert (await create(client, student, key=None)).json()["error"][
        "code"
    ] == "idempotency_key_required"
    for days in (0, -3, 731):
        bad = await create(client, student, key=f"d{days}", days=days)
        assert (bad.status_code, bad.json()["error"]["code"]) == (400, "invalid_exam_date")
    assert (await create(client, student, key="m1", daily_minutes=10)).status_code == 422
    assert (await create(client, student, key="m2", daily_minutes=721)).status_code == 422
    unknown = await client.post(
        PLANS,
        headers=bearer(student) | {"Idempotency-Key": "u"},
        json={"exam_slug": "nope", "exam_date": exam_date(30)},
    )
    assert (unknown.status_code, unknown.json()["error"]["code"]) == (404, "exam_not_found")
    assert (await client.get(f"{PLANS}/current?exam_slug=ssc-cgl", headers=bearer(student))).json()[
        "error"
    ]["code"] == "no_active_plan"


async def test_a_plan_covers_every_day_to_the_exam_within_the_daily_minutes(
    client: AsyncClient, ctx: dict[str, Any]
) -> None:
    await set_mastery(ctx, 0, "2", "8", 8)
    response = await create(client, ctx["student"], days=30, daily_minutes=60)
    assert response.status_code == 201, response.text
    plan = response.json()
    assert len(plan["days"]) == 30
    assert plan["daily_minutes"] == 60
    assert plan["summary"]["days_planned"] == 30
    assert plan["progress"] == {
        "done_tasks": 0,
        "total_tasks": sum(len(d["tasks"]) for d in plan["days"]),
        "done_minutes": 0,
        "total_minutes": plan["summary"]["total_minutes"],
        "pct": "0.0",
    }
    assert "not a guarantee" in plan["disclaimer"]
    for day in plan["days"]:
        assert sum(t["minutes"] for t in day["tasks"]) <= 60
    assert [t["key"] for t in plan["today"]] == [t["key"] for t in plan["days"][0]["tasks"]]
    named = [t for d in plan["days"] for t in d["tasks"] if t["topic_id"]]
    assert named
    assert all(t["topic_name"] for t in named)


async def test_the_profile_default_applies_and_an_explicit_value_overrides_it(
    client: AsyncClient, ctx: dict[str, Any], session_factory: Sessions
) -> None:
    default = (await create(client, ctx["student"], key="a")).json()
    assert default["daily_minutes"] == 90
    async with session_factory() as session, session.begin():
        await session.execute(
            update(User).where(User.id == ctx["user_id"]).values(daily_study_minutes=45)
        )
    from_profile = (await create(client, ctx["student"], key="b")).json()
    assert from_profile["daily_minutes"] == 45
    explicit = (await create(client, ctx["student"], key="c", daily_minutes=120)).json()
    assert explicit["daily_minutes"] == 120


async def test_weak_topics_are_planned_strong_ones_are_not_and_mistakes_get_revision_time(
    client: AsyncClient, ctx: dict[str, Any], session_factory: Sessions
) -> None:
    weak = await set_mastery(ctx, 0, "1", "8", 8)
    strong = await set_mastery(ctx, 1, "8", "8", 12)

    await give_test_series_access(client, ctx["staff"], ctx["student"])
    test = await build_test(client, ctx["staff"], session_factory)
    started = await start(client, ctx["student"], test["id"])
    await client.put(
        f"/api/v1/attempts/{started['attempt_id']}/answers",
        headers=bearer(ctx["student"]),
        json=answers(started, {1: "A", 2: CORRECT}),
    )
    await client.post(
        f"/api/v1/attempts/{started['attempt_id']}/submit", headers=bearer(ctx["student"])
    )
    async with session_factory() as session, session.begin():
        await mistakes.apply_attempt(session, uuid.UUID(started["attempt_id"]))

    plan = (await create(client, ctx["student"], days=30)).json()
    topics = planned_topics(plan)
    assert weak in topics
    assert strong not in topics  # already strong: left alone
    assert plan["summary"]["revision_minutes_per_day"] > 0
    assert any(t["kind"] == "revise" for d in plan["days"] for t in d["tasks"])
    by_topic = {t["topic_id"]: t["minutes"] for t in plan["summary"]["topics"]}
    assert by_topic[weak] > 0


async def test_a_weak_prerequisite_is_planned_before_the_topic_that_needs_it(
    client: AsyncClient, ctx: dict[str, Any]
) -> None:
    foundation = await set_mastery(ctx, 0, "3", "6", 6)  # mastery ~ 50: mildly weak
    advanced = await set_mastery(ctx, 1, "0", "10", 10)  # badly weak
    put = await client.put(
        f"/api/v1/admin/topics/{advanced}/prerequisites",
        headers=bearer(ctx["staff"]),
        json={"prerequisite_ids": [foundation]},
    )
    assert put.status_code == 200, put.text

    plan = (await create(client, ctx["student"], days=40)).json()
    order = planned_topics(plan)
    assert order.index(foundation) < order.index(advanced)
    entry = next(t for t in plan["summary"]["topics"] if t["topic_id"] == foundation)
    assert entry["foundation_for"] == advanced


async def test_a_retry_returns_the_same_plan_and_a_new_key_replaces_it(
    client: AsyncClient, ctx: dict[str, Any], session_factory: Sessions
) -> None:
    student = ctx["student"]
    first = await create(client, student, key="same")
    again = await create(client, student, key="same")
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json()["plan_id"] == first.json()["plan_id"]
    assert again.json()["reused"] is True

    second = (await create(client, student, key="other", days=20)).json()
    assert second["plan_id"] != first.json()["plan_id"]
    current = (
        await client.get(f"{PLANS}/current?exam_slug=ssc-cgl", headers=bearer(student))
    ).json()
    assert current["plan_id"] == second["plan_id"]
    old = (await client.get(f"{PLANS}/{first.json()['plan_id']}", headers=bearer(student))).json()
    assert old["status"] == "superseded"
    async with session_factory() as session:
        active = await session.scalar(
            select(func.count()).select_from(StudyPlan).where(StudyPlan.status == ACTIVE)
        )
    assert active == 1


async def test_simultaneous_new_plans_leave_exactly_one_active(
    client: AsyncClient, ctx: dict[str, Any], session_factory: Sessions
) -> None:
    results = await asyncio.gather(
        *(create(client, ctx["student"], key=f"race{i}") for i in range(6))
    )
    assert all(r.status_code == 201 for r in results)
    async with session_factory() as session:
        total = await session.scalar(select(func.count()).select_from(StudyPlan))
        active = await session.scalar(
            select(func.count()).select_from(StudyPlan).where(StudyPlan.status == ACTIVE)
        )
    assert (total, active) == (6, 1)


async def test_ticking_tasks_updates_progress_idempotently_and_only_for_that_plan(
    client: AsyncClient, ctx: dict[str, Any]
) -> None:
    await set_mastery(ctx, 0, "1", "8", 8)
    plan = (await create(client, ctx["student"])).json()
    task = plan["days"][0]["tasks"][0]
    url = f"{PLANS}/{plan['plan_id']}/tasks/{task['key']}"

    ticked = (await client.put(url, headers=bearer(ctx["student"]), json={"done": True})).json()
    assert ticked["done"] is True
    assert ticked["progress"]["done_tasks"] == 1
    assert ticked["progress"]["done_minutes"] == task["minutes"]
    again = (await client.put(url, headers=bearer(ctx["student"]), json={"done": True})).json()
    assert again["progress"]["done_tasks"] == 1  # idempotent

    refreshed = (
        await client.get(f"{PLANS}/{plan['plan_id']}", headers=bearer(ctx["student"]))
    ).json()
    assert refreshed["days"][0]["tasks"][0]["done"] is True
    assert Decimal(refreshed["progress"]["pct"]) > 0

    undone = (await client.put(url, headers=bearer(ctx["student"]), json={"done": False})).json()
    assert (undone["done"], undone["progress"]["done_tasks"]) == (False, 0)
    missing = await client.put(
        f"{PLANS}/{plan['plan_id']}/tasks/2000-01-01:9",
        headers=bearer(ctx["student"]),
        json={"done": True},
    )
    assert (missing.status_code, missing.json()["error"]["code"]) == (404, "task_not_found")


async def test_plans_are_private(client: AsyncClient, ctx: dict[str, Any]) -> None:
    plan = (await create(client, ctx["student"])).json()
    task_key = plan["days"][0]["tasks"][0]["key"]
    staff = ctx["staff"]
    assert (await client.get(f"{PLANS}/{plan['plan_id']}")).status_code == 401
    assert (
        await client.get(f"{PLANS}/{plan['plan_id']}", headers=bearer(staff))
    ).status_code == 404
    assert (
        await client.put(
            f"{PLANS}/{plan['plan_id']}/tasks/{task_key}",
            headers=bearer(staff),
            json={"done": True},
        )
    ).status_code == 404
    assert (
        await client.get(f"{PLANS}/{plan['plan_id']}/verify", headers=bearer(staff))
    ).status_code == 404
    assert (
        await client.get(f"{PLANS}/current?exam_slug=ssc-cgl", headers=bearer(staff))
    ).status_code == 404


async def test_a_stored_plan_re_derives_from_its_stored_inputs_and_tampering_is_caught(
    client: AsyncClient, ctx: dict[str, Any], session_factory: Sessions
) -> None:
    await set_mastery(ctx, 0, "1", "8", 8)
    plan = (await create(client, ctx["student"])).json()
    url = f"{PLANS}/{plan['plan_id']}/verify"
    ok = (await client.get(url, headers=bearer(ctx["student"]))).json()
    assert ok["reproducible"] is True

    async with session_factory() as session, session.begin():
        row = await session.get(StudyPlan, uuid.UUID(plan["plan_id"]))
        assert row is not None
        edited = dict(row.plan)
        edited["days"] = [dict(d) for d in edited["days"]]
        edited["days"][0] = {**edited["days"][0], "tasks": []}
        await session.execute(update(StudyPlan).where(StudyPlan.id == row.id).values(plan=edited))
    assert (await client.get(url, headers=bearer(ctx["student"]))).json()["reproducible"] is False
