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
walked backwards.
"""

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Select, select
from sqlalchemy.orm import aliased

from app.core.pagination import keyset_after
from app.modules.catalog.models import ExamStage, Subject, Subtopic, Topic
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

QUESTION_HEADER_COLUMNS: tuple[Any, ...] = (
    Question.id,
    Question.year,
    Question.question_number,
    Question.difficulty,
    Question.question_type,
    Question.pattern,
    Question.correct_options,
    ExamPaper.paper_code,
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
    paper_id: uuid.UUID, *, after_number: int | None, limit: int
) -> AnySelect:
    """A paper in question-number order. Only published questions of a published paper."""
    query = _with_refs(
        select(*QUESTION_HEADER_COLUMNS)
        .select_from(Question)
        .join(ExamPaper, ExamPaper.id == Question.paper_id)
    ).where(
        Question.paper_id == paper_id,
        Question.status == QuestionStatus.PUBLISHED,
        ExamPaper.status == PaperStatus.PUBLISHED,
    )
    if after_number is not None:
        query = query.where(Question.question_number > after_number)
    return query.order_by(Question.question_number).limit(limit + 1)


@dataclass(frozen=True, slots=True)
class PyqFilter:
    exam_id: uuid.UUID
    subject_id: uuid.UUID | None = None
    topic_id: uuid.UUID | None = None
    subtopic_id: uuid.UUID | None = None
    year: int | None = None
    free_preview_only: bool = False


def pyq_questions_query(
    filters: PyqFilter, *, after: tuple[int, uuid.UUID] | None, limit: int
) -> AnySelect:
    """Topic-, subject-, year- or exam-wide PYQs, newest paper year first."""
    query = _with_refs(
        select(*QUESTION_HEADER_COLUMNS)
        .select_from(Question)
        .join(ExamPaper, ExamPaper.id == Question.paper_id)
    ).where(
        Question.exam_id == filters.exam_id,
        Question.status == QuestionStatus.PUBLISHED,
        Question.source_type == SourceType.PYQ,
        ExamPaper.status == PaperStatus.PUBLISHED,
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
        # The paper-side exam predicate is redundant (the composite FK ties a question's exam
        # to its paper's), but here papers are the selective side: it lets the planner find
        # the few free papers through ix_exam_papers_exam_id_year_id instead of scanning them
        # all. Only here: on the other paths it makes the planner multiply two correlated
        # selectivities, underestimate rows ~30x and drop the ordered index scan (measured).
        query = query.where(ExamPaper.is_free_preview, ExamPaper.exam_id == filters.exam_id)
    if after is not None:
        query = query.where(keyset_after([Question.year, Question.id], after))
    return query.order_by(Question.year.desc(), Question.id.desc()).limit(limit + 1)
