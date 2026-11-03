"""Exam events: what students read, and how staff enter, correct, publish and re-check them.

A published event is never edited in place. A correction is a new draft that supersedes it;
publishing the draft retires the old one in the same transaction, so students always see exactly
one current row per fact and the history stays. Every staff action is audited.

An event can be tied to one stage of the exam (Tier 1, Tier 2...); without a stage it is about the
whole exam.
"""

import uuid
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.core.time import utcnow
from app.modules.catalog.models import Exam, ExamStage
from app.modules.examevents.models import Certainty, EventKind, EventStatus, ExamEvent
from app.platform.audit import record_admin_action
from app.platform.outbox import publish_event

IST = timezone(timedelta(hours=5, minutes=30))
MAX_LIST = 100
EXAM_EVENT_PUBLISHED = "examevents.published"
_CLOCK_SKEW = timedelta(minutes=5)


# ── schemas ──────────────────────────────────────────────────────────────────────────────────


class EventFields(BaseModel):
    """What staff supply about an event (the kind is fixed once created)."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=200)
    starts_on: date
    ends_on: date | None = None
    certainty: Certainty = Certainty.TENTATIVE
    source_url: str = Field(max_length=500)
    source_checked_at: datetime | None = None  # defaults to now: staff are checking it as they type
    stage_slug: str | None = Field(default=None, max_length=64)  # None: the whole exam
    note: str | None = Field(default=None, max_length=2000)

    @field_validator("source_url")
    @classmethod
    def _official_https_link(cls, value: str) -> str:
        parts = urlsplit(value)
        if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
            raise ValueError("source_url must be an https link without a username or password")
        if any(ch.isspace() for ch in value):
            raise ValueError("source_url must not contain spaces")
        return value

    @field_validator("starts_on", "ends_on")
    @classmethod
    def _sane_year(cls, value: date | None) -> date | None:
        if value is not None and not 2000 <= value.year <= 2100:
            raise ValueError("date is out of range")
        return value

    @field_validator("source_checked_at")
    @classmethod
    def _aware_and_past(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("source_checked_at needs a time zone")
        if value > utcnow() + _CLOCK_SKEW:
            raise ValueError("source_checked_at cannot be in the future")
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def _ordered(self) -> "EventFields":
        if self.ends_on is not None and self.ends_on < self.starts_on:
            raise ValueError("ends_on cannot be before starts_on")
        return self


class EventCreate(EventFields):
    kind: EventKind


class EventOut(BaseModel):
    """What a student sees. No staff note, no status, no author."""

    id: uuid.UUID
    kind: EventKind
    title: str
    stage_slug: str | None  # None: about the whole exam
    starts_on: date
    ends_on: date | None
    certainty: Certainty
    source_url: str
    source_checked_at: datetime
    days_until: int  # from today (IST) to the start; negative once it has started


class EventsOut(BaseModel):
    exam_slug: str
    as_of: date  # today in IST
    events: list[EventOut]
    notice: str


class AdminEventOut(BaseModel):
    id: uuid.UUID
    exam_slug: str
    stage_slug: str | None
    kind: EventKind
    title: str
    starts_on: date
    ends_on: date | None
    certainty: Certainty
    source_url: str
    source_checked_at: datetime
    checked_by: uuid.UUID | None
    status: EventStatus
    supersedes_id: uuid.UUID | None
    created_by: uuid.UUID
    published_by: uuid.UUID | None
    published_at: datetime | None
    note: str | None


NOTICE = "Dates come from the official source linked on each item. Check it before you act."


def today_ist() -> date:
    return utcnow().astimezone(IST).date()


def _snapshot(event: ExamEvent, stage_slug: str | None) -> dict[str, Any]:
    return {
        "kind": event.kind,
        "title": event.title,
        "stage": stage_slug,
        "starts_on": event.starts_on.isoformat(),
        "ends_on": event.ends_on.isoformat() if event.ends_on else None,
        "certainty": event.certainty,
        "source_url": event.source_url,
        "status": event.status,
    }


class ExamEventService:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    # ── student reads ────────────────────────────────────────────────────────────────────────

    async def upcoming(
        self,
        exam_slug: str,
        *,
        from_date: date | None = None,
        kinds: list[EventKind] | None = None,
        stage_slug: str | None = None,
        limit: int = MAX_LIST,
    ) -> EventsOut:
        """With `stage_slug`, the events for that stage plus those about the whole exam."""
        today = today_ist()
        start = from_date or today
        async with self._sessions() as session:
            exam_id = await _exam_id(session, exam_slug)
            stmt = (
                select(ExamEvent, ExamStage.slug)
                .outerjoin(ExamStage, ExamStage.id == ExamEvent.exam_stage_id)
                .where(
                    ExamEvent.exam_id == exam_id,
                    ExamEvent.status == EventStatus.PUBLISHED.value,
                    # still relevant: it has not ended (a one-day event ends on its start date)
                    func.coalesce(ExamEvent.ends_on, ExamEvent.starts_on) >= start,
                )
                .order_by(ExamEvent.starts_on, ExamEvent.id)
                .limit(min(limit, MAX_LIST))
            )
            if kinds:
                stmt = stmt.where(ExamEvent.kind.in_([k.value for k in kinds]))
            if stage_slug is not None:
                stmt = stmt.where(
                    or_(ExamEvent.exam_stage_id.is_(None), ExamStage.slug == stage_slug)
                )
            rows = (await session.execute(stmt)).all()
        return EventsOut(
            exam_slug=exam_slug,
            as_of=today,
            events=[
                EventOut(
                    id=e.id,
                    kind=EventKind(e.kind),
                    title=e.title,
                    stage_slug=stage,
                    starts_on=e.starts_on,
                    ends_on=e.ends_on,
                    certainty=Certainty(e.certainty),
                    source_url=e.source_url,
                    source_checked_at=e.source_checked_at,
                    days_until=(e.starts_on - today).days,
                )
                for e, stage in rows
            ],
            notice=NOTICE,
        )

    # ── staff reads ──────────────────────────────────────────────────────────────────────────

    async def admin_list(
        self, exam_slug: str, status: EventStatus | None = None
    ) -> list[AdminEventOut]:
        async with self._sessions() as session:
            exam_id = await _exam_id(session, exam_slug)
            stmt = (
                select(ExamEvent, ExamStage.slug)
                .outerjoin(ExamStage, ExamStage.id == ExamEvent.exam_stage_id)
                .where(ExamEvent.exam_id == exam_id)
            )
            if status is not None:
                stmt = stmt.where(ExamEvent.status == status.value)
            rows = (
                await session.execute(
                    stmt.order_by(ExamEvent.starts_on.desc(), ExamEvent.id).limit(500)
                )
            ).all()
            return [_admin_out(e, exam_slug, stage) for e, stage in rows]

    async def stale(self, *, older_than_days: int, within_days: int) -> list[AdminEventOut]:
        """Published events that are close but were last confirmed against their source long ago:
        the ones a person should re-check first."""
        today = today_ist()
        cutoff = utcnow() - timedelta(days=older_than_days)
        async with self._sessions() as session:
            rows = (
                await session.execute(
                    select(ExamEvent, Exam.slug, ExamStage.slug)
                    .join(Exam, Exam.id == ExamEvent.exam_id)
                    .outerjoin(ExamStage, ExamStage.id == ExamEvent.exam_stage_id)
                    .where(
                        ExamEvent.status == EventStatus.PUBLISHED.value,
                        ExamEvent.source_checked_at < cutoff,
                        func.coalesce(ExamEvent.ends_on, ExamEvent.starts_on) >= today,
                        ExamEvent.starts_on <= today + timedelta(days=within_days),
                    )
                    .order_by(ExamEvent.starts_on, ExamEvent.id)
                    .limit(500)
                )
            ).all()
            return [_admin_out(e, slug, stage) for e, slug, stage in rows]

    # ── staff writes ─────────────────────────────────────────────────────────────────────────

    async def create(self, actor: uuid.UUID, exam_slug: str, data: EventCreate) -> AdminEventOut:
        async with self._sessions() as session, session.begin():
            exam_id = await _exam_id(session, exam_slug)
            stage_id = await _stage_id(session, exam_id, data.stage_slug)
            event = ExamEvent(
                exam_id=exam_id,
                kind=data.kind.value,
                created_by=actor,
                **_fields(data, actor, stage_id),
            )
            session.add(event)
            await session.flush()
            await _audit(session, actor, "exam_events.created", event, data.stage_slug, before=None)
            return _admin_out(event, exam_slug, data.stage_slug)

    async def update_draft(
        self, actor: uuid.UUID, event_id: uuid.UUID, data: EventFields
    ) -> AdminEventOut:
        async with self._sessions() as session, session.begin():
            event, slug, stage_slug = await _lock(session, event_id)
            if event.status != EventStatus.DRAFT.value:
                raise ConflictError(
                    "Only a draft can be edited. Revise a published event instead.",
                    code="exam_event_not_draft",
                )
            before = _snapshot(event, stage_slug)
            stage_id = await _stage_id(session, event.exam_id, data.stage_slug)
            for name, value in _fields(data, actor, stage_id).items():
                setattr(event, name, value)
            await session.flush()
            await _audit(
                session, actor, "exam_events.updated", event, data.stage_slug, before=before
            )
            return _admin_out(event, slug, data.stage_slug)

    async def revise(
        self, actor: uuid.UUID, event_id: uuid.UUID, data: EventFields
    ) -> AdminEventOut:
        """A correction to a published event: a new draft that will replace it when published."""
        async with self._sessions() as session, session.begin():
            old, slug, old_stage = await _lock(session, event_id)
            if old.status != EventStatus.PUBLISHED.value:
                raise ConflictError(
                    "Only a published event can be revised.", code="exam_event_not_published"
                )
            open_draft = await session.scalar(
                select(ExamEvent.id).where(
                    ExamEvent.supersedes_id == old.id,
                    ExamEvent.status == EventStatus.DRAFT.value,
                )
            )
            if open_draft is not None:
                raise ConflictError(
                    "A revision of this event is already in progress.",
                    code="revision_in_progress",
                    details={"draft_id": str(open_draft)},
                )
            stage_id = await _stage_id(session, old.exam_id, data.stage_slug)
            draft = ExamEvent(
                exam_id=old.exam_id,
                kind=old.kind,
                supersedes_id=old.id,
                created_by=actor,
                **_fields(data, actor, stage_id),
            )
            session.add(draft)
            await session.flush()
            await _audit(
                session,
                actor,
                "exam_events.revised",
                draft,
                data.stage_slug,
                before=_snapshot(old, old_stage),
            )
            return _admin_out(draft, slug, data.stage_slug)

    async def publish(self, actor: uuid.UUID, event_id: uuid.UUID) -> AdminEventOut:
        """Idempotent. Publishing a revision retires the event it replaces, atomically."""
        async with self._sessions() as session, session.begin():
            event, slug, stage_slug = await _lock(session, event_id)
            if event.status == EventStatus.PUBLISHED.value:
                return _admin_out(event, slug, stage_slug)
            if event.status == EventStatus.RETIRED.value:
                raise ConflictError(
                    "A retired event cannot be published.", code="exam_event_retired"
                )
            before = _snapshot(event, stage_slug)
            if event.supersedes_id is not None:
                old = await session.get(ExamEvent, event.supersedes_id, with_for_update=True)
                if old is not None and old.status == EventStatus.PUBLISHED.value:
                    old_stage = await _stage_slug(session, old.exam_stage_id)
                    old_before = _snapshot(old, old_stage)
                    old.status = EventStatus.RETIRED.value
                    await _audit(
                        session, actor, "exam_events.retired", old, old_stage, before=old_before
                    )
            event.status = EventStatus.PUBLISHED.value
            event.published_at = utcnow()
            event.published_by = actor
            await session.flush()
            await _audit(session, actor, "exam_events.published", event, stage_slug, before=before)
            await publish_event(
                session,
                event_type=EXAM_EVENT_PUBLISHED,
                aggregate_type="exam_event",
                aggregate_id=event.id,
                payload={
                    "exam_event_id": str(event.id),
                    "exam_id": str(event.exam_id),
                    "revision": event.supersedes_id is not None,
                },
            )
            return _admin_out(event, slug, stage_slug)

    async def retire(self, actor: uuid.UUID, event_id: uuid.UUID) -> AdminEventOut:
        """Idempotent. Takes an event away from students (for example one that was cancelled)."""
        async with self._sessions() as session, session.begin():
            event, slug, stage_slug = await _lock(session, event_id)
            if event.status == EventStatus.RETIRED.value:
                return _admin_out(event, slug, stage_slug)
            before = _snapshot(event, stage_slug)
            event.status = EventStatus.RETIRED.value
            await session.flush()
            await _audit(session, actor, "exam_events.retired", event, stage_slug, before=before)
            return _admin_out(event, slug, stage_slug)

    async def recheck(self, actor: uuid.UUID, event_id: uuid.UUID) -> AdminEventOut:
        """A person looked at the source again and it still says the same thing."""
        async with self._sessions() as session, session.begin():
            event, slug, stage_slug = await _lock(session, event_id)
            if event.status != EventStatus.PUBLISHED.value:
                raise ConflictError(
                    "Only a published event is re-checked.", code="exam_event_not_published"
                )
            before = {"source_checked_at": event.source_checked_at.isoformat()}
            event.source_checked_at = utcnow()
            event.checked_by = actor
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="exam_events.rechecked",
                entity_type="exam_event",
                entity_id=event.id,
                before=before,
                after={"source_checked_at": event.source_checked_at.isoformat()},
            )
            return _admin_out(event, slug, stage_slug)


# ── helpers ──────────────────────────────────────────────────────────────────────────────────


async def _exam_id(session: AsyncSession, slug: str) -> uuid.UUID:
    exam_id = await session.scalar(select(Exam.id).where(Exam.slug == slug))
    if exam_id is None:
        raise NotFoundError("Exam not found.", code="exam_not_found")
    return exam_id


async def _stage_id(
    session: AsyncSession, exam_id: uuid.UUID, stage_slug: str | None
) -> uuid.UUID | None:
    """The stage of this exam with that slug; None for a date about the whole exam."""
    if stage_slug is None:
        return None
    stage_id = await session.scalar(
        select(ExamStage.id).where(ExamStage.exam_id == exam_id, ExamStage.slug == stage_slug)
    )
    if stage_id is None:
        raise BadRequestError(
            "That stage does not belong to this exam.",
            code="stage_not_in_exam",
            details={"stage_slug": stage_slug},
        )
    return stage_id


async def _stage_slug(session: AsyncSession, stage_id: uuid.UUID | None) -> str | None:
    if stage_id is None:
        return None
    return await session.scalar(select(ExamStage.slug).where(ExamStage.id == stage_id))


async def _lock(session: AsyncSession, event_id: uuid.UUID) -> tuple[ExamEvent, str, str | None]:
    """The event row locked for update, with its exam's slug and its stage's slug. Two staff
    acting on one event queue up here, so a double publish or a publish racing a retire sees the
    other's result."""
    event = await session.get(ExamEvent, event_id, with_for_update=True)
    if event is None:
        raise NotFoundError("Exam event not found.", code="exam_event_not_found")
    slug = await session.scalar(select(Exam.slug).where(Exam.id == event.exam_id))
    return event, slug or "", await _stage_slug(session, event.exam_stage_id)


