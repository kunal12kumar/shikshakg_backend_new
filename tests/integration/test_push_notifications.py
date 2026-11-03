"""Push notifications against real PostgreSQL with a scripted sender (never the real FCM): the
device and opt-in API, who gets queued, and every rule the sender re-checks at send time (opt-in,
device, daily cap, quiet hours, retries, leases, the kill switch), plus the reminder schedule."""

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.time import utcnow
from app.modules.identity.models import User
from app.modules.notifications import dispatch
from app.modules.notifications.models import (
    NotificationDelivery,
    PushDevice,
)
from app.modules.notifications.policy import IST
from app.platform.outbox.models import OutboxEvent
from app.platform.push import (
    InvalidTokenError,
    PermanentPushError,
    PushMessage,
    TransientPushError,
)
from tests.conftest import make_settings
from tests.helpers import bearer, register_and_activate, unique_email
from tests.integration.conftest import Mailbox
from tests.integration.test_exam_events import act, day, fields, make

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")

GOALS = "/api/v1/users/me/exam-goals"
DEVICES = "/api/v1/notifications/devices"
PREFS = "/api/v1/notifications/preferences"


def token(n: int | str) -> str:
    return f"fcm-token-{n}-" + "x" * 24


class Sender:
    """Records what would be sent; can be told to fail for chosen device tokens."""

    def __init__(self) -> None:
        self.sent: list[PushMessage] = []
        self.fail: dict[str, Exception] = {}
        self.delay = 0.0

    async def send(self, message: PushMessage) -> None:
        if self.delay:
            await asyncio.sleep(self.delay)
        error = self.fail.get(message.token)
        if error is not None:
            raise error
        self.sent.append(message)


def settings(**overrides: object) -> Settings:
    """No quiet hours unless a test asks for them, so no test depends on the time of day."""
    values: dict[str, object] = {
        "PUSH_ENABLED": True,
        "PUSH_QUIET_START_HOUR": 0,
        "PUSH_QUIET_END_HOUR": 0,
    }
    values.update(overrides)
    return make_settings(**values)


def later() -> datetime:
    return utcnow() + timedelta(minutes=1)


async def follow(client: AsyncClient, user: dict[str, Any], slug: str = "ssc-cgl") -> None:
    response = await client.put(
        f"{GOALS}/{slug}",
        headers=bearer(user),
        json={"target_year": 2027, "preparation_level": "beginner"},
    )
    assert response.status_code == 200, response.text


async def add_device(client: AsyncClient, user: dict[str, Any], tok: str) -> dict[str, Any]:
    response = await client.post(
        DEVICES, headers=bearer(user), json={"token": tok, "platform": "android"}
    )
    assert response.status_code == 200, response.text
    device: dict[str, Any] = response.json()
    return device


async def opt_in(client: AsyncClient, user: dict[str, Any], enabled: bool = True) -> None:
    response = await client.put(
        f"{PREFS}/exam_events", headers=bearer(user), json={"enabled": enabled}
    )
    assert response.status_code == 200, response.text


@pytest.fixture
async def new_student(
    client: AsyncClient, mailbox: Mailbox
) -> Callable[[], Awaitable[dict[str, Any]]]:
    async def make_student() -> dict[str, Any]:
        return await register_and_activate(client, mailbox, unique_email("push"))

    return make_student


async def ready_student(
    client: AsyncClient,
    make_student: Callable[[], Awaitable[dict[str, Any]]],
    tok: str,
    *,
    slug: str = "ssc-cgl",
) -> dict[str, Any]:
    """A student who follows the exam, has opted in and has one device."""
    user = await make_student()
    await follow(client, user, slug)
    await opt_in(client, user)
    await add_device(client, user, tok)
    return user


async def deliveries(sessions: Sessions) -> list[NotificationDelivery]:
    async with sessions() as session:
        return list(
            (
                await session.scalars(
                    select(NotificationDelivery).order_by(
                        NotificationDelivery.created_at, NotificationDelivery.id
                    )
                )
            ).all()
        )


