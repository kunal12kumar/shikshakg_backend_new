"""PYQ read queries (PostgreSQL is the source of truth for deterministic PYQ fetching; vector
search is never used here, spec §17).

Each builder is used by the service AND by `scripts/explain_pyq_queries.py`, so the EXPLAIN
plans recorded in the phase report are for exactly the SQL that runs in production. Index per
query:

* paper list ................ ix_exam_papers_exam_id_year_id
* questions of one paper .... uq_questions_paper_id_question_number
* topic-wise PYQs ........... ix_questions_pyq_exam_topic   (partial: published PYQs)
* subject-wise PYQs ......... ix_questions_pyq_exam_subject (partial: published PYQs)
* year / exam-wide PYQs ..... ix_questions_pyq_exam_year    (partial: published PYQs)

List pages are keyset-paginated on (year DESC, id DESC); the indexes are ascending and are
walked backwards. With a shared PYQ pool (owner decision, Phase 2b) the same indexes serve one
scan per member exam, merged and sorted (measured in the Phase 2b report).
"""

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import ColumnElement, Select, and_, or_, select, true, union_all
from sqlalchemy.orm import aliased

from app.core.pagination import keyset_after
from app.modules.catalog.models import Exam, ExamStage, Subject, Subtopic, Topic
from app.modules.questions.models import (
    ExamPaper,
    PaperStatus,
    Question,
    QuestionStatus,
    SourceType,
)

type AnySelect = Select[*tuple[Any, ...]]

_TopicRef = aliased(Topic, name="topic_ref")
_SubtopicRef = aliased(Subtopic, name="subtopic_ref")
_SourceExam = aliased(Exam, name="source_exam")

QUESTION_HEADER_COLUMNS: tuple[Any, ...] = (
    Question.id,
    Question.year,
    Question.question_number,
    Question.difficulty,
    Question.question_type,
    Question.pattern,
    Question.correct_options,
    ExamPaper.paper_code,
    ExamPaper.title.label("paper_title"),
    ExamPaper.is_partial.label("paper_is_partial"),
    ExamPaper.exam_date.label("paper_date"),
    _SourceExam.slug.label("source_exam_slug"),
    _SourceExam.name.label("source_exam_name"),
    Subject.slug.label("subject_slug"),
    Subject.name.label("subject_name"),
    _TopicRef.slug.label("topic_slug"),
    _TopicRef.name.label("topic_name"),
    _SubtopicRef.slug.label("subtopic_slug"),
    _SubtopicRef.name.label("subtopic_name"),
)


def _with_refs(query: AnySelect) -> AnySelect:
    return (
        query.join(Subject, Subject.id == Question.subject_id)
        .join(_SourceExam, _SourceExam.id == Question.exam_id)
        .outerjoin(_TopicRef, _TopicRef.id == Question.topic_id)
        .outerjoin(_SubtopicRef, _SubtopicRef.id == Question.subtopic_id)
    )


def paper_list_query(
    exam_id: uuid.UUID,
    *,
    stage_id: uuid.UUID | None,
    year: int | None,
    after: tuple[int, uuid.UUID] | None,
    limit: int,
) -> AnySelect:
    query = (
        select(ExamPaper, ExamStage.slug.label("stage_slug"), ExamStage.name.label("stage_name"))
        .join(ExamStage, ExamStage.id == ExamPaper.exam_stage_id)
        .where(ExamPaper.exam_id == exam_id, ExamPaper.status == PaperStatus.PUBLISHED)
    )
    if stage_id is not None:
        query = query.where(ExamPaper.exam_stage_id == stage_id)
    if year is not None:
        query = query.where(ExamPaper.year == year)
    if after is not None:
        query = query.where(keyset_after([ExamPaper.year, ExamPaper.id], after))
    return query.order_by(ExamPaper.year.desc(), ExamPaper.id.desc()).limit(limit + 1)


def paper_questions_query(
    paper_id: uuid.UUID,
    *,
    partial: bool = False,
    after_number: int | None = None,
    after_id: uuid.UUID | None = None,
    limit: int,
) -> AnySelect:
    """A paper in question-number order; a partial paper (no original numbers) in the order its
    questions were added. Only published questions of a published paper."""
    query = _with_refs(
        select(*QUESTION_HEADER_COLUMNS)
        .select_from(Question)
        .join(ExamPaper, ExamPaper.id == Question.paper_id)
    ).where(
        Question.paper_id == paper_id,
        Question.status == QuestionStatus.PUBLISHED,
        ExamPaper.status == PaperStatus.PUBLISHED,
    )
    if partial:
        if after_id is not None:
            query = query.where(Question.id > after_id)
        return query.order_by(Question.id).limit(limit + 1)
    if after_number is not None:
        query = query.where(Question.question_number > after_number)
    return query.order_by(Question.question_number).limit(limit + 1)


