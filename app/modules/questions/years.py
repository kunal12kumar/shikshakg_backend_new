"""PYQs organised by exam and year.

Compilation books split one exam sitting into many small papers (one per book chapter or shift),
so a single paper is often 1-7 questions. The year is the unit students practise and staff
manage: every published PYQ whose *source exam* is the browsed exam and whose paper is from that
year. Questions shared in through a PYQ pool are left out on purpose, so "BPSC 2022" means BPSC
2022 papers only (they still appear in topic- and subject-wise practice).

Access follows the papers: a year is free when every one of its published papers is a free
preview. Staff publish a year's papers and make a year free or paid in one action here; each
paper keeps its own status and flag, so the per-paper screens stay accurate.
"""

import uuid
from datetime import date
from typing import Any

from pydantic import BaseModel
from sqlalchemy import ColumnElement, Integer, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import NotFoundError
from app.modules.catalog.models import Exam
from app.modules.catalog.service import resolve_exam_stage
from app.modules.questions.models import (
    ExamPaper,
    PaperStatus,
    Question,
    QuestionStatus,
    SourceType,
)
from app.modules.questions.queries import AnySelect
from app.platform.audit import record_admin_action

# ── student / public ────────────────────────────────────────────────────────────────────────


class PyqYearOut(BaseModel):
    year: int
    questions: int  # published PYQs of this exam in published papers
    sittings: int  # published papers (source sittings) they come from
    first_date: date | None
    last_date: date | None
    is_free: bool  # every published paper of the year is a free preview


class PyqYearsOut(BaseModel):
    exam_slug: str
    exam_name: str
    total_questions: int
    years: list[PyqYearOut]


def _published_pyq() -> tuple[ColumnElement[bool], ...]:
    return (
        Question.status == QuestionStatus.PUBLISHED,
        Question.source_type == SourceType.PYQ,
        ExamPaper.status == PaperStatus.PUBLISHED,
    )


async def year_is_free(session: AsyncSession, exam_id: uuid.UUID, year: int) -> bool:
    """True when the year has published papers and all of them are free previews."""
    row = (
        await session.execute(
            select(func.count(), func.bool_and(ExamPaper.is_free_preview)).where(
                ExamPaper.exam_id == exam_id,
                ExamPaper.year == year,
                ExamPaper.status == PaperStatus.PUBLISHED,
            )
        )
    ).one()
    return bool(row[0]) and bool(row[1])


class PyqYearService:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    async def list_years(self, exam_slug: str) -> PyqYearsOut:
        async with self._sessions() as session:
            exam, _ = await resolve_exam_stage(session, exam_slug, None)
            rows = (
                await session.execute(
                    select(
                        ExamPaper.year,
                        func.count(Question.id),
                        func.count(func.distinct(ExamPaper.id)),
                        func.min(ExamPaper.exam_date),
                        func.max(ExamPaper.exam_date),
                    )
                    .select_from(Question)
                    .join(ExamPaper, ExamPaper.id == Question.paper_id)
                    .where(Question.exam_id == exam.id, *_published_pyq())
                    .group_by(ExamPaper.year)
                    .order_by(ExamPaper.year.desc())
                )
            ).all()
            # Free means every published paper of the year, including ones whose questions are
            # all still in review, so a year never turns "free" by accident.
            paid_years = set(
                await session.scalars(
                    select(ExamPaper.year)
                    .where(
                        ExamPaper.exam_id == exam.id,
                        ExamPaper.status == PaperStatus.PUBLISHED,
                        ExamPaper.is_free_preview.is_(False),
                    )
                    .distinct()
                )
            )
        years = [
            PyqYearOut(
                year=year,
                questions=questions,
                sittings=sittings,
                first_date=first,
                last_date=last,
                is_free=year not in paid_years,
            )
            for year, questions, sittings, first, last in rows
        ]
        return PyqYearsOut(
            exam_slug=exam.slug,
            exam_name=exam.name,
            total_questions=sum(y.questions for y in years),
            years=years,
        )