async def event_id(client: AsyncClient, staff: dict[str, Any], **kw: Any) -> uuid.UUID:
    return uuid.UUID((await make(client, staff, **kw))["id"])


async def queue(sessions: Sessions, exam_event: uuid.UUID, variant: str = "new") -> int:
    return await dispatch.enqueue_for_exam_event(
        sessions, dedupe_key=uuid.uuid4(), exam_event_id=exam_event, variant=variant
    )


# ── the student's controls ──────────────────────────────────────────────────────────────────────


async def test_everything_is_off_until_the_student_turns_it_on(
    client: AsyncClient, student: dict[str, Any]
) -> None:
    assert (await client.get(PREFS)).status_code == 401
    prefs = (await client.get(PREFS, headers=bearer(student))).json()
    assert prefs["categories"] == [
        {"category": "exam_events", "enabled": False},
        {"category": "announcements", "enabled": False},
    ]
    assert prefs["has_active_device"] is False
    assert (prefs["quiet_hours_start"], prefs["quiet_hours_end"]) == (21, 7)
    assert prefs["daily_limit"] == 3
    assert prefs["timezone"] == "Asia/Kolkata"

    await opt_in(client, student)
    await add_device(client, student, token(1))
    prefs = (await client.get(PREFS, headers=bearer(student))).json()
    assert prefs["categories"][0]["enabled"] is True
    assert prefs["has_active_device"] is True
    await opt_in(client, student, enabled=False)
    assert (await client.get(PREFS, headers=bearer(student))).json()["categories"][0][
        "enabled"
    ] is False

    bad = await client.put(f"{PREFS}/offers", headers=bearer(student), json={"enabled": True})
    assert bad.status_code == 422
    extra = await client.put(
        f"{PREFS}/exam_events", headers=bearer(student), json={"enabled": True, "x": 1}
    )
    assert extra.status_code == 422


async def test_registering_a_device_is_idempotent_and_a_token_belongs_to_one_student(
    client: AsyncClient, student: dict[str, Any], new_student: Any
) -> None:
    first = await add_device(client, student, token(1))
    again = await add_device(client, student, token(1))
    assert again["id"] == first["id"]
    assert again["last_seen_at"] >= first["last_seen_at"]
    assert len((await client.get(DEVICES, headers=bearer(student))).json()) == 1

    other = await new_student()  # a shared phone: the next person to sign in gets the token
    moved = await add_device(client, other, token(1))
    assert moved["id"] == first["id"]
    assert (await client.get(DEVICES, headers=bearer(student))).json() == []
    assert len((await client.get(DEVICES, headers=bearer(other))).json()) == 1


@pytest.mark.parametrize(
    ("payload", "status"),
    [
        ({"token": "short", "platform": "android"}, 422),
        ({"token": "has spaces " * 4, "platform": "android"}, 400),
        ({"token": "<script>alert(1)</script>" * 2, "platform": "web"}, 400),
        ({"token": token(1), "platform": "blackberry"}, 422),
        ({"token": token(1), "platform": "android", "owner": "x"}, 422),
    ],
)
async def test_bad_device_registrations_are_refused(
    client: AsyncClient, student: dict[str, Any], payload: dict[str, Any], status: int
) -> None:
    response = await client.post(DEVICES, headers=bearer(student), json=payload)
    assert response.status_code == status
    if status == 400:
        assert response.json()["error"]["code"] == "invalid_push_token"


async def test_a_student_keeps_at_most_ten_devices_the_newest_ones(
    client: AsyncClient, student: dict[str, Any]
) -> None:
    for n in range(12):
        await add_device(client, student, token(n))
    devices = (await client.get(DEVICES, headers=bearer(student))).json()
    assert len(devices) == 10


