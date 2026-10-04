"""Announcement push (Phase 17): a second, opt-in category. Who is queued, what the sender re-checks at
send time, what the message says, and that the exam-date push is untouched."""

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.notifications import dispatch
from app.modules.notifications.models import NotificationDelivery
from app.platform.outbox.models import OutboxEvent
from app.workers.tasks.announcements import process_send_requested
from tests.helpers import bearer, register_and_activate, unique_email
from tests.integration.conftest import Mailbox
from tests.integration.test_push_notifications import PREFS, Sender, add_device, deliveries, follow, later, opt_in, settings

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")

URL = "/api/v1/admin/announcements"
NewStudent = Callable[[], Awaitable[dict[str, Any]]]


@pytest.fixture
async def new_student(client: AsyncClient, mailbox: Mailbox) -> NewStudent:
    async def make_student() -> dict[str, Any]:
        return await register_and_activate(client, mailbox, unique_email("annpush"))

    return make_student


async def opt_in_announcements(client: AsyncClient, user: dict[str, Any], enabled: bool = True) -> None:
    response = await client.put(f"{PREFS}/announcements", headers=bearer(user), json={"enabled": enabled})
    assert response.status_code == 200, response.text


async def announce(
    client: AsyncClient, staff: dict[str, Any], sessions: Sessions, **kw: Any
) -> dict[str, Any]:
    """Create, send and deliver an announcement the way the worker does."""
    payload = {"title": "Mock test tonight", "body": "A free mock test opens at 8 pm.", "send_push": True, "deep_link": "/exams/ssc-cgl/tests"}
    payload.update(kw)
    created = await client.post(URL, headers=bearer(staff), json=payload)
    assert created.status_code == 201, created.text
    item: dict[str, Any] = created.json()
    assert (await client.post(f"{URL}/{item['id']}/send", headers=bearer(staff))).status_code == 200
    async with sessions() as session:
        event = await session.scalar(
            select(OutboxEvent).where(
                OutboxEvent.event_type == "announcements.send_requested", OutboxEvent.aggregate_id == item["id"]
            )
        )
    assert event is not None
    await process_send_requested(sessions, event.id)
    return item


def token(n: str) -> str:
    return f"fcm-announce-{n}-" + "x" * 24


async def test_announcements_are_a_second_category_that_is_off_until_turned_on(
    client: AsyncClient, student: dict[str, Any]
) -> None:
    prefs = (await client.get(PREFS, headers=bearer(student))).json()
    assert {c["category"]: c["enabled"] for c in prefs["categories"]} == {"exam_events": False, "announcements": False}
    await opt_in_announcements(client, student)
    again = (await client.get(PREFS, headers=bearer(student))).json()
    assert {c["category"]: c["enabled"] for c in again["categories"]} == {"exam_events": False, "announcements": True}


async def test_only_students_who_opted_in_and_have_a_device_are_queued_but_everyone_gets_the_inbox_row(
    client: AsyncClient, staff: dict[str, Any], new_student: NewStudent, session_factory: Sessions
) -> None:
    ready, no_device, not_opted, exam_only = [await new_student() for _ in range(4)]
    await opt_in_announcements(client, ready)
    await add_device(client, ready, token("ready"))
    await opt_in_announcements(client, no_device)
    await add_device(client, not_opted, token("not-opted"))
    await opt_in(client, exam_only)  # turned on exam dates, not announcements
    await add_device(client, exam_only, token("exam-only"))

    await announce(client, staff, session_factory)

    rows = await deliveries(session_factory)
    assert len(rows) == 1
    assert (rows[0].category, rows[0].variant, rows[0].status) == ("announcements", "announce", "pending")
    for who in (ready, no_device, not_opted, exam_only):  # the inbox is not a push channel
        items = (await client.get("/api/v1/notifications/inbox", headers=bearer(who))).json()["items"]
        assert [i["title"] for i in items] == ["Mock test tonight"]


