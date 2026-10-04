"""Announcements: write, schedule, send and cancel (staff), and deliver (worker).

Delivery is split from the request on purpose. `send` only moves an announcement to `sending` and
stages an outbox event; a worker then writes one inbox row per recipient in chunks, each its own
transaction, and marks it `sent` at the end. The inbox row has a unique `(user, announcement)` key,
so a worker that dies halfway, a redelivered event, or the sweep picking the job up again writes
nothing twice and simply finishes the job.
"""

import re
import uuid
from datetime import datetime, timedelta
from typing import Any, cast

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import exists, func, literal, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.core.ids import uuid7
from app.core.pagination import PageParams, build_page, decode_cursor
from app.core.time import utcnow
from app.modules.announcements.models import Announcement, AnnouncementStatus
from app.modules.catalog.models import Exam
from app.modules.identity.models import Role, User, UserExamGoal, UserStatus
from app.modules.notifications.models import (
    Category,
    InboxCategory,
    InboxItem,
    NotificationDelivery,
    NotificationPreference,
    PushDevice,
)
from app.platform.audit import record_admin_action
from app.platform.outbox import publish_event

SEND_REQUESTED = "announcements.send_requested"
MIN_LEAD = timedelta(minutes=1)
LEASE = timedelta(minutes=10)
STALE_SENDING = timedelta(minutes=2)  # how long a `sending` job may sit before the sweep takes it
_CHUNK = 1000
_APP_PATH = re.compile(r"^/(?!/)\S*$")


class AnnouncementIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=120)
    body: str = Field(min_length=1, max_length=1000)
    deep_link: str | None = Field(default=None, max_length=500)
    exam_slug: str | None = Field(default=None, max_length=64)  # None: every student
    send_push: bool = False
    send_at: datetime | None = None  # None: keep it as a draft and send it by hand

    @field_validator("title", "body")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("This cannot be empty.")
        return value

    @field_validator("deep_link")
    @classmethod
    def _in_app(cls, value: str | None) -> str | None:
        if value is None or value == "":
            return None
        if not _APP_PATH.match(value):
            raise ValueError("The link must be a path inside the app, such as /exams/bpsc/tests.")
        return value

    @field_validator("send_at")
    @classmethod
    def _aware(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.tzinfo is None:
            raise ValueError("Give the time with its time zone, for example +05:30.")
        return value


class AnnouncementOut(BaseModel):
    id: uuid.UUID
    title: str
    body: str
    deep_link: str | None
    exam_slug: str | None
    send_push: bool
    status: str
    send_at: datetime | None
    sent_at: datetime | None
    recipients: int | None
    read_count: int | None
    created_at: datetime


class AnnouncementService:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    # ── staff ────────────────────────────────────────────────────────────────────────────────

    async def list_page(self, page: PageParams, status: str | None) -> dict[str, Any]:
        after = cast(uuid.UUID, decode_cursor(page.cursor, [uuid.UUID])[0]) if page.cursor else None
        query = select(Announcement).order_by(Announcement.id.desc()).limit(page.limit + 1)
        if status is not None:
            query = query.where(Announcement.status == status)
        if after is not None:
            query = query.where(Announcement.id < after)
        async with self._sessions() as session:
            rows = (await session.scalars(query)).all()
            items, next_cursor, has_more = build_page(
                rows, limit=page.limit, cursor_key=lambda a: (a.id,)
            )
            reads = await _read_counts(session, [a.id for a in items if a.status == "sent"])
            slugs = await _exam_slugs(session, {a.exam_id for a in items if a.exam_id})
            out = [_out(a, slugs, reads).model_dump(mode="json") for a in items]
        return {"items": out, "next_cursor": next_cursor, "has_more": has_more}

    async def create(self, actor: uuid.UUID, data: AnnouncementIn) -> AnnouncementOut:
        async with self._sessions() as session, session.begin():
            exam_id = await _resolve_exam(session, data.exam_slug)
            _check_send_at(data.send_at)
            row = Announcement(
                title=data.title,
                body=data.body,
                deep_link=data.deep_link,
                exam_id=exam_id,
                send_push=data.send_push,
                status=_status_for(data.send_at),
                send_at=data.send_at,
                created_by=actor,
            )
            session.add(row)
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="announcements.created",
                entity_type="announcement",
                entity_id=row.id,
                after={"title": row.title, "status": row.status, "exam": data.exam_slug},
            )
            return await _one(session, row)

    async def update(
        self, actor: uuid.UUID, announcement_id: uuid.UUID, data: AnnouncementIn
    ) -> AnnouncementOut:
        async with self._sessions() as session, session.begin():
            row = await _locked(session, announcement_id)
            if row.status not in (AnnouncementStatus.DRAFT.value, AnnouncementStatus.SCHEDULED.value):
                raise ConflictError(
                    "A sent, sending or cancelled announcement cannot be changed.",
                    code="announcement_locked",
                )
            exam_id = await _resolve_exam(session, data.exam_slug)
            _check_send_at(data.send_at)
            before = {"title": row.title, "status": row.status}
            row.title, row.body, row.deep_link = data.title, data.body, data.deep_link
            row.exam_id, row.send_push = exam_id, data.send_push
            row.status, row.send_at = _status_for(data.send_at), data.send_at
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="announcements.updated",
                entity_type="announcement",
                entity_id=row.id,
                before=before,
                after={"title": row.title, "status": row.status, "exam": data.exam_slug},
            )
            return await _one(session, row)

    async def send_now(self, actor: uuid.UUID, announcement_id: uuid.UUID) -> AnnouncementOut:
        """Hand a draft or scheduled announcement to the worker. The answer says `sending`; it
        becomes `sent` once every inbox row is written (normally within seconds)."""
        async with self._sessions() as session, session.begin():
            row = await _locked(session, announcement_id)
            if row.status not in (AnnouncementStatus.DRAFT.value, AnnouncementStatus.SCHEDULED.value):
                raise ConflictError(
                    "This announcement was already sent, is being sent, or was cancelled.",
                    code="announcement_locked",
                )
            before = {"status": row.status}
            row.status, row.send_at = AnnouncementStatus.SENDING.value, None
            await session.flush()
            await publish_event(
                session,
                event_type=SEND_REQUESTED,
                aggregate_type="announcement",
                aggregate_id=row.id,
                payload={"announcement_id": str(row.id)},
            )
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="announcements.sent",
                entity_type="announcement",
                entity_id=row.id,
                before=before,
                after={"status": row.status},
            )
            return await _one(session, row)

    async def cancel(self, actor: uuid.UUID, announcement_id: uuid.UUID) -> AnnouncementOut:
        async with self._sessions() as session, session.begin():
            row = await _locked(session, announcement_id)
            if row.status == AnnouncementStatus.SENT.value:
                raise ConflictError(
                    "It has already been sent and cannot be cancelled.", code="announcement_sent"
                )
            if row.status == AnnouncementStatus.SENDING.value:
                raise ConflictError(
                    "It is being sent right now and cannot be cancelled.", code="announcement_sending"
                )
            if row.status == AnnouncementStatus.CANCELLED.value:
                raise ConflictError("Already cancelled.", code="announcement_locked")
            before = {"status": row.status}
            row.status, row.send_at = AnnouncementStatus.CANCELLED.value, None
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="announcements.cancelled",
                entity_type="announcement",
                entity_id=row.id,
                before=before,
                after={"status": row.status},
            )
            return await _one(session, row)

    # ── the worker ───────────────────────────────────────────────────────────────────────────

    async def claim_due(self, *, now: datetime | None = None) -> list[uuid.UUID]:
        """Scheduled announcements whose time has come become `sending`; announcements that have
        been `sending` for a while without finishing (a lost event, a dead worker) are returned too.
        Returns the ids to deliver."""
        now = now or utcnow()
        async with self._sessions() as session, session.begin():
            due = (
                await session.scalars(
                    update(Announcement)
                    .where(
                        Announcement.status == AnnouncementStatus.SCHEDULED.value,
                        Announcement.send_at <= now,
                    )
                    .values(status=AnnouncementStatus.SENDING.value, send_at=None)
                    .returning(Announcement.id)
                )
            ).all()
            stuck = (
                await session.scalars(
                    select(Announcement.id).where(
                        Announcement.status == AnnouncementStatus.SENDING.value,
                        Announcement.updated_at < now - STALE_SENDING,
                        (Announcement.locked_until.is_(None)) | (Announcement.locked_until < now),
                    )
                )
            ).all()
        return [*due, *[i for i in stuck if i not in due]]

    async def deliver(
        self, announcement_id: uuid.UUID, *, now: datetime | None = None
    ) -> dict[str, int]:
        """Write the inbox rows and finish the announcement. Safe to run twice at once or again
        after a crash: one worker holds the lease, and rows already written are skipped."""
        now = now or utcnow()
        async with self._sessions() as session, session.begin():
            claimed = await session.scalar(
                update(Announcement)
                .where(
                    Announcement.id == announcement_id,
                    Announcement.status == AnnouncementStatus.SENDING.value,
                    (Announcement.locked_until.is_(None)) | (Announcement.locked_until < now),
                )
                .values(locked_until=now + LEASE)
                .returning(Announcement.id)
            )
            if claimed is None:
                return {"skipped": 1}
            row = await session.get_one(Announcement, announcement_id)
            title, body, link = row.title, row.body, row.deep_link
            exam_id, send_push = row.exam_id, row.send_push

        written = await self._fan_out_inbox(announcement_id, title, body, link, exam_id)
        queued = await self._queue_push(announcement_id, exam_id) if send_push else 0

        async with self._sessions() as session, session.begin():
            total = await session.scalar(
                select(func.count()).where(InboxItem.dedupe_key == announcement_id)
            )
            await session.execute(
                update(Announcement)
                .where(Announcement.id == announcement_id)
                .values(
                    status=AnnouncementStatus.SENT.value,
                    sent_at=utcnow(),
                    recipients=int(total or 0),
                    locked_until=None,
                    send_at=None,
                )
            )
            await record_admin_action(
                session,
                actor_user_id=None,
                action="announcements.delivered",
                entity_type="announcement",
                entity_id=announcement_id,
                after={"recipients": int(total or 0), "push_queued": queued},
            )
        return {"written": written, "recipients": int(total or 0), "push_queued": queued}

    async def _fan_out_inbox(
        self,
        announcement_id: uuid.UUID,
        title: str,
        body: str,
        link: str | None,
        exam_id: uuid.UUID | None,
    ) -> int:
        """One inbox row per active student (of the exam, when one is named), in chunks that each
        commit on their own, walking users by id so memory stays flat."""
        written = 0
        last: uuid.UUID | None = None
        while True:
            async with self._sessions() as session, session.begin():
                ids = (await session.scalars(_audience(exam_id, last))).all()
                if not ids:
                    return written
                result = await session.execute(
                    pg_insert(InboxItem)
                    .values(
                        [
                            {
                                "id": uuid7(),
                                "user_id": user_id,
                                "category": InboxCategory.ANNOUNCEMENT.value,
                                "title": title,
                                "body": body[:500],
                                "deep_link": link,
                                "dedupe_key": announcement_id,
                            }
                            for user_id in ids
                        ]
                    )
                    .on_conflict_do_nothing(index_elements=["user_id", "dedupe_key"])
                    .returning(InboxItem.id)
                )
                written += len(result.all())
                last = ids[-1]

    async def _queue_push(self, announcement_id: uuid.UUID, exam_id: uuid.UUID | None) -> int:
        """Queue a push for each student who turned announcements on and has a device. The sender
        (`notifications.send_due`) then re-checks the preference, quiet hours and the daily limit
        at send time, exactly as it does for exam dates. One delivery per student per
        announcement, so repeating this queues nothing twice."""
        wants = exists().where(
            NotificationPreference.user_id == User.id,
            NotificationPreference.category == Category.ANNOUNCEMENTS.value,
            NotificationPreference.enabled.is_(True),
        )
        has_device = exists().where(PushDevice.user_id == User.id, PushDevice.disabled_at.is_(None))
        audience = select(
            func.gen_random_uuid(),
            literal(announcement_id),
            User.id,
            literal(Category.ANNOUNCEMENTS.value),
            literal(announcement_id),
            literal("announce"),
        ).where(
            User.status == UserStatus.ACTIVE,
            User.anonymized_at.is_(None),
            User.role == Role.STUDENT.value,
            wants,
            has_device,
        )
        if exam_id is not None:
            audience = audience.where(
                exists().where(UserExamGoal.user_id == User.id, UserExamGoal.exam_id == exam_id)
            )
        async with self._sessions() as session, session.begin():
            result = await session.execute(
                pg_insert(NotificationDelivery)
                .from_select(
                    ["id", "dedupe_key", "user_id", "category", "ref_id", "variant"], audience
                )
                .on_conflict_do_nothing(index_elements=["dedupe_key", "user_id"])
                .returning(NotificationDelivery.id)
            )
            return len(result.all())


