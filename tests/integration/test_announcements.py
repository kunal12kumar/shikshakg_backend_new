"""Announcements (Phase 17): what staff may write and change, that sending hands delivery to a worker,
that delivery reaches the right students exactly once however it is retried, and who may do any of it."""

import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.ids import uuid7
from app.core.time import utcnow
from app.modules.announcements.models import Announcement
from app.modules.identity.models import User
from app.modules.notifications.models import InboxItem
from app.platform.outbox.models import OutboxEvent
from app.workers.tasks.announcements import process_send_requested, sweep_due
from tests.helpers import bearer, register_and_activate, unique_email
from tests.integration.conftest import Mailbox
from tests.integration.test_push_notifications import follow

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")

URL = "/api/v1/admin/announcements"
NewStudent = Callable[[], Awaitable[dict[str, Any]]]


@pytest.fixture
async def new_student(client: AsyncClient, mailbox: Mailbox) -> NewStudent:
    async def make_student() -> dict[str, Any]:
        return await register_and_activate(client, mailbox, unique_email("ann"))

    return make_student


def body(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {"title": "New batch", "body": "A new batch starts on Monday."}
    data.update(overrides)
    return data


def soon(minutes: int = 30) -> str:
    return (utcnow() + timedelta(minutes=minutes)).isoformat()


async def make(client: AsyncClient, staff: dict[str, Any], **kw: Any) -> dict[str, Any]:
    response = await client.post(URL, headers=bearer(staff), json=body(**kw))
    assert response.status_code == 201, response.text
    made: dict[str, Any] = response.json()
    return made


def code_of(response: Any) -> str:
    return str(response.json()["error"]["code"])


async def inbox(client: AsyncClient, user: dict[str, Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = (await client.get("/api/v1/notifications/inbox", headers=bearer(user))).json()["items"]
    return items


async def rows(sessions: Sessions, announcement_id: str) -> int:
    async with sessions() as session:
        return int(
            await session.scalar(select(func.count()).where(InboxItem.dedupe_key == uuid.UUID(announcement_id))) or 0
        )


# ── writing and changing ────────────────────────────────────────────────────────────────────────


async def test_an_announcement_starts_as_a_draft_or_is_scheduled(
    client: AsyncClient, staff: dict[str, Any]
) -> None:
    draft = await make(client, staff, deep_link="/exams/bpsc/tests", exam_slug="bpsc", send_push=True)
    assert (draft["status"], draft["send_at"], draft["exam_slug"], draft["send_push"]) == ("draft", None, "bpsc", True)
    assert (draft["recipients"], draft["read_count"], draft["sent_at"]) == (None, None, None)
    assert draft["deep_link"] == "/exams/bpsc/tests"

    when = soon(45)
    scheduled = await make(client, staff, send_at=when)
    assert scheduled["status"] == "scheduled" and scheduled["exam_slug"] is None
    assert datetime.fromisoformat(scheduled["send_at"]) == datetime.fromisoformat(when)


async def test_what_is_wrong_with_an_announcement_is_named(client: AsyncClient, staff: dict[str, Any]) -> None:
    h = bearer(staff)
    bad_bodies = [
        {"title": "", "body": "x"},
        {"title": "   ", "body": "x"},
        {"title": "x" * 121, "body": "x"},
        {"title": "x", "body": ""},
        {"title": "x", "body": "y" * 1001},
        {"title": "x", "body": "y", "deep_link": "https://elsewhere.example"},
        {"title": "x", "body": "y", "deep_link": "//elsewhere.example"},
        {"title": "x", "body": "y", "deep_link": "tests"},
        {"title": "x", "body": "y", "deep_link": "/has space"},
        {"title": "x", "body": "y", "send_at": "2030-01-01T10:00:00"},  # no time zone
        {"title": "x", "body": "y", "surprise": 1},
    ]
    for bad in bad_bodies:
        assert (await client.post(URL, headers=h, json=bad)).status_code == 422, bad
    past = await client.post(URL, headers=h, json=body(send_at=soon(0)))
    assert (past.status_code, code_of(past)) == (400, "send_at_in_past")
    unknown = await client.post(URL, headers=h, json=body(exam_slug="no-such-exam"))
    assert (unknown.status_code, code_of(unknown)) == (404, "exam_not_found")
    assert (await client.get(URL, headers=h)).json()["items"] == []  # nothing half-made


async def test_a_draft_or_scheduled_announcement_can_be_changed_and_a_sent_one_cannot(
    client: AsyncClient, staff: dict[str, Any], app: FastAPI
) -> None:
    h = bearer(staff)
    item = await make(client, staff)
    scheduled = await client.patch(f"{URL}/{item['id']}", headers=h, json=body(title="Changed", send_at=soon(20)))
    assert scheduled.status_code == 200 and scheduled.json()["status"] == "scheduled"
    assert scheduled.json()["title"] == "Changed"
    back = await client.patch(f"{URL}/{item['id']}", headers=h, json=body(title="Changed again"))
    assert (back.json()["status"], back.json()["send_at"]) == ("draft", None)

    await client.post(f"{URL}/{item['id']}/send", headers=h)
    locked = await client.patch(f"{URL}/{item['id']}", headers=h, json=body())
    assert (locked.status_code, code_of(locked)) == (409, "announcement_locked")
    missing = await client.patch(f"{URL}/{uuid.uuid4()}", headers=h, json=body())
    assert (missing.status_code, code_of(missing)) == (404, "announcement_not_found")


async def test_cancelling_follows_the_same_rules_as_changing(client: AsyncClient, staff: dict[str, Any]) -> None:
    h = bearer(staff)
    draft, scheduled, sending = await make(client, staff), await make(client, staff, send_at=soon()), await make(client, staff)
    assert (await client.post(f"{URL}/{draft['id']}/cancel", headers=h)).json()["status"] == "cancelled"
    assert (await client.post(f"{URL}/{scheduled['id']}/cancel", headers=h)).json()["status"] == "cancelled"
    twice = await client.post(f"{URL}/{draft['id']}/cancel", headers=h)
    assert (twice.status_code, code_of(twice)) == (409, "announcement_locked")
    sent_cancelled = await client.post(f"{URL}/{draft['id']}/send", headers=h)
    assert (sent_cancelled.status_code, code_of(sent_cancelled)) == (409, "announcement_locked")

    await client.post(f"{URL}/{sending['id']}/send", headers=h)
    during = await client.post(f"{URL}/{sending['id']}/cancel", headers=h)
    assert (during.status_code, code_of(during)) == (409, "announcement_sending")


# ── sending and delivery ────────────────────────────────────────────────────────────────────────


async def test_send_now_hands_delivery_to_a_worker_which_reaches_every_student_once(
    client: AsyncClient,
    staff: dict[str, Any],
    editor: dict[str, Any],
    new_student: NewStudent,
    session_factory: Sessions,
    app: FastAPI,
) -> None:
    one, two = await new_student(), await new_student()
    item = await make(client, staff, deep_link="/exams/ssc-cgl/tests")
    sent = await client.post(f"{URL}/{item['id']}/send", headers=bearer(staff))
    assert sent.status_code == 200, sent.text
    assert sent.json()["status"] == "sending"
    assert await rows(session_factory, item["id"]) == 0  # nothing is written by the request itself

    async with session_factory() as session:  # the event the relay will hand to the worker
        event = await session.scalar(select(OutboxEvent).where(OutboxEvent.event_type == "announcements.send_requested"))
    assert event is not None and event.payload == {"announcement_id": item["id"]}

    result = await process_send_requested(session_factory, event.id)
    assert result["recipients"] == 2 and result["written"] == 2

    for student in (one, two):
        [notice] = await inbox(client, student)
        assert (notice["category"], notice["title"], notice["body"]) == ("announcement", "New batch", "A new batch starts on Monday.")
        assert notice["deep_link"] == "/exams/ssc-cgl/tests" and notice["read_at"] is None
    assert await inbox(client, staff) == [] and await inbox(client, editor) == []  # staff are not students

    # A student reads it; the staff list counts reads.
    await client.post(f"/api/v1/notifications/inbox/{(await inbox(client, one))[0]['id']}/read", headers=bearer(one))
    listed = (await client.get(URL, headers=bearer(staff))).json()["items"][0]
    assert (listed["status"], listed["recipients"], listed["read_count"]) == ("sent", 2, 1)
    assert listed["sent_at"] and listed["send_at"] is None

    # The same event again, a second worker: nothing is written twice.
    again = await process_send_requested(session_factory, event.id)
    assert again == {"skipped": 1}
    assert await rows(session_factory, item["id"]) == 2


async def test_an_exam_announcement_reaches_only_the_students_who_follow_that_exam(
    client: AsyncClient, staff: dict[str, Any], new_student: NewStudent, session_factory: Sessions
) -> None:
    follower, other, nobody = await new_student(), await new_student(), await new_student()
    await follow(client, follower, "bpsc")
    await follow(client, other, "ssc-cgl")
    item = await make(client, staff, exam_slug="bpsc")
    await client.post(f"{URL}/{item['id']}/send", headers=bearer(staff))
    async with session_factory() as session:
        event = await session.scalar(select(OutboxEvent).where(OutboxEvent.event_type == "announcements.send_requested"))
    assert event is not None
    result = await process_send_requested(session_factory, event.id)
    assert result["recipients"] == 1
    assert len(await inbox(client, follower)) == 1
    assert await inbox(client, other) == [] and await inbox(client, nobody) == []


async def test_a_job_that_died_halfway_finishes_without_duplicates(
    client: AsyncClient, staff: dict[str, Any], new_student: NewStudent, session_factory: Sessions, app: FastAPI
) -> None:
    students = [await new_student() for _ in range(3)]
    item = await make(client, staff)
    await client.post(f"{URL}/{item['id']}/send", headers=bearer(staff))
    # One student already got theirs before the worker died.
    async with session_factory() as session, session.begin():
        first = await session.scalar(select(User.id).where(User.email == students[0]["user"]["email"]))
        session.add(InboxItem(id=uuid7(), user_id=first, category="announcement", title="New batch", body="x", dedupe_key=uuid.UUID(item["id"])))
    # ...and its lease expired, so the sweep, a minute or two later, picks it up.
    later = utcnow() + timedelta(minutes=5)
    claimed = await app.state.announcements.claim_due(now=later)
    assert uuid.UUID(item["id"]) in claimed
    result = await app.state.announcements.deliver(uuid.UUID(item["id"]), now=later)
    assert result["recipients"] == 3 and result["written"] == 2
    assert await rows(session_factory, item["id"]) == 3
    assert (await client.get(URL, headers=bearer(staff))).json()["items"][0]["status"] == "sent"


async def test_the_sweep_sends_what_is_scheduled_and_due_and_only_that(
    client: AsyncClient, staff: dict[str, Any], new_student: NewStudent, session_factory: Sessions
) -> None:
    student = await new_student()
    due = await make(client, staff, title="Due", send_at=soon(30))
    later = await make(client, staff, title="Later", send_at=soon(600))
    draft = await make(client, staff, title="Draft")
    nothing = await sweep_due(session_factory)
    assert nothing == {"sent": 0, "skipped": 0} and await inbox(client, student) == []

    async with session_factory() as session, session.begin():  # its time comes
        await session.execute(update(Announcement).where(Announcement.id == uuid.UUID(due["id"])).values(send_at=utcnow() - timedelta(seconds=5)))
    assert await sweep_due(session_factory) == {"sent": 1, "skipped": 0}
    assert [n["title"] for n in await inbox(client, student)] == ["Due"]
    statuses = {a["title"]: a["status"] for a in (await client.get(URL, headers=bearer(staff))).json()["items"]}
    assert statuses == {"Due": "sent", "Later": "scheduled", "Draft": "draft"}
    assert await sweep_due(session_factory) == {"sent": 0, "skipped": 0}  # and it does not repeat
    assert later["id"] and draft["id"]


async def test_a_cancelled_announcement_is_never_delivered(
    client: AsyncClient, staff: dict[str, Any], new_student: NewStudent, session_factory: Sessions, app: FastAPI
) -> None:
    student = await new_student()
    item = await make(client, staff, send_at=soon())
    await client.post(f"{URL}/{item['id']}/cancel", headers=bearer(staff))
    assert await app.state.announcements.deliver(uuid.UUID(item["id"])) == {"skipped": 1}
    assert await inbox(client, student) == []


# ── the list and who may use it ─────────────────────────────────────────────────────────────────


async def test_the_list_is_newest_first_in_pages_and_can_be_filtered(client: AsyncClient, staff: dict[str, Any]) -> None:
    h = bearer(staff)
    for n in range(3):
        await make(client, staff, title=f"Item {n}")
    await client.post(f"{URL}/{(await make(client, staff, title='Item 3'))['id']}/cancel", headers=h)
    first = (await client.get(f"{URL}?limit=2", headers=h)).json()
    assert [i["title"] for i in first["items"]] == ["Item 3", "Item 2"] and first["has_more"]
    rest = (await client.get(f"{URL}?limit=2&cursor={first['next_cursor']}", headers=h)).json()
    assert [i["title"] for i in rest["items"]] == ["Item 1", "Item 0"]
    cancelled = (await client.get(f"{URL}?status=cancelled", headers=h)).json()["items"]
    assert [i["title"] for i in cancelled] == ["Item 3"]
    assert (await client.get(f"{URL}?status=nonsense", headers=h)).status_code == 422


async def test_only_administrators_can_use_the_announcement_routes(
    client: AsyncClient, staff: dict[str, Any], editor: dict[str, Any], student: dict[str, Any]
) -> None:
    item = await make(client, staff)
    some = uuid.uuid4()
    calls = (
        ("GET", URL, None),
        ("POST", URL, body()),
        ("PATCH", f"{URL}/{item['id']}", body()),
        ("POST", f"{URL}/{item['id']}/send", None),
        ("POST", f"{URL}/{item['id']}/cancel", None),
        ("POST", f"{URL}/{some}/send", None),
    )
    for method, path, payload in calls:
        assert (await client.request(method, path, json=payload)).status_code == 401, (method, path)
        assert (await client.request(method, path, headers=bearer(student), json=payload)).status_code == 403, (method, path)
        assert (await client.request(method, path, headers=bearer(editor), json=payload)).status_code == 403, (method, path)
    assert (await client.get(f"{URL}/{item['id']}", headers=bearer(staff))).status_code == 405  # no single read route
