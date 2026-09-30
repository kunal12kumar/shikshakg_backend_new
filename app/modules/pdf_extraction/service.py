"""Staff API for PDF extraction: upload, progress, review, import. Every write is audited.

Approval never publishes anything: approved questions are imported through the JSON importer
with `publish=false`, so they land in the question bank's review queue like any other import."""

import asyncio
import hashlib
import json
import uuid
from datetime import date
from typing import Any, cast

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import array
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.core.ids import uuid7
from app.core.pagination import PageParams, build_page, decode_cursor, keyset_after
from app.modules.catalog.models import Exam, ExamStage, Subject, Subtopic, Topic
from app.modules.pdf_extraction import pdf as pdflib
from app.modules.pdf_extraction.models import (
    DocumentMode,
    DocumentStatus,
    ExtractionStage,
    PdfDocument,
    PdfPage,
    PdfQuestion,
    ReviewStatus,
)
from app.modules.pdf_extraction.pipeline import (
    SourceResolver,
    compute_issues,
    resolve_compilation_source,
)
from app.modules.pdf_extraction.schemas import (
    ApproveAllOut,
    DocumentDetailOut,
    DocumentOut,
    ImportStartedOut,
    PageOut,
    PdfQuestionOut,
    PdfQuestionUpdateIn,
    ReviewIn,
    UploadSettings,
)
from app.modules.questions.imports import ImportLimits, ImportOptions, create_import_job
from app.modules.questions.models import Question
from app.platform.audit import record_admin_action
from app.platform.outbox import publish_event
from app.platform.storage import LocalObjectStorage

DOCUMENT_UPLOADED_EVENT = "pdf.document_uploaded"
# Issues that must be fixed before a question can be approved.
BLOCKING_ISSUES = frozenset(
    {
        "stem_missing",
        "options_missing",
        "answer_missing",
        "source_missing",
        "source_exam_unknown",
        "source_stage_unknown",
    }
)


def _review_counts(rows: list[Any]) -> dict[str, int]:
    return {str(status): int(count) for status, count in rows}


