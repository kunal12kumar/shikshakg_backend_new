"""Catalog reads (public, cached) and writes (staff only, audited, cache-invalidating)."""

import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.core.ids import uuid7
from app.db.errors import FOREIGN_KEY_VIOLATION, UNIQUE_VIOLATION, violation
from app.modules.catalog.cache import CatalogCache
from app.modules.catalog.models import (
    BlueprintSection,
    Exam,
    ExamBlueprint,
    ExamCategory,
    ExamStage,
    ExamSyllabusTopic,
    Subject,
    Subtopic,
    Topic,
)
from app.modules.catalog.schemas import (
    BlueprintCreateIn,
    BlueprintDetailOut,
    BlueprintOut,
    BlueprintSectionOut,
    CategoryAdminOut,
    CategoryCreateIn,
    CategoryOut,
    CategoryRef,
    CategoryUpdateIn,
    CreatedOut,
    ExamAdminOut,
    ExamCreateIn,
    ExamOut,
    ExamSummaryAdminOut,
    ExamSummaryOut,
    ExamUpdateIn,
    PatternOut,
    PatternSectionOut,
    StageCreateIn,
    StageOut,
    StageUpdateIn,
    SubtopicOut,
    SyllabusOut,
    SyllabusReplaceIn,
    SyllabusSubjectOut,
    SyllabusTopicOut,
    TaxonomyNodeCreateIn,
    TaxonomyNodeUpdateIn,
    TaxonomySubjectOut,
    TaxonomySubtopicOut,
    TaxonomyTopicOut,
)
from app.platform.audit import record_admin_action

# ── shared lookups (also used by other modules) ──────────────────────────────────────────────


async def resolve_exam_stage(
    session: AsyncSession, exam_slug: str, stage_slug: str | None
) -> tuple[Exam, ExamStage | None]:
    """Resolve an active exam and (optionally) one of its stages from client-supplied slugs.
    The stage must belong to that exam: clients never pick ids across exams (plan §9)."""
    exam = await session.scalar(select(Exam).where(Exam.slug == exam_slug, Exam.is_active))
    if exam is None:
        raise NotFoundError("Exam not found.", code="exam_not_found")
    if stage_slug is None:
        return exam, None
    stage = await session.scalar(
        select(ExamStage).where(ExamStage.exam_id == exam.id, ExamStage.slug == stage_slug)
    )
    if stage is None:
        raise NotFoundError("This exam has no such stage.", code="stage_not_found")
    return exam, stage


def _refuse_description(data: TaxonomyNodeCreateIn) -> None:
    """Subjects and subtopics have no description column. Say so instead of dropping the text."""
    if data.description:
        raise BadRequestError("Only topics have a description.", code="unsupported_field")


def _exam_admin_summary(exam: Exam, category_slug: str) -> ExamSummaryAdminOut:
    return ExamSummaryAdminOut(
        slug=exam.slug,
        name=exam.name,
        short_name=exam.short_name,
        localized_names=exam.localized_names,
        category_slug=category_slug,
        display_order=exam.display_order,
        is_active=exam.is_active,
    )


async def _blueprint_detail(session: AsyncSession, blueprint: ExamBlueprint) -> BlueprintDetailOut:
    rows = (
        await session.execute(
            select(BlueprintSection, Subject.slug)
            .outerjoin(Subject, Subject.id == BlueprintSection.subject_id)
            .where(BlueprintSection.blueprint_id == blueprint.id)
            .order_by(BlueprintSection.position)
        )
    ).all()
    return BlueprintDetailOut(
        version=blueprint.version,
        name=blueprint.name,
        is_active=blueprint.is_active,
        duration_seconds=blueprint.duration_seconds,
        total_questions=blueprint.total_questions,
        total_marks=blueprint.total_marks,
        default_correct_marks=blueprint.default_correct_marks,
        default_negative_marks=blueprint.default_negative_marks,
        sections=[
            BlueprintSectionOut(
                position=section.position,
                name=section.name,
                subject_slug=subject_slug,
                question_count=section.question_count,
                marks_per_question=section.marks_per_question,
                negative_marks=section.negative_marks,
                duration_seconds=section.duration_seconds,
                difficulty_mix=section.difficulty_mix,
                topic_weights=section.topic_weights,
            )
            for section, subject_slug in rows
        ],
    )


def _stage_out(stage: ExamStage) -> StageOut:
    return StageOut(
        slug=stage.slug, name=stage.name, sequence=stage.sequence, description=stage.description
    )


