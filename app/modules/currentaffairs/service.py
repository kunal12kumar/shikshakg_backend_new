"""Current affairs: staff write and review (editors write and send for review, administrators
publish and retire), students read the published items of their exam.

The feed is keyset-paged newest news first by `(published_on, id)`, so a page never repeats or skips
an item when a new one is published meanwhile. Words are fetched for the whole page in one query.
"""

import uuid
from datetime import date
from typing import Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import (
    BadRequestError,
    ConflictError,
    InvalidCursorError,
    NotFoundError,
    PermissionDeniedError,
)
from app.core.pagination import PageParams, build_page, decode_cursor
from app.core.time import utcnow
from app.modules.catalog.models import Exam, ExamStage, ExamSyllabusTopic, Topic
from app.modules.currentaffairs.models import (
    CurrentAffairsItem,
    CurrentAffairsItemExam,
    CurrentAffairsTranslation,
    ItemStatus,
)
from app.modules.examevents.service import today_ist
from app.modules.identity.models import Role, User
from app.platform.audit import record_admin_action

# Where each state may go. Publishing and retiring are for administrators.
MOVES: dict[ItemStatus, frozenset[ItemStatus]] = {
    ItemStatus.DRAFT: frozenset({ItemStatus.IN_REVIEW}),
    ItemStatus.IN_REVIEW: frozenset({ItemStatus.PUBLISHED, ItemStatus.DRAFT}),
    ItemStatus.PUBLISHED: frozenset({ItemStatus.RETIRED}),
    ItemStatus.RETIRED: frozenset({ItemStatus.DRAFT}),
}
ADMIN_ONLY = frozenset({ItemStatus.PUBLISHED, ItemStatus.RETIRED})
EDITABLE = frozenset({ItemStatus.DRAFT, ItemStatus.IN_REVIEW})


class TranslationIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    language: Literal["en", "hi"]
    headline: str = Field(min_length=1, max_length=200)
    summary: str = Field(min_length=1, max_length=600)

    @field_validator("headline", "summary")
    @classmethod
    def _present(cls, value: str) -> str:
        value = " ".join(value.split())
        if not value:
            raise ValueError("This cannot be empty.")
        return value


class ItemIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exam_slugs: list[str] = Field(min_length=1, max_length=10)
    importance: int = Field(ge=1, le=3)
    topic_id: uuid.UUID | None = None
    source_name: str = Field(min_length=1, max_length=80)
    source_url: str = Field(max_length=2000)
    published_on: date
    translations: list[TranslationIn] = Field(min_length=1, max_length=2)

    @field_validator("source_name")
    @classmethod
    def _name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Name the source, for example PIB.")
        return value

    @field_validator("source_url")
    @classmethod
    def _https(cls, value: str) -> str:
        value = value.strip()
        if not value.startswith("https://") or any(c.isspace() for c in value) or len(value) < 12:
            raise ValueError("The source link must be an https:// address.")
        return value

    @field_validator("exam_slugs")
    @classmethod
    def _unique_exams(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("Each exam can be listed once.")
        return value

    @field_validator("translations")
    @classmethod
    def _english_required(cls, value: list[TranslationIn]) -> list[TranslationIn]:
        languages = [t.language for t in value]
        if len(set(languages)) != len(languages):
            raise ValueError("Each language can be given once.")
        if "en" not in languages:
            raise ValueError("The English text is required.")
        return value


class StatusIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: ItemStatus
    note: str | None = Field(default=None, max_length=300)


class TopicOut(BaseModel):
    id: uuid.UUID
    name: str


class TranslationOut(BaseModel):
    language: str
    headline: str
    summary: str


class AdminItemOut(BaseModel):
    id: uuid.UUID
    exam_slugs: list[str]
    importance: int
    topic: TopicOut | None
    source_name: str
    source_url: str
    published_on: date
    status: str
    translations: list[TranslationOut]
    created_by: str | None  # the writer's email
    published_at: str | None
    updated_at: str


class StudentItemOut(BaseModel):
    id: uuid.UUID
    headline: str
    summary: str
    importance: int
    topic: TopicOut | None
    source_name: str
    source_url: str
    published_on: date
    language: str


class CurrentAffairsService:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    # ── students ─────────────────────────────────────────────────────────────────────────────

    async def feed(
        self,
        user: User,
        exam_slug: str,
        page: PageParams,
        *,
        start: date | None,
        topic_id: uuid.UUID | None,
        importance: int | None,
    ) -> dict[str, Any]:
        """Published items for one exam, newest news first. The student's language where the item
        has it, English otherwise."""
        query = (
            select(CurrentAffairsItem)
            .join(CurrentAffairsItemExam, CurrentAffairsItemExam.item_id == CurrentAffairsItem.id)
            .where(CurrentAffairsItem.status == ItemStatus.PUBLISHED.value)
            .order_by(CurrentAffairsItem.published_on.desc(), CurrentAffairsItem.id.desc())
            .limit(page.limit + 1)
        )
        if start is not None:
            query = query.where(CurrentAffairsItem.published_on >= start)
        if topic_id is not None:
            query = query.where(CurrentAffairsItem.topic_id == topic_id)
        if importance is not None:
            query = query.where(CurrentAffairsItem.importance == importance)
        if page.cursor:
            day, last_id = decode_cursor(page.cursor, [str, uuid.UUID])
            try:
                after_day = date.fromisoformat(cast(str, day))
            except ValueError as exc:
                raise InvalidCursorError() from exc
            query = query.where(
                or_(
                    CurrentAffairsItem.published_on < after_day,
                    and_(
                        CurrentAffairsItem.published_on == after_day,
                        CurrentAffairsItem.id < cast(uuid.UUID, last_id),
                    ),
                )
            )
        async with self._sessions() as session:
            exam = await _exam(session, exam_slug)
            rows = (await session.scalars(query.where(CurrentAffairsItemExam.exam_id == exam.id))).all()
            items, next_cursor, has_more = build_page(
                rows,
                limit=page.limit,
                cursor_key=lambda i: (i.published_on.isoformat(), i.id),
            )
            words = await _translations(session, [i.id for i in items])
            topics = await _topics(session, {i.topic_id for i in items if i.topic_id})
        out = []
        for item in items:
            by_language = words.get(item.id, {})
            language = user.preferred_language if user.preferred_language in by_language else "en"
            chosen = by_language.get(language) or by_language.get("en")
            if chosen is None:  # an item without English text cannot be published; skip, never fail
                continue
            out.append(
                StudentItemOut(
                    id=item.id,
                    headline=chosen.headline,
                    summary=chosen.summary,
                    importance=item.importance,
                    topic=topics.get(item.topic_id) if item.topic_id else None,
                    source_name=item.source_name,
                    source_url=item.source_url,
                    published_on=item.published_on,
                    language=language,
                ).model_dump(mode="json")
            )
        return {"items": out, "next_cursor": next_cursor, "has_more": has_more}

    # ── staff ────────────────────────────────────────────────────────────────────────────────

    async def list_page(
        self, page: PageParams, *, exam_slug: str | None, status: ItemStatus | None
    ) -> dict[str, Any]:
        after = cast(uuid.UUID, decode_cursor(page.cursor, [uuid.UUID])[0]) if page.cursor else None
        query = select(CurrentAffairsItem).order_by(CurrentAffairsItem.id.desc()).limit(page.limit + 1)
        if status is not None:
            query = query.where(CurrentAffairsItem.status == status.value)
        if after is not None:
            query = query.where(CurrentAffairsItem.id < after)
        async with self._sessions() as session:
            if exam_slug is not None:
                exam = await _exam(session, exam_slug)
                query = query.where(
                    CurrentAffairsItem.id.in_(
                        select(CurrentAffairsItemExam.item_id).where(CurrentAffairsItemExam.exam_id == exam.id)
                    )
                )
            rows = (await session.scalars(query)).all()
            items, next_cursor, has_more = build_page(rows, limit=page.limit, cursor_key=lambda i: (i.id,))
            out = [m.model_dump(mode="json") for m in await _admin_outs(session, items)]
        return {"items": out, "next_cursor": next_cursor, "has_more": has_more}

    async def get(self, item_id: uuid.UUID) -> AdminItemOut:
        async with self._sessions() as session:
            item = await _item(session, item_id)
            return (await _admin_outs(session, [item]))[0]

    async def create(self, actor: uuid.UUID, data: ItemIn) -> AdminItemOut:
        async with self._sessions() as session, session.begin():
            exam_ids = await _check(session, data)
            item = CurrentAffairsItem(
                importance=data.importance,
                topic_id=data.topic_id,
                source_name=data.source_name,
                source_url=data.source_url,
                published_on=data.published_on,
                status=ItemStatus.DRAFT.value,
                created_by=actor,
            )
            session.add(item)
            await session.flush()
            _fill(session, item.id, data, exam_ids)
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="current_affairs.created",
                entity_type="current_affairs",
                entity_id=item.id,
                after={"headline": _english(data), "exams": data.exam_slugs},
            )
            return (await _admin_outs(session, [item]))[0]

    async def update(self, actor: uuid.UUID, item_id: uuid.UUID, data: ItemIn) -> AdminItemOut:
        async with self._sessions() as session, session.begin():
            item = await _item(session, item_id, lock=True)
            if ItemStatus(item.status) not in EDITABLE:
                raise ConflictError(
                    "A published or retired item cannot be edited. Retire it and move it back to draft first.",
                    code="item_locked",
                )
            exam_ids = await _check(session, data)
            before = {"headline": await _english_of(session, item.id)}
            item.importance, item.topic_id = data.importance, data.topic_id
            item.source_name, item.source_url, item.published_on = data.source_name, data.source_url, data.published_on
            await session.execute(CurrentAffairsItemExam.__table__.delete().where(CurrentAffairsItemExam.item_id == item.id))
            await session.execute(CurrentAffairsTranslation.__table__.delete().where(CurrentAffairsTranslation.item_id == item.id))
            await session.flush()
            _fill(session, item.id, data, exam_ids)
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="current_affairs.updated",
                entity_type="current_affairs",
                entity_id=item.id,
                before=before,
                after={"headline": _english(data), "exams": data.exam_slugs},
            )
            await session.refresh(item)
            return (await _admin_outs(session, [item]))[0]

    async def set_status(
        self, staff: User, item_id: uuid.UUID, data: StatusIn
    ) -> AdminItemOut:
        async with self._sessions() as session, session.begin():
            item = await _item(session, item_id, lock=True)
            current = ItemStatus(item.status)
            if data.status not in MOVES[current]:
                raise ConflictError(
                    f"An item that is {current.value.replace('_', ' ')} cannot move to "
                    f"{data.status.value.replace('_', ' ')}.",
                    code="invalid_transition",
                )
            if data.status in ADMIN_ONLY and staff.role != Role.ADMIN.value:
                raise PermissionDeniedError("Only an administrator can publish or retire an item.")
            if data.status is ItemStatus.PUBLISHED:
                if await _english_of(session, item.id) is None:
                    raise ConflictError("The English text is required.", code="english_required")
                item.reviewed_by, item.published_at = staff.id, utcnow()
            item.status = data.status.value
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=staff.id,
                action=f"current_affairs.{data.status.value}",
                entity_type="current_affairs",
                entity_id=item.id,
                before={"status": current.value},
                after={"status": data.status.value, "note": data.note},
            )
            await session.refresh(item)
            return (await _admin_outs(session, [item]))[0]


