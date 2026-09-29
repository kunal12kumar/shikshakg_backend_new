"""Student-facing question bank: PYQ papers, PYQ study/practice lists, and question reports."""

import uuid
from collections import defaultdict
from collections.abc import Sequence
from typing import Any, cast

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import BadRequestError, NotFoundError, PermissionDeniedError
from app.core.pagination import PageParams, build_page, decode_cursor
from app.modules.catalog.models import Exam, ExamStage, Subject, Subtopic, Topic
from app.modules.catalog.service import resolve_exam_stage
from app.modules.identity.models import User
from app.modules.questions.access import PyqAccess, pyq_access
from app.modules.questions.models import (
    ExamPaper,
    Language,
    PaperStatus,
    Question,
    QuestionReport,
    QuestionStatus,
    QuestionTranslation,
    ReportStatus,
)
from app.modules.questions.queries import (
    PyqFilter,
    paper_list_query,
    paper_questions_query,
    pyq_questions_query,
)
from app.modules.questions.schemas import (
    PaperDetailOut,
    PaperOut,
    PracticeTranslationOut,
    PyqPageOut,
    PyqView,
    QuestionPracticeOut,
    QuestionStudyOut,
    RefOut,
    ReportCreatedOut,
    ReportCreateIn,
    StudyTranslationOut,
)
from app.platform.audit import record_admin_action

_LANGUAGE_ORDER = {Language.ENGLISH.value: 0, Language.HINDI.value: 1}


def _ref(slug: str | None, name: str | None) -> RefOut | None:
    return RefOut(slug=slug, name=name) if slug is not None and name is not None else None


def _paper_out(paper: ExamPaper, stage_slug: str, stage_name: str) -> dict[str, Any]:
    return {
        "paper_code": paper.paper_code,
        "title": paper.title,
        "year": paper.year,
        "exam_date": paper.exam_date,
        "shift": paper.shift,
        "stage": RefOut(slug=stage_slug, name=stage_name),
        "total_questions": paper.total_questions,
        "duration_seconds": paper.duration_seconds,
        "is_free_preview": paper.is_free_preview,
    }


async def _translations(
    session: AsyncSession, question_ids: Sequence[uuid.UUID], language: Language | None
) -> dict[uuid.UUID, list[QuestionTranslation]]:
    """All translations of the page's questions. With `language`, keep just that one, falling
    back to whatever exists so a Hindi-only question still shows."""
    if not question_ids:
        return {}
    rows = (
        await session.scalars(
            select(QuestionTranslation).where(QuestionTranslation.question_id.in_(question_ids))
        )
    ).all()
    grouped: dict[uuid.UUID, list[QuestionTranslation]] = defaultdict(list)
    for row in sorted(rows, key=lambda r: _LANGUAGE_ORDER.get(r.language, 9)):
        grouped[row.question_id].append(row)
    if language is not None:
        for question_id, items in grouped.items():
            preferred = [t for t in items if t.language == language.value]
            grouped[question_id] = preferred or items[:1]
    return grouped


def _header(row: Any) -> dict[str, Any]:
    return {
        "id": row.id,
        "paper_code": row.paper_code,
        "question_number": row.question_number,
        "year": row.year,
        "subject": RefOut(slug=row.subject_slug, name=row.subject_name),
        "topic": _ref(row.topic_slug, row.topic_name),
        "subtopic": _ref(row.subtopic_slug, row.subtopic_name),
        "difficulty": row.difficulty,
        "question_type": row.question_type,
        "pattern": row.pattern,
    }


def _page_items(
    rows: Sequence[Any], translations: dict[uuid.UUID, list[QuestionTranslation]], view: PyqView
) -> list[QuestionStudyOut] | list[QuestionPracticeOut]:
    """Practice items are built from a separate class that has no answer or explanation
    fields at all, so they can't leak even by accident."""
    if view == "practice":
        return [
            QuestionPracticeOut(
                **_header(row),
                translations=[
                    PracticeTranslationOut(language=t.language, stem=t.stem, options=t.options)
                    for t in translations.get(row.id, [])
                ],
            )
            for row in rows
        ]
    return [
        QuestionStudyOut(
            **_header(row),
            correct_options=list(row.correct_options),
            translations=[
                StudyTranslationOut(
                    language=t.language, stem=t.stem, options=t.options, explanation=t.explanation
                )
                for t in translations.get(row.id, [])
            ],
        )
        for row in rows
    ]


