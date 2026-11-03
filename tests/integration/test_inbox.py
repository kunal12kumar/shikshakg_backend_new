"""The in-app inbox (Phase 16): who gets a row when a date is published, whatever their push
settings; the text and link; that producers are idempotent; and the routes the bell uses, all
scoped to their owner."""

import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.ids import uuid7
from app.core.time import utcnow
from app.modules.identity.models import User
from app.modules.notifications import dispatch
from app.modules.notifications.models import InboxItem, NotificationDelivery
from tests.helpers import bearer, register_and_activate, unique_email
from tests.integration.conftest import Mailbox
from tests.integration.test_exam_events import day, make
from tests.integration.test_push_notifications import add_device, follow, opt_in
from tests.integration.test_stage_dates_and_plan_rebuild import follow_stage

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")

INBOX = "/api/v1/notifications/inbox"


@pytest.fixture
async def new_student(
    client: AsyncClient, mailbox: Mailbox
) -> Callable[[], Awaitable[dict[str, Any]]]:
    async def make_student() -> dict[str, Any]:
        return await register_and_activate(client, mailbox, unique_email("inbox"))

    return make_student


async def user_id(sessions: Sessions, user: dict[str, Any]) -> uuid.UUID:
    async with sessions() as session:
        found = await session.scalar(select(User.id).where(User.email == user["user"]["email"]))
    assert found is not None
    return found


async def rows_for(sessions: Sessions, user: dict[str, Any]) -> list[InboxItem]:
    uid = await user_id(sessions, user)
    async with sessions() as session:
        return list(
            (await session.scalars(select(InboxItem).where(InboxItem.user_id == uid).order_by(InboxItem.id))).all()
        )


async def publish(
    client: AsyncClient, sessions: Sessions, staff: dict[str, Any], variant: str = "new", **kw: Any
) -> uuid.UUID:
    event = await make(client, staff, title="Tier 1 examination", starts_on=day(30), **kw)
    key = uuid.uuid4()
    await dispatch.enqueue_for_exam_event(
        sessions, dedupe_key=key, exam_event_id=uuid.UUID(event["id"]), variant=variant
    )
    return key


# ── who gets an inbox row ───────────────────────────────────────────────────────────────────────


async def test_a_published_date_reaches_every_follower_whether_or_not_push_is_on(
    client: AsyncClient,
    staff: dict[str, Any],
    new_student: Callable[[], Awaitable[dict[str, Any]]],
    session_factory: Sessions,
) -> None:
    quiet = await new_student()  # follows, never turned push on, has no device
    pushy = await new_student()  # follows, opted in, has a device
    stranger = await new_student()  # follows nothing
    other_exam = await new_student()  # follows a different exam
    await follow(client, quiet)
    await follow(client, pushy)
    await opt_in(client, pushy)
    await add_device(client, pushy, "fcm-token-inbox-1-" + "x" * 24)
    await follow(client, other_exam, "bpsc")

    await publish(client, session_factory, staff)

    assert len(await rows_for(session_factory, quiet)) == 1
    assert len(await rows_for(session_factory, pushy)) == 1
    assert await rows_for(session_factory, stranger) == []
    assert await rows_for(session_factory, other_exam) == []
    async with session_factory() as session:  # the push queue is unchanged: only the opted-in student
        assert await session.scalar(select(func.count()).select_from(NotificationDelivery)) == 1

    item = (await client.get(INBOX, headers=bearer(quiet))).json()["items"][0]
    assert item["category"] == "exam_events"
    assert item["deep_link"] == "/dates?exam=ssc-cgl"
    assert item["title"].startswith("New date")
    assert "Tier 1 examination" in item["body"]
    assert item["read_at"] is None
    assert (await client.get(f"{INBOX}/unread-count", headers=bearer(quiet))).json() == {"count": 1}
    assert (await client.get(f"{INBOX}/unread-count", headers=bearer(stranger))).json() == {"count": 0}