async def test_the_sender_delivers_the_announcement_text_and_link(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], session_factory: Sessions
) -> None:
    await opt_in_announcements(client, student)
    await add_device(client, student, token("one"))
    item = await announce(client, staff, session_factory)

    sender = Sender()
    totals = await dispatch.process_due(session_factory, sender, settings(), now=later())
    assert totals == {"sent": 1}
    [message] = sender.sent
    assert (message.title, message.body) == ("Mock test tonight", "A free mock test opens at 8 pm.")
    assert message.data == {"type": "announcement", "announcement_id": item["id"], "deep_link": "/exams/ssc-cgl/tests"}
    assert [r.status for r in await deliveries(session_factory)] == ["sent"]


async def test_the_sender_rechecks_the_preference_at_send_time(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], session_factory: Sessions
) -> None:
    await opt_in_announcements(client, student)
    await add_device(client, student, token("two"))
    await announce(client, staff, session_factory)
    await opt_in_announcements(client, student, enabled=False)  # changed their mind before it went out
    sender = Sender()
    totals = await dispatch.process_due(session_factory, sender, settings(), now=later())
    assert totals == {"skipped_preference": 1} and sender.sent == []


async def test_a_push_text_is_cut_to_what_a_phone_shows(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], session_factory: Sessions
) -> None:
    await opt_in_announcements(client, student)
    await add_device(client, student, token("long"))
    await announce(client, staff, session_factory, title="T" * 120, body="B" * 900)
    sender = Sender()
    await dispatch.process_due(session_factory, sender, settings(), now=later())
    [message] = sender.sent
    assert len(message.title) <= 60 and len(message.body) <= 170


async def test_no_push_is_queued_unless_the_announcement_asks_for_one(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], session_factory: Sessions
) -> None:
    await opt_in_announcements(client, student)
    await add_device(client, student, token("three"))
    await announce(client, staff, session_factory, send_push=False)
    assert await deliveries(session_factory) == []
    assert len((await client.get("/api/v1/notifications/inbox", headers=bearer(student))).json()["items"]) == 1


async def test_an_exam_announcement_queues_push_only_for_followers_and_never_twice(
    client: AsyncClient, staff: dict[str, Any], new_student: NewStudent, session_factory: Sessions, app: Any
) -> None:
    follower, other = await new_student(), await new_student()
    for student, exam in ((follower, "bpsc"), (other, "ssc-cgl")):
        await follow(client, student, exam)
        await opt_in_announcements(client, student)
        await add_device(client, student, token(exam))
    item = await announce(client, staff, session_factory, exam_slug="bpsc")
    assert len(await deliveries(session_factory)) == 1
    # Running delivery again (a redelivered event, the sweep) queues nothing more.
    assert await app.state.announcements.deliver(uuid.UUID(item["id"])) == {"skipped": 1}
    assert len(await deliveries(session_factory)) == 1


async def test_exam_date_push_is_unchanged_by_the_new_category(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], session_factory: Sessions
) -> None:
    """Opting in to exam dates alone still queues exam-date pushes, and announcements never do."""
    from tests.integration.test_exam_events import day, make

    await follow(client, student)
    await opt_in(client, student)
    await add_device(client, student, token("dates"))
    event = await make(client, staff, starts_on=day(30))
    queued = await dispatch.enqueue_for_exam_event(
        session_factory, dedupe_key=uuid.uuid4(), exam_event_id=uuid.UUID(event["id"]), variant="new"
    )
    assert queued == 1
    sender = Sender()
    assert await dispatch.process_due(session_factory, sender, settings(), now=later()) == {"sent": 1}
    assert sender.sent[0].data["type"] == "exam_event"
    await announce(client, staff, session_factory)  # not opted in to announcements: nothing more is queued
    rows = await deliveries(session_factory)
    assert [(r.category, r.status) for r in rows] == [("exam_events", "sent")]
    assert isinstance(rows[0], NotificationDelivery)