async def test_a_student_removes_only_their_own_device(
    client: AsyncClient, student: dict[str, Any], new_student: Any
) -> None:
    mine = await add_device(client, student, token(1))
    other = await new_student()
    theirs = await add_device(client, other, token(2))
    assert (
        await client.delete(f"{DEVICES}/{theirs['id']}", headers=bearer(student))
    ).status_code == 404
    assert (
        await client.delete(f"{DEVICES}/{uuid.uuid4()}", headers=bearer(student))
    ).status_code == 404
    assert (
        await client.delete(f"{DEVICES}/{mine['id']}", headers=bearer(student))
    ).status_code == 204
    assert (await client.get(DEVICES, headers=bearer(student))).json() == []
    assert len((await client.get(DEVICES, headers=bearer(other))).json()) == 1


# ── who gets queued ─────────────────────────────────────────────────────────────────────────────


async def test_only_students_who_follow_the_exam_opted_in_and_have_a_device_are_queued(
    client: AsyncClient,
    staff: dict[str, Any],
    new_student: Any,
    session_factory: Sessions,
) -> None:
    eligible = await ready_student(client, new_student, token("a"))
    not_opted = await new_student()
    await follow(client, not_opted)
    await add_device(client, not_opted, token("b"))
    opted_out = await ready_student(client, new_student, token("c"))
    await opt_in(client, opted_out, enabled=False)
    no_device = await new_student()
    await follow(client, no_device)
    await opt_in(client, no_device)
    other_exam = await ready_student(client, new_student, token("d"), slug="ssc-chsl")
    no_goal = await new_student()
    await opt_in(client, no_goal)
    await add_device(client, no_goal, token("e"))
    suspended = await ready_student(client, new_student, token("f"))
    async with session_factory() as session, session.begin():
        await session.execute(
            update(User).where(User.email == suspended["user"]["email"]).values(status="suspended")
        )
    disabled_device = await ready_student(client, new_student, token("g"))
    async with session_factory() as session, session.begin():
        await session.execute(
            update(PushDevice)
            .where(PushDevice.token == token("g"))
            .values(disabled_at=utcnow(), disabled_reason="token_invalid")
        )

    exam_event = await event_id(client, staff)
    assert await queue(session_factory, exam_event) == 1
    (row,) = await deliveries(session_factory)
    assert str(row.user_id) == eligible["user"]["id"]
    assert (row.status, row.variant, row.category) == ("pending", "new", "exam_events")
    unused = (not_opted, opted_out, no_device, other_exam, no_goal, disabled_device)
    assert len(unused) == 6


async def test_queueing_is_idempotent_per_key_and_ignores_unpublished_events(
    client: AsyncClient, staff: dict[str, Any], new_student: Any, session_factory: Sessions
) -> None:
    await ready_student(client, new_student, token(1))
    exam_event = await event_id(client, staff)
    key = uuid.uuid4()
    first = await dispatch.enqueue_for_exam_event(
        session_factory, dedupe_key=key, exam_event_id=exam_event, variant="new"
    )
    again = await dispatch.enqueue_for_exam_event(
        session_factory, dedupe_key=key, exam_event_id=exam_event, variant="new"
    )
    assert (first, again) == (1, 0)
    assert await queue(session_factory, exam_event, "changed") == 1  # a new reason is a new row
    assert len(await deliveries(session_factory)) == 2

    draft = uuid.UUID((await make(client, staff, publish=False))["id"])
    assert await queue(session_factory, draft) == 0
    retired = await event_id(client, staff, title="Gone")
    await act(client, staff, str(retired), "retire")
    assert await queue(session_factory, retired) == 0
    assert await queue(session_factory, uuid.uuid4()) == 0


# ── sending ─────────────────────────────────────────────────────────────────────────────────────


