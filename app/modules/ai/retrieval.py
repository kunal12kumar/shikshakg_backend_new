"""Exam-scoped semantic retrieval over `question_embeddings` (plan §12.4).

`exam_id` is a required, keyword-only argument: there is no code path that searches across
exams, so a student's request can never see another exam's questions by omission. Students only
ever see published questions (`published_only=True` is the default); staff tools and duplicate
checks opt in to in-review ones.

`exact=True` disables the ANN index for the query (ordering by a function of the distance
cannot use it). That is the recall oracle: ANN results are measured against it.
"""

import uuid
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.ai.embedding_text import EMBEDDING_TEXT_VERSION
from app.modules.ai.models import QuestionEmbedding

DEFAULT_EF_SEARCH = 100


@dataclass(frozen=True, slots=True)
class Hit:
    question_id: uuid.UUID
    language: str
    similarity: float
    topic_id: uuid.UUID | None
    subject_id: uuid.UUID
    source_type: str
    difficulty: str
    is_published: bool


async def retrieve_similar(
    session: AsyncSession,
    *,
    exam_id: uuid.UUID,
    query_vector: list[float],
    model_id: str,
    k: int = 10,
    language: str | None = None,
    source_types: Collection[str] | None = None,
    topic_id: uuid.UUID | None = None,
    subject_id: uuid.UUID | None = None,
    published_only: bool = True,
    allow_ids: Collection[uuid.UUID] | None = None,
    exclude_ids: Collection[uuid.UUID] | None = None,
    exact: bool = False,
    ef_search: int = DEFAULT_EF_SEARCH,
) -> list[Hit]:
    """Nearest questions, best first, at most one hit per question.

    `language=None` searches every translation (cross-lingual); the best-scoring translation of
    each question represents it."""
    if k < 1:
        raise ValueError("k must be >= 1")
    # LOCAL settings last until the transaction ends. Iterative scans keep a strictly filtered
    # ANN search from returning too few rows (pgvector 0.8).
    await session.execute(text(f"SET LOCAL hnsw.ef_search = {int(ef_search)}"))
    await session.execute(text("SET LOCAL hnsw.iterative_scan = relaxed_order"))

    distance = QuestionEmbedding.embedding.cosine_distance(query_vector)
    stmt = select(
        QuestionEmbedding.question_id,
        QuestionEmbedding.language,
        distance.label("distance"),
        QuestionEmbedding.topic_id,
        QuestionEmbedding.subject_id,
        QuestionEmbedding.source_type,
        QuestionEmbedding.difficulty,
        QuestionEmbedding.is_published,
    ).where(
        QuestionEmbedding.exam_id == exam_id,
        QuestionEmbedding.model == model_id,
        QuestionEmbedding.model_version == EMBEDDING_TEXT_VERSION,
        QuestionEmbedding.is_active,
    )
    if published_only:
        stmt = stmt.where(QuestionEmbedding.is_published)
    if language is not None:
        stmt = stmt.where(QuestionEmbedding.language == language)
    if source_types:
        stmt = stmt.where(QuestionEmbedding.source_type.in_(list(source_types)))
    if topic_id is not None:
        stmt = stmt.where(QuestionEmbedding.topic_id == topic_id)
    if subject_id is not None:
        stmt = stmt.where(QuestionEmbedding.subject_id == subject_id)
    if allow_ids is not None:
        stmt = stmt.where(QuestionEmbedding.question_id.in_(list(allow_ids)))
    if exclude_ids:
        stmt = stmt.where(QuestionEmbedding.question_id.not_in(list(exclude_ids)))

    order: Any = func.abs(distance) if exact else distance
    # A question can have several translations: over-fetch, then keep each question's best.
    rows = (await session.execute(stmt.order_by(order).limit(k * 3))).all()
    seen: set[uuid.UUID] = set()
    hits: list[Hit] = []
    for row in rows:
        if row.question_id in seen:
            continue
        seen.add(row.question_id)
        hits.append(
            Hit(
                question_id=row.question_id,
                language=row.language,
                similarity=1.0 - float(row.distance),
                topic_id=row.topic_id,
                subject_id=row.subject_id,
                source_type=row.source_type,
                difficulty=row.difficulty,
                is_published=row.is_published,
            )
        )
        if len(hits) == k:
            break
    return hits