class QuestionService:
    def __init__(
        self, session_factory: async_sessionmaker[AsyncSession], *, report_review_threshold: int
    ) -> None:
        self._sessions = session_factory
        self._report_threshold = report_review_threshold

    # ── papers (public) ──────────────────────────────────────────────────────────────────────

    async def list_papers(
        self, exam_slug: str, stage_slug: str | None, year: int | None, page: PageParams
    ) -> dict[str, Any]:
        after = (
            cast(tuple[int, uuid.UUID], decode_cursor(page.cursor, [int, uuid.UUID]))
            if page.cursor
            else None
        )
        async with self._sessions() as session:
            exam, stage = await resolve_exam_stage(session, exam_slug, stage_slug)
            rows = (
                await session.execute(
                    paper_list_query(
                        exam.id,
                        stage_id=stage.id if stage else None,
                        year=year,
                        after=after,
                        limit=page.limit,
                    )
                )
            ).all()
        items, next_cursor, has_more = build_page(
            rows, limit=page.limit, cursor_key=lambda r: (r.ExamPaper.year, r.ExamPaper.id)
        )
        return {
            "items": [
                PaperOut(**_paper_out(r.ExamPaper, r.stage_slug, r.stage_name)).model_dump(
                    mode="json"
                )
                for r in items
            ],
            "next_cursor": next_cursor,
            "has_more": has_more,
        }

    async def _published_paper(
        self, session: AsyncSession, exam_slug: str, paper_code: str
    ) -> tuple[Exam, ExamPaper, ExamStage]:
        exam, _ = await resolve_exam_stage(session, exam_slug, None)
        row = (
            await session.execute(
                select(ExamPaper, ExamStage)
                .join(ExamStage, ExamStage.id == ExamPaper.exam_stage_id)
                .where(
                    ExamPaper.exam_id == exam.id,
                    ExamPaper.paper_code == paper_code.upper(),
                    ExamPaper.status == PaperStatus.PUBLISHED,
                )
            )
        ).one_or_none()
        if row is None:
            raise NotFoundError("Paper not found.", code="paper_not_found")
        return exam, row.ExamPaper, row.ExamStage

    async def get_paper(self, exam_slug: str, paper_code: str) -> dict[str, Any]:
        async with self._sessions() as session:
            _, paper, stage = await self._published_paper(session, exam_slug, paper_code)
            count = await session.scalar(
                select(func.count())
                .select_from(Question)
                .where(Question.paper_id == paper.id, Question.status == QuestionStatus.PUBLISHED)
            )
        return PaperDetailOut(
            **_paper_out(paper, stage.slug, stage.name),
            marking=paper.marking,
            published_questions=count or 0,
        ).model_dump(mode="json")

    # ── PYQ questions (signed in) ────────────────────────────────────────────────────────────

    async def paper_questions(
        self,
        user: User,
        exam_slug: str,
        paper_code: str,
        *,
        view: PyqView,
        language: Language | None,
        page: PageParams,
    ) -> PyqPageOut:
        after = cast(int, decode_cursor(page.cursor, [int])[0]) if page.cursor else None
        async with self._sessions() as session:
            exam, paper, _ = await self._published_paper(session, exam_slug, paper_code)
            access = await pyq_access(session, user, exam.id)
            if access == PyqAccess.FREE_PREVIEW and not paper.is_free_preview:
                raise PermissionDeniedError(
                    "Unlock this exam's test series to study this paper.",
                    code="entitlement_required",
                    details={"exam_slug": exam.slug, "paper_code": paper.paper_code},
                )
            rows = (
                await session.execute(
                    paper_questions_query(paper.id, after_number=after, limit=page.limit)
                )
            ).all()
            items, next_cursor, has_more = build_page(
                rows, limit=page.limit, cursor_key=lambda r: (r.question_number,)
            )
            translations = await _translations(session, [r.id for r in items], language)
        return PyqPageOut(
            items=_page_items(items, translations, view),
            next_cursor=next_cursor,
            has_more=has_more,
            view=view,
            access=access.value,
        )

    async def pyq_questions(
        self,
        user: User,
        exam_slug: str,
        *,
        subject_slug: str | None,
        topic_slug: str | None,
        subtopic_slug: str | None,
        year: int | None,
        view: PyqView,
        language: Language | None,
        page: PageParams,
    ) -> PyqPageOut:
        after = (
            cast(tuple[int, uuid.UUID], decode_cursor(page.cursor, [int, uuid.UUID]))
            if page.cursor
            else None
        )
        async with self._sessions() as session:
            exam, _ = await resolve_exam_stage(session, exam_slug, None)
            subject_id, topic_id, subtopic_id = await self._resolve_taxonomy(
                session, subject_slug, topic_slug, subtopic_slug
            )
            access = await pyq_access(session, user, exam.id)
            filters = PyqFilter(
                exam_id=exam.id,
                subject_id=subject_id,
                topic_id=topic_id,
                subtopic_id=subtopic_id,
                year=year,
                free_preview_only=access == PyqAccess.FREE_PREVIEW,
            )
            rows = (
                await session.execute(pyq_questions_query(filters, after=after, limit=page.limit))
            ).all()
            items, next_cursor, has_more = build_page(
                rows, limit=page.limit, cursor_key=lambda r: (r.year, r.id)
            )
            translations = await _translations(session, [r.id for r in items], language)
        return PyqPageOut(
            items=_page_items(items, translations, view),
            next_cursor=next_cursor,
            has_more=has_more,
            view=view,
            access=access.value,
        )

    @staticmethod
    async def _resolve_taxonomy(
        session: AsyncSession,
        subject_slug: str | None,
        topic_slug: str | None,
        subtopic_slug: str | None,
    ) -> tuple[uuid.UUID | None, uuid.UUID | None, uuid.UUID | None]:
        if (topic_slug or subtopic_slug) and not subject_slug:
            raise BadRequestError(
                "Pass the subject together with the topic.", code="subject_required"
            )
        if subtopic_slug and not topic_slug:
            raise BadRequestError(
                "Pass the topic together with the subtopic.", code="topic_required"
            )
        if subject_slug is None:
            return None, None, None
        subject_id = await session.scalar(select(Subject.id).where(Subject.slug == subject_slug))
        if subject_id is None:
            raise NotFoundError("Subject not found.", code="subject_not_found")
        topic_id = subtopic_id = None
        if topic_slug is not None:
            topic_id = await session.scalar(
                select(Topic.id).where(Topic.subject_id == subject_id, Topic.slug == topic_slug)
            )
            if topic_id is None:
                raise NotFoundError("Topic not found.", code="topic_not_found")
        if subtopic_slug is not None:
            subtopic_id = await session.scalar(
                select(Subtopic.id).where(
                    Subtopic.topic_id == topic_id, Subtopic.slug == subtopic_slug
                )
            )
            if subtopic_id is None:
                raise NotFoundError("Subtopic not found.", code="subtopic_not_found")
        return subject_id, topic_id, subtopic_id

    # ── reports ──────────────────────────────────────────────────────────────────────────────

    async def report_question(
        self, user: User, question_id: uuid.UUID, data: ReportCreateIn
    ) -> ReportCreatedOut:
        """One report per student per question (repeat reports are a no-op). When a published
        question collects `report_review_threshold` open reports it is pulled back into review
        (hidden from students) until staff look at it. The conditional UPDATE makes that
        transition happen exactly once however many reports race in."""
        async with self._sessions() as session, session.begin():
            status = await session.scalar(select(Question.status).where(Question.id == question_id))
            if status != QuestionStatus.PUBLISHED:
                raise NotFoundError("Question not found.", code="question_not_found")
            report_id = await session.scalar(
                insert(QuestionReport)
                .values(
                    question_id=question_id,
                    user_id=user.id,
                    reason=data.reason.value,
                    details=data.details or None,
                )
                .on_conflict_do_nothing(
                    index_elements=[QuestionReport.question_id, QuestionReport.user_id]
                )
                .returning(QuestionReport.id)
            )
            if report_id is None:
                return ReportCreatedOut(report_id=None, created=False)
            await session.execute(
                update(Question)
                .where(Question.id == question_id)
                .values(report_count=Question.report_count + 1)
            )
            open_reports = await session.scalar(
                select(func.count())
                .select_from(QuestionReport)
                .where(
                    QuestionReport.question_id == question_id,
                    QuestionReport.status == ReportStatus.OPEN,
                )
            )
            if (open_reports or 0) >= self._report_threshold:
                pulled = await session.scalar(
                    update(Question)
                    .where(Question.id == question_id, Question.status == QuestionStatus.PUBLISHED)
                    .values(
                        status=QuestionStatus.IN_REVIEW,
                        review_note=f"Pulled back after {open_reports} student reports.",
                    )
                    .returning(Question.id)
                )
                if pulled is not None:
                    await record_admin_action(
                        session,
                        actor_user_id=None,
                        action="questions.pulled_for_review_after_reports",
                        entity_type="question",
                        entity_id=question_id,
                        after={"open_reports": open_reports},
                    )
        return ReportCreatedOut(report_id=report_id, created=True)
