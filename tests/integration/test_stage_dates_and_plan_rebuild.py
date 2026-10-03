"""Exam dates tied to a stage, and study plans that rebuild themselves when their official date
moves (Phase 14): which date a student gets for their stage, who is notified, and every rule of
the rebuild (once only, ticks carried over, student-chosen dates left alone, one failure not
blocking the rest)."""

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import date
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.catalog.models import Exam, ExamStage
from app.modules.examevents.models import ExamEvent
from app.modules.notifications import content, dispatch
from app.modules.notifications.models import NotificationDelivery
from app.modules.studyplan.models import SUPERSEDED, StudyPlan
from app.platform.outbox.models import OutboxEvent
from app.workers.tasks.examevents import process_published
from tests.conftest import make_settings
from tests.helpers import bearer
from tests.integration.test_exam_events import act, day, fields, make
from tests.integration.test_push_notifications import (
    Sender,
    add_device,
    deliveries,
    later,
    opt_in,
    settings,
)
from tests.integration.test_study_plan_exam_date import plan_request, suggestion

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")

GOALS = "/api/v1/users/me/exam-goals"
NewStudent = Callable[[], Awaitable[dict[str, Any]]]


async def follow_stage(
    client: AsyncClient, user: dict[str, Any], stage: str | None, slug: str = "ssc-cgl"
) -> None:
    body: dict[str, Any] = {"target_year": 2027, "preparation_level": "beginner"}
    if stage:
        body["stage_slug"] = stage
    response = await client.put(f"{GOALS}/{slug}", headers=bearer(user), json=body)
    assert response.status_code == 200, response.text


async def exam_date(
    client: AsyncClient, staff: dict[str, Any], days: int, stage: str | None = None, **kw: Any
) -> dict[str, Any]:
    return await make(
        client,
        staff,
        kind="exam_date",
        title=f"{stage or 'Whole exam'} in {days} days",
        starts_on=day(days),
        stage_slug=stage,
        **kw,
    )


@pytest.fixture
async def new_student(client: AsyncClient, mailbox: Any) -> NewStudent:
    from tests.helpers import register_and_activate, unique_email

    async def make_student() -> dict[str, Any]:
        return await register_and_activate(client, mailbox, unique_email("stage"))

    return make_student


async def exam_id_of(sessions: Sessions, slug: str = "ssc-cgl") -> uuid.UUID:
    async with sessions() as session:
        value = await session.scalar(select(Exam.id).where(Exam.slug == slug))
    assert value is not None
    return value


# ── a date belongs to a stage ───────────────────────────────────────────────────────────────────


async def test_a_date_can_be_tied_to_a_stage_and_the_stage_must_belong_to_the_exam(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any]
) -> None:
    tier1 = await exam_date(client, staff, 40, "tier-1")
    assert tier1["stage_slug"] == "tier-1"
    whole = await exam_date(client, staff, 60)
    assert whole["stage_slug"] is None

    other_exam_stage = await client.post(
        "/api/v1/admin/exams/ssc-cgl/events",
        headers=bearer(staff),
        json={
            "kind": "exam_date",
            "title": "Wrong stage",
            "starts_on": day(30),
            "source_url": "https://ssc.gov.in/x",
            "stage_slug": "prelims",  # a BPSC stage
        },
    )
    assert other_exam_stage.status_code == 400
    assert other_exam_stage.json()["error"]["code"] == "stage_not_in_exam"

    shown = (await client.get("/api/v1/exams/ssc-cgl/events", headers=bearer(student))).json()
    assert {e["title"]: e["stage_slug"] for e in shown["events"]} == {
        "tier-1 in 40 days": "tier-1",
        "Whole exam in 60 days": None,
    }


