"""Test doubles and builders for the AI index tests: a deterministic fake Bedrock whose vectors
reflect shared words (so similar texts are close), and a direct ORM question builder."""

import hashlib
import math
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.catalog.models import Exam, Subject, Topic
from app.modules.questions.models import Question, QuestionTranslation
from app.modules.questions.validation import content_hash

DIMENSIONS = 1024


def _token_vector(token: str) -> list[float]:
    out: list[float] = []
    counter = 0
    while len(out) < DIMENSIONS:
        block = hashlib.sha256(f"{token}:{counter}".encode()).digest()
        out.extend((byte - 127.5) / 127.5 for byte in block)
        counter += 1
    return out[:DIMENSIONS]


def word_vector(text: str) -> list[float]:
    """Sum of per-word pseudo-random vectors, normalised: shared words mean high cosine."""
    total = [0.0] * DIMENSIONS
    for token in text.lower().split():
        for i, value in enumerate(_token_vector(token)):
            total[i] += value
    norm = math.sqrt(sum(v * v for v in total)) or 1.0
    return [v / norm for v in total]


class FakeBedrock:
    """Stands in for BedrockClient.embed. Texts containing 'EXPLODE' fail, to test isolation."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def embed(self, text: str, *, model_id: str, expected_dimensions: int) -> list[float]:
        self.calls.append(text)
        if "EXPLODE" in text:
            raise RuntimeError("simulated embedding failure")
        assert expected_dimensions == DIMENSIONS
        return word_vector(text)


async def make_question(
    session: AsyncSession,
    *,
    exam_slug: str = "ssc-cgl",
    topic_slug: str = "mauryan-empire",
    status: str = "published",
    translations: dict[str, str] | None = None,
    difficulty: str = "easy",
) -> uuid.UUID:
    exam = await session.scalar(select(Exam).where(Exam.slug == exam_slug))
    topic = await session.scalar(select(Topic).where(Topic.slug == topic_slug))
    assert exam is not None
    assert topic is not None
    subject = await session.get(Subject, topic.subject_id)
    assert subject is not None
    question = Question(
        exam_id=exam.id,
        subject_id=subject.id,
        topic_id=topic.id,
        source_type="AI_GENERATED",
        difficulty=difficulty,
        question_type="direct_fact",
        pattern="single_correct_mcq",
        correct_options=["A"],
        status=status,
        published_at=datetime.now(UTC) if status == "published" else None,
    )
    session.add(question)
    await session.flush()
    for language, stem in (translations or {"en": "The capital of the Mauryan empire"}).items():
        options: dict[str, Any] = {"A": "Pataliputra", "B": "Kashi", "C": "Mathura", "D": "Ujjain"}
        session.add(
            QuestionTranslation(
                question_id=question.id,
                language=language,
                stem=stem,
                options=options,
                content_hash=content_hash(stem, options),
            )
        )
    await session.flush()
    return question.id