# ── helpers ──────────────────────────────────────────────────────────────────────────────────


def _english(data: ItemIn) -> str:
    return next(t.headline for t in data.translations if t.language == "en")


def _fill(session: AsyncSession, item_id: uuid.UUID, data: ItemIn, exam_ids: list[uuid.UUID]) -> None:
    session.add_all(CurrentAffairsItemExam(item_id=item_id, exam_id=e) for e in exam_ids)
    session.add_all(
        CurrentAffairsTranslation(item_id=item_id, language=t.language, headline=t.headline, summary=t.summary)
        for t in data.translations
    )


async def _check(session: AsyncSession, data: ItemIn) -> list[uuid.UUID]:
    """The exams exist, the day is not in the future, and a topic belongs to one of the exams'
    syllabuses. Returns the exam ids in the order given."""
    if data.published_on > today_ist():
        raise BadRequestError("The news cannot be from a future day.", code="published_on_in_future")
    rows = (await session.execute(select(Exam.slug, Exam.id).where(Exam.slug.in_(data.exam_slugs)))).all()
    ids = {slug: eid for slug, eid in rows}
    missing = [s for s in data.exam_slugs if s not in ids]
    if missing:
        raise NotFoundError("Exam not found.", code="exam_not_found", details={"exam_slugs": missing})
    exam_ids = [ids[s] for s in data.exam_slugs]
    if data.topic_id is not None:
        if await session.get(Topic, data.topic_id) is None:
            raise NotFoundError("Topic not found.", code="topic_not_found")
        covered = await session.scalar(
            select(ExamSyllabusTopic.topic_id)
            .join(ExamStage, ExamStage.id == ExamSyllabusTopic.exam_stage_id)
            .where(ExamStage.exam_id.in_(exam_ids), ExamSyllabusTopic.topic_id == data.topic_id)
            .limit(1)
        )
        if covered is None:
            raise ConflictError(
                "That topic is not in the syllabus of the exams chosen.", code="topic_not_in_exam"
            )
    return exam_ids


