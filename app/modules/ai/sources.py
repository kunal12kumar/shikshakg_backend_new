"""Loading source questions for generation.

Source selection is the caller's job (the orchestrating job or the eval script), never the
generation pipeline's. This module only turns question ids into `SourceQuestion` objects and
offers a simple, deterministic SQL selector for callers that need one.
"""

import uuid
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.ai.generator import SourceQuestion
from app.modules.catalog.models import Exam, Subject, Subtopic, Topic
from app.modules.questions.models import Question, QuestionTranslation


async def load_sources(
    session: AsyncSession, question_ids: Sequence[uuid.UUID], *, language: str | None = None
) -> list[SourceQuestion]:
    """One SourceQuestion per id, in the order given. `language=None` takes the question's
    Hindi translation if it has one, else English, else any."""
    rows = (
        await session.execute(
            select(
                Question,
                QuestionTranslation,
                Exam.name,
                Subject.name,
                Topic.name,
                Subtopic.name,
                Topic.slug,
            )
            .join(QuestionTranslation, QuestionTranslation.question_id == Question.id)
            .join(Exam, Exam.id == Question.exam_id)
            .join(Subject, Subject.id == Question.subject_id)
            .outerjoin(Topic, Topic.id == Question.topic_id)
            .outerjoin(Subtopic, Subtopic.id == Question.subtopic_id)
            .where(Question.id.in_(list(question_ids)))
        )
    ).all()
    by_question: dict[uuid.UUID, list[tuple[Question, QuestionTranslation, tuple[str, ...]]]] = {}
    for question, translation, exam, subject, topic, subtopic, slug in rows:
        by_question.setdefault(question.id, []).append(
            (question, translation, (exam, subject, topic or "", subtopic or "", slug or ""))
        )
    sources: list[SourceQuestion] = []
    for qid in question_ids:
        candidates = by_question.get(qid)
        if not candidates:
            continue
        preferred = [language] if language else ["hi", "en"]
        chosen = next(
            (c for lang in preferred for c in candidates if c[1].language == lang), candidates[0]
        )
        question, translation, (exam, subject, topic, subtopic, topic_slug) = chosen
        sources.append(
            SourceQuestion(
                question_id=str(question.id),
                exam_id=str(question.exam_id),
                subject_id=str(question.subject_id),
                topic_id=str(question.topic_id) if question.topic_id else None,
                subtopic_id=str(question.subtopic_id) if question.subtopic_id else None,
                exam=exam,
                subject=subject,
                topic=topic,
                subtopic=subtopic or None,
                language=translation.language,
                stem=translation.stem,
                options={str(k): str(v) for k, v in translation.options.items()},
                difficulty=question.difficulty,
                question_type=question.question_type,
                pattern=question.pattern,
                source_type=question.source_type,
                external_id=question.external_id,
                topic_slug=topic_slug or None,
            )
        )
    return sources