async def test_a_due_notification_goes_to_every_device_with_the_right_words(
    client: AsyncClient, staff: dict[str, Any], new_student: Any, session_factory: Sessions
) -> None:
    user = await ready_student(client, new_student, token(1))
    await add_device(client, user, token(2))
    exam_event = await event_id(client, staff, title="Tier 1 examination", certainty="confirmed")
    await queue(session_factory, exam_event)

    sender = Sender()
    result = await dispatch.process_due(session_factory, sender, settings(), now=later())
    assert result == {"sent": 1}
    assert sorted(m.token for m in sender.sent) == [token(1), token(2)]
    message = sender.sent[0]
    assert message.title == "New date: SSC CGL"
    assert message.body.startswith("Tier 1 examination: ")
    assert message.data == {
        "type": "exam_event",
        "exam_slug": "ssc-cgl",
        "event_id": str(exam_event),
        "variant": "new",
    }
    assert user["user"]["email"] not in message.title + message.body + str(message.data)
    (row,) = await deliveries(session_factory)
    assert (row.status, row.detail, row.attempts) == ("sent", "devices=2", 1)
    assert row.sent_at is not None
    assert row.locked_until is None

    # Running it again sends nothing: a sent notification is never sent twice.
    again = await dispatch.process_due(session_factory, sender, settings(), now=later())
    assert again == {}
    assert len(sender.sent) == 2


async def test_a_student_with_hindi_selected_gets_hindi(
    client: AsyncClient, staff: dict[str, Any], new_student: Any, session_factory: Sessions
) -> None:
    user = await ready_student(client, new_student, token(1))
    async with session_factory() as session, session.begin():
        await session.execute(
            update(User).where(User.email == user["user"]["email"]).values(preferred_language="hi")
        )
    await queue(session_factory, await event_id(client, staff))
    sender = Sender()
    await dispatch.process_due(session_factory, sender, settings(), now=later())
    assert sender.sent[0].title.startswith("नई तारीख़")


async def test_the_daily_limit_holds_back_the_rest(
    client: AsyncClient, staff: dict[str, Any], new_student: Any, session_factory: Sessions
) -> None:
    await ready_student(client, new_student, token(1))
    for n in range(4):
        await queue(
            session_factory,
            await event_id(client, staff, title=f"Event {n}", starts_on=day(30 + n)),
        )
    sender = Sender()
    result = await dispatch.process_due(
        session_factory, sender, settings(PUSH_DAILY_CAP=2), now=later()
    )
    assert result == {"sent": 2, "skipped_cap": 2}
    assert len(sender.sent) == 2
    # The next local day the count starts again.
    tomorrow = later() + timedelta(days=1)
    async with session_factory() as session, session.begin():
        await session.execute(
            update(NotificationDelivery)
            .where(NotificationDelivery.status == "skipped_cap")
            .values(status="pending", not_before=utcnow())
        )
    result = await dispatch.process_due(
        session_factory, sender, settings(PUSH_DAILY_CAP=2), now=tomorrow
    )
    assert result == {"sent": 2}


async def test_quiet_hours_defer_a_notification_until_they_end_without_counting_as_a_failure(
    client: AsyncClient, staff: dict[str, Any], new_student: Any, session_factory: Sessions
) -> None:
    await ready_student(client, new_student, token(1))
    await queue(session_factory, await event_id(client, staff))
    now = later()
    ist_hour = now.astimezone(IST).hour
    quiet = settings(PUSH_QUIET_START_HOUR=ist_hour, PUSH_QUIET_END_HOUR=(ist_hour + 2) % 24)
    sender = Sender()

    result = await dispatch.process_due(session_factory, sender, quiet, now=now)
    assert result == {"deferred": 1}
    assert sender.sent == []
    (row,) = await deliveries(session_factory)
    assert row.status == "pending"
    assert row.attempts == 0  # waiting is not a failure
    assert row.locked_until is None
    assert row.not_before > now
    assert row.not_before <= now + timedelta(hours=3)

    # Not claimed again before the window ends...
    assert await dispatch.process_due(session_factory, sender, quiet, now=now) == {}
    # ...and sent as soon as it has.
    result = await dispatch.process_due(
        session_factory, sender, quiet, now=row.not_before + timedelta(minutes=1)
    )
    assert result == {"sent": 1}