async def test_a_producer_run_twice_writes_one_row_per_student(
    client: AsyncClient,
    staff: dict[str, Any],
    student: dict[str, Any],
    session_factory: Sessions,
) -> None:
    await follow(client, student)
    event = await make(client, staff, starts_on=day(30))
    key = uuid.uuid4()
    for _ in range(3):  # an outbox event redelivered, a reminder job run twice
        await dispatch.enqueue_for_exam_event(
            session_factory, dedupe_key=key, exam_event_id=uuid.UUID(event["id"]), variant="new"
        )
    assert len(await rows_for(session_factory, student)) == 1
    await dispatch.enqueue_for_exam_event(  # a different notification is a different row
        session_factory, dedupe_key=uuid.uuid4(), exam_event_id=uuid.UUID(event["id"]), variant="changed"
    )
    assert len(await rows_for(session_factory, student)) == 2


async def test_the_text_is_in_the_students_language(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], session_factory: Sessions
) -> None:
    await follow(client, student)
    changed = await client.patch(
        "/api/v1/users/me", headers=bearer(student), json={"preferred_language": "hi"}
    )
    assert changed.status_code == 200, changed.text
    await publish(client, session_factory, staff)
    [row] = await rows_for(session_factory, student)
    assert row.title.startswith("नई तारीख़")


async def test_a_date_for_one_stage_skips_students_aiming_at_another(
    client: AsyncClient,
    staff: dict[str, Any],
    new_student: Callable[[], Awaitable[dict[str, Any]]],
    session_factory: Sessions,
) -> None:
    whole, tier1, tier2 = await new_student(), await new_student(), await new_student()
    await follow_stage(client, whole, None)
    await follow_stage(client, tier1, "tier-1")
    await follow_stage(client, tier2, "tier-2")
    await publish(client, session_factory, staff, stage_slug="tier-1")
    assert [len(await rows_for(session_factory, u)) for u in (whole, tier1, tier2)] == [1, 1, 0]


async def test_a_plan_rebuilt_notice_goes_only_to_the_named_student_and_links_to_the_plan(
    client: AsyncClient,
    staff: dict[str, Any],
    new_student: Callable[[], Awaitable[dict[str, Any]]],
    session_factory: Sessions,
) -> None:
    mine, other = await new_student(), await new_student()
    await follow(client, mine)
    await follow(client, other)
    event = await make(client, staff, starts_on=day(30))
    await dispatch.enqueue_for_exam_event(
        session_factory,
        dedupe_key=uuid.uuid4(),
        exam_event_id=uuid.UUID(event["id"]),
        variant="plan",
        user_ids=[await user_id(session_factory, mine)],
    )
    [row] = await rows_for(session_factory, mine)
    assert row.deep_link == "/study-plan"
    assert row.title.startswith("Study plan updated")
    assert await rows_for(session_factory, other) == []


async def test_an_unpublished_event_writes_nothing(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], session_factory: Sessions
) -> None:
    await follow(client, student)
    draft = await make(client, staff, publish=False, starts_on=day(30))
    queued = await dispatch.enqueue_for_exam_event(
        session_factory, dedupe_key=uuid.uuid4(), exam_event_id=uuid.UUID(draft["id"]), variant="new"
    )
    assert queued == 0
    assert await rows_for(session_factory, student) == []


# ── the routes ──────────────────────────────────────────────────────────────────────────────────


async def seed(sessions: Sessions, owner: dict[str, Any], count: int, *, read: int = 0) -> list[uuid.UUID]:
    """`count` inbox rows for `owner`, oldest first; the oldest `read` of them already read."""
    uid = await user_id(sessions, owner)
    ids: list[uuid.UUID] = []
    async with sessions() as session, session.begin():
        for n in range(count):
            row = InboxItem(
                id=uuid7(),
                user_id=uid,
                category="general",
                title=f"Title {n}",
                body=f"Body {n}",
                deep_link="/notifications",
                dedupe_key=uuid.uuid4(),
                read_at=utcnow() - timedelta(minutes=1) if n < read else None,
            )
            session.add(row)
            ids.append(row.id)
            await session.flush()
    return ids


