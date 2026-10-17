"""Staff tools for the question bank: imports, papers, the question editor, the review queue
and student reports. Every write is audited in the same transaction (plan §9)."""

import json
import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable
from typing import Any, cast

from sqlalchemy import and_, exists, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.core.ids import uuid7
from app.core.pagination import PageParams, build_page, decode_cursor, keyset_after
from app.core.request_context import get_request_id
from app.db.errors import CHECK_VIOLATION, UNIQUE_VIOLATION, violation
from app.modules.ai.events import request_reindex
from app.modules.assessments.content_cache import AttemptContentCache
from app.modules.catalog.models import Exam, ExamStage, Subject, Subtopic, Topic
from app.modules.catalog.service import resolve_exam_stage
from app.modules.questions.imports import (
    CreatedJob,
    ImportLimits,
    ImportOptions,
    create_import_job,
    request_resume,
)
from app.modules.questions.models import (
    ExamPaper,
    ImportItemStatus,
    ImportStatus,
    PaperStatus,
    Pattern,
    Question,
    QuestionImportItem,
    QuestionImportJob,
    QuestionReport,
    QuestionStatus,
    QuestionTranslation,
    ReportStatus,
    SourceType,
)
from app.modules.questions.schemas import (
    AdminTranslationOut,
    BulkStatusIn,
    BulkStatusOut,
    ImportFailureGroupOut,
    ImportFailureSummaryOut,
    ImportItemOut,
    ImportJobOut,
    PaperAdminOut,
    PaperCreateIn,
    PaperUpdateIn,
    QuestionAdminOut,
    QuestionCreateIn,
    QuestionListItemOut,
    QuestionUpdateIn,
    RefOut,
    ReportAdminOut,
    ReportResolveIn,
    StatusChangeIn,
    TranslationIn,
)
from app.modules.questions.validation import ContentError, check_answer_key, content_hash
from app.platform.audit import AdminAuditLog, record_admin_action

# Allowed review transitions: target status → statuses it may come from.
TRANSITIONS: dict[QuestionStatus, frozenset[QuestionStatus]] = {
    QuestionStatus.DRAFT: frozenset({QuestionStatus.IN_REVIEW, QuestionStatus.REJECTED}),
    QuestionStatus.IN_REVIEW: frozenset(
        {
            QuestionStatus.DRAFT,
            QuestionStatus.PUBLISHED,
            QuestionStatus.REJECTED,
            QuestionStatus.RETIRED,
        }
    ),
    QuestionStatus.PUBLISHED: frozenset(
        {QuestionStatus.DRAFT, QuestionStatus.IN_REVIEW, QuestionStatus.RETIRED}
    ),
    QuestionStatus.REJECTED: frozenset({QuestionStatus.DRAFT, QuestionStatus.IN_REVIEW}),
    QuestionStatus.RETIRED: frozenset({QuestionStatus.PUBLISHED}),
}


def _job_out(job: QuestionImportJob, *, deduplicated: bool = False) -> ImportJobOut:
    return ImportJobOut(
        id=job.id,
        source=job.source,
        filename=job.filename,
        status=ImportStatus(job.status),
        options=job.options,
        total_records=job.total_records,
        processed_records=job.created_count
        + job.updated_count
        + job.unchanged_count
        + job.failed_count,
        created_count=job.created_count,
        updated_count=job.updated_count,
        unchanged_count=job.unchanged_count,
        failed_count=job.failed_count,
        error=job.error,
        runs=job.runs,
        created_at=job.created_at,
        started_at=job.started_at,
        finished_at=job.finished_at,
        deduplicated=deduplicated,
    )


def _snapshot(question: Question) -> dict[str, Any]:
    return {
        "status": question.status,
        "subject_id": str(question.subject_id),
        "topic_id": str(question.topic_id) if question.topic_id else None,
        "subtopic_id": str(question.subtopic_id) if question.subtopic_id else None,
        "difficulty": question.difficulty,
        "question_type": question.question_type,
        "pattern": question.pattern,
        "correct_options": list(question.correct_options),
        "version": question.version,
    }