class PdfExtractionService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        storage: LocalObjectStorage,
        *,
        max_bytes: int,
        max_pages: int,
        import_limits: ImportLimits,
    ) -> None:
        self._sessions = session_factory
        self._storage = storage
        self._max_bytes = max_bytes
        self._max_pages = max_pages
        self._import_limits = import_limits

    # ── documents ────────────────────────────────────────────────────────────────────────────

    async def upload(
        self, actor: uuid.UUID, filename: str, body: bytes, settings: UploadSettings
    ) -> DocumentOut:
        if not body.startswith(b"%PDF-"):
            raise BadRequestError("That isn't a PDF file.", code="invalid_pdf")
        try:
            pages = await asyncio.to_thread(lambda: len(pdflib.open_pdf(body)))
        except pdflib.InvalidPdfError as exc:
            raise BadRequestError("The PDF can't be read.", code="invalid_pdf") from exc
        if pages > self._max_pages:
            raise BadRequestError(
                f"The PDF has more than {self._max_pages} pages; upload it in parts or set "
                "page_from/page_to.",
                code="too_many_pages",
            )
        digest = hashlib.sha256(body).digest()
        async with self._sessions() as session:
            subject = await session.scalar(
                select(Subject.id).where(Subject.slug == settings.subject_slug)
            )
            if subject is None:
                raise NotFoundError("Subject not found.", code="subject_not_found")
            running = await session.scalar(
                select(PdfDocument).where(
                    PdfDocument.file_sha256 == digest,
                    PdfDocument.status.in_([DocumentStatus.UPLOADED, DocumentStatus.PROCESSING]),
                )
            )
            if running is not None:  # a double-clicked upload: return the running document
                out = await self._document_out(session, running)
                return out.model_copy(update={"deduplicated": True})
        document_id = uuid7()
        key = f"pdf/{document_id}/source.pdf"
        await self._storage.put(key, body)
        async with self._sessions() as session, session.begin():
            doc = PdfDocument(
                id=document_id,
                filename=filename[:255],
                file_sha256=digest,
                file_size=len(body),
                storage_key=key,
                page_count=pages,
                mode=settings.mode.value,
                settings=settings.model_dump(mode="json", exclude={"mode"}),
                created_by=actor,
            )
            session.add(doc)
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="pdf.document_uploaded",
                entity_type="pdf_document",
                entity_id=document_id,
                after={"filename": filename, "pages": pages, **settings.model_dump(mode="json")},
            )
            await publish_event(
                session,
                event_type=DOCUMENT_UPLOADED_EVENT,
                aggregate_type="pdf_document",
                aggregate_id=document_id,
                payload={"document_id": str(document_id)},
            )
            await session.refresh(doc)
            return await self._document_out(session, doc)

    @staticmethod
    async def _document_out(session: AsyncSession, doc: PdfDocument) -> DocumentOut:
        counts = (
            await session.execute(
                select(PdfQuestion.review_status, func.count())
                .where(PdfQuestion.document_id == doc.id)
                .group_by(PdfQuestion.review_status)
            )
        ).all()
        return DocumentOut(
            id=doc.id,
            filename=doc.filename,
            mode=doc.mode,
            status=DocumentStatus(doc.status),
            settings=doc.settings,
            page_count=doc.page_count,
            stats=doc.stats,
            error=doc.error,
            review_counts=_review_counts(list(counts)),
            created_at=doc.created_at,
            updated_at=doc.updated_at,
        )

    async def list_documents(self, page: PageParams) -> dict[str, Any]:
        after = cast(uuid.UUID, decode_cursor(page.cursor, [uuid.UUID])[0]) if page.cursor else None
        query = select(PdfDocument).order_by(PdfDocument.id.desc()).limit(page.limit + 1)
        if after is not None:
            query = query.where(PdfDocument.id < after)
        async with self._sessions() as session:
            rows = (await session.scalars(query)).all()
            items, next_cursor, has_more = build_page(
                rows, limit=page.limit, cursor_key=lambda d: (d.id,)
            )
            out = [(await self._document_out(session, d)).model_dump(mode="json") for d in items]
        return {"items": out, "next_cursor": next_cursor, "has_more": has_more}

    async def _get_document(self, session: AsyncSession, document_id: uuid.UUID) -> PdfDocument:
        doc = await session.get(PdfDocument, document_id)
        if doc is None:
            raise NotFoundError("Document not found.", code="document_not_found")
        return doc

    async def get_document(self, document_id: uuid.UUID) -> DocumentDetailOut:
        async with self._sessions() as session, session.begin():
            doc = await self._get_document(session, document_id)
            # Link imported questions once their import has run (by the stable external id).
            await session.execute(
                text(
                    "UPDATE pdf_questions p SET imported_question_id = q.id FROM questions q "
                    "WHERE p.document_id = :d AND p.imported_question_id IS NULL "
                    "AND p.import_job_id IS NOT NULL AND q.external_id = p.external_id"
                ),
                {"d": document_id},
            )
            pages = (
                await session.scalars(
                    select(PdfPage)
                    .where(PdfPage.document_id == document_id)
                    .order_by(PdfPage.page_no)
                )
            ).all()
            base = await self._document_out(session, doc)
        return DocumentDetailOut(
            **base.model_dump(),
            pages=[
                PageOut(
                    page_no=p.page_no,
                    kind=p.kind,
                    layout_source=p.layout_source,
                    question_count=p.question_count,
                    width_pt=p.width_pt,
                    height_pt=p.height_pt,
                )
                for p in pages
            ],
        )

    async def page_image(self, document_id: uuid.UUID, page_no: int) -> bytes:
        async with self._sessions() as session:
            key = await session.scalar(
                select(PdfPage.image_key).where(
                    PdfPage.document_id == document_id, PdfPage.page_no == page_no
                )
            )
        if key is None:
            raise NotFoundError("Page not found.", code="page_not_found")
        return await self._storage.get(key)

    async def resume(self, actor: uuid.UUID, document_id: uuid.UUID) -> DocumentOut:
        async with self._sessions() as session, session.begin():
            doc = await self._get_document(session, document_id)
            if doc.status not in (
                DocumentStatus.UPLOADED,
                DocumentStatus.PROCESSING,
                DocumentStatus.FAILED,
            ):
                raise ConflictError("This document is already extracted.", code="document_finished")
            if doc.status == DocumentStatus.FAILED:
                doc.status = DocumentStatus.PROCESSING
                doc.runs = 0
                doc.locked_until = None
            await publish_event(
                session,
                event_type=DOCUMENT_UPLOADED_EVENT,
                aggregate_type="pdf_document",
                aggregate_id=document_id,
                payload={"document_id": str(document_id), "resume": True},
            )
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="pdf.document_resumed",
                entity_type="pdf_document",
                entity_id=document_id,
            )
            await session.flush()
            await session.refresh(doc)
            return await self._document_out(session, doc)

    # ── questions ────────────────────────────────────────────────────────────────────────────

    @staticmethod
    async def _question_out(session: AsyncSession, row: PdfQuestion) -> PdfQuestionOut:
        async def slug(model: Any, id_: uuid.UUID | None) -> str | None:
            return await session.scalar(select(model.slug).where(model.id == id_)) if id_ else None

        return PdfQuestionOut(
            id=row.id,
            section=row.section,
            number=row.number,
            first_page=row.first_page,
            boxes=[
                {
                    "page": p["page"],
                    "x0": p["x0"],
                    "x1": p["x1"],
                    "top": p["top"],
                    "bottom": p["bottom"],
                }
                for p in row.pieces
            ],
            stem=row.stem,
            options=row.options,
            answer=row.answer,
            key_answer=row.key_answer,
            solver_answer=row.solver_answer,
            corrected_fields=list(row.corrected_fields),
            ocr_text=row.ocr_text,
            layer_text=row.layer_text,
            source_text=row.source_text,
            source_date=row.source_date,
            exam_slug=await slug(Exam, row.exam_id),
            stage_slug=await slug(ExamStage, row.exam_stage_id),
            paper_code=row.paper_code,
            paper_title=row.paper_title,
            subject_slug=await slug(Subject, row.subject_id),
            topic_slug=await slug(Topic, row.topic_id),
            subtopic_slug=await slug(Subtopic, row.subtopic_id),
            difficulty=row.difficulty,
            question_type=row.question_type,
            language=row.language,
            issues=list(row.issues),
            stage=row.stage,
            review_status=ReviewStatus(row.review_status),
            review_note=row.review_note,
            version=row.version,
            import_job_id=row.import_job_id,
            imported_question_id=row.imported_question_id,
        )

    async def list_questions(
        self,
        document_id: uuid.UUID,
        *,
        review_status: ReviewStatus | None,
        issue: str | None,
        page: PageParams,
    ) -> dict[str, Any]:
        after = (
            cast(tuple[int, int], decode_cursor(page.cursor, [int, int])) if page.cursor else None
        )
        query = (
            select(PdfQuestion)
            .where(PdfQuestion.document_id == document_id)
            .order_by(PdfQuestion.section, PdfQuestion.number)
            .limit(page.limit + 1)
        )
        if review_status is not None:
            query = query.where(PdfQuestion.review_status == review_status)
        if issue is not None:
            query = query.where(PdfQuestion.issues.contains([issue]))
        if after is not None:
            query = query.where(
                keyset_after([PdfQuestion.section, PdfQuestion.number], after, descending=False)
            )
        async with self._sessions() as session:
            await self._get_document(session, document_id)
            rows = (await session.scalars(query)).all()
            items, next_cursor, has_more = build_page(
                rows, limit=page.limit, cursor_key=lambda r: (r.section, r.number)
            )
            out = [(await self._question_out(session, r)).model_dump(mode="json") for r in items]
        return {"items": out, "next_cursor": next_cursor, "has_more": has_more}

    async def _locked_question(
        self, session: AsyncSession, question_id: uuid.UUID
    ) -> tuple[PdfQuestion, PdfDocument]:
        row = await session.scalar(
            select(PdfQuestion).where(PdfQuestion.id == question_id).with_for_update()
        )
        if row is None:
            raise NotFoundError("Question not found.", code="question_not_found")
        doc = await self._get_document(session, row.document_id)
        return row, doc

    async def update_question(
        self, actor: uuid.UUID, question_id: uuid.UUID, data: PdfQuestionUpdateIn
    ) -> PdfQuestionOut:
        changes = data.model_dump(exclude_unset=True, exclude={"expected_version"})
        if not changes:
            raise BadRequestError("Nothing to change.", code="empty_update")
        async with self._sessions() as session, session.begin():
            row, doc = await self._locked_question(session, question_id)
            if row.version != data.expected_version:
                raise ConflictError(
                    "Someone else changed this question. Reload it and try again.",
                    code="stale_version",
                    details={"current_version": row.version},
                )
            if row.import_job_id is not None:
                raise ConflictError(
                    "This question was already imported; edit it in the question bank.",
                    code="already_imported",
                )
            if data.stem is not None:
                row.stem = data.stem
            if data.options is not None:
                row.options = {**row.options, **{str(k): v for k, v in data.options.items()}}
            if data.answer is not None:
                row.answer = data.answer
            if data.exam_slug is not None:
                exam = await session.scalar(select(Exam).where(Exam.slug == data.exam_slug))
                if exam is None:
                    raise NotFoundError("Exam not found.", code="exam_not_found")
                row.exam_id, row.exam_stage_id = exam.id, None
            if data.stage_slug is not None:
                if row.exam_id is None:
                    raise BadRequestError("Set the exam first.", code="exam_required")
                stage_id = await session.scalar(
                    select(ExamStage.id).where(
                        ExamStage.exam_id == row.exam_id, ExamStage.slug == data.stage_slug
                    )
                )
                if stage_id is None:
                    raise NotFoundError("This exam has no such stage.", code="stage_not_found")
                row.exam_stage_id = stage_id
            elif data.exam_slug is not None and row.exam_id is not None:
                stages = list(
                    await session.scalars(
                        select(ExamStage.id).where(ExamStage.exam_id == row.exam_id)
                    )
                )
                row.exam_stage_id = stages[0] if len(stages) == 1 else None
            for name in ("paper_code", "paper_title", "source_date"):
                if name in changes:
                    setattr(row, name, getattr(data, name))
            if data.clear_topic:
                row.topic_id = row.subtopic_id = None
            if data.topic_slug is not None:
                topic_id = await session.scalar(
                    select(Topic.id).where(
                        Topic.subject_id == row.subject_id, Topic.slug == data.topic_slug
                    )
                )
                if topic_id is None:
                    raise NotFoundError("That topic isn't in this subject.", code="topic_not_found")
                row.topic_id, row.subtopic_id = topic_id, None
            if data.subtopic_slug is not None:
                subtopic_id = await session.scalar(
                    select(Subtopic.id).where(
                        Subtopic.topic_id == row.topic_id, Subtopic.slug == data.subtopic_slug
                    )
                )
                if subtopic_id is None:
                    raise NotFoundError(
                        "That subtopic isn't in this topic.", code="subtopic_not_found"
                    )
                row.subtopic_id = subtopic_id
            if data.difficulty is not None:
                row.difficulty = data.difficulty.value
            if data.question_type is not None:
                row.question_type = data.question_type.value
            row.issues = compute_issues(row, doc)
            row.version += 1
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="pdf.question_edited",
                entity_type="pdf_question",
                entity_id=row.id,
                after=data.model_dump(mode="json", exclude_unset=True),
            )
            await session.refresh(row)
            return await self._question_out(session, row)

    async def review(
        self, actor: uuid.UUID, question_id: uuid.UUID, data: ReviewIn
    ) -> PdfQuestionOut:
        async with self._sessions() as session, session.begin():
            row, doc = await self._locked_question(session, question_id)
            if row.import_job_id is not None:
                raise ConflictError("This question was already imported.", code="already_imported")
            if row.stage != ExtractionStage.READY:
                raise ConflictError("This question is still being extracted.", code="not_ready")
            row.issues = compute_issues(row, doc)
            blocking = sorted(BLOCKING_ISSUES & set(row.issues))
            if data.status == ReviewStatus.APPROVED and blocking:
                raise ConflictError(
                    "Fix these first: " + ", ".join(blocking) + ".",
                    code="not_approvable",
                    details={"issues": blocking},
                )
            row.review_status = data.status.value
            row.review_note = data.note
            row.reviewed_by = actor
            row.reviewed_at = func.now()
            row.version += 1
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="pdf.question_reviewed",
                entity_type="pdf_question",
                entity_id=row.id,
                after={"status": data.status.value, "note": data.note},
            )
            await session.refresh(row)
            return await self._question_out(session, row)

    async def approve_all(self, actor: uuid.UUID, document_id: uuid.UUID) -> ApproveAllOut:
        """Approve every pending, ready question with no blocking issue (in one statement)."""
        async with self._sessions() as session, session.begin():
            await self._get_document(session, document_id)
            blocking = list(BLOCKING_ISSUES)
            approved = list(
                await session.scalars(
                    update(PdfQuestion)
                    .where(
                        PdfQuestion.document_id == document_id,
                        PdfQuestion.review_status == ReviewStatus.PENDING,
                        PdfQuestion.stage == ExtractionStage.READY,
                        PdfQuestion.import_job_id.is_(None),
                        ~PdfQuestion.issues.has_any(array(blocking)),
                    )
                    .values(
                        review_status=ReviewStatus.APPROVED,
                        reviewed_by=actor,
                        reviewed_at=func.now(),
                        version=PdfQuestion.version + 1,
                    )
                    .returning(PdfQuestion.id)
                    .execution_options(synchronize_session=False)
                )
            )
            pending = await session.scalar(
                select(func.count())
                .select_from(PdfQuestion)
                .where(
                    PdfQuestion.document_id == document_id,
                    PdfQuestion.review_status == ReviewStatus.PENDING,
                )
            )
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="pdf.questions_approved_in_bulk",
                entity_type="pdf_document",
                entity_id=document_id,
                after={"approved": len(approved)},
            )
        return ApproveAllOut(approved=len(approved), still_pending=pending or 0)

    # ── import ───────────────────────────────────────────────────────────────────────────────

    async def import_approved(self, actor: uuid.UUID, document_id: uuid.UUID) -> ImportStartedOut:
        async with self._sessions() as session:
            doc = await self._get_document(session, document_id)
            rows = (
                await session.execute(
                    select(
                        PdfQuestion,
                        Exam.slug.label("exam_slug"),
                        ExamStage.slug.label("stage_slug"),
                        Subject.slug.label("subject_slug"),
                        Topic.slug.label("topic_slug"),
                        Subtopic.slug.label("subtopic_slug"),
                    )
                    .join(Exam, Exam.id == PdfQuestion.exam_id)
                    .outerjoin(ExamStage, ExamStage.id == PdfQuestion.exam_stage_id)
                    .join(Subject, Subject.id == PdfQuestion.subject_id)
                    .outerjoin(Topic, Topic.id == PdfQuestion.topic_id)
                    .outerjoin(Subtopic, Subtopic.id == PdfQuestion.subtopic_id)
                    .where(
                        PdfQuestion.document_id == document_id,
                        PdfQuestion.review_status == ReviewStatus.APPROVED,
                        PdfQuestion.import_job_id.is_(None),
                    )
                    .order_by(PdfQuestion.section, PdfQuestion.number)
                )
            ).all()
        if not rows:
            return ImportStartedOut(import_job_id=None, questions=0)
        records = [self._record(doc, r) for r in rows]
        body = json.dumps(records, ensure_ascii=False).encode()
        created = await create_import_job(
            self._sessions,
            actor=actor,
            filename=f"{doc.filename} (PDF review)"[:255],
            body=body,
            options=ImportOptions(publish=False, create_missing_taxonomy=False),
            limits=self._import_limits,
        )
        async with self._sessions() as session, session.begin():
            await session.execute(
                update(PdfQuestion)
                .where(PdfQuestion.id.in_([r.PdfQuestion.id for r in rows]))
                .values(import_job_id=created.job_id)
            )
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="pdf.questions_imported",
                entity_type="pdf_document",
                entity_id=document_id,
                after={"import_job_id": str(created.job_id), "questions": len(rows)},
            )
        return ImportStartedOut(import_job_id=created.job_id, questions=len(rows))

    @staticmethod
    def _record(doc: PdfDocument, r: Any) -> dict[str, Any]:
        q: PdfQuestion = r.PdfQuestion
        on: date | None = q.source_date
        partial = doc.mode == DocumentMode.COMPILATION
        reference = f"{doc.filename}, Q{q.number}" + (
            f" (section {q.section})" if q.section > 1 else ""
        )
        return {
            "question_id": q.external_id,
            "content": {"question": q.stem, "options": q.options, "answer": q.answer},
            "metadata": {
                "source_type": "PYQ",
                "exam_id": r.exam_slug,
                "exam_stage": r.stage_slug,
                "paper_id": q.paper_code,
                "paper_title": q.paper_title,
                "paper_is_partial": partial,
                "year": on.year if on else None,
                "date": on.isoformat() if on else None,
                "question_number": None if partial else q.number,
                "subject_id": r.subject_slug,
                "topic_id": r.topic_slug,
                "subtopic_id": r.subtopic_slug,
                "language": q.language,
                "difficulty": q.difficulty or "medium",
                "question_type": q.question_type or "other",
                "pattern": "single_correct_mcq",
                "source_reference": reference[:300],
            },
        }

    async def imported_count(self, document_id: uuid.UUID) -> int:
        async with self._sessions() as session:
            return int(
                await session.scalar(
                    select(func.count())
                    .select_from(Question)
                    .join(PdfQuestion, PdfQuestion.external_id == Question.external_id)
                    .where(PdfQuestion.document_id == document_id)
                )
                or 0
            )

    async def resolve_sources(self, actor: uuid.UUID, document_id: uuid.UUID) -> dict[str, int]:
        """Map printed sources to exams and papers again (e.g. after adding an alias), for every
        question not yet approved or imported. No OCR or AI is re-run."""
        async with self._sessions() as session, session.begin():
            doc = await self._get_document(session, document_id)
            if doc.mode != DocumentMode.COMPILATION:
                raise ConflictError(
                    "Only compilation documents cite sources.", code="not_compilation"
                )
            rows = (
                await session.scalars(
                    select(PdfQuestion)
                    .where(
                        PdfQuestion.document_id == document_id,
                        PdfQuestion.stage == ExtractionStage.READY,
                        PdfQuestion.review_status != ReviewStatus.APPROVED,
                        PdfQuestion.import_job_id.is_(None),
                    )
                    .order_by(PdfQuestion.section, PdfQuestion.number)
                    .with_for_update()
                )
            ).all()
            resolver = SourceResolver(session, document_id)
            await resolver.load()
            changed = 0
            for row in rows:
                before = (row.exam_id, row.exam_stage_id, row.paper_code)
                await resolve_compilation_source(resolver, row)
                row.issues = compute_issues(row, doc)
                if before != (row.exam_id, row.exam_stage_id, row.paper_code):
                    row.version += 1
                    changed += 1
                await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="pdf.sources_resolved",
                entity_type="pdf_document",
                entity_id=document_id,
                after={"questions": len(rows), "changed": changed},
            )
        return {"questions": len(rows), "changed": changed}
