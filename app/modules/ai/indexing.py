"""Builds and maintains `question_embeddings` (plan §12.3).

Flow per batch of questions: (1) read and plan in a short transaction, (2) embed with no
transaction open (a Bedrock call must never hold a database connection), (3) upsert in a short
transaction. Re-running is free: a translation whose embedding text hash is unchanged is not
re-embedded, and a metadata-only change just refreshes the filter columns.

Only published and in-review questions are indexed (in-review ones so duplicate checks can see
pending AI drafts). Anything else (draft, rejected, retired) is deactivated, never deleted.
"""

import asyncio
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.logging import get_logger
from app.modules.ai.embedding_text import (
    EMBEDDING_TEXT_VERSION,
    EmbeddingFields,
    build_embedding_text,
    text_hash,
)
from app.modules.ai.embeddings import EmbeddingService
from app.modules.ai.models import EMBEDDING_DIMENSIONS, QuestionEmbedding
from app.modules.catalog.models import Exam, ExamStage, Subject, Subtopic, Topic
from app.modules.questions.models import Question, QuestionStatus, QuestionTranslation

log = get_logger(__name__)

INDEXABLE_STATUSES = (QuestionStatus.PUBLISHED, QuestionStatus.IN_REVIEW)


@dataclass(slots=True)
class IndexReport:
    questions_seen: int = 0
    embedded: int = 0
    unchanged: int = 0  # text hash matched: filters refreshed, no Bedrock call
    deactivated: int = 0
    failed: list[tuple[uuid.UUID, str, str]] = field(default_factory=list)  # (question, lang, err)
    embedded_chars: int = 0


@dataclass(frozen=True, slots=True)
class _Plan:
    question_id: uuid.UUID
    language: str
    text: str
    digest: bytes
    filters: dict[str, object]
    needs_embedding: bool


def _filters(q: Question) -> dict[str, object]:
    return {
        "exam_id": q.exam_id,
        "exam_stage_id": q.exam_stage_id,
        "subject_id": q.subject_id,
        "topic_id": q.topic_id,
        "subtopic_id": q.subtopic_id,
        "source_type": q.source_type,
        "difficulty": q.difficulty,
        "is_active": True,
        "is_published": q.status == QuestionStatus.PUBLISHED,
    }