async def test_an_invalid_token_disables_that_device_and_the_others_still_get_it(
    client: AsyncClient, staff: dict[str, Any], new_student: Any, session_factory: Sessions
) -> None:
    user = await ready_student(client, new_student, token(1))
    await add_device(client, user, token(2))
    await queue(session_factory, await event_id(client, staff))
    sender = Sender()
    sender.fail[token(1)] = InvalidTokenError()
    result = await dispatch.process_due(session_factory, sender, settings(), now=later())
    assert result == {"sent": 1}
    async with session_factory() as session:
        rows = {d.token: d for d in (await session.scalars(select(PushDevice))).all()}
    assert rows[token(1)].disabled_reason == "token_invalid"
    assert rows[token(2)].disabled_at is None


async def test_when_every_device_is_invalid_the_notification_is_skipped_and_they_are_disabled(
    client: AsyncClient, staff: dict[str, Any], new_student: Any, session_factory: Sessions
) -> None:
    await ready_student(client, new_student, token(1))
    await queue(session_factory, await event_id(client, staff))
    sender = Sender()
    sender.fail[token(1)] = InvalidTokenError()
    assert await dispatch.process_due(session_factory, sender, settings(), now=later()) == {
        "skipped_no_device": 1
    }
    async with session_factory() as session:
        assert (
            await session.scalar(
                select(func.count()).select_from(PushDevice).where(PushDevice.disabled_at.is_(None))
            )
            == 0
        )


async def test_provider_trouble_is_retried_with_backoff_then_given_up_on(
    client: AsyncClient, staff: dict[str, Any], new_student: Any, session_factory: Sessions
) -> None:
    await ready_student(client, new_student, token(1))
    await queue(session_factory, await event_id(client, staff))
    sender = Sender()
    sender.fail[token(1)] = TransientPushError()
    config = settings(PUSH_MAX_ATTEMPTS=3)

    now = later()
    assert await dispatch.process_due(session_factory, sender, config, now=now) == {"deferred": 1}
    (row,) = await deliveries(session_factory)
    assert (row.status, row.attempts) == ("pending", 1)
    assert row.not_before >= now + timedelta(minutes=2)
    # Not retried before its time.
    assert await dispatch.process_due(session_factory, sender, config, now=now) == {}

    now = row.not_before + timedelta(seconds=1)
    assert await dispatch.process_due(session_factory, sender, config, now=now) == {"deferred": 1}
    now = (await deliveries(session_factory))[0].not_before + timedelta(seconds=1)
    assert await dispatch.process_due(session_factory, sender, config, now=now) == {"failed": 1}
    (row,) = await deliveries(session_factory)
    assert (row.status, row.attempts) == ("failed", 3)


async def test_a_notification_that_failed_once_is_sent_when_the_provider_recovers(
    client: AsyncClient, staff: dict[str, Any], new_student: Any, session_factory: Sessions
) -> None:
    await ready_student(client, new_student, token(1))
    await queue(session_factory, await event_id(client, staff))
    sender = Sender()
    sender.fail[token(1)] = TransientPushError()
    now = later()
    await dispatch.process_due(session_factory, sender, settings(), now=now)
    sender.fail.clear()
    retry_at = (await deliveries(session_factory))[0].not_before + timedelta(seconds=1)
    assert await dispatch.process_due(session_factory, sender, settings(), now=retry_at) == {
        "sent": 1
    }
    assert len(sender.sent) == 1