@dataclass(frozen=True, slots=True)
class SharedScope:
    """PYQs of other exams that the browsed exam shares through a pool, optionally only for
    some subjects (None = every subject)."""

    exam_ids: tuple[uuid.UUID, ...]
    subject_ids: tuple[uuid.UUID, ...] | None = None


@dataclass(frozen=True, slots=True)
class PyqFilter:
    exam_id: uuid.UUID
    shared: tuple[SharedScope, ...] = ()
    subject_id: uuid.UUID | None = None
    topic_id: uuid.UUID | None = None
    subtopic_id: uuid.UUID | None = None
    year: int | None = None
    free_preview_only: bool = False


def _one_exam_candidates(
    filters: PyqFilter, exam_id: uuid.UUID, after: tuple[int, uuid.UUID] | None, limit: int
) -> AnySelect:
    """(year, id) of one exam's matching PYQs, newest first. Narrow on purpose: the partial
    index carries exam, subject/topic, year and id, so PostgreSQL walks it backwards and stops
    after `limit + 1` rows without touching the question rows themselves."""
    query = (
        select(Question.year, Question.id)
        .select_from(Question)
        .join(ExamPaper, ExamPaper.id == Question.paper_id)
        .where(
            Question.exam_id == exam_id,
            Question.status == QuestionStatus.PUBLISHED,
            Question.source_type == SourceType.PYQ,
            ExamPaper.status == PaperStatus.PUBLISHED,
        )
    )
    # The topic filter implies the subject, so it alone picks the narrowest index.
    if filters.topic_id is not None:
        query = query.where(Question.topic_id == filters.topic_id)
    elif filters.subject_id is not None:
        query = query.where(Question.subject_id == filters.subject_id)
    if filters.subtopic_id is not None:
        query = query.where(Question.subtopic_id == filters.subtopic_id)
    if filters.year is not None:
        query = query.where(Question.year == filters.year)
    if filters.free_preview_only:
        # The paper-side exam predicate is redundant (the composite FK ties a question's exam to
        # its paper's), but here papers are the selective side: it lets the planner find the few
        # free papers through ix_exam_papers_exam_id_year_id instead of scanning them all. Only
        # here: on the other paths it makes the planner multiply two correlated selectivities,
        # underestimate rows ~30x and drop the ordered index scan (measured).
        query = query.where(ExamPaper.is_free_preview, ExamPaper.exam_id == exam_id)
    if after is not None:
        query = query.where(keyset_after([Question.year, Question.id], after))
    return query.order_by(Question.year.desc(), Question.id.desc()).limit(limit + 1)


def pyq_questions_query(
    filters: PyqFilter, *, after: tuple[int, uuid.UUID] | None, limit: int
) -> AnySelect:
    """Topic-, subject-, year- or exam-wide PYQs, newest paper year first.

    One ordered index scan per exam in scope (usually just the browsed exam), merged and cut to
    one page, and only then joined to papers, subjects and the taxonomy. With a shared pool this
    keeps the page cost proportional to the page, not to the size of the question bank."""
    exam_ids = all_exam_ids(filters)
    candidates = union_all(
        *(_one_exam_candidates(filters, exam_id, after, limit) for exam_id in exam_ids)
    ).subquery("candidates")
    page = (
        select(candidates.c.id)
        .order_by(candidates.c.year.desc(), candidates.c.id.desc())
        .limit(limit + 1)
        .subquery("page")
    )
    return (
        _with_refs(
            select(*QUESTION_HEADER_COLUMNS)
            .select_from(page)
            .join(Question, Question.id == page.c.id)
            .join(ExamPaper, ExamPaper.id == Question.paper_id)
        )
        .where(_subject_scope(filters))
        .order_by(Question.year.desc(), Question.id.desc())
    )


def _subject_scope(filters: PyqFilter) -> ColumnElement[bool]:
    """Subject-scoped pools, applied to the page's rows. Redundant when the request already
    filters by subject (then a pool either applies to it or its exams are out of scope), so it
    only matters for exam-wide lists."""
    if filters.subject_id is not None or all(s.subject_ids is None for s in filters.shared):
        return true()
    clauses: list[ColumnElement[bool]] = [Question.exam_id == filters.exam_id]
    for scope in filters.shared:
        subjects = Question.subject_id.in_(scope.subject_ids) if scope.subject_ids else true()
        clauses.append(and_(Question.exam_id.in_(scope.exam_ids), subjects))
    return or_(*clauses)


def all_exam_ids(filters: PyqFilter) -> list[uuid.UUID]:
    """The exams whose PYQs this request may return: the browsed exam plus the pooled exams
    whose sharing covers the requested subject (all of them when no subject is requested)."""
    ids = [filters.exam_id]
    for scope in filters.shared:
        if _scope_applies(scope, filters.subject_id):
            ids += [e for e in scope.exam_ids if e not in ids]
    return ids


def _scope_applies(scope: SharedScope, subject_id: uuid.UUID | None) -> bool:
    return scope.subject_ids is None or subject_id is None or subject_id in scope.subject_ids