def _json(value: Any) -> Any:
    if isinstance(value, uuid.UUID | Decimal):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _json(v) for k, v in value.items()}
    return value


def _snapshot(obj: Any, fields: list[str]) -> dict[str, Any]:
    return {field: _json(getattr(obj, field)) for field in fields}


class CatalogService:
    def __init__(
        self, session_factory: async_sessionmaker[AsyncSession], cache: CatalogCache
    ) -> None:
        self._sessions = session_factory
        self._cache = cache

    async def invalidate_cache(self) -> None:
        await self._cache.invalidate()

    # ── public reads ─────────────────────────────────────────────────────────────────────────

    async def list_categories(self) -> Any:
        async def load() -> Any:
            async with self._sessions() as session:
                categories = (
                    await session.scalars(
                        select(ExamCategory)
                        .where(ExamCategory.is_active)
                        .order_by(ExamCategory.display_order, ExamCategory.name)
                    )
                ).all()
                exams = (
                    await session.scalars(
                        select(Exam).where(Exam.is_active).order_by(Exam.display_order, Exam.name)
                    )
                ).all()
            by_category: dict[uuid.UUID, list[Exam]] = defaultdict(list)
            for exam in exams:
                by_category[exam.category_id].append(exam)
            return [
                CategoryOut(
                    slug=category.slug,
                    name=category.name,
                    description=category.description,
                    localized_names=category.localized_names,
                    exams=[
                        ExamSummaryOut(
                            slug=exam.slug,
                            name=exam.name,
                            short_name=exam.short_name,
                            localized_names=exam.localized_names,
                            category_slug=category.slug,
                        )
                        for exam in by_category[category.id]
                    ],
                ).model_dump(mode="json")
                for category in categories
            ]

        return await self._cache.get_or_load("categories", load)

    async def list_exams(self, category_slug: str | None) -> Any:
        async def load() -> Any:
            async with self._sessions() as session:
                query = (
                    select(Exam, ExamCategory.slug)
                    .join(ExamCategory, ExamCategory.id == Exam.category_id)
                    .where(Exam.is_active, ExamCategory.is_active)
                    .order_by(ExamCategory.display_order, Exam.display_order, Exam.name)
                )
                if category_slug is not None:
                    query = query.where(ExamCategory.slug == category_slug)
                rows = (await session.execute(query)).all()
            return [
                ExamSummaryOut(
                    slug=exam.slug,
                    name=exam.name,
                    short_name=exam.short_name,
                    localized_names=exam.localized_names,
                    category_slug=cat_slug,
                ).model_dump(mode="json")
                for exam, cat_slug in rows
            ]

        return await self._cache.get_or_load(f"exams:{category_slug or '*'}", load)

    async def get_exam(self, exam_slug: str) -> Any:
        async def load() -> Any:
            async with self._sessions() as session:
                row = (
                    await session.execute(
                        select(Exam, ExamCategory)
                        .join(ExamCategory, ExamCategory.id == Exam.category_id)
                        .where(Exam.slug == exam_slug, Exam.is_active)
                    )
                ).first()
                if row is None:
                    return None
                exam, category = row
                stages = (
                    await session.scalars(
                        select(ExamStage)
                        .where(ExamStage.exam_id == exam.id)
                        .order_by(ExamStage.sequence)
                    )
                ).all()
            return ExamOut(
                slug=exam.slug,
                name=exam.name,
                short_name=exam.short_name,
                conducting_body=exam.conducting_body,
                description=exam.description,
                localized_names=exam.localized_names,
                category=CategoryRef(slug=category.slug, name=category.name),
                stages=[_stage_out(stage) for stage in stages],
            ).model_dump(mode="json")

        result = await self._cache.get_or_load(f"exam:{exam_slug}", load)
        if result is None:
            raise NotFoundError("Exam not found.", code="exam_not_found")
        return result

    # ── staff reads: nothing is hidden, nothing is cached ────────────────────────────────────

    async def admin_categories(self) -> list[CategoryAdminOut]:
        """Every category and exam, inactive ones included, so staff can see and restore them."""
        async with self._sessions() as session:
            categories = (
                await session.scalars(
                    select(ExamCategory).order_by(ExamCategory.display_order, ExamCategory.name)
                )
            ).all()
            exams = (
                await session.scalars(select(Exam).order_by(Exam.display_order, Exam.name))
            ).all()
        by_category: dict[uuid.UUID, list[Exam]] = defaultdict(list)
        for exam in exams:
            by_category[exam.category_id].append(exam)
        return [
            CategoryAdminOut(
                slug=c.slug,
                name=c.name,
                description=c.description,
                localized_names=c.localized_names,
                display_order=c.display_order,
                is_active=c.is_active,
                exams=[_exam_admin_summary(e, c.slug) for e in by_category[c.id]],
            )
            for c in categories
        ]

    async def admin_exams(self, category_slug: str | None) -> list[ExamSummaryAdminOut]:
        async with self._sessions() as session:
            query = (
                select(Exam, ExamCategory.slug)
                .join(ExamCategory, ExamCategory.id == Exam.category_id)
                .order_by(ExamCategory.display_order, Exam.display_order, Exam.name)
            )
            if category_slug is not None:
                query = query.where(ExamCategory.slug == category_slug)
            rows = (await session.execute(query)).all()
        return [_exam_admin_summary(exam, cat_slug) for exam, cat_slug in rows]

    async def admin_exam(self, exam_slug: str) -> ExamAdminOut:
        async with self._sessions() as session:
            row = (
                await session.execute(
                    select(Exam, ExamCategory)
                    .join(ExamCategory, ExamCategory.id == Exam.category_id)
                    .where(Exam.slug == exam_slug)
                )
            ).first()
            if row is None:
                raise NotFoundError("Exam not found.", code="exam_not_found")
            exam, category = row
            stages = (
                await session.scalars(
                    select(ExamStage)
                    .where(ExamStage.exam_id == exam.id)
                    .order_by(ExamStage.sequence)
                )
            ).all()
        return ExamAdminOut(
            slug=exam.slug,
            name=exam.name,
            short_name=exam.short_name,
            conducting_body=exam.conducting_body,
            description=exam.description,
            localized_names=exam.localized_names,
            category=CategoryRef(slug=category.slug, name=category.name),
            stages=[_stage_out(stage) for stage in stages],
            display_order=exam.display_order,
            is_active=exam.is_active,
        )

    async def _default_stage(
        self, session: AsyncSession, exam: Exam, stage_slug: str | None
    ) -> ExamStage:
        if stage_slug is not None:
            _, stage = await resolve_exam_stage(session, exam.slug, stage_slug)
            assert stage is not None  # noqa: S101
            return stage
        stages = (
            await session.scalars(select(ExamStage).where(ExamStage.exam_id == exam.id))
        ).all()
        if len(stages) != 1:
            raise BadRequestError(
                "This exam has several stages. Choose one with ?stage=…",
                code="stage_required",
                details={"stages": sorted(stage.slug for stage in stages)},
            )
        return stages[0]

    async def get_syllabus(self, exam_slug: str, stage_slug: str | None) -> Any:
        async def load() -> Any:
            async with self._sessions() as session:
                exam, _ = await resolve_exam_stage(session, exam_slug, None)
                stage = await self._default_stage(session, exam, stage_slug)
                rows = (
                    await session.execute(
                        select(ExamSyllabusTopic, Topic, Subject)
                        .join(Topic, Topic.id == ExamSyllabusTopic.topic_id)
                        .join(Subject, Subject.id == ExamSyllabusTopic.subject_id)
                        .where(ExamSyllabusTopic.exam_stage_id == stage.id)
                        .order_by(ExamSyllabusTopic.position, Topic.name)
                    )
                ).all()
                topic_ids = [topic.id for _, topic, _ in rows]
                subtopics = (
                    (
                        await session.scalars(
                            select(Subtopic)
                            .where(Subtopic.topic_id.in_(topic_ids))
                            .order_by(Subtopic.name)
                        )
                    ).all()
                    if topic_ids
                    else []
                )
            subtopics_by_topic: dict[uuid.UUID, list[Subtopic]] = defaultdict(list)
            for subtopic in subtopics:
                subtopics_by_topic[subtopic.topic_id].append(subtopic)
            subjects: dict[uuid.UUID, SyllabusSubjectOut] = {}
            for mapping, topic, subject in rows:
                subject_out = subjects.setdefault(
                    subject.id,
                    SyllabusSubjectOut(
                        id=subject.id, slug=subject.slug, name=subject.name, topics=[]
                    ),
                )
                subject_out.topics.append(
                    SyllabusTopicOut(
                        id=topic.id,
                        slug=topic.slug,
                        name=mapping.display_name or topic.name,
                        weightage=mapping.weightage,
                        position=mapping.position,
                        display_name=mapping.display_name,
                        subtopics=[
                            SubtopicOut(id=s.id, slug=s.slug, name=s.name)
                            for s in subtopics_by_topic[topic.id]
                        ],
                    )
                )
            return SyllabusOut(
                exam_slug=exam.slug, stage=_stage_out(stage), subjects=list(subjects.values())
            ).model_dump(mode="json")

        return await self._cache.get_or_load(f"syllabus:{exam_slug}:{stage_slug or '*'}", load)

    async def get_pattern(self, exam_slug: str, stage_slug: str | None) -> Any:
        async def load() -> Any:
            async with self._sessions() as session:
                exam, _ = await resolve_exam_stage(session, exam_slug, None)
                stage = await self._default_stage(session, exam, stage_slug)
                blueprint = await session.scalar(
                    select(ExamBlueprint).where(
                        ExamBlueprint.exam_stage_id == stage.id, ExamBlueprint.is_active
                    )
                )
                if blueprint is None:
                    return None
                rows = (
                    await session.execute(
                        select(BlueprintSection, Subject.slug)
                        .outerjoin(Subject, Subject.id == BlueprintSection.subject_id)
                        .where(BlueprintSection.blueprint_id == blueprint.id)
                        .order_by(BlueprintSection.position)
                    )
                ).all()
            return PatternOut(
                exam_slug=exam.slug,
                stage=_stage_out(stage),
                version=blueprint.version,
                name=blueprint.name,
                duration_seconds=blueprint.duration_seconds,
                total_questions=blueprint.total_questions,
                total_marks=blueprint.total_marks,
                sections=[
                    PatternSectionOut(
                        position=section.position,
                        name=section.name,
                        subject_slug=subject_slug,
                        question_count=section.question_count,
                        marks_per_question=section.marks_per_question,
                        negative_marks=section.negative_marks,
                        duration_seconds=section.duration_seconds,
                    )
                    for section, subject_slug in rows
                ],
            ).model_dump(mode="json")

        result = await self._cache.get_or_load(f"pattern:{exam_slug}:{stage_slug or '*'}", load)
        if result is None:
            raise NotFoundError(
                "No exam pattern has been published for this stage yet.", code="pattern_not_found"
            )
        return result

    # ── staff writes ─────────────────────────────────────────────────────────────────────────

    async def _write[T](
        self,
        work: Callable[[AsyncSession], Awaitable[T]],
        *,
        duplicate_message: str = "Something with this slug already exists.",
    ) -> T:
        """Run a write in one transaction, translate constraint violations, then invalidate the
        public cache after commit."""
        try:
            async with self._sessions() as session, session.begin():
                result = await work(session)
        except IntegrityError as exc:
            v = violation(exc)
            if v.sqlstate == UNIQUE_VIOLATION:
                raise ConflictError(
                    duplicate_message, code="duplicate", details={"constraint": v.constraint}
                ) from exc
            if v.sqlstate == FOREIGN_KEY_VIOLATION:
                raise ConflictError(
                    "This is still referenced elsewhere and can't be changed this way.",
                    code="in_use",
                    details={"constraint": v.constraint},
                ) from exc
            raise
        await self._cache.invalidate()
        return result

    async def create_category(self, actor: uuid.UUID, data: CategoryCreateIn) -> CreatedOut:
        async def work(session: AsyncSession) -> CreatedOut:
            category = ExamCategory(id=uuid7(), **data.model_dump())
            session.add(category)
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="catalog.category_created",
                entity_type="exam_category",
                entity_id=category.id,
                after=_json(data.model_dump()),
            )
            return CreatedOut(id=category.id, slug=category.slug)

        return await self._write(
            work, duplicate_message="A category with this slug already exists."
        )

    async def update_category(
        self, actor: uuid.UUID, slug: str, data: CategoryUpdateIn
    ) -> CreatedOut:
        changes = {k: v for k, v in data.model_dump(exclude_unset=True).items() if v is not None}

        async def work(session: AsyncSession) -> CreatedOut:
            category = await session.scalar(
                select(ExamCategory).where(ExamCategory.slug == slug).with_for_update()
            )
            if category is None:
                raise NotFoundError("Category not found.")
            before = _snapshot(category, list(changes))
            for field, value in changes.items():
                setattr(category, field, value)
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="catalog.category_updated",
                entity_type="exam_category",
                entity_id=category.id,
                before=before,
                after=_json(changes),
            )
            return CreatedOut(id=category.id, slug=category.slug)

        return await self._write(work)

    async def _category_id(self, session: AsyncSession, slug: str) -> uuid.UUID:
        category_id = await session.scalar(select(ExamCategory.id).where(ExamCategory.slug == slug))
        if category_id is None:
            raise NotFoundError("Category not found.", code="category_not_found")
        return category_id

    async def create_exam(self, actor: uuid.UUID, data: ExamCreateIn) -> CreatedOut:
        async def work(session: AsyncSession) -> CreatedOut:
            values = data.model_dump(exclude={"category_slug"})
            exam = Exam(
                id=uuid7(),
                category_id=await self._category_id(session, data.category_slug),
                **values,
            )
            session.add(exam)
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="catalog.exam_created",
                entity_type="exam",
                entity_id=exam.id,
                after=_json(data.model_dump()),
            )
            return CreatedOut(id=exam.id, slug=exam.slug)

        return await self._write(work, duplicate_message="An exam with this slug already exists.")

    async def update_exam(self, actor: uuid.UUID, slug: str, data: ExamUpdateIn) -> CreatedOut:
        changes = {k: v for k, v in data.model_dump(exclude_unset=True).items() if v is not None}

        async def work(session: AsyncSession) -> CreatedOut:
            exam = await session.scalar(select(Exam).where(Exam.slug == slug).with_for_update())
            if exam is None:
                raise NotFoundError("Exam not found.")
            if "category_slug" in changes:
                changes["category_id"] = await self._category_id(
                    session, changes.pop("category_slug")
                )
            before = _snapshot(exam, list(changes))
            for field, value in changes.items():
                setattr(exam, field, value)
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="catalog.exam_updated",
                entity_type="exam",
                entity_id=exam.id,
                before=before,
                after=_json(changes),
            )
            return CreatedOut(id=exam.id, slug=exam.slug)

        return await self._write(work)

    async def _exam_for_update(self, session: AsyncSession, slug: str) -> Exam:
        exam = await session.scalar(select(Exam).where(Exam.slug == slug).with_for_update())
        if exam is None:
            raise NotFoundError("Exam not found.", code="exam_not_found")
        return exam

    async def create_stage(
        self, actor: uuid.UUID, exam_slug: str, data: StageCreateIn
    ) -> CreatedOut:
        async def work(session: AsyncSession) -> CreatedOut:
            exam = await self._exam_for_update(session, exam_slug)
            stage = ExamStage(id=uuid7(), exam_id=exam.id, **data.model_dump())
            session.add(stage)
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="catalog.stage_created",
                entity_type="exam_stage",
                entity_id=stage.id,
                after=_json({"exam": exam_slug, **data.model_dump()}),
            )
            return CreatedOut(id=stage.id, slug=stage.slug)

        return await self._write(
            work, duplicate_message="This exam already has a stage with that slug or sequence."
        )

    async def update_stage(
        self, actor: uuid.UUID, exam_slug: str, stage_slug: str, data: StageUpdateIn
    ) -> CreatedOut:
        changes = {k: v for k, v in data.model_dump(exclude_unset=True).items() if v is not None}

        async def work(session: AsyncSession) -> CreatedOut:
            exam = await self._exam_for_update(session, exam_slug)
            stage = await session.scalar(
                select(ExamStage).where(ExamStage.exam_id == exam.id, ExamStage.slug == stage_slug)
            )
            if stage is None:
                raise NotFoundError("Stage not found.", code="stage_not_found")
            before = _snapshot(stage, list(changes))
            for field, value in changes.items():
                setattr(stage, field, value)
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="catalog.stage_updated",
                entity_type="exam_stage",
                entity_id=stage.id,
                before=before,
                after=_json(changes),
            )
            return CreatedOut(id=stage.id, slug=stage.slug)

        return await self._write(
            work, duplicate_message="This exam already has a stage with that sequence."
        )

    # taxonomy

    async def taxonomy(self) -> list[TaxonomySubjectOut]:
        async with self._sessions() as session:
            subjects = (await session.scalars(select(Subject).order_by(Subject.name))).all()
            topics = (await session.scalars(select(Topic).order_by(Topic.name))).all()
            subtopics = (await session.scalars(select(Subtopic).order_by(Subtopic.name))).all()
        subs: dict[uuid.UUID, list[TaxonomySubtopicOut]] = defaultdict(list)
        for s in subtopics:
            subs[s.topic_id].append(
                TaxonomySubtopicOut(
                    id=s.id, slug=s.slug, name=s.name, localized_names=s.localized_names
                )
            )
        tops: dict[uuid.UUID, list[TaxonomyTopicOut]] = defaultdict(list)
        for t in topics:
            tops[t.subject_id].append(
                TaxonomyTopicOut(
                    id=t.id,
                    slug=t.slug,
                    name=t.name,
                    description=t.description,
                    localized_names=t.localized_names,
                    subtopics=subs[t.id],
                )
            )
        return [
            TaxonomySubjectOut(
                id=s.id,
                slug=s.slug,
                name=s.name,
                localized_names=s.localized_names,
                topics=tops[s.id],
            )
            for s in subjects
        ]

    async def create_subject(self, actor: uuid.UUID, data: TaxonomyNodeCreateIn) -> CreatedOut:
        _refuse_description(data)

        async def work(session: AsyncSession) -> CreatedOut:
            subject = Subject(id=uuid7(), **data.model_dump(exclude={"description"}))
            session.add(subject)
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="catalog.subject_created",
                entity_type="subject",
                entity_id=subject.id,
                after=_json(data.model_dump()),
            )
            return CreatedOut(id=subject.id, slug=subject.slug)

        return await self._write(work, duplicate_message="A subject with this slug already exists.")

    async def create_topic(
        self, actor: uuid.UUID, subject_slug: str, data: TaxonomyNodeCreateIn
    ) -> CreatedOut:
        async def work(session: AsyncSession) -> CreatedOut:
            subject_id = await session.scalar(
                select(Subject.id).where(Subject.slug == subject_slug)
            )
            if subject_id is None:
                raise NotFoundError("Subject not found.", code="subject_not_found")
            topic = Topic(id=uuid7(), subject_id=subject_id, **data.model_dump())
            session.add(topic)
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="catalog.topic_created",
                entity_type="topic",
                entity_id=topic.id,
                after=_json({"subject": subject_slug, **data.model_dump()}),
            )
            return CreatedOut(id=topic.id, slug=topic.slug)

        return await self._write(
            work, duplicate_message="This subject already has a topic with that slug."
        )

    async def create_subtopic(
        self, actor: uuid.UUID, topic_id: uuid.UUID, data: TaxonomyNodeCreateIn
    ) -> CreatedOut:
        _refuse_description(data)

        async def work(session: AsyncSession) -> CreatedOut:
            if await session.get(Topic, topic_id) is None:
                raise NotFoundError("Topic not found.", code="topic_not_found")
            subtopic = Subtopic(
                id=uuid7(), topic_id=topic_id, **data.model_dump(exclude={"description"})
            )
            session.add(subtopic)
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="catalog.subtopic_created",
                entity_type="subtopic",
                entity_id=subtopic.id,
                after=_json({"topic_id": topic_id, **data.model_dump()}),
            )
            return CreatedOut(id=subtopic.id, slug=subtopic.slug)

        return await self._write(
            work, duplicate_message="This topic already has a subtopic with that slug."
        )

    async def update_taxonomy_node(
        self, actor: uuid.UUID, kind: str, node_id: uuid.UUID, data: TaxonomyNodeUpdateIn
    ) -> CreatedOut:
        models: dict[str, type[Subject] | type[Topic] | type[Subtopic]] = {
            "subject": Subject,
            "topic": Topic,
            "subtopic": Subtopic,
        }
        model = models[kind]
        changes = {k: v for k, v in data.model_dump(exclude_unset=True).items() if v is not None}
        if "description" in changes and model is not Topic:
            raise BadRequestError("Only topics have a description.", code="unsupported_field")

        async def work(session: AsyncSession) -> CreatedOut:
            node = cast(
                "Subject | Topic | Subtopic | None",
                await session.get(model, node_id, with_for_update=True),
            )
            if node is None:
                raise NotFoundError(f"{kind.capitalize()} not found.")
            before = _snapshot(node, list(changes))
            for field, value in changes.items():
                setattr(node, field, value)
            await record_admin_action(
                session,
                actor_user_id=actor,
                action=f"catalog.{kind}_updated",
                entity_type=kind,
                entity_id=node.id,
                before=before,
                after=_json(changes),
            )
            return CreatedOut(id=node.id, slug=node.slug)

        return await self._write(work)

    # syllabus and blueprints

    async def _stage_for_update(
        self, session: AsyncSession, exam_slug: str, stage_slug: str
    ) -> ExamStage:
        exam = await session.scalar(select(Exam).where(Exam.slug == exam_slug))
        if exam is None:
            raise NotFoundError("Exam not found.", code="exam_not_found")
        stage = await session.scalar(
            select(ExamStage)
            .where(ExamStage.exam_id == exam.id, ExamStage.slug == stage_slug)
            .with_for_update()
        )
        if stage is None:
            raise NotFoundError("Stage not found.", code="stage_not_found")
        return stage

    async def replace_syllabus(
        self, actor: uuid.UUID, exam_slug: str, stage_slug: str, data: SyllabusReplaceIn
    ) -> int:
        async def work(session: AsyncSession) -> int:
            stage = await self._stage_for_update(session, exam_slug, stage_slug)
            topic_ids = [item.topic_id for item in data.topics]
            subject_of = (
                dict(
                    (
                        await session.execute(
                            select(Topic.id, Topic.subject_id).where(Topic.id.in_(topic_ids))
                        )
                    ).all()
                )
                if topic_ids
                else {}
            )
            missing = [str(t) for t in topic_ids if t not in subject_of]
            if missing:
                raise BadRequestError(
                    "Some topics don't exist.",
                    code="unknown_topics",
                    details={"topic_ids": missing},
                )
            before_count = await session.scalar(
                select(func.count())
                .select_from(ExamSyllabusTopic)
                .where(ExamSyllabusTopic.exam_stage_id == stage.id)
            )
            await session.execute(
                delete(ExamSyllabusTopic).where(ExamSyllabusTopic.exam_stage_id == stage.id)
            )
            session.add_all(
                ExamSyllabusTopic(
                    exam_stage_id=stage.id,
                    topic_id=item.topic_id,
                    subject_id=subject_of[item.topic_id],  # derived server-side, never client-sent
                    weightage=item.weightage,
                    display_name=item.display_name,
                    position=position,
                )
                for position, item in enumerate(data.topics)
            )
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="catalog.syllabus_replaced",
                entity_type="exam_stage",
                entity_id=stage.id,
                before={"topics": before_count},
                after={"topics": len(data.topics)},
            )
            return len(data.topics)

        return await self._write(work)

    async def list_blueprints(self, exam_slug: str, stage_slug: str) -> list[BlueprintOut]:
        async with self._sessions() as session:
            _, stage = await resolve_exam_stage(session, exam_slug, stage_slug)
            assert stage is not None  # noqa: S101
            blueprints = (
                await session.scalars(
                    select(ExamBlueprint)
                    .where(ExamBlueprint.exam_stage_id == stage.id)
                    .order_by(ExamBlueprint.version)
                )
            ).all()
        return [
            BlueprintOut(
                version=b.version,
                name=b.name,
                is_active=b.is_active,
                duration_seconds=b.duration_seconds,
                total_questions=b.total_questions,
                total_marks=b.total_marks,
            )
            for b in blueprints
        ]

    async def get_blueprint(
        self, exam_slug: str, stage_slug: str, version: int
    ) -> BlueprintDetailOut:
        async with self._sessions() as session:
            _, stage = await resolve_exam_stage(session, exam_slug, stage_slug)
            assert stage is not None  # noqa: S101
            blueprint = await session.scalar(
                select(ExamBlueprint).where(
                    ExamBlueprint.exam_stage_id == stage.id, ExamBlueprint.version == version
                )
            )
            if blueprint is None:
                raise NotFoundError("Blueprint version not found.", code="blueprint_not_found")
            return await _blueprint_detail(session, blueprint)

    async def create_blueprint(
        self, actor: uuid.UUID, exam_slug: str, stage_slug: str, data: BlueprintCreateIn
    ) -> BlueprintDetailOut:
        async def work(session: AsyncSession) -> BlueprintDetailOut:
            # Locking the stage serialises version numbering for concurrent creates.
            stage = await self._stage_for_update(session, exam_slug, stage_slug)
            subject_slugs = {s.subject_slug for s in data.sections if s.subject_slug}
            subject_ids = (
                dict(
                    (
                        await session.execute(
                            select(Subject.slug, Subject.id).where(Subject.slug.in_(subject_slugs))
                        )
                    ).all()
                )
                if subject_slugs
                else {}
            )
            unknown = sorted(subject_slugs - set(subject_ids))
            if unknown:
                raise BadRequestError(
                    "Unknown subjects.", code="unknown_subjects", details={"subjects": unknown}
                )
            weighted_topics = {t for s in data.sections for t in s.topic_weights}
            if weighted_topics:
                in_syllabus = set(
                    (
                        await session.scalars(
                            select(ExamSyllabusTopic.topic_id).where(
                                ExamSyllabusTopic.exam_stage_id == stage.id,
                                ExamSyllabusTopic.topic_id.in_(weighted_topics),
                            )
                        )
                    ).all()
                )
                outside = sorted(str(t) for t in weighted_topics - in_syllabus)
                if outside:
                    raise BadRequestError(
                        "topic_weights may only use topics from this stage's syllabus.",
                        code="topics_outside_syllabus",
                        details={"topic_ids": outside},
                    )
            version = (
                await session.scalar(
                    select(func.coalesce(func.max(ExamBlueprint.version), 0)).where(
                        ExamBlueprint.exam_stage_id == stage.id
                    )
                )
                or 0
            ) + 1
            blueprint = ExamBlueprint(
                id=uuid7(),
                exam_stage_id=stage.id,
                version=version,
                name=data.name,
                duration_seconds=data.duration_seconds,
                total_questions=data.total_questions,
                total_marks=data.total_marks,
                default_correct_marks=data.default_correct_marks,
                default_negative_marks=data.default_negative_marks,
                created_by=actor,
            )
            session.add(blueprint)
            # Flush the parent first: without relationship() mappings SQLAlchemy does not order
            # INSERTs by foreign key, and sections could reach PostgreSQL before their blueprint.
            await session.flush()
            session.add_all(
                BlueprintSection(
                    id=uuid7(),
                    blueprint_id=blueprint.id,
                    position=position,
                    name=section.name,
                    subject_id=subject_ids.get(section.subject_slug)
                    if section.subject_slug
                    else None,
                    question_count=section.question_count,
                    marks_per_question=section.marks_per_question,
                    negative_marks=section.negative_marks,
                    duration_seconds=section.duration_seconds,
                    difficulty_mix=section.difficulty_mix,
                    topic_weights={str(k): str(v) for k, v in section.topic_weights.items()},
                )
                for position, section in enumerate(data.sections, start=1)
            )
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="catalog.blueprint_created",
                entity_type="exam_blueprint",
                entity_id=blueprint.id,
                after={
                    "version": version,
                    "total_questions": data.total_questions,
                    "total_marks": str(data.total_marks),
                },
            )
            await session.refresh(blueprint)  # the stored numbers, as a later read will show them
            return await _blueprint_detail(session, blueprint)

        return await self._write(work)

    async def activate_blueprint(
        self, actor: uuid.UUID, exam_slug: str, stage_slug: str, version: int
    ) -> BlueprintOut:
        async def work(session: AsyncSession) -> BlueprintOut:
            stage = await self._stage_for_update(session, exam_slug, stage_slug)
            target = await session.scalar(
                select(ExamBlueprint).where(
                    ExamBlueprint.exam_stage_id == stage.id, ExamBlueprint.version == version
                )
            )
            if target is None:
                raise NotFoundError("Blueprint version not found.", code="blueprint_not_found")
            previous = await session.scalar(
                select(ExamBlueprint.version).where(
                    ExamBlueprint.exam_stage_id == stage.id, ExamBlueprint.is_active
                )
            )
            # Deactivate first, then activate: the partial unique index allows one active row.
            # Both are explicit UPDATEs; mixing a bulk UPDATE with an ORM attribute change could
            # leave the ORM believing nothing changed and skip the second write.
            await session.execute(
                update(ExamBlueprint)
                .where(ExamBlueprint.exam_stage_id == stage.id, ExamBlueprint.is_active)
                .values(is_active=False)
            )
            await session.execute(
                update(ExamBlueprint).where(ExamBlueprint.id == target.id).values(is_active=True)
            )
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="catalog.blueprint_activated",
                entity_type="exam_blueprint",
                entity_id=target.id,
                before={"active_version": previous},
                after={"active_version": version},
            )
            return BlueprintOut(
                version=target.version,
                name=target.name,
                is_active=True,
                duration_seconds=target.duration_seconds,
                total_questions=target.total_questions,
                total_marks=target.total_marks,
            )

        return await self._write(work)
