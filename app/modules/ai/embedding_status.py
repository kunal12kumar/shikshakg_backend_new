"""Read-only health view of the embedding index, for the staff console.

A question counts as *ready* when every one of its translations has an active embedding for the
current model and text version that is newer than its last edit — the same rule the 10-minute
sweep (`EmbeddingIndexer.find_stale`) uses to decide what to embed. So "pending" here is exactly
the backlog the next sweeps will work through; a number that stays above zero across several
sweeps means embedding is failing (Bedrock throttling or errors, see the worker logs).
"""

import uuid
from datetime import UTC, datetime

from pydantic import BaseModel
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql import Subquery

from app.modules.ai.embedding_text import EMBEDDING_TEXT_VERSION
from app.modules.ai.indexing import INDEXABLE_STATUSES
from app.modules.ai.models import QuestionEmbedding
from app.modules.catalog.models import Exam
from app.modules.questions.models import Question, QuestionStatus, QuestionTranslation

# Matches the `ai-embedding-sweep` beat schedule in app/workers/celery_app.py.
EMBEDDING_SWEEP_INTERVAL_SECONDS = 600
PENDING_SAMPLE = 25
_PREVIEW_CHARS = 140


class EmbeddingCounts(BaseModel):
    published: int = 0
    in_review: int = 0
    ready: int = 0
    missing: int = 0  # at least one translation never embedded
    outdated: int = 0  # embedded, but edited (or status changed) since

    @property
    def pending(self) -> int:
        return self.missing + self.outdated


class ExamEmbeddingRow(EmbeddingCounts):
    exam_id: uuid.UUID
    exam_slug: str
    exam_name: str
    last_embedded_at: datetime | None


class PendingQuestion(BaseModel):
    question_id: uuid.UUID
    exam_slug: str
    status: str
    reason: str  # missing | outdated
    preview: str
    updated_at: datetime


class EmbeddingStatusOut(BaseModel):
    checked_at: datetime
    model: str
    text_version: str
    sweep_interval_seconds: int
    totals: EmbeddingCounts
    pending_total: int
    # Draft, rejected and retired questions are never embedded; shown so the totals add up.
    not_indexed: dict[str, int]
    last_embedded_at: datetime | None
    exams: list[ExamEmbeddingRow]
    pending: list[PendingQuestion]


class EmbeddingStatusService:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession], *, model_id: str) -> None:
        self._sessions = session_factory
        self._model = model_id

    def _per_question(self) -> Subquery:
        e = QuestionEmbedding
        has_row = e.id.is_not(None)
        outdated = and_(
            has_row,
            or_(
                func.greatest(QuestionTranslation.updated_at, Question.updated_at) > e.updated_at,
                e.is_active.is_(False),
                e.is_published != (Question.status == QuestionStatus.PUBLISHED),
            ),
        )
        return (
            select(
                Question.id.label("question_id"),
                Question.exam_id.label("exam_id"),
                Question.status.label("status"),
                Question.updated_at.label("updated_at"),
                func.bool_or(e.id.is_(None)).label("missing"),
                func.bool_or(outdated).label("outdated"),
                func.max(e.updated_at).label("embedded_at"),
            )
            .join(QuestionTranslation, QuestionTranslation.question_id == Question.id)
            .outerjoin(
                e,
                (e.question_id == Question.id)
                & (e.language == QuestionTranslation.language)
                & (e.model == self._model)
                & (e.model_version == EMBEDDING_TEXT_VERSION),
            )
            .where(Question.status.in_(INDEXABLE_STATUSES))
            .group_by(Question.id)
            .subquery()
        )

    async def status(self) -> EmbeddingStatusOut:
        pq = self._per_question()
        is_missing = pq.c.missing.is_(True)
        is_outdated = and_(pq.c.missing.is_(False), pq.c.outdated.is_(True))
        by_exam = (
            select(
                Exam.id,
                Exam.slug,
                Exam.name,
                func.count().filter(pq.c.status == QuestionStatus.PUBLISHED),
                func.count().filter(pq.c.status == QuestionStatus.IN_REVIEW),
                func.count().filter(is_missing),
                func.count().filter(is_outdated),
                func.max(pq.c.embedded_at),
            )
            .join(Exam, Exam.id == pq.c.exam_id)
            .group_by(Exam.id, Exam.slug, Exam.name)
            .order_by(Exam.name)
        )
        first_stem = (
            select(QuestionTranslation.stem)
            .where(QuestionTranslation.question_id == pq.c.question_id)
            .order_by(QuestionTranslation.language)
            .limit(1)
            .scalar_subquery()
        )
        pending = (
            select(
                pq.c.question_id,
                Exam.slug,
                pq.c.status,
                pq.c.missing,
                first_stem,
                pq.c.updated_at,
            )
            .join(Exam, Exam.id == pq.c.exam_id)
            .where(or_(is_missing, is_outdated))
            .order_by(pq.c.updated_at.desc())
            .limit(PENDING_SAMPLE)
        )
        not_indexed = (
            select(Question.status, func.count())
            .where(Question.status.not_in(INDEXABLE_STATUSES))
            .group_by(Question.status)
        )
        async with self._sessions() as session:
            exam_rows = (await session.execute(by_exam)).all()
            pending_rows = (await session.execute(pending)).all()
            skipped = (await session.execute(not_indexed)).all()

        exams: list[ExamEmbeddingRow] = []
        totals = EmbeddingCounts()
        for exam_id, slug, name, published, in_review, missing, outdated, last in exam_rows:
            row = ExamEmbeddingRow(
                exam_id=exam_id,
                exam_slug=slug,
                exam_name=name,
                published=published,
                in_review=in_review,
                ready=published + in_review - missing - outdated,
                missing=missing,
                outdated=outdated,
                last_embedded_at=last,
            )
            exams.append(row)
            for key in ("published", "in_review", "ready", "missing", "outdated"):
                setattr(totals, key, getattr(totals, key) + getattr(row, key))

        lasts = [r.last_embedded_at for r in exams if r.last_embedded_at is not None]
        return EmbeddingStatusOut(
            checked_at=datetime.now(UTC),
            model=self._model,
            text_version=EMBEDDING_TEXT_VERSION,
            sweep_interval_seconds=EMBEDDING_SWEEP_INTERVAL_SECONDS,
            totals=totals,
            pending_total=totals.pending,
            not_indexed={str(status): count for status, count in skipped},
            last_embedded_at=max(lasts) if lasts else None,
            exams=exams,
            pending=[
                PendingQuestion(
                    question_id=qid,
                    exam_slug=slug,
                    status=str(status),
                    reason="missing" if missing else "outdated",
                    preview=" ".join((stem or "").split())[:_PREVIEW_CHARS],
                    updated_at=updated_at,
                )
                for qid, slug, status, missing, stem, updated_at in pending_rows
            ],
        )
