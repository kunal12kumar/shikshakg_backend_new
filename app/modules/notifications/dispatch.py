"""Turning exam events into push notifications, and sending them safely.

Producers (an outbox event when a date is published or corrected, and a daily reminder job) only
INSERT delivery rows for the students who are eligible: they follow the exam, have turned the
category on, and have a device. The unique `(dedupe_key, user_id)` makes producers idempotent.
`process_due` then claims due rows with a lease (`FOR UPDATE SKIP LOCKED`), re-checks every rule at
send time, calls the provider outside any transaction, and records each outcome right after each
send so a crash cannot resend what already went out.
"""

import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote
from zoneinfo import ZoneInfo

from sqlalchemy import and_, exists, func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.logging import get_logger
from app.core.ids import uuid7
from app.core.time import utcnow
from app.modules.announcements.models import Announcement
from app.modules.catalog.models import Exam
from app.modules.examevents.models import EventKind, EventStatus, ExamEvent
from app.modules.examevents.service import today_ist
from app.modules.identity.models import User, UserExamGoal, UserStatus
from app.modules.notifications import content, policy
from app.modules.notifications.models import (
    Category,
    DeliveryStatus,
    InboxCategory,
    InboxItem,
    NotificationDelivery,
    NotificationPreference,
    PushDevice,
)
from app.platform.push import (
    InvalidTokenError,
    PermanentPushError,
    PushMessage,
    PushSender,
    TransientPushError,
    UnavailablePushSender,
)

log = get_logger(__name__)

LEASE = timedelta(minutes=5)
REMINDER_KINDS = frozenset({EventKind.APPLICATION_CLOSE, EventKind.ADMIT_CARD, EventKind.EXAM_DATE})
REMINDER_OFFSETS = {7: "t7", 1: "t1"}  # days before -> delivery variant
_REMINDER_NAMESPACE = uuid.UUID("5b0f5d6e-52f0-4a52-9f4e-6c0d6f3a1d11")
_MAX_ROUNDS = 50


def event_date(kind: str, starts_on: date, ends_on: date | None) -> date:
    """The date a student must act by: the close of an application window, else the start."""
    return (ends_on or starts_on) if kind == EventKind.APPLICATION_CLOSE else starts_on


def reminder_key(event_id: uuid.UUID, variant: str) -> uuid.UUID:
    return uuid.uuid5(_REMINDER_NAMESPACE, f"{event_id}:{variant}")


# ── producers ───────────────────────────────────────────────────────────────────────────────────


async def enqueue_for_exam_event(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    dedupe_key: uuid.UUID,
    exam_event_id: uuid.UUID,
    variant: str,
    user_ids: list[uuid.UUID] | None = None,
) -> int:
    """Queue one notification for each eligible student (or only those in `user_ids`). A date for
    one stage goes to students aiming at that stage and to those who chose no stage; a date for
    the whole exam goes to every follower. Returns how many were newly queued."""
    async with session_factory() as session, session.begin():
        event = await session.get(ExamEvent, exam_event_id)
        if event is None or event.status != EventStatus.PUBLISHED.value:
            return 0
        has_device = exists().where(PushDevice.user_id == User.id, PushDevice.disabled_at.is_(None))
        eligible = (
            select(
                func.gen_random_uuid(),
                literal(dedupe_key),
                User.id,
                literal(Category.EXAM_EVENTS.value),
                literal(event.id),
                literal(variant),
            )
            .select_from(UserExamGoal)
            .join(User, User.id == UserExamGoal.user_id)
            .join(
                NotificationPreference,
                and_(
                    NotificationPreference.user_id == User.id,
                    NotificationPreference.category == Category.EXAM_EVENTS.value,
                    NotificationPreference.enabled.is_(True),
                ),
            )
            .where(
                UserExamGoal.exam_id == event.exam_id,
                User.status == UserStatus.ACTIVE,
                User.anonymized_at.is_(None),
                has_device,
            )
        )
        if event.exam_stage_id is not None:
            eligible = eligible.where(
                or_(
                    UserExamGoal.exam_stage_id.is_(None),
                    UserExamGoal.exam_stage_id == event.exam_stage_id,
                )
            )
        if user_ids is not None:
            eligible = eligible.where(User.id.in_(user_ids))
        result = await session.execute(
            pg_insert(NotificationDelivery)
            .from_select(["id", "dedupe_key", "user_id", "category", "ref_id", "variant"], eligible)
            .on_conflict_do_nothing(index_elements=["dedupe_key", "user_id"])
            .returning(NotificationDelivery.id)
        )
        queued = len(result.all())
        await _write_inbox(
            session, event, dedupe_key=dedupe_key, variant=variant, user_ids=user_ids
        )
        return queued