async def test_the_list_can_be_limited_to_one_stage_plus_the_whole_exam(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any]
) -> None:
    await exam_date(client, staff, 40, "tier-1")
    await exam_date(client, staff, 100, "tier-2")
    await exam_date(client, staff, 60)
    url = "/api/v1/exams/ssc-cgl/events?stage=tier-2"
    titles = [e["title"] for e in (await client.get(url, headers=bearer(student))).json()["events"]]
    assert titles == ["Whole exam in 60 days", "tier-2 in 100 days"]


async def test_a_correction_can_move_a_date_to_another_stage_and_the_database_guards_the_pairing(
    client: AsyncClient,
    staff: dict[str, Any],
    session_factory: Sessions,
) -> None:
    event = await exam_date(client, staff, 40, "tier-1")
    revision = (
        await client.post(
            f"/api/v1/admin/exam-events/{event['id']}/revise",
            headers=bearer(staff),
            json=fields(title="Tier 2 instead", starts_on=day(40), stage_slug="tier-2"),
        )
    ).json()
    assert revision["stage_slug"] == "tier-2"

    async with session_factory() as session:
        foreign = await session.scalar(select(ExamStage.id).where(ExamStage.slug == "prelims"))
        row = await session.get(ExamEvent, uuid.UUID(event["id"]))
        assert row is not None
        row.exam_stage_id = foreign  # a stage of a different exam
        with pytest.raises(IntegrityError):
            await session.commit()


# ── which date a student gets ───────────────────────────────────────────────────────────────────


async def test_each_student_gets_the_date_for_their_own_stage(
    client: AsyncClient, staff: dict[str, Any], new_student: NewStudent
) -> None:
    tier1 = await exam_date(client, staff, 40, "tier-1")
    tier2 = await exam_date(client, staff, 100, "tier-2")
    whole = await exam_date(client, staff, 60)

    a = await new_student()
    await follow_stage(client, a, "tier-1")
    b = await new_student()
    await follow_stage(client, b, "tier-2")
    c = await new_student()
    await follow_stage(client, c, None)

    for user, expected, stage in ((a, tier1, "tier-1"), (b, tier2, "tier-2"), (c, tier1, None)):
        suggested = (await suggestion(client, user)).json()
        assert suggested["official"]["event_id"] == expected["id"], stage
        assert suggested["exam_stage_slug"] == stage
    assert whole["id"] not in {tier1["id"], tier2["id"]}


async def test_a_stage_without_its_own_date_falls_back_to_the_whole_exam_never_another_stage(
    client: AsyncClient, staff: dict[str, Any], new_student: NewStudent
) -> None:
    tier1 = await exam_date(client, staff, 40, "tier-1")
    student = await new_student()
    await follow_stage(client, student, "tier-2")
    assert (await suggestion(client, student)).json()["official"] is None  # tier-1 is not theirs
    assert (await plan_request(client, student)).json()["error"]["code"] == "exam_date_required"

    whole = await exam_date(client, staff, 90)
    assert (await suggestion(client, student)).json()["official"]["event_id"] == whole["id"]
    assert tier1["id"] != whole["id"]


async def test_the_whole_exam_date_loses_to_a_date_for_the_students_own_stage(
    client: AsyncClient, staff: dict[str, Any], new_student: NewStudent
) -> None:
    await exam_date(client, staff, 30)  # sooner, but for the whole exam
    own = await exam_date(client, staff, 100, "tier-2")
    student = await new_student()
    await follow_stage(client, student, "tier-2")
    assert (await suggestion(client, student)).json()["official"]["event_id"] == own["id"]


# ── who is notified ─────────────────────────────────────────────────────────────────────────────