async def _exam(session: AsyncSession, slug: str) -> Exam:
    exam = await session.scalar(select(Exam).where(Exam.slug == slug))
    if exam is None:
        raise NotFoundError("Exam not found.", code="exam_not_found")
    return exam


async def _item(session: AsyncSession, item_id: uuid.UUID, *, lock: bool = False) -> CurrentAffairsItem:
    query = select(CurrentAffairsItem).where(CurrentAffairsItem.id == item_id)
    if lock:
        query = query.with_for_update()
    item = await session.scalar(query)
    if item is None:
        raise NotFoundError("Item not found.", code="item_not_found")
    return item


async def _english_of(session: AsyncSession, item_id: uuid.UUID) -> str | None:
    return await session.scalar(
        select(CurrentAffairsTranslation.headline).where(
            CurrentAffairsTranslation.item_id == item_id, CurrentAffairsTranslation.language == "en"
        )
    )


async def _translations(
    session: AsyncSession, item_ids: list[uuid.UUID]
) -> dict[uuid.UUID, dict[str, CurrentAffairsTranslation]]:
    out: dict[uuid.UUID, dict[str, CurrentAffairsTranslation]] = {}
    if not item_ids:
        return out
    for t in await session.scalars(
        select(CurrentAffairsTranslation).where(CurrentAffairsTranslation.item_id.in_(item_ids))
    ):
        out.setdefault(t.item_id, {})[t.language] = t
    return out


async def _topics(session: AsyncSession, topic_ids: set[uuid.UUID]) -> dict[uuid.UUID, TopicOut]:
    if not topic_ids:
        return {}
    rows = await session.execute(select(Topic.id, Topic.name).where(Topic.id.in_(topic_ids)))
    return {i: TopicOut(id=i, name=n) for i, n in rows.all()}


async def _admin_outs(session: AsyncSession, items: list[CurrentAffairsItem]) -> list[AdminItemOut]:
    ids = [i.id for i in items]
    words = await _translations(session, ids)
    topics = await _topics(session, {i.topic_id for i in items if i.topic_id})
    exams: dict[uuid.UUID, list[str]] = {}
    if ids:
        for item_id, slug in (
            await session.execute(
                select(CurrentAffairsItemExam.item_id, Exam.slug)
                .join(Exam, Exam.id == CurrentAffairsItemExam.exam_id)
                .where(CurrentAffairsItemExam.item_id.in_(ids))
                .order_by(Exam.slug)
            )
        ).all():
            exams.setdefault(item_id, []).append(slug)
    authors = {}
    author_ids = {i.created_by for i in items if i.created_by}
    if author_ids:
        authors = {u: e for u, e in (await session.execute(select(User.id, User.email).where(User.id.in_(author_ids)))).all()}
    return [
        AdminItemOut(
            id=i.id,
            exam_slugs=exams.get(i.id, []),
            importance=i.importance,
            topic=topics.get(i.topic_id) if i.topic_id else None,
            source_name=i.source_name,
            source_url=i.source_url,
            published_on=i.published_on,
            status=i.status,
            translations=[
                TranslationOut(language=t.language, headline=t.headline, summary=t.summary)
                for _, t in sorted(words.get(i.id, {}).items())
            ],
            created_by=authors.get(i.created_by) if i.created_by else None,
            published_at=i.published_at.isoformat() if i.published_at else None,
            updated_at=i.updated_at.isoformat(),
        )
        for i in items
    ]