_INBOX_CHUNK = 1000


async def _write_inbox(
    session: AsyncSession,
    event: ExamEvent,
    *,
    dedupe_key: uuid.UUID,
    variant: str,
    user_ids: list[uuid.UUID] | None,
) -> int:
    """The in-app copy of the same notification, for every student the push rules would reach
    except that push settings and devices do not matter: the inbox is what the bell shows, not a
    channel the student has to opt into. The text is written here, in the student's language, from
    the event as it is now. Safe to repeat: one row per student per `dedupe_key`.

    Returns how many rows were newly written."""
    exam = await session.get(Exam, event.exam_id)
    if exam is None:
        return 0
    audience = (
        select(User.id, User.preferred_language)
        .select_from(UserExamGoal)
        .join(User, User.id == UserExamGoal.user_id)
        .where(
            UserExamGoal.exam_id == event.exam_id,
            User.status == UserStatus.ACTIVE,
            User.anonymized_at.is_(None),
        )
        .distinct()
    )
    if event.exam_stage_id is not None:
        audience = audience.where(
            or_(
                UserExamGoal.exam_stage_id.is_(None),
                UserExamGoal.exam_stage_id == event.exam_stage_id,
            )
        )
    if user_ids is not None:
        audience = audience.where(User.id.in_(user_ids))
    rows = (await session.execute(audience)).all()
    if not rows:
        return 0
    when = event_date(event.kind, event.starts_on, event.ends_on)
    link = "/study-plan" if variant == "plan" else f"/dates?exam={quote(exam.slug, safe='')}"
    texts: dict[str, tuple[str, str]] = {}
    written = 0
    for start in range(0, len(rows), _INBOX_CHUNK):
        values = []
        for user_id, language in rows[start : start + _INBOX_CHUNK]:
            if language not in texts:
                texts[language] = content.render(
                    language,
                    variant,
                    content.EventFacts(_exam_name(exam, language), event.title, when, event.certainty),
                )
            title, body = texts[language]
            values.append(
                {
                    "id": uuid7(),
                    "user_id": user_id,
                    "category": InboxCategory.EXAM_EVENTS.value,
                    "title": title,
                    "body": body,
                    "deep_link": link,
                    "dedupe_key": dedupe_key,
                }
            )
        result = await session.execute(
            pg_insert(InboxItem)
            .values(values)
            .on_conflict_do_nothing(index_elements=["user_id", "dedupe_key"])
            .returning(InboxItem.id)
        )
        written += len(result.all())
    return written


def plan_rebuilt_key(plan_id: uuid.UUID) -> uuid.UUID:
    return uuid.uuid5(_REMINDER_NAMESPACE, f"plan-rebuilt:{plan_id}")