# ── staff ───────────────────────────────────────────────────────────────────────────────────


class AdminYearOut(BaseModel):
    exam_slug: str
    exam_name: str
    year: int
    papers: int
    papers_published: int
    papers_free: int  # published or not, flagged free preview
    papers_partial: int
    questions: int  # every PYQ of the year, any status
    published: int
    in_review: int
    draft: int
    rejected_or_retired: int
    visible_to_students: int  # published questions in published papers
    is_free: bool  # every published paper is free (false when none is published)


class YearActionOut(BaseModel):
    exam_slug: str
    year: int
    changed: list[str]  # paper codes this action changed
    unchanged: list[str]  # already in the requested state
    skipped: list[str]  # could not change (publishing a paper with no published question)
    summary: AdminYearOut


class PyqYearAdminService:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    @staticmethod
    def _summary_query(exam_ids: list[uuid.UUID] | None) -> AnySelect:
        q_count = (
            select(
                Question.paper_id,
                func.count().label("questions"),
                func.count().filter(Question.status == QuestionStatus.PUBLISHED).label("pub"),
                func.count().filter(Question.status == QuestionStatus.IN_REVIEW).label("rev"),
                func.count().filter(Question.status == QuestionStatus.DRAFT).label("draft"),
                func.count()
                .filter(Question.status.in_([QuestionStatus.REJECTED, QuestionStatus.RETIRED]))
                .label("gone"),
            )
            .where(Question.source_type == SourceType.PYQ)
            .group_by(Question.paper_id)
            .subquery()
        )
        published_paper = ExamPaper.status == PaperStatus.PUBLISHED

        def coalesce(col: ColumnElement[Any]) -> ColumnElement[int]:
            return func.coalesce(func.sum(col), 0).cast(Integer)

        query = (
            select(
                Exam.slug,
                Exam.name,
                ExamPaper.year,
                func.count(ExamPaper.id),
                func.count().filter(published_paper),
                func.count().filter(ExamPaper.is_free_preview),
                func.count().filter(ExamPaper.is_partial),
                coalesce(q_count.c.questions),
                coalesce(q_count.c.pub),
                coalesce(q_count.c.rev),
                coalesce(q_count.c.draft),
                coalesce(q_count.c.gone),
                func.coalesce(func.sum(q_count.c.pub).filter(published_paper), 0).cast(Integer),
                func.count().filter(published_paper, ExamPaper.is_free_preview.is_(False)),
            )
            .select_from(ExamPaper)
            .join(Exam, Exam.id == ExamPaper.exam_id)
            .outerjoin(q_count, q_count.c.paper_id == ExamPaper.id)
            .group_by(Exam.slug, Exam.name, ExamPaper.year)
            .order_by(Exam.name, ExamPaper.year.desc())
        )
        if exam_ids is not None:
            query = query.where(ExamPaper.exam_id.in_(exam_ids))
        return query

    @staticmethod
    def _row(row: Any) -> AdminYearOut:
        slug, name, year, papers, pub_papers, free, partial = row[:7]
        questions, published, in_review, draft, gone, visible, paid = row[7:]
        return AdminYearOut(
            exam_slug=slug,
            exam_name=name,
            year=year,
            papers=papers,
            papers_published=pub_papers,
            papers_free=free,
            papers_partial=partial,
            questions=questions,
            published=published,
            in_review=in_review,
            draft=draft,
            rejected_or_retired=gone,
            visible_to_students=visible,
            is_free=bool(pub_papers) and not paid,
        )

    async def list_years(self, exam_slug: str | None) -> list[AdminYearOut]:
        async with self._sessions() as session:
            exam_ids = None
            if exam_slug:
                exam, _ = await resolve_exam_stage(session, exam_slug, None)
                exam_ids = [exam.id]
            rows = (await session.execute(self._summary_query(exam_ids))).all()
        return [self._row(r) for r in rows]

    async def _summary(self, session: AsyncSession, exam: Exam, year: int) -> AdminYearOut:
        rows = (
            await session.execute(self._summary_query([exam.id]).where(ExamPaper.year == year))
        ).all()
        return self._row(rows[0])

    async def _papers(
        self, session: AsyncSession, exam_slug: str, year: int
    ) -> tuple[Exam, list[ExamPaper]]:
        exam, _ = await resolve_exam_stage(session, exam_slug, None)
        papers = list(
            await session.scalars(
                select(ExamPaper)
                .where(ExamPaper.exam_id == exam.id, ExamPaper.year == year)
                .order_by(ExamPaper.paper_code)
                .with_for_update()
            )
        )
        if not papers:
            raise NotFoundError(
                f"{exam.name} has no papers from {year}.", code="pyq_year_not_found"
            )
        return exam, papers

    async def set_published(
        self, actor: uuid.UUID, exam_slug: str, year: int, *, publish: bool
    ) -> YearActionOut:
        """Publish (or unpublish) every paper of the year. Publishing skips papers with no
        published question yet: their questions still need review first."""
        async with self._sessions() as session, session.begin():
            exam, papers = await self._papers(session, exam_slug, year)
            published_counts = dict(
                (
                    await session.execute(
                        select(Question.paper_id, func.count())
                        .where(
                            Question.paper_id.in_([p.id for p in papers]),
                            Question.status == QuestionStatus.PUBLISHED,
                        )
                        .group_by(Question.paper_id)
                    )
                ).all()
            )
            target = PaperStatus.PUBLISHED if publish else PaperStatus.DRAFT
            changed, unchanged, skipped = [], [], []
            for paper in papers:
                if paper.status == target:
                    unchanged.append(paper.paper_code)
                    continue
                count = published_counts.get(paper.id, 0)
                if publish and not count:
                    skipped.append(paper.paper_code)
                    continue
                if publish:
                    if not paper.is_partial:
                        paper.total_questions = paper.total_questions or count
                    paper.published_at = func.now()
                else:
                    paper.published_at = None
                paper.status = target
                changed.append(paper.paper_code)
            await session.flush()
            if changed:
                await record_admin_action(
                    session,
                    actor_user_id=actor,
                    action="questions.pyq_year_published"
                    if publish
                    else "questions.pyq_year_unpublished",
                    entity_type="pyq_year",
                    entity_id=f"{exam.slug}:{year}",
                    after={"papers": changed, "skipped": skipped},
                )
            summary = await self._summary(session, exam, year)
        return YearActionOut(
            exam_slug=exam.slug,
            year=year,
            changed=changed,
            unchanged=unchanged,
            skipped=skipped,
            summary=summary,
        )

    async def set_free(
        self, actor: uuid.UUID, exam_slug: str, year: int, *, is_free: bool
    ) -> YearActionOut:
        """Make the whole year free for everyone, or paid (needs the exam's test series)."""
        async with self._sessions() as session, session.begin():
            exam, papers = await self._papers(session, exam_slug, year)
            changed = [p.paper_code for p in papers if p.is_free_preview != is_free]
            unchanged = [p.paper_code for p in papers if p.is_free_preview == is_free]
            if changed:
                await session.execute(
                    update(ExamPaper)
                    .where(ExamPaper.exam_id == exam.id, ExamPaper.year == year)
                    .values(is_free_preview=is_free)
                )
                await record_admin_action(
                    session,
                    actor_user_id=actor,
                    action="questions.pyq_year_free" if is_free else "questions.pyq_year_paid",
                    entity_type="pyq_year",
                    entity_id=f"{exam.slug}:{year}",
                    after={"papers": changed},
                )
            summary = await self._summary(session, exam, year)
        return YearActionOut(
            exam_slug=exam.slug,
            year=year,
            changed=changed,
            unchanged=unchanged,
            skipped=[],
            summary=summary,
        )