class EmbeddingIndexer:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        embedder: EmbeddingService,
        *,
        concurrency: int = 8,
    ) -> None:
        if embedder.dimensions != EMBEDDING_DIMENSIONS:
            raise ValueError(
                f"EMBEDDING_DIMENSIONS={embedder.dimensions} but the column is "
                f"vector({EMBEDDING_DIMENSIONS}); changing it needs a migration and a re-embed"
            )
        self._sessions = session_factory
        self._embedder = embedder
        self._concurrency = max(concurrency, 1)

    # ── public ───────────────────────────────────────────────────────────────────────────────

    async def index_questions(
        self, question_ids: Sequence[uuid.UUID], *, force: bool = False
    ) -> IndexReport:
        report = IndexReport()
        ids = list(dict.fromkeys(question_ids))
        report.questions_seen = len(ids)
        if not ids:
            return report
        plans = await self._plan(ids, force=force, report=report)
        await self._embed_and_store(plans, report)
        return report

    async def find_stale(
        self, *, exam_id: uuid.UUID | None = None, limit: int = 500
    ) -> list[uuid.UUID]:
        """Questions whose index is missing or older than their last edit."""
        model = self._embedder.model_id
        async with self._sessions() as session:
            missing_or_old = (
                select(Question.id)
                .join(QuestionTranslation, QuestionTranslation.question_id == Question.id)
                .outerjoin(
                    QuestionEmbedding,
                    (QuestionEmbedding.question_id == Question.id)
                    & (QuestionEmbedding.language == QuestionTranslation.language)
                    & (QuestionEmbedding.model == model)
                    & (QuestionEmbedding.model_version == EMBEDDING_TEXT_VERSION),
                )
                .where(
                    Question.status.in_(INDEXABLE_STATUSES),
                    or_(
                        QuestionEmbedding.id.is_(None),
                        func.greatest(QuestionTranslation.updated_at, Question.updated_at)
                        > QuestionEmbedding.updated_at,
                        QuestionEmbedding.is_active.is_(False),
                        QuestionEmbedding.is_published
                        != (Question.status == QuestionStatus.PUBLISHED),
                    ),
                )
            )
            to_deactivate = (
                select(QuestionEmbedding.question_id)
                .join(Question, Question.id == QuestionEmbedding.question_id)
                .where(QuestionEmbedding.is_active, Question.status.not_in(INDEXABLE_STATUSES))
            )
            if exam_id is not None:
                missing_or_old = missing_or_old.where(Question.exam_id == exam_id)
                to_deactivate = to_deactivate.where(Question.exam_id == exam_id)
            found = list(await session.scalars(missing_or_old.distinct().limit(limit)))
            found += list(await session.scalars(to_deactivate.distinct().limit(limit)))
        return list(dict.fromkeys(found))[:limit]

    async def reindex(
        self,
        *,
        exam_id: uuid.UUID | None = None,
        force: bool = False,
        limit: int | None = None,
        batch_size: int = 100,
    ) -> IndexReport:
        """Backfill. Idempotent: without `force`, only stale or missing rows cost anything."""
        total = IndexReport()
        remaining = limit
        attempted: set[uuid.UUID] = set()
        while remaining is None or remaining > 0:
            size = batch_size if remaining is None else min(batch_size, remaining)
            if force:
                async with self._sessions() as session:
                    stmt = select(Question.id).where(Question.status.in_(INDEXABLE_STATUSES))
                    if exam_id is not None:
                        stmt = stmt.where(Question.exam_id == exam_id)
                    batch = [
                        qid
                        for qid in await session.scalars(stmt.order_by(Question.id))
                        if qid not in attempted
                    ][:size]
            else:
                stale = await self.find_stale(exam_id=exam_id, limit=size + len(attempted))
                batch = [qid for qid in stale if qid not in attempted][:size]
            if not batch:
                break
            attempted.update(batch)
            part = await self.index_questions(batch, force=force)
            total.questions_seen += part.questions_seen
            total.embedded += part.embedded
            total.unchanged += part.unchanged
            total.deactivated += part.deactivated
            total.embedded_chars += part.embedded_chars
            total.failed += part.failed
            if remaining is not None:
                remaining -= len(batch)
        return total

    # ── internals ────────────────────────────────────────────────────────────────────────────

    async def _plan(self, ids: list[uuid.UUID], *, force: bool, report: IndexReport) -> list[_Plan]:
        model = self._embedder.model_id
        plans: list[_Plan] = []
        async with self._sessions() as session, session.begin():
            questions = (await session.scalars(select(Question).where(Question.id.in_(ids)))).all()
            inactive = [q.id for q in questions if q.status not in INDEXABLE_STATUSES]
            if inactive:
                result = await session.execute(
                    update(QuestionEmbedding)
                    .where(QuestionEmbedding.question_id.in_(inactive), QuestionEmbedding.is_active)
                    .values(is_active=False, is_published=False)
                )
                report.deactivated += result.rowcount or 0  # type: ignore[attr-defined]
            for q in (q for q in questions if q.status in INDEXABLE_STATUSES):
                names = await self._names(session, q)
                translations = (
                    await session.scalars(
                        select(QuestionTranslation).where(QuestionTranslation.question_id == q.id)
                    )
                ).all()
                existing = {
                    row.language: row.text_hash
                    for row in await session.scalars(
                        select(QuestionEmbedding).where(
                            QuestionEmbedding.question_id == q.id,
                            QuestionEmbedding.model == model,
                            QuestionEmbedding.model_version == EMBEDDING_TEXT_VERSION,
                        )
                    )
                }
                for t in translations:
                    text = build_embedding_text(
                        EmbeddingFields(
                            stem=t.stem,
                            options={str(k): str(v) for k, v in t.options.items()},
                            language=t.language,
                            year=q.year,
                            difficulty=q.difficulty,
                            question_type=q.question_type,
                            pattern=q.pattern,
                            **names,
                        )
                    )
                    digest = text_hash(text)
                    plans.append(
                        _Plan(
                            q.id,
                            t.language,
                            text,
                            digest,
                            _filters(q),
                            needs_embedding=force or existing.get(t.language) != digest,
                        )
                    )
        return plans

    @staticmethod
    async def _names(session: AsyncSession, q: Question) -> dict[str, str | None]:
        exam = await session.get(Exam, q.exam_id)
        stage = await session.get(ExamStage, q.exam_stage_id) if q.exam_stage_id else None
        subject = await session.get(Subject, q.subject_id)
        topic = await session.get(Topic, q.topic_id) if q.topic_id else None
        subtopic = await session.get(Subtopic, q.subtopic_id) if q.subtopic_id else None
        return {
            "exam": exam.name if exam else None,
            "stage": stage.name if stage else None,
            "subject": subject.name if subject else None,
            "topic": topic.name if topic else None,
            "subtopic": subtopic.name if subtopic else None,
        }

    async def _embed_and_store(self, plans: list[_Plan], report: IndexReport) -> None:
        gate = asyncio.Semaphore(self._concurrency)
        vectors: dict[tuple[uuid.UUID, str], list[float]] = {}

        async def embed(plan: _Plan) -> None:
            async with gate:
                try:
                    vectors[(plan.question_id, plan.language)] = await self._embedder.embed(
                        plan.text
                    )
                except Exception as exc:  # one bad record must not abort the batch
                    log.warning(
                        "embedding.failed",
                        question_id=str(plan.question_id),
                        language=plan.language,
                        error=type(exc).__name__,
                    )
                    report.failed.append((plan.question_id, plan.language, type(exc).__name__))

        await asyncio.gather(*(embed(p) for p in plans if p.needs_embedding))
        model = self._embedder.model_id
        async with self._sessions() as session, session.begin():
            for plan in plans:
                key = (plan.question_id, plan.language)
                if plan.needs_embedding and key not in vectors:
                    continue  # failed: left for the next sweep
                base = {
                    "question_id": plan.question_id,
                    "language": plan.language,
                    "model": model,
                    "model_version": EMBEDDING_TEXT_VERSION,
                    "dimensions": EMBEDDING_DIMENSIONS,
                    "text_hash": plan.digest,
                    **plan.filters,
                }
                if plan.needs_embedding:
                    values = {**base, "embedding": vectors[key]}
                    stmt = pg_insert(QuestionEmbedding).values(**values)
                    await session.execute(
                        stmt.on_conflict_do_update(
                            index_elements=["question_id", "language", "model", "model_version"],
                            set_={
                                k: v
                                for k, v in values.items()
                                if k not in ("question_id", "language", "model", "model_version")
                            },
                        )
                    )
                    report.embedded += 1
                    report.embedded_chars += len(plan.text)
                else:
                    await session.execute(
                        update(QuestionEmbedding)
                        .where(
                            QuestionEmbedding.question_id == plan.question_id,
                            QuestionEmbedding.language == plan.language,
                            QuestionEmbedding.model == model,
                            QuestionEmbedding.model_version == EMBEDDING_TEXT_VERSION,
                        )
                        .values(**plan.filters)
                    )
                    report.unchanged += 1