async def test_a_stage_date_goes_to_that_stage_and_to_students_with_no_stage_only(
    client: AsyncClient,
    staff: dict[str, Any],
    new_student: NewStudent,
    session_factory: Sessions,
) -> None:
    users = {}
    for name, stage in (("t1", "tier-1"), ("t2", "tier-2"), ("none", None)):
        user = await new_student()
        await follow_stage(client, user, stage)
        await opt_in(client, user)
        await add_device(client, user, f"fcm-token-{name}-" + "x" * 24)
        users[name] = user
    event = await exam_date(client, staff, 100, "tier-2")
    whole = await exam_date(client, staff, 120)

    assert (
        await dispatch.enqueue_for_exam_event(
            session_factory,
            dedupe_key=uuid.uuid4(),
            exam_event_id=uuid.UUID(event["id"]),
            variant="new",
        )
        == 2
    )
    queued = {str(d.user_id) for d in await deliveries(session_factory)}
    assert queued == {users["t2"]["user"]["id"], users["none"]["user"]["id"]}

    assert (
        await dispatch.enqueue_for_exam_event(
            session_factory,
            dedupe_key=uuid.uuid4(),
            exam_event_id=uuid.UUID(whole["id"]),
            variant="new",
        )
        == 3
    )


# ── plans rebuild themselves ────────────────────────────────────────────────────────────────────


async def revise_and_publish(
    client: AsyncClient, staff: dict[str, Any], event: dict[str, Any], days: int, **kw: Any
) -> dict[str, Any]:
    stage = kw.pop("stage_slug", event.get("stage_slug"))
    draft = (
        await client.post(
            f"/api/v1/admin/exam-events/{event['id']}/revise",
            headers=bearer(staff),
            json=fields(title="Moved", starts_on=day(days), stage_slug=stage, **kw),
        )
    ).json()
    return await act(client, staff, draft["id"], "publish")


async def current(client: AsyncClient, user: dict[str, Any]) -> dict[str, Any]:
    response = await client.get(
        "/api/v1/study-plans/current?exam_slug=ssc-cgl", headers=bearer(user)
    )
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def test_a_plan_built_from_the_official_date_is_rebuilt_when_the_date_moves(
    client: AsyncClient,
    staff: dict[str, Any],
    new_student: NewStudent,
    app: FastAPI,
    session_factory: Sessions,
) -> None:
    event = await exam_date(client, staff, 40, "tier-1")
    student = await new_student()
    await follow_stage(client, student, "tier-1")
    first = (await plan_request(client, student, daily_minutes=120)).json()
    assert first["exam_date"] == day(40)

    # The student ticks everything planned for today and tomorrow.
    ticked: set[str] = set()
    for d in first["days"][:2]:
        for task in d["tasks"]:
            put = await client.put(
                f"/api/v1/study-plans/{first['plan_id']}/tasks/{task['key']}",
                headers=bearer(student),
                json={"done": True},
            )
            assert put.status_code == 200
            ticked.add(task["key"])
    assert ticked

    await revise_and_publish(client, staff, event, 70, certainty="confirmed")
    exam_id = await exam_id_of(session_factory)
    result = await app.state.study_plans.rebuild_for_exam(exam_id)
    assert (len(result.rebuilt), result.unchanged, result.failed) == (1, 0, 0)

    plan = await current(client, student)
    assert plan["plan_id"] != first["plan_id"]
    assert plan["exam_date"] == day(70)
    assert plan["exam_date_source"] == "official"
    assert plan["exam_date_certainty"] == "confirmed"
    assert plan["official_date_differs"] is False
    assert plan["daily_minutes"] == 120  # the student's choice is kept
    assert plan["rebuilt"] == {
        "replaces_plan_id": first["plan_id"],
        "reason": "official_date_changed",
        "previous_exam_date": day(40),
    }
    # Progress carries over for every task that is still in the new schedule.
    new_keys = {t["key"] for d in plan["days"] for t in d["tasks"]}
    done_now = {t["key"] for d in plan["days"] for t in d["tasks"] if t["done"]}
    assert done_now == ticked & new_keys

    async with session_factory() as session:
        old = await session.get(StudyPlan, uuid.UUID(first["plan_id"]))
        assert old is not None
        assert old.status == SUPERSEDED