def _audience(exam_id: uuid.UUID | None, after: uuid.UUID | None):  # type: ignore[no-untyped-def]
    """Active student accounts, optionally only those who follow the exam, in id order."""
    query = (
        select(User.id)
        .where(
            User.status == UserStatus.ACTIVE,
            User.anonymized_at.is_(None),
            User.role == Role.STUDENT.value,
        )
        .order_by(User.id)
        .limit(_CHUNK)
    )
    if exam_id is not None:
        query = query.where(
            exists().where(UserExamGoal.user_id == User.id, UserExamGoal.exam_id == exam_id)
        )
    if after is not None:
        query = query.where(User.id > after)
    return query


def _status_for(send_at: datetime | None) -> str:
    return (AnnouncementStatus.SCHEDULED if send_at else AnnouncementStatus.DRAFT).value


def _check_send_at(send_at: datetime | None) -> None:
    if send_at is not None and send_at < utcnow() + MIN_LEAD:
        raise BadRequestError("Choose a time at least a minute from now.", code="send_at_in_past")


async def _resolve_exam(session: AsyncSession, slug: str | None) -> uuid.UUID | None:
    if slug is None:
        return None
    exam_id = await session.scalar(select(Exam.id).where(Exam.slug == slug))
    if exam_id is None:
        raise NotFoundError("Exam not found.", code="exam_not_found")
    return exam_id