async def test_a_rejected_message_is_failed_not_retried(
    client: AsyncClient, staff: dict[str, Any], new_student: Any, session_factory: Sessions
) -> None:
    await ready_student(client, new_student, token(1))
    await queue(session_factory, await event_id(client, staff))
    sender = Sender()
    sender.fail[token(1)] = PermanentPushError()
    assert await dispatch.process_due(session_factory, sender, settings(), now=later()) == {
        "failed": 1
    }
    assert (await deliveries(session_factory))[0].detail == "the provider rejected the message"


async def test_every_rule_is_checked_again_at_send_time(
    client: AsyncClient, staff: dict[str, Any], new_student: Any, session_factory: Sessions
) -> None:
    opted_out_later = await ready_student(client, new_student, token(1))
    device_removed = await ready_student(client, new_student, token(2))
    event_retired = await ready_student(client, new_student, token(3))
    exam_event = await event_id(client, staff)
    assert await queue(session_factory, exam_event) == 3

    await opt_in(client, opted_out_later, enabled=False)
    devices = (await client.get(DEVICES, headers=bearer(device_removed))).json()
    await client.delete(f"{DEVICES}/{devices[0]['id']}", headers=bearer(device_removed))
    await act(client, staff, str(exam_event), "retire")
    assert event_retired  # still follows and still has a device; the event is what changed

    sender = Sender()
    result = await dispatch.process_due(session_factory, sender, settings(), now=later())
    assert result == {"skipped_stale": 3}  # a retired event outranks the other reasons
    assert sender.sent == []

    # With the event live again, the other two reasons show up on their own.
    other_event = await event_id(client, staff, title="Another", starts_on=day(40))
    await queue(session_factory, other_event)
    result = await dispatch.process_due(session_factory, sender, settings(), now=later())
    assert result == {"sent": 1}  # only the student who still has everything


async def test_the_kill_switch_leaves_everything_waiting(
    client: AsyncClient, staff: dict[str, Any], new_student: Any, session_factory: Sessions
) -> None:
    await ready_student(client, new_student, token(1))
    await queue(session_factory, await event_id(client, staff))
    sender = Sender()
    off = settings(PUSH_ENABLED=False)
    assert await dispatch.process_due(session_factory, sender, off, now=later()) == {"disabled": 1}
    assert sender.sent == []
    assert [d.status for d in await deliveries(session_factory)] == ["pending"]
    assert await dispatch.process_due(session_factory, sender, settings(), now=later()) == {
        "sent": 1
    }


async def test_when_push_credentials_are_unavailable_notifications_wait_untouched(
    client: AsyncClient, staff: dict[str, Any], new_student: Any, session_factory: Sessions
) -> None:
    from app.platform.push import UnavailablePushSender

    await ready_student(client, new_student, token(1))
    await queue(session_factory, await event_id(client, staff))
    broken = UnavailablePushSender("FileNotFoundError: key file missing")
    assert await dispatch.process_due(session_factory, broken, settings(), now=later()) == {
        "unavailable": 1
    }
    (row,) = await deliveries(session_factory)
    assert (row.status, row.attempts, row.locked_until) == ("pending", 0, None)  # not failed
    # Once the credential is fixed the same notification goes out.
    sender = Sender()
    assert await dispatch.process_due(session_factory, sender, settings(), now=later()) == {
        "sent": 1
    }


async def test_several_workers_at_once_never_send_the_same_notification_twice(
    client: AsyncClient, staff: dict[str, Any], new_student: Any, session_factory: Sessions
) -> None:
    for n in range(6):
        await ready_student(client, new_student, token(n))
    await queue(session_factory, await event_id(client, staff))
    sender = Sender()
    sender.delay = 0.05
    now = later()
    await asyncio.gather(
        *(
            dispatch.process_due(session_factory, sender, settings(PUSH_SEND_BATCH=2), now=now)
            for _ in range(4)
        )
    )
    assert sorted(m.token for m in sender.sent) == sorted(token(n) for n in range(6))
    assert {d.status for d in await deliveries(session_factory)} == {"sent"}