async def test_the_inbox_lists_newest_first_in_pages_and_can_show_only_unread(
    client: AsyncClient, student: dict[str, Any], session_factory: Sessions
) -> None:
    await seed(session_factory, student, 5, read=2)
    first = (await client.get(f"{INBOX}?limit=2", headers=bearer(student))).json()
    assert [i["title"] for i in first["items"]] == ["Title 4", "Title 3"]
    assert first["has_more"] is True and first["next_cursor"]
    second = (await client.get(f"{INBOX}?limit=2&cursor={first['next_cursor']}", headers=bearer(student))).json()
    assert [i["title"] for i in second["items"]] == ["Title 2", "Title 1"]
    third = (await client.get(f"{INBOX}?limit=2&cursor={second['next_cursor']}", headers=bearer(student))).json()
    assert [i["title"] for i in third["items"]] == ["Title 0"] and third["has_more"] is False

    unread = (await client.get(f"{INBOX}?unread_only=true", headers=bearer(student))).json()
    assert [i["title"] for i in unread["items"]] == ["Title 4", "Title 3", "Title 2"]
    assert (await client.get(f"{INBOX}/unread-count", headers=bearer(student))).json() == {"count": 3}
    bad = await client.get(f"{INBOX}?cursor=not-a-cursor", headers=bearer(student))
    assert bad.status_code == 400


async def test_reading_is_idempotent_and_read_all_marks_the_rest(
    client: AsyncClient, student: dict[str, Any], session_factory: Sessions
) -> None:
    ids = await seed(session_factory, student, 4)
    first = await client.post(f"{INBOX}/{ids[3]}/read", headers=bearer(student))
    assert first.status_code == 200 and first.json()["read_at"]
    again = await client.post(f"{INBOX}/{ids[3]}/read", headers=bearer(student))
    assert again.json()["read_at"] == first.json()["read_at"]  # the first read time is kept
    assert (await client.get(f"{INBOX}/unread-count", headers=bearer(student))).json() == {"count": 3}

    everything = await client.post(f"{INBOX}/read-all", headers=bearer(student))
    assert everything.json() == {"marked": 3}
    assert (await client.post(f"{INBOX}/read-all", headers=bearer(student))).json() == {"marked": 0}
    assert (await client.get(f"{INBOX}/unread-count", headers=bearer(student))).json() == {"count": 0}


async def test_a_notification_can_be_deleted_and_only_by_its_owner(
    client: AsyncClient,
    student: dict[str, Any],
    new_student: Callable[[], Awaitable[dict[str, Any]]],
    session_factory: Sessions,
) -> None:
    mine = await seed(session_factory, student, 2)
    stranger = await new_student()
    for call in (
        client.post(f"{INBOX}/{mine[0]}/read", headers=bearer(stranger)),
        client.delete(f"{INBOX}/{mine[0]}", headers=bearer(stranger)),
    ):
        response = await call
        assert (response.status_code, response.json()["error"]["code"]) == (404, "notification_not_found")
    assert (await client.get(f"{INBOX}/unread-count", headers=bearer(student))).json() == {"count": 2}

    assert (await client.delete(f"{INBOX}/{mine[0]}", headers=bearer(student))).status_code == 204
    assert (await client.delete(f"{INBOX}/{mine[0]}", headers=bearer(student))).status_code == 404
    left = (await client.get(INBOX, headers=bearer(student))).json()["items"]
    assert [i["id"] for i in left] == [str(mine[1])]
    # Someone else's inbox never mixes in.
    assert (await client.get(INBOX, headers=bearer(stranger))).json()["items"] == []


async def test_every_inbox_route_needs_a_signed_in_user(client: AsyncClient) -> None:
    some = uuid.uuid4()
    for method, path in (
        ("GET", INBOX),
        ("GET", f"{INBOX}/unread-count"),
        ("POST", f"{INBOX}/read-all"),
        ("POST", f"{INBOX}/{some}/read"),
        ("DELETE", f"{INBOX}/{some}"),
    ):
        assert (await client.request(method, path)).status_code == 401, (method, path)


async def test_the_inbox_is_never_cached(client: AsyncClient, student: dict[str, Any]) -> None:
    for path in (INBOX, f"{INBOX}/unread-count"):
        assert (await client.get(path, headers=bearer(student))).headers["Cache-Control"] == "private, no-store"