async def schedule_reminders(
    session_factory: async_sessionmaker[AsyncSession], *, today: date | None = None
) -> dict[str, int]:
    """Queue the "7 days to go" and "tomorrow" reminders for what is coming. Safe to run any
    number of times a day: the reminder key is fixed per event and variant."""
    today = today or today_ist()
    horizon = today + timedelta(days=max(REMINDER_OFFSETS))
    async with session_factory() as session:
        events = (
            await session.scalars(
                select(ExamEvent).where(
                    ExamEvent.status == EventStatus.PUBLISHED.value,
                    ExamEvent.kind.in_([k.value for k in REMINDER_KINDS]),
                    ExamEvent.certainty != "cancelled",
                    ExamEvent.starts_on <= horizon,
                    func.coalesce(ExamEvent.ends_on, ExamEvent.starts_on) >= today,
                )
            )
        ).all()
    queued = Counter[str]()
    for event in events:
        days = (event_date(event.kind, event.starts_on, event.ends_on) - today).days
        variant = REMINDER_OFFSETS.get(days)
        if variant is None:
            continue
        queued[variant] += await enqueue_for_exam_event(
            session_factory,
            dedupe_key=reminder_key(event.id, variant),
            exam_event_id=event.id,
            variant=variant,
        )
    return dict(queued)


# ── the sender ──────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _Claimed:
    id: uuid.UUID
    user_id: uuid.UUID
    ref_id: uuid.UUID
    variant: str
    attempts: int
    category: str


@dataclass(frozen=True, slots=True)
class _Outcome:
    status: DeliveryStatus
    detail: str | None = None
    not_before: datetime | None = None  # set => stays pending until then


async def process_due(
    session_factory: async_sessionmaker[AsyncSession],
    sender: PushSender,
    settings: Settings,
    *,
    now: datetime | None = None,
) -> dict[str, int]:
    """Send everything that is due. Several workers can run this at once."""
    if not settings.PUSH_ENABLED:
        return {"disabled": 1}
    if isinstance(sender, UnavailablePushSender):
        log.error("push.not_sending", reason=sender.reason)
        return {"unavailable": 1}  # leave everything waiting; the error was logged at startup
    totals = Counter[str]()
    for _ in range(_MAX_ROUNDS):
        moment = now or utcnow()
        batch = await _claim(session_factory, settings.PUSH_SEND_BATCH, moment)
        if not batch:
            break
        await _deliver(session_factory, sender, settings, batch, moment, totals)
        if len(batch) < settings.PUSH_SEND_BATCH:
            break
    return dict(totals)