def _fields(data: EventFields, actor: uuid.UUID, stage_id: uuid.UUID | None) -> dict[str, Any]:
    return {
        "title": data.title,
        "starts_on": data.starts_on,
        "ends_on": data.ends_on,
        "certainty": data.certainty.value,
        "source_url": data.source_url,
        "source_checked_at": data.source_checked_at or utcnow(),
        "checked_by": actor,
        "exam_stage_id": stage_id,
        "note": data.note,
    }


async def _audit(
    session: AsyncSession,
    actor: uuid.UUID,
    action: str,
    event: ExamEvent,
    stage_slug: str | None,
    *,
    before: dict[str, Any] | None,
) -> None:
    await record_admin_action(
        session,
        actor_user_id=actor,
        action=action,
        entity_type="exam_event",
        entity_id=event.id,
        before=before,
        after=_snapshot(event, stage_slug),
    )


def _admin_out(e: ExamEvent, exam_slug: str, stage_slug: str | None) -> AdminEventOut:
    return AdminEventOut(
        id=e.id,
        exam_slug=exam_slug,
        stage_slug=stage_slug,
        kind=EventKind(e.kind),
        title=e.title,
        starts_on=e.starts_on,
        ends_on=e.ends_on,
        certainty=Certainty(e.certainty),
        source_url=e.source_url,
        source_checked_at=e.source_checked_at,
        checked_by=e.checked_by,
        status=EventStatus(e.status),
        supersedes_id=e.supersedes_id,
        created_by=e.created_by,
        published_by=e.published_by,
        published_at=e.published_at,
        note=e.note,
    )