async def _locked(session: AsyncSession, announcement_id: uuid.UUID) -> Announcement:
    row = await session.scalar(
        select(Announcement).where(Announcement.id == announcement_id).with_for_update()
    )
    if row is None:
        raise NotFoundError("Announcement not found.", code="announcement_not_found")
    return row


async def _exam_slugs(session: AsyncSession, exam_ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    if not exam_ids:
        return {}
    rows = await session.execute(select(Exam.id, Exam.slug).where(Exam.id.in_(exam_ids)))
    return {i: s for i, s in rows.all()}


async def _read_counts(session: AsyncSession, ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    if not ids:
        return {}
    rows = await session.execute(
        select(InboxItem.dedupe_key, func.count())
        .where(InboxItem.dedupe_key.in_(ids), InboxItem.read_at.is_not(None))
        .group_by(InboxItem.dedupe_key)
    )
    return {k: int(n) for k, n in rows.all()}


def _out(row: Announcement, slugs: dict[uuid.UUID, str], reads: dict[uuid.UUID, int]) -> AnnouncementOut:
    return AnnouncementOut(
        id=row.id,
        title=row.title,
        body=row.body,
        deep_link=row.deep_link,
        exam_slug=slugs.get(row.exam_id) if row.exam_id else None,
        send_push=row.send_push,
        status=row.status,
        send_at=row.send_at,
        sent_at=row.sent_at,
        recipients=row.recipients,
        read_count=reads.get(row.id, 0) if row.status == AnnouncementStatus.SENT.value else None,
        created_at=row.created_at,
    )


async def _one(session: AsyncSession, row: Announcement) -> AnnouncementOut:
    await session.refresh(row)
    slugs = await _exam_slugs(session, {row.exam_id} if row.exam_id else set())
    reads = await _read_counts(session, [row.id] if row.status == "sent" else [])
    return _out(row, slugs, reads)