async def _claim(
    session_factory: async_sessionmaker[AsyncSession], limit: int, now: datetime
) -> list[_Claimed]:
    due = (
        select(NotificationDelivery.id)
        .where(
            NotificationDelivery.status == DeliveryStatus.PENDING.value,
            NotificationDelivery.not_before <= now,
            or_(
                NotificationDelivery.locked_until.is_(None),
                NotificationDelivery.locked_until < now,
            ),
        )
        .order_by(NotificationDelivery.not_before, NotificationDelivery.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    async with session_factory() as session, session.begin():
        rows = (
            await session.execute(
                update(NotificationDelivery)
                .where(NotificationDelivery.id.in_(due))
                .values(locked_until=now + LEASE, attempts=NotificationDelivery.attempts + 1)
                .returning(
                    NotificationDelivery.id,
                    NotificationDelivery.user_id,
                    NotificationDelivery.ref_id,
                    NotificationDelivery.variant,
                    NotificationDelivery.attempts,
                    NotificationDelivery.category,
                )
            )
        ).all()
    return [_Claimed(*row) for row in rows]


async def _deliver(
    session_factory: async_sessionmaker[AsyncSession],
    sender: PushSender,
    settings: Settings,
    batch: list[_Claimed],
    now: datetime,
    totals: Counter[str],
) -> None:
    user_ids = {c.user_id for c in batch}
    ref_ids = {c.ref_id for c in batch}
    async with session_factory() as session:
        users = {
            u.id: u
            for u in (await session.scalars(select(User).where(User.id.in_(user_ids)))).all()
        }
        # Which categories each student has turned on: (student, category) pairs.
        enabled = {
            (uid, category)
            for uid, category in (
                await session.execute(
                    select(NotificationPreference.user_id, NotificationPreference.category).where(
                        NotificationPreference.user_id.in_(user_ids),
                        NotificationPreference.enabled.is_(True),
                    )
                )
            ).all()
        }
        devices: dict[uuid.UUID, list[PushDevice]] = defaultdict(list)
        for device in (
            await session.scalars(
                select(PushDevice)
                .where(PushDevice.user_id.in_(user_ids), PushDevice.disabled_at.is_(None))
                .order_by(PushDevice.last_seen_at.desc())
            )
        ).all():
            devices[device.user_id].append(device)
        recent: dict[uuid.UUID, list[datetime]] = defaultdict(list)
        for uid, sent_at in (
            await session.execute(
                select(NotificationDelivery.user_id, NotificationDelivery.sent_at).where(
                    NotificationDelivery.user_id.in_(user_ids),
                    NotificationDelivery.status == DeliveryStatus.SENT.value,
                    NotificationDelivery.sent_at >= now - timedelta(hours=36),
                )
            )
        ).all():
            if sent_at is not None:
                recent[uid].append(sent_at)
        events = {
            e.id: (e, exam)
            for e, exam in (
                await session.execute(
                    select(ExamEvent, Exam)
                    .join(Exam, Exam.id == ExamEvent.exam_id)
                    .where(ExamEvent.id.in_(ref_ids))
                )
            ).all()
        }
        announcements = {
            a.id: a
            for a in (
                await session.scalars(select(Announcement).where(Announcement.id.in_(ref_ids)))
            ).all()
        }

    for claimed in batch:
        user = users.get(claimed.user_id)
        is_announcement = claimed.category == Category.ANNOUNCEMENTS.value
        pair = None if is_announcement else events.get(claimed.ref_id)
        announcement = announcements.get(claimed.ref_id) if is_announcement else None
        if user is None or (pair is None and announcement is None):
            outcome = _Outcome(DeliveryStatus.SKIPPED_STALE, "event or student is gone")
            invalid: list[uuid.UUID] = []
        else:
            tz = policy.zone_for(user.timezone)
            sent_today = sum(1 for t in recent[user.id] if t >= policy.local_day_start(now, tz))
            outcome, invalid = await _decide_and_send(
                sender,
                settings,
                claimed,
                user,
                pair,
                announcement=announcement,
                enabled=(user.id, claimed.category) in enabled,
                devices=devices.get(user.id, []),
                sent_today=sent_today,
                now=now,
                tz=tz,
            )
            if outcome.status is DeliveryStatus.SENT:
                recent[user.id].append(now)
        await _record(session_factory, claimed, outcome, invalid, now)
        totals[outcome.status.value if outcome.not_before is None else "deferred"] += 1


async def _decide_and_send(
    sender: PushSender,
    settings: Settings,
    claimed: _Claimed,
    user: User,
    pair: tuple[ExamEvent, Exam] | None,
    *,
    announcement: Announcement | None = None,
    enabled: bool,
    devices: list[PushDevice],
    sent_today: int,
    now: datetime,
    tz: ZoneInfo | timezone,
) -> tuple[_Outcome, list[uuid.UUID]]:
    today = now.astimezone(policy.IST).date()
    if announcement is not None:
        # A cancelled announcement is never delivered; a sent or sending one is.
        if announcement.status not in ("sending", "sent"):
            return _Outcome(DeliveryStatus.SKIPPED_STALE, "the announcement was not sent"), []
    else:
        assert pair is not None  # noqa: S101
        event, exam = pair
        if event.status != EventStatus.PUBLISHED.value:
            return _Outcome(DeliveryStatus.SKIPPED_STALE, "event is no longer published"), []
        when = event_date(event.kind, event.starts_on, event.ends_on)
        offset = next((d for d, v in REMINDER_OFFSETS.items() if v == claimed.variant), None)
        if offset is not None and (when - today).days not in (offset, offset - 1):
            return _Outcome(DeliveryStatus.SKIPPED_STALE, "the date has moved or passed"), []
    if not enabled:
        return _Outcome(DeliveryStatus.SKIPPED_PREFERENCE, "turned off"), []
    if not devices:
        return _Outcome(DeliveryStatus.SKIPPED_NO_DEVICE, "no active device"), []
    if sent_today >= settings.PUSH_DAILY_CAP:
        return _Outcome(DeliveryStatus.SKIPPED_CAP, "daily limit reached"), []
    quiet_end = policy.quiet_until(
        now,
        tz,
        settings.PUSH_QUIET_START_HOUR,
        settings.PUSH_QUIET_END_HOUR,
    )
    if quiet_end is not None:
        return _Outcome(DeliveryStatus.PENDING, "quiet hours", not_before=quiet_end), []

    data: dict[str, str]
    if announcement is not None:
        title = content.clip(announcement.title, content.MAX_TITLE)
        body = content.clip(announcement.body, content.MAX_BODY)
        data = {
            "type": "announcement",
            "announcement_id": str(announcement.id),
            "deep_link": announcement.deep_link or "",
        }
    else:
        assert pair is not None  # noqa: S101
        exam_name = _exam_name(exam, user.preferred_language)
        title, body = content.render(
            user.preferred_language,
            claimed.variant,
            content.EventFacts(exam_name, event.title, when, event.certainty),
        )
        data = {
            "type": "exam_event",
            "exam_slug": exam.slug,
            "event_id": str(event.id),
            "variant": claimed.variant,
        }
    delivered = 0
    transient = 0
    invalid: list[uuid.UUID] = []
    for device in devices:
        try:
            await sender.send(PushMessage(device.token, title, body, data))
            delivered += 1
        except InvalidTokenError:
            invalid.append(device.id)
        except PermanentPushError:
            log.warning("push.permanent_error", delivery_id=str(claimed.id))
        except TransientPushError:
            transient += 1
        except Exception:  # an unexpected provider bug must not lose the batch
            log.exception("push.unexpected_error", delivery_id=str(claimed.id))
            transient += 1
    if delivered:
        return _Outcome(DeliveryStatus.SENT, f"devices={delivered}"), invalid
    if transient:
        if claimed.attempts >= settings.PUSH_MAX_ATTEMPTS:
            return _Outcome(DeliveryStatus.FAILED, "gave up after repeated errors"), invalid
        return (
            _Outcome(
                DeliveryStatus.PENDING,
                "will retry",
                not_before=now + policy.retry_delay(claimed.attempts),
            ),
            invalid,
        )
    if len(invalid) == len(devices):
        return _Outcome(DeliveryStatus.SKIPPED_NO_DEVICE, "every device token was invalid"), invalid
    return _Outcome(DeliveryStatus.FAILED, "the provider rejected the message"), invalid


async def _record(
    session_factory: async_sessionmaker[AsyncSession],
    claimed: _Claimed,
    outcome: _Outcome,
    invalid_devices: list[uuid.UUID],
    now: datetime,
) -> None:
    async with session_factory() as session, session.begin():
        values: dict[str, object] = {
            "status": outcome.status.value,
            "detail": outcome.detail,
            "locked_until": None,
        }
        if outcome.not_before is not None:
            values["not_before"] = outcome.not_before
            if outcome.detail == "quiet hours":
                values["attempts"] = max(claimed.attempts - 1, 0)  # waiting is not a failure
        if outcome.status is DeliveryStatus.SENT:
            values["sent_at"] = now
        await session.execute(
            update(NotificationDelivery)
            .where(NotificationDelivery.id == claimed.id)
            .values(**values)
        )
        if invalid_devices:
            await session.execute(
                update(PushDevice)
                .where(PushDevice.id.in_(invalid_devices), PushDevice.disabled_at.is_(None))
                .values(disabled_at=now, disabled_reason="token_invalid")
            )


def _exam_name(exam: Exam, language: str) -> str:
    localized = exam.localized_names.get(language) if exam.localized_names else None
    if isinstance(localized, str) and localized:
        return localized
    return exam.short_name or exam.name