async def test_rebuilding_twice_changes_nothing_the_second_time(
    client: AsyncClient,
    staff: dict[str, Any],
    new_student: NewStudent,
    app: FastAPI,
    session_factory: Sessions,
) -> None:
    event = await exam_date(client, staff, 40)
    student = await new_student()
    await follow_stage(client, student, None)
    await plan_request(client, student)
    await revise_and_publish(client, staff, event, 55)
    exam_id = await exam_id_of(session_factory)
    first = await app.state.study_plans.rebuild_for_exam(exam_id)
    second = await app.state.study_plans.rebuild_for_exam(exam_id)
    assert len(first.rebuilt) == 1
    assert (len(second.rebuilt), second.unchanged) == (0, 1)
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(StudyPlan)) == 2


async def test_two_rebuilds_at_once_rebuild_a_plan_once(
    client: AsyncClient,
    staff: dict[str, Any],
    new_student: NewStudent,
    app: FastAPI,
    session_factory: Sessions,
) -> None:
    event = await exam_date(client, staff, 40)
    student = await new_student()
    await follow_stage(client, student, None)
    await plan_request(client, student)
    await revise_and_publish(client, staff, event, 55)
    exam_id = await exam_id_of(session_factory)
    results = await asyncio.gather(
        *(app.state.study_plans.rebuild_for_exam(exam_id) for _ in range(4))
    )
    assert sum(len(r.rebuilt) for r in results) == 1
    assert sum(r.failed for r in results) == 0  # they queue up; none trips the database
    async with session_factory() as session:
        active = await session.scalar(
            select(func.count()).select_from(StudyPlan).where(StudyPlan.status == "active")
        )
    assert active == 1


async def test_only_plans_that_followed_the_official_date_for_that_stage_are_rebuilt(
    client: AsyncClient,
    staff: dict[str, Any],
    new_student: NewStudent,
    app: FastAPI,
    session_factory: Sessions,
) -> None:
    tier1 = await exam_date(client, staff, 40, "tier-1")
    await exam_date(client, staff, 100, "tier-2")
    on_tier1 = await new_student()
    await follow_stage(client, on_tier1, "tier-1")
    on_tier2 = await new_student()
    await follow_stage(client, on_tier2, "tier-2")
    chose_own = await new_student()
    await follow_stage(client, chose_own, "tier-1")
    plans = {
        "tier1": (await plan_request(client, on_tier1)).json(),
        "tier2": (await plan_request(client, on_tier2)).json(),
        "own": (await plan_request(client, chose_own, exam_date=day(90))).json(),
    }

    await revise_and_publish(client, staff, tier1, 55)
    result = await app.state.study_plans.rebuild_for_exam(await exam_id_of(session_factory))
    assert [r.user_id for r in result.rebuilt] == [uuid.UUID(on_tier1["user"]["id"])]

    assert (await current(client, on_tier1))["exam_date"] == day(55)
    unchanged_tier2 = await current(client, on_tier2)
    assert unchanged_tier2["plan_id"] == plans["tier2"]["plan_id"]
    own = await current(client, chose_own)
    assert own["plan_id"] == plans["own"]["plan_id"]  # a date the student chose is never replaced
    assert own["official_date_differs"] is True  # but they are told


async def test_a_plan_is_left_alone_when_the_new_date_is_unusable_or_there_is_none(
    client: AsyncClient,
    staff: dict[str, Any],
    new_student: NewStudent,
    app: FastAPI,
    session_factory: Sessions,
) -> None:
    event = await exam_date(client, staff, 40)
    student = await new_student()
    await follow_stage(client, student, None)
    original = (await plan_request(client, student)).json()
    exam_id = await exam_id_of(session_factory)

    moved = await revise_and_publish(client, staff, event, 800)  # beyond what a plan can cover
    assert len((await app.state.study_plans.rebuild_for_exam(exam_id)).rebuilt) == 0
    await act(client, staff, moved["id"], "retire")  # and then no date at all
    assert len((await app.state.study_plans.rebuild_for_exam(exam_id)).rebuilt) == 0
    assert (await current(client, student))["plan_id"] == original["plan_id"]