class QuestionAdminService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        import_limits: ImportLimits,
        content_cache: AttemptContentCache | None = None,
    ) -> None:
        self._sessions = session_factory
        self._import_limits = import_limits
        self._content_cache = content_cache

    async def _retire_cached_content(self) -> None:
        """Question text, status or images changed: tests already started must show the new
        content, so every shared copy of started-test content is retired."""
        if self._content_cache is not None:
            await self._content_cache.invalidate_all()

    async def _write[T](self, work: Callable[[AsyncSession], Awaitable[T]]) -> T:
        try:
            async with self._sessions() as session, session.begin():
                return await work(session)
        except IntegrityError as exc:
            v = violation(exc)
            if v.sqlstate == UNIQUE_VIOLATION:
                raise ConflictError(
                    "That already exists.", code="duplicate", details={"constraint": v.constraint}
                ) from exc
            if v.sqlstate == CHECK_VIOLATION:
                raise ConflictError(
                    "That would break a data rule.",
                    code="constraint_violation",
                    details={"constraint": v.constraint},
                ) from exc
            raise

    # ── imports ──────────────────────────────────────────────────────────────────────────────

    async def create_import(
        self, actor: uuid.UUID, filename: str, body: bytes, options: ImportOptions
    ) -> ImportJobOut:
        created: CreatedJob = await create_import_job(
            self._sessions,
            actor=actor,
            filename=filename,
            body=body,
            options=options,
            limits=self._import_limits,
        )
        async with self._sessions() as session:
            job = await session.get_one(QuestionImportJob, created.job_id)
        return _job_out(job, deduplicated=created.deduplicated)

    async def list_imports(self, page: PageParams) -> dict[str, Any]:
        after = cast(uuid.UUID, decode_cursor(page.cursor, [uuid.UUID])[0]) if page.cursor else None
        query = (
            select(QuestionImportJob).order_by(QuestionImportJob.id.desc()).limit(page.limit + 1)
        )
        if after is not None:
            query = query.where(QuestionImportJob.id < after)
        async with self._sessions() as session:
            rows = (await session.scalars(query)).all()
        items, next_cursor, has_more = build_page(
            rows, limit=page.limit, cursor_key=lambda j: (j.id,)
        )
        return {
            "items": [_job_out(job).model_dump(mode="json") for job in items],
            "next_cursor": next_cursor,
            "has_more": has_more,
        }

    async def get_import(self, job_id: uuid.UUID) -> ImportJobOut:
        async with self._sessions() as session:
            job = await session.get(QuestionImportJob, job_id)
            if job is None:
                raise NotFoundError("Import not found.", code="import_not_found")
            if job.status in (ImportStatus.PENDING, ImportStatus.PROCESSING):
                # Live progress while the worker runs (the stored counts are set at the end).
                counts = dict(
                    (
                        await session.execute(
                            select(QuestionImportItem.status, func.count())
                            .where(QuestionImportItem.import_job_id == job_id)
                            .group_by(QuestionImportItem.status)
                        )
                    ).all()
                )
                job.created_count = counts.get(ImportItemStatus.CREATED, 0)
                job.updated_count = counts.get(ImportItemStatus.UPDATED, 0)
                job.unchanged_count = counts.get(ImportItemStatus.UNCHANGED, 0)
                job.failed_count = counts.get(ImportItemStatus.FAILED, 0)
            out = _job_out(job)
            await session.rollback()  # the live counts above are for display only
        return out

    async def import_items(
        self, job_id: uuid.UUID, status: ImportItemStatus | None, page: PageParams
    ) -> dict[str, Any]:
        after = cast(int, decode_cursor(page.cursor, [int])[0]) if page.cursor else None
        query = (
            select(QuestionImportItem)
            .where(QuestionImportItem.import_job_id == job_id)
            .order_by(QuestionImportItem.record_index)
            .limit(page.limit + 1)
        )
        if status is not None:
            query = query.where(QuestionImportItem.status == status)
        if after is not None:
            query = query.where(QuestionImportItem.record_index > after)
        async with self._sessions() as session:
            if await session.get(QuestionImportJob, job_id) is None:
                raise NotFoundError("Import not found.", code="import_not_found")
            rows = (await session.scalars(query)).all()
        items, next_cursor, has_more = build_page(
            rows, limit=page.limit, cursor_key=lambda i: (i.record_index,)
        )
        return {
            "items": [
                ImportItemOut(
                    record_index=i.record_index,
                    status=ImportItemStatus(i.status),
                    external_id=i.external_id,
                    question_id=i.question_id,
                    error=i.error,
                    warnings=i.warnings,
                ).model_dump(mode="json")
                for i in items
            ],
            "next_cursor": next_cursor,
            "has_more": has_more,
        }

    async def import_failure_summary(self, job_id: uuid.UUID) -> ImportFailureSummaryOut:
        """Failed records grouped by cause, biggest first: "47 records name exam `csbc`" beats
        scrolling 47 identical rows, and tells the admin exactly what to add or correct."""
        async with self._sessions() as session:
            if await session.get(QuestionImportJob, job_id) is None:
                raise NotFoundError("Import not found.", code="import_not_found")
            rows = (
                await session.execute(
                    select(QuestionImportItem.record_index, QuestionImportItem.error)
                    .where(
                        QuestionImportItem.import_job_id == job_id,
                        QuestionImportItem.status == ImportItemStatus.FAILED,
                    )
                    .order_by(QuestionImportItem.record_index)
                )
            ).all()
        groups: dict[tuple[str, str], dict[str, Any]] = {}
        for index, error in rows:
            error = error or {}
            details = error.get("details")
            key = (str(error.get("code")), json.dumps(details, sort_keys=True, default=str))
            group = groups.setdefault(
                key,
                {
                    "code": key[0],
                    "message": str(error.get("message", "")),
                    "details": details,
                    "count": 0,
                    "sample_record_indexes": [],
                },
            )
            group["count"] += 1
            if len(group["sample_record_indexes"]) < 5:
                group["sample_record_indexes"].append(index)
        ordered = sorted(groups.values(), key=lambda g: (-g["count"], g["code"]))
        return ImportFailureSummaryOut(
            failed_count=len(rows), groups=[ImportFailureGroupOut(**g) for g in ordered]
        )

    async def resume_import(self, actor: uuid.UUID, job_id: uuid.UUID) -> ImportJobOut:
        async with self._sessions() as session, session.begin():
            job = await session.get(QuestionImportJob, job_id)
            if job is None:
                raise NotFoundError("Import not found.", code="import_not_found")
            if job.status not in (ImportStatus.PENDING, ImportStatus.PROCESSING):
                raise ConflictError("This import has already finished.", code="import_finished")
            await request_resume(session, job_id)
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="questions.import_resumed",
                entity_type="question_import_job",
                entity_id=job_id,
            )
            out = _job_out(job)
        return out

    # ── papers ───────────────────────────────────────────────────────────────────────────────

    async def _paper_out(self, session: AsyncSession, paper: ExamPaper) -> PaperAdminOut:
        exam_slug = await session.scalar(select(Exam.slug).where(Exam.id == paper.exam_id))
        stage = await session.get_one(ExamStage, paper.exam_stage_id)
        counts = dict(
            (
                await session.execute(
                    select(Question.status, func.count())
                    .where(Question.paper_id == paper.id)
                    .group_by(Question.status)
                )
            ).all()
        )
        return PaperAdminOut(
            id=paper.id,
            paper_code=paper.paper_code,
            exam_slug=exam_slug or "",
            stage=RefOut(slug=stage.slug, name=stage.name),
            year=paper.year,
            exam_date=paper.exam_date,
            shift=paper.shift,
            title=paper.title,
            status=paper.status,
            is_free_preview=paper.is_free_preview,
            is_partial=paper.is_partial,
            total_questions=paper.total_questions,
            duration_seconds=paper.duration_seconds,
            marking=paper.marking,
            source_url=paper.source_url,
            published_at=paper.published_at,
            question_counts=counts,
        )

    @staticmethod
    async def _paper_by_code(session: AsyncSession, code: str, *, lock: bool = False) -> ExamPaper:
        query = select(ExamPaper).where(ExamPaper.paper_code == code.upper())
        if lock:
            query = query.with_for_update()
        paper = await session.scalar(query)
        if paper is None:
            raise NotFoundError("Paper not found.", code="paper_not_found")
        return paper

    async def list_papers(self, exam_slug: str, page: PageParams) -> dict[str, Any]:
        after = (
            cast(tuple[int, uuid.UUID], decode_cursor(page.cursor, [int, uuid.UUID]))
            if page.cursor
            else None
        )
        async with self._sessions() as session:
            exam, _ = await resolve_exam_stage(session, exam_slug, None)
            query = (
                select(ExamPaper)
                .where(ExamPaper.exam_id == exam.id)
                .order_by(ExamPaper.year.desc(), ExamPaper.id.desc())
                .limit(page.limit + 1)
            )
            if after is not None:
                query = query.where(keyset_after([ExamPaper.year, ExamPaper.id], after))
            rows = (await session.scalars(query)).all()
            items, next_cursor, has_more = build_page(
                rows, limit=page.limit, cursor_key=lambda p: (p.year, p.id)
            )
            out = [(await self._paper_out(session, p)).model_dump(mode="json") for p in items]
        return {"items": out, "next_cursor": next_cursor, "has_more": has_more}

    async def get_paper(self, code: str) -> PaperAdminOut:
        async with self._sessions() as session:
            return await self._paper_out(session, await self._paper_by_code(session, code))

    async def create_paper(self, actor: uuid.UUID, data: PaperCreateIn) -> PaperAdminOut:
        async def work(session: AsyncSession) -> PaperAdminOut:
            exam, stage = await resolve_exam_stage(session, data.exam_slug, data.stage_slug)
            assert stage is not None  # noqa: S101 — a stage slug was given
            fields = data.model_dump(exclude={"exam_slug", "stage_slug"})
            paper = ExamPaper(
                id=uuid7(), exam_id=exam.id, exam_stage_id=stage.id, created_by=actor, **fields
            )
            session.add(paper)
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="questions.paper_created",
                entity_type="exam_paper",
                entity_id=paper.id,
                after=data.model_dump(mode="json"),
            )
            await session.refresh(paper)
            return await self._paper_out(session, paper)

        return await self._write(work)

    async def update_paper(self, actor: uuid.UUID, code: str, data: PaperUpdateIn) -> PaperAdminOut:
        changes = data.model_dump(exclude_unset=True)
        if not changes:
            raise BadRequestError("Nothing to change.", code="empty_update")

        async def work(session: AsyncSession) -> PaperAdminOut:
            paper = await self._paper_by_code(session, code, lock=True)
            before = {k: str(getattr(paper, k)) for k in changes}
            for key, value in changes.items():
                setattr(paper, key, value)
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="questions.paper_updated",
                entity_type="exam_paper",
                entity_id=paper.id,
                before=before,
                after=data.model_dump(mode="json", exclude_unset=True),
            )
            await session.refresh(paper)
            return await self._paper_out(session, paper)

        return await self._write(work)

    async def set_paper_status(self, actor: uuid.UUID, code: str, publish: bool) -> PaperAdminOut:
        async def work(session: AsyncSession) -> PaperAdminOut:
            paper = await self._paper_by_code(session, code, lock=True)
            target = PaperStatus.PUBLISHED if publish else PaperStatus.DRAFT
            if paper.status == target:
                return await self._paper_out(session, paper)
            if publish:
                published = await session.scalar(
                    select(func.count())
                    .select_from(Question)
                    .where(
                        Question.paper_id == paper.id,
                        Question.status == QuestionStatus.PUBLISHED,
                    )
                )
                if not published:
                    raise ConflictError(
                        "Publish at least one question of this paper first.",
                        code="paper_has_no_published_questions",
                    )
                if not paper.is_partial:  # a partial paper's real size is unknown
                    paper.total_questions = paper.total_questions or published
                paper.published_at = func.now()
            else:
                paper.published_at = None
            paper.status = target
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="questions.paper_published" if publish else "questions.paper_unpublished",
                entity_type="exam_paper",
                entity_id=paper.id,
            )
            await session.refresh(paper)
            return await self._paper_out(session, paper)

        return await self._write(work)

    # ── questions: reads ─────────────────────────────────────────────────────────────────────

    async def list_questions(
        self,
        *,
        exam_slug: str | None,
        status: QuestionStatus | None,
        paper_code: str | None,
        source_type: SourceType | None,
        page: PageParams,
    ) -> dict[str, Any]:
        after = cast(uuid.UUID, decode_cursor(page.cursor, [uuid.UUID])[0]) if page.cursor else None
        query = (
            select(
                Question,
                Exam.slug.label("exam_slug"),
                ExamPaper.paper_code,
                Subject.slug.label("subject_slug"),
                Topic.slug.label("topic_slug"),
            )
            .join(Exam, Exam.id == Question.exam_id)
            .join(Subject, Subject.id == Question.subject_id)
            .outerjoin(Topic, Topic.id == Question.topic_id)
            .outerjoin(ExamPaper, ExamPaper.id == Question.paper_id)
            .order_by(Question.id.desc())
            .limit(page.limit + 1)
        )
        async with self._sessions() as session:
            if exam_slug is not None:
                exam, _ = await resolve_exam_stage(session, exam_slug, None)
                query = query.where(Question.exam_id == exam.id)
            if paper_code is not None:
                paper = await self._paper_by_code(session, paper_code)
                query = query.where(Question.paper_id == paper.id)
            if status is not None:
                query = query.where(Question.status == status)
            if source_type is not None:
                query = query.where(Question.source_type == source_type)
            if after is not None:
                query = query.where(Question.id < after)
            rows = (await session.execute(query)).all()
            items, next_cursor, has_more = build_page(
                rows, limit=page.limit, cursor_key=lambda r: (r.Question.id,)
            )
            translations: dict[uuid.UUID, list[QuestionTranslation]] = defaultdict(list)
            ids = [r.Question.id for r in items]
            if ids:
                for t in await session.scalars(
                    select(QuestionTranslation)
                    .where(QuestionTranslation.question_id.in_(ids))
                    .order_by(QuestionTranslation.language)
                ):
                    translations[t.question_id].append(t)
        out = []
        for r in items:
            q = r.Question
            langs = translations.get(q.id, [])
            out.append(
                QuestionListItemOut(
                    id=q.id,
                    status=q.status,
                    source_type=q.source_type,
                    exam_slug=r.exam_slug,
                    paper_code=r.paper_code,
                    question_number=q.question_number,
                    year=q.year,
                    subject_slug=r.subject_slug,
                    topic_slug=r.topic_slug,
                    difficulty=q.difficulty,
                    languages=[t.language for t in langs],
                    preview=langs[0].stem[:160] if langs else "",
                    report_count=q.report_count,
                    version=q.version,
                    updated_at=q.updated_at,
                ).model_dump(mode="json")
            )
        return {"items": out, "next_cursor": next_cursor, "has_more": has_more}

    async def _question_out(self, session: AsyncSession, question: Question) -> QuestionAdminOut:
        exam_slug = await session.scalar(select(Exam.slug).where(Exam.id == question.exam_id))
        stage_slug = (
            await session.scalar(
                select(ExamStage.slug).where(ExamStage.id == question.exam_stage_id)
            )
            if question.exam_stage_id
            else None
        )
        paper_code = (
            await session.scalar(
                select(ExamPaper.paper_code).where(ExamPaper.id == question.paper_id)
            )
            if question.paper_id
            else None
        )
        subject = await session.get_one(Subject, question.subject_id)
        topic = await session.get(Topic, question.topic_id) if question.topic_id else None
        subtopic = (
            await session.get(Subtopic, question.subtopic_id) if question.subtopic_id else None
        )
        translations = (
            await session.scalars(
                select(QuestionTranslation)
                .where(QuestionTranslation.question_id == question.id)
                .order_by(QuestionTranslation.language)
            )
        ).all()
        open_reports = await session.scalar(
            select(func.count())
            .select_from(QuestionReport)
            .where(
                QuestionReport.question_id == question.id,
                QuestionReport.status == ReportStatus.OPEN,
            )
        )
        return QuestionAdminOut(
            id=question.id,
            external_id=question.external_id,
            source_type=question.source_type,
            status=question.status,
            version=question.version,
            exam_slug=exam_slug or "",
            stage_slug=stage_slug,
            paper_code=paper_code,
            question_number=question.question_number,
            year=question.year,
            subject=RefOut(slug=subject.slug, name=subject.name),
            topic=RefOut(slug=topic.slug, name=topic.name) if topic else None,
            subtopic=RefOut(slug=subtopic.slug, name=subtopic.name) if subtopic else None,
            difficulty=question.difficulty,
            question_type=question.question_type,
            pattern=question.pattern,
            correct_options=list(question.correct_options),
            translations=[
                AdminTranslationOut(
                    language=t.language,
                    stem=t.stem,
                    options=t.options,
                    explanation=t.explanation,
                    updated_at=t.updated_at,
                )
                for t in translations
            ],
            report_count=question.report_count,
            open_reports=open_reports or 0,
            review_note=question.review_note,
            reviewed_at=question.reviewed_at,
            published_at=question.published_at,
            created_at=question.created_at,
            updated_at=question.updated_at,
        )

    async def get_question(self, question_id: uuid.UUID) -> QuestionAdminOut:
        async with self._sessions() as session:
            question = await session.get(Question, question_id)
            if question is None:
                raise NotFoundError("Question not found.", code="question_not_found")
            return await self._question_out(session, question)

    # ── questions: writes ────────────────────────────────────────────────────────────────────

    @staticmethod
    async def _resolve_classification(
        session: AsyncSession,
        subject_slug: str,
        topic_slug: str | None,
        subtopic_slug: str | None,
    ) -> tuple[uuid.UUID, uuid.UUID | None, uuid.UUID | None]:
        subject_id = await session.scalar(select(Subject.id).where(Subject.slug == subject_slug))
        if subject_id is None:
            raise NotFoundError("Subject not found.", code="subject_not_found")
        topic_id = subtopic_id = None
        if topic_slug is not None:
            topic_id = await session.scalar(
                select(Topic.id).where(Topic.subject_id == subject_id, Topic.slug == topic_slug)
            )
            if topic_id is None:
                raise NotFoundError("That topic isn't in this subject.", code="topic_not_found")
        if subtopic_slug is not None:
            if topic_id is None:
                raise BadRequestError("A subtopic needs its topic.", code="topic_required")
            subtopic_id = await session.scalar(
                select(Subtopic.id).where(
                    Subtopic.topic_id == topic_id, Subtopic.slug == subtopic_slug
                )
            )
            if subtopic_id is None:
                raise NotFoundError("That subtopic isn't in this topic.", code="subtopic_not_found")
        return subject_id, topic_id, subtopic_id

    @staticmethod
    async def _current_slugs(
        session: AsyncSession, question: Question
    ) -> tuple[str, str | None, str | None]:
        subject = await session.get_one(Subject, question.subject_id)
        topic = await session.get(Topic, question.topic_id) if question.topic_id else None
        subtopic = (
            await session.get(Subtopic, question.subtopic_id) if question.subtopic_id else None
        )
        return (
            subject.slug,
            topic.slug if topic else None,
            subtopic.slug if subtopic else None,
        )

    @staticmethod
    def _check_content(
        correct_options: list[str], pattern: Pattern, translations: list[dict[str, Any]]
    ) -> None:
        """Rules that span the question and all its translations."""
        if not translations:
            raise BadRequestError(
                "A question needs at least one language.", code="translation_required"
            )
        key_sets = {tuple(sorted(t["options"])) for t in translations}
        if len(key_sets) > 1:
            raise BadRequestError(
                "Every language must have the same options.", code="option_keys_mismatch"
            )
        try:
            check_answer_key(correct_options, list(next(iter(key_sets))), pattern)
        except ContentError as exc:
            raise BadRequestError(exc.message, code=exc.code, details=exc.details) from exc

    async def create_question(self, actor: uuid.UUID, data: QuestionCreateIn) -> QuestionAdminOut:
        languages = [t.language for t in data.translations]
        if len(set(languages)) != len(languages):
            raise BadRequestError("Each language may appear once.", code="duplicate_language")
        self._check_content(
            data.correct_options, data.pattern, [t.model_dump() for t in data.translations]
        )

        async def work(session: AsyncSession) -> QuestionAdminOut:
            exam, stage = await resolve_exam_stage(session, data.exam_slug, data.stage_slug)
            subject_id, topic_id, subtopic_id = await self._resolve_classification(
                session, data.subject_slug, data.topic_slug, data.subtopic_slug
            )
            paper: ExamPaper | None = None
            if data.source_type == SourceType.PYQ:
                if data.paper_code is None:
                    raise BadRequestError(
                        "A PYQ needs its paper code and question number.", code="pyq_fields_missing"
                    )
                paper = await self._paper_by_code(session, data.paper_code)
                if paper.exam_id != exam.id or (stage and stage.id != paper.exam_stage_id):
                    raise BadRequestError(
                        "That paper belongs to another exam or stage.", code="paper_mismatch"
                    )
                if data.question_number is None and not paper.is_partial:
                    raise BadRequestError(
                        "A PYQ of a complete paper needs its question number.",
                        code="pyq_fields_missing",
                    )
            elif data.paper_code is not None or data.question_number is not None:
                raise BadRequestError("Only PYQs belong to a paper.", code="paper_only_for_pyq")
            question = Question(
                id=uuid7(),
                external_id=data.external_id or None,
                exam_id=exam.id,
                exam_stage_id=paper.exam_stage_id if paper else (stage.id if stage else None),
                subject_id=subject_id,
                topic_id=topic_id,
                subtopic_id=subtopic_id,
                source_type=data.source_type.value,
                paper_id=paper.id if paper else None,
                paper_is_partial=paper.is_partial if paper else None,
                question_number=data.question_number if paper else None,
                year=paper.year if paper else None,
                difficulty=data.difficulty.value,
                question_type=data.question_type.value,
                pattern=data.pattern.value,
                correct_options=data.correct_options,
                status=QuestionStatus.DRAFT,
                created_by=actor,
            )
            session.add(question)
            await session.flush()
            for t in data.translations:
                session.add(self._translation_row(question.id, t))
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="questions.question_created",
                entity_type="question",
                entity_id=question.id,
                after=_snapshot(question),
            )
            await session.refresh(question)
            return await self._question_out(session, question)

        return await self._write(work)

    @staticmethod
    def _translation_row(question_id: uuid.UUID, t: TranslationIn) -> QuestionTranslation:
        return QuestionTranslation(
            question_id=question_id,
            language=t.language.value,
            stem=t.stem,
            options=t.options,
            explanation=t.explanation,
            content_hash=content_hash(t.stem, t.options),
        )

    async def update_question(
        self, actor: uuid.UUID, question_id: uuid.UUID, data: QuestionUpdateIn
    ) -> QuestionAdminOut:
        changes = data.model_dump(exclude_unset=True, exclude={"expected_version"})
        if not changes:
            raise BadRequestError("Nothing to change.", code="empty_update")
        new_languages = [t.language for t in data.translations or []]
        if len(set(new_languages)) != len(new_languages) or set(new_languages) & set(
            data.remove_languages
        ):
            raise BadRequestError(
                "Each language may appear once across translations and removals.",
                code="duplicate_language",
            )

        async def work(session: AsyncSession) -> QuestionAdminOut:
            question = await session.scalar(
                select(Question).where(Question.id == question_id).with_for_update()
            )
            if question is None:
                raise NotFoundError("Question not found.", code="question_not_found")
            if question.version != data.expected_version:
                raise ConflictError(
                    "Someone else changed this question. Reload it and try again.",
                    code="stale_version",
                    details={"current_version": question.version},
                )
            before = _snapshot(question)
            if {"subject_slug", "topic_slug", "subtopic_slug", "clear_subtopic"} & changes.keys():
                # Omitted parts keep their current value while their parent is unchanged.
                current_subject, current_topic, current_subtopic = await self._current_slugs(
                    session, question
                )
                subject_slug = data.subject_slug or current_subject
                topic_slug = data.topic_slug
                if topic_slug is None and subject_slug == current_subject:
                    topic_slug = current_topic
                subtopic_slug = data.subtopic_slug
                if (
                    subtopic_slug is None
                    and not data.clear_subtopic
                    and subject_slug == current_subject
                    and topic_slug == current_topic
                ):
                    subtopic_slug = current_subtopic
                (
                    question.subject_id,
                    question.topic_id,
                    question.subtopic_id,
                ) = await self._resolve_classification(
                    session, subject_slug, topic_slug, subtopic_slug
                )
            for name in ("difficulty", "question_type", "pattern"):
                value = getattr(data, name)
                if value is not None:
                    setattr(question, name, value.value)
            if data.correct_options is not None:
                question.correct_options = data.correct_options

            existing = {
                t.language: t
                for t in await session.scalars(
                    select(QuestionTranslation).where(
                        QuestionTranslation.question_id == question.id
                    )
                )
            }
            for language in data.remove_languages:
                if language.value in existing:
                    await session.delete(existing.pop(language.value))
            for t in data.translations or []:
                row = existing.get(t.language.value)
                if row is None:
                    existing[t.language.value] = self._translation_row(question.id, t)
                    session.add(existing[t.language.value])
                else:
                    row.stem, row.options, row.explanation = t.stem, t.options, t.explanation
                    row.content_hash = content_hash(t.stem, t.options)
            self._check_content(
                list(question.correct_options),
                Pattern(question.pattern),
                [{"options": t.options} for t in existing.values()],
            )
            question.version += 1
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="questions.question_updated",
                entity_type="question",
                entity_id=question.id,
                before=before,
                after={
                    **_snapshot(question),
                    "translations_changed": sorted(t.value for t in new_languages),
                    "languages_removed": sorted(t.value for t in data.remove_languages),
                },
            )
            await request_reindex(session, [question_id])
            await session.refresh(question)
            return await self._question_out(session, question)

        result = await self._write(work)
        await self._retire_cached_content()
        return result

    @staticmethod
    def _status_values(
        target: QuestionStatus, actor: uuid.UUID, note: str | None
    ) -> dict[str, Any]:
        values: dict[str, Any] = {"status": target, "version": Question.version + 1}
        if target in (QuestionStatus.PUBLISHED, QuestionStatus.REJECTED):
            values |= {"reviewed_by": actor, "reviewed_at": func.now()}
        if target == QuestionStatus.PUBLISHED:
            values["published_at"] = func.coalesce(Question.published_at, func.now())
        if note is not None:
            values["review_note"] = note
        return values

    @staticmethod
    def _publishable() -> Any:
        """Publishing needs a topic and at least one language (checked in the same statement
        that changes the status, so it can't race with an edit)."""
        return and_(
            Question.topic_id.is_not(None),
            exists().where(QuestionTranslation.question_id == Question.id),
        )

    async def change_status(
        self, actor: uuid.UUID, question_id: uuid.UUID, data: StatusChangeIn
    ) -> QuestionAdminOut:
        async def work(session: AsyncSession) -> QuestionAdminOut:
            current = await session.scalar(
                select(Question.status).where(Question.id == question_id)
            )
            if current is None:
                raise NotFoundError("Question not found.", code="question_not_found")
            allowed = TRANSITIONS[data.status]
            conditions = [Question.id == question_id, Question.status.in_(allowed)]
            if data.status == QuestionStatus.PUBLISHED:
                conditions.append(self._publishable())
            changed = await session.scalar(
                update(Question)
                .where(*conditions)
                .values(**self._status_values(data.status, actor, data.note))
                .returning(Question.id)
                .execution_options(synchronize_session=False)
            )
            if changed is None:
                if QuestionStatus(current) not in allowed:
                    raise ConflictError(
                        f"A {current} question can't move to {data.status.value}.",
                        code="invalid_transition",
                        details={"from": current, "to": data.status.value},
                    )
                raise ConflictError(
                    "Classify the question (topic) and add at least one language before "
                    "publishing.",
                    code="not_publishable",
                )
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="questions.status_changed",
                entity_type="question",
                entity_id=question_id,
                before={"status": current},
                after={"status": data.status.value, "note": data.note},
            )
            await request_reindex(session, [question_id])
            question = await session.get_one(Question, question_id, populate_existing=True)
            return await self._question_out(session, question)

        result = await self._write(work)
        await self._retire_cached_content()
        return result

    async def bulk_status(self, actor: uuid.UUID, data: BulkStatusIn) -> BulkStatusOut:
        ids = list(dict.fromkeys(data.ids))

        async def work(session: AsyncSession) -> BulkStatusOut:
            conditions = [Question.id.in_(ids), Question.status.in_(TRANSITIONS[data.status])]
            if data.status == QuestionStatus.PUBLISHED:
                conditions.append(self._publishable())
            changed = list(
                await session.scalars(
                    update(Question)
                    .where(*conditions)
                    .values(**self._status_values(data.status, actor, data.note))
                    .returning(Question.id)
                    .execution_options(synchronize_session=False)
                )
            )
            if changed:
                request_id = get_request_id()
                await session.execute(
                    insert(AdminAuditLog),
                    [
                        {
                            "actor_user_id": actor,
                            "action": "questions.status_changed",
                            "entity_type": "question",
                            "entity_id": str(question_id),
                            "after": {"status": data.status.value, "note": data.note, "bulk": True},
                            "request_id": request_id,
                        }
                        for question_id in changed
                    ],
                )
            await request_reindex(session, changed)
            changed_set = set(changed)
            return BulkStatusOut(
                changed=[i for i in ids if i in changed_set],
                unchanged=[i for i in ids if i not in changed_set],
            )

        result = await self._write(work)
        await self._retire_cached_content()
        return result

    # ── reports ──────────────────────────────────────────────────────────────────────────────

    async def list_reports(self, status: ReportStatus, page: PageParams) -> dict[str, Any]:
        after = cast(uuid.UUID, decode_cursor(page.cursor, [uuid.UUID])[0]) if page.cursor else None
        query = (
            select(QuestionReport)
            .where(QuestionReport.status == status)
            .order_by(QuestionReport.id)
            .limit(page.limit + 1)
        )
        if after is not None:
            query = query.where(QuestionReport.id > after)
        async with self._sessions() as session:
            rows = (await session.scalars(query)).all()
        items, next_cursor, has_more = build_page(
            rows, limit=page.limit, cursor_key=lambda r: (r.id,)
        )
        return {
            "items": [
                ReportAdminOut.model_validate(r, from_attributes=True).model_dump(mode="json")
                for r in items
            ],
            "next_cursor": next_cursor,
            "has_more": has_more,
        }

    async def resolve_report(
        self, actor: uuid.UUID, report_id: uuid.UUID, data: ReportResolveIn
    ) -> ReportAdminOut:
        async def work(session: AsyncSession) -> ReportAdminOut:
            report = await session.scalar(
                update(QuestionReport)
                .where(QuestionReport.id == report_id, QuestionReport.status == ReportStatus.OPEN)
                .values(
                    status=data.status.value,
                    resolved_by=actor,
                    resolved_at=func.now(),
                    resolution_note=data.note,
                )
                .returning(QuestionReport)
                .execution_options(synchronize_session=False)
            )
            if report is None:
                if await session.get(QuestionReport, report_id) is None:
                    raise NotFoundError("Report not found.", code="report_not_found")
                raise ConflictError("This report is already closed.", code="report_closed")
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="questions.report_resolved",
                entity_type="question_report",
                entity_id=report_id,
                after={"status": data.status.value, "note": data.note},
            )
            return ReportAdminOut.model_validate(report, from_attributes=True)

        return await self._write(work)