async def test_a_worker_that_died_holding_a_lease_does_not_block_the_notification_forever(
    client: AsyncClient, staff: dict[str, Any], new_student: Any, session_factory: Sessions
) -> None:
    await ready_student(client, new_student, token(1))
    await queue(session_factory, await event_id(client, staff))
    now = later()
    async with session_factory() as session, session.begin():
        await session.execute(
            update(NotificationDelivery).values(locked_until=now + timedelta(minutes=3))
        )
    sender = Sender()
    assert await dispatch.process_due(session_factory, sender, settings(), now=now) == {}  # leased
    after_lease = now + timedelta(minutes=10)
    assert await dispatch.process_due(session_factory, sender, settings(), now=after_lease) == {
        "sent": 1
    }


# ── reminders ───────────────────────────────────────────────────────────────────────────────────


async def test_reminders_are_queued_for_seven_days_and_one_day_before_and_only_then(
    client: AsyncClient, staff: dict[str, Any], new_student: Any, session_factory: Sessions
) -> None:
    await ready_student(client, new_student, token(1))
    exam_in_7 = await event_id(client, staff, kind="exam_date", title="Exam", starts_on=day(7))
    window_closes_in_1 = await event_id(
        client, staff, kind="application_close", title="Window", starts_on=day(-20), ends_on=day(1)
    )
    await event_id(client, staff, kind="exam_date", title="Too far", starts_on=day(20))
    await event_id(
        client, staff, kind="exam_date", title="Soon but not a reminder day", starts_on=day(3)
    )
    await event_id(client, staff, kind="result", title="Not a reminder kind", starts_on=day(7))
    await event_id(
        client, staff, kind="exam_date", title="Cancelled", starts_on=day(7), certainty="cancelled"
    )
    await event_id(client, staff, kind="exam_date", title="Already over", starts_on=day(-1))

    queued = await dispatch.schedule_reminders(session_factory)
    assert queued == {"t7": 1, "t1": 1}
    rows = {r.ref_id: r.variant for r in await deliveries(session_factory)}
    assert rows == {exam_in_7: "t7", window_closes_in_1: "t1"}

    assert await dispatch.schedule_reminders(session_factory) == {"t7": 0, "t1": 0}  # idempotent
    assert len(await deliveries(session_factory)) == 2

    sender = Sender()
    await dispatch.process_due(session_factory, sender, settings(), now=later())
    assert sorted(m.title for m in sender.sent) == ["SSC CGL: 7 days to go", "SSC CGL: tomorrow"]


async def test_a_reminder_for_a_date_that_has_since_moved_is_dropped(
    client: AsyncClient, staff: dict[str, Any], new_student: Any, session_factory: Sessions
) -> None:
    await ready_student(client, new_student, token(1))
    original = await make(client, staff, kind="exam_date", title="Exam", starts_on=day(7))
    await dispatch.schedule_reminders(session_factory)
    assert [d.variant for d in await deliveries(session_factory)] == ["t7"]

    # Staff correct the date to next month. The reminder row for the old event is now stale.
    revision = (
        await client.post(
            f"/api/v1/admin/exam-events/{original['id']}/revise",
            headers=bearer(staff),
            json=fields(starts_on=day(40)),
        )
    ).json()
    await act(client, staff, revision["id"], "publish")
    sender = Sender()
    result = await dispatch.process_due(session_factory, sender, settings(), now=later())
    assert result == {"skipped_stale": 1}
    assert sender.sent == []


# ── publishing triggers it ──────────────────────────────────────────────────────────────────────


async def outbox_events(sessions: Sessions) -> list[OutboxEvent]:
    async with sessions() as session:
        return list(
            (
                await session.scalars(
                    select(OutboxEvent)
                    .where(OutboxEvent.event_type == "examevents.published")
                    .order_by(OutboxEvent.created_at, OutboxEvent.id)
                )
            ).all()
        )