async def test_one_students_failure_does_not_stop_the_others(
    client: AsyncClient,
    staff: dict[str, Any],
    new_student: NewStudent,
    app: FastAPI,
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    event = await exam_date(client, staff, 40)
    students = [await new_student() for _ in range(3)]
    for student in students:
        await follow_stage(client, student, None)
        await plan_request(client, student)
    await revise_and_publish(client, staff, event, 55)

    service = app.state.study_plans
    real = service._store
    calls = {"n": 0}

    async def flaky(*args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        return await real(*args, **kwargs)

    monkeypatch.setattr(service, "_store", flaky)
    result = await service.rebuild_for_exam(await exam_id_of(session_factory))
    assert (len(result.rebuilt), result.failed) == (2, 1)
    monkeypatch.undo()
    retry = await service.rebuild_for_exam(await exam_id_of(session_factory))
    assert (len(retry.rebuilt), retry.failed) == (1, 0)  # the failed one, and only that one


# ── the whole chain: publish -> rebuild -> notify ───────────────────────────────────────────────


async def test_publishing_a_moved_date_rebuilds_plans_and_tells_the_student(
    client: AsyncClient,
    staff: dict[str, Any],
    new_student: NewStudent,
    app: FastAPI,
    session_factory: Sessions,
) -> None:
    event = await exam_date(client, staff, 40, "tier-1")
    student = await new_student()
    await follow_stage(client, student, "tier-1")
    await opt_in(client, student)
    await add_device(client, student, "fcm-token-chain-" + "x" * 24)
    await plan_request(client, student)

    await revise_and_publish(client, staff, event, 70)
    async with session_factory() as session:
        outbox = (
            await session.scalars(
                select(OutboxEvent)
                .where(OutboxEvent.event_type == "examevents.published")
                .order_by(OutboxEvent.created_at, OutboxEvent.id)
            )
        ).all()
    assert len(outbox) == 2
    result = await process_published(session_factory, make_settings(), outbox[-1].id)
    assert result == {"plans_rebuilt": 1, "queued": 1, "plan_pushes": 1}
    # The same outbox event delivered again does nothing more.
    again = await process_published(session_factory, make_settings(), outbox[-1].id)
    assert again == {"plans_rebuilt": 0, "queued": 0, "plan_pushes": 0}

    assert sorted(d.variant for d in await deliveries(session_factory)) == ["changed", "plan"]
    sender = Sender()
    await dispatch.process_due(session_factory, sender, settings(), now=later())
    titles = sorted(m.title for m in sender.sent)
    assert titles == ["Date changed: SSC CGL", "Study plan updated: SSC CGL"]
    plan_message = next(m for m in sender.sent if m.title.startswith("Study plan"))
    assert content.format_date(date.fromisoformat(day(70)), "en") in plan_message.body
    assert plan_message.data["variant"] == "plan"

    plan = await current(client, student)
    assert plan["exam_date"] == day(70)
    assert plan["rebuilt"]["previous_exam_date"] == day(40)

    async with session_factory() as session:
        rows = (await session.scalars(select(NotificationDelivery))).all()
        assert {r.status for r in rows} == {"sent"}


async def test_the_database_requires_a_rebuild_reason_and_previous_date_together(
    client: AsyncClient, student: dict[str, Any], session_factory: Sessions
) -> None:
    assert (await plan_request(client, student, exam_date=day(30))).status_code == 201
    async with session_factory() as session:
        with pytest.raises(IntegrityError):
            await session.execute(update(StudyPlan).values(rebuild_reason="official_date_changed"))


async def test_the_worker_routes_a_published_date_to_the_combined_task() -> None:
    import app.workers.tasks.examevents  # noqa: F401 - registers the task
    from app.platform.outbox.registry import route_for
    from app.workers.celery_app import celery_app

    assert route_for("examevents.published").task == "examevents.handle_published"
    assert "examevents.handle_published" in celery_app.tasks