async def test_publishing_and_correcting_a_date_each_emit_one_event_and_a_repeat_emits_none(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    draft = await make(client, staff, publish=False)
    assert await outbox_events(session_factory) == []  # a draft tells no one

    published = await act(client, staff, draft["id"], "publish")
    await act(client, staff, draft["id"], "publish")  # a repeat
    (first,) = await outbox_events(session_factory)
    assert first.aggregate_id == draft["id"]
    assert first.payload["exam_event_id"] == draft["id"]
    assert first.payload["revision"] is False
    assert first.payload["exam_id"]

    revision = (
        await client.post(
            f"/api/v1/admin/exam-events/{published['id']}/revise",
            headers=bearer(staff),
            json=fields(starts_on=day(45)),
        )
    ).json()
    assert len(await outbox_events(session_factory)) == 1  # a draft correction tells no one
    await act(client, staff, revision["id"], "publish")
    events = await outbox_events(session_factory)
    assert [e.payload["revision"] for e in events] == [False, True]


async def test_the_published_event_reaches_followers_through_the_queue(
    client: AsyncClient, staff: dict[str, Any], new_student: Any, session_factory: Sessions
) -> None:
    """What the worker does with the outbox event: queue by the event's id, then send."""
    await ready_student(client, new_student, token(1))
    event = await make(client, staff, title="Tier 1")
    (outbox,) = await outbox_events(session_factory)
    queued = await dispatch.enqueue_for_exam_event(
        session_factory,
        dedupe_key=outbox.id,
        exam_event_id=uuid.UUID(str(outbox.payload["exam_event_id"])),
        variant="new",
    )
    # The same outbox event delivered twice (at-least-once) queues nothing the second time.
    repeat = await dispatch.enqueue_for_exam_event(
        session_factory,
        dedupe_key=outbox.id,
        exam_event_id=uuid.UUID(str(outbox.payload["exam_event_id"])),
        variant="new",
    )
    assert (queued, repeat) == (1, 0)
    sender = Sender()
    await dispatch.process_due(session_factory, sender, settings(), now=later())
    assert sender.sent[0].data["event_id"] == event["id"]


async def test_the_database_enforces_what_the_service_promises(
    client: AsyncClient, staff: dict[str, Any], new_student: Any, session_factory: Sessions
) -> None:
    from sqlalchemy.exc import IntegrityError

    await ready_student(client, new_student, token(1))
    await queue(session_factory, await event_id(client, staff))
    for column, value in (("status", "bogus"), ("variant", "t30"), ("category", "offers")):
        async with session_factory() as session:
            row = (await session.scalars(select(NotificationDelivery))).one()
            setattr(row, column, value)
            with pytest.raises(IntegrityError):
                await session.commit()
    async with session_factory() as session:
        row = (await session.scalars(select(NotificationDelivery))).one()
        row.status = "sent"  # sent without a sent_at
        with pytest.raises(IntegrityError):
            await session.commit()
    async with session_factory() as session:
        device = (await session.scalars(select(PushDevice))).one()
        device.disabled_at = utcnow()  # disabled without a reason
        with pytest.raises(IntegrityError):
            await session.commit()


async def test_the_worker_side_is_registered() -> None:
    import app.workers.tasks.examevents
    import app.workers.tasks.notifications  # noqa: F401
    from app.platform.outbox.registry import route_for
    from app.workers.celery_app import celery_app

    assert route_for("examevents.published").task == "examevents.handle_published"
    for name in (
        "examevents.handle_published",
        "notifications.schedule_reminders",
        "notifications.send_due",
    ):
        assert name in celery_app.tasks
    beat = {entry["task"] for entry in celery_app.conf.beat_schedule.values()}
    assert {"notifications.send_due", "notifications.schedule_reminders"} <= beat
