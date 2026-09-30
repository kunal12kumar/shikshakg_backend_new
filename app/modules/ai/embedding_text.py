"""The text that represents a question in the vector index (plan §12.3).

One question = one document: no chunking, no sentence splitting. The answer is deliberately
NOT part of the text, so similarity reflects what a question is about and how it is asked, never
which option is right. Missing optional fields are left out as whole lines so the text is
deterministic; option keys keep their position so match-the-following stays aligned.

Changing this format changes every vector: bump `EMBEDDING_TEXT_VERSION` so the indexer
re-embeds under the new version instead of mixing formats.
"""

import hashlib
from dataclasses import dataclass

EMBEDDING_TEXT_VERSION = "t1"


@dataclass(frozen=True, slots=True)
class EmbeddingFields:
    stem: str
    options: dict[str, str]
    language: str
    exam: str | None = None
    stage: str | None = None
    year: int | None = None
    subject: str | None = None
    topic: str | None = None
    subtopic: str | None = None
    difficulty: str | None = None
    question_type: str | None = None
    pattern: str | None = None


def build_embedding_text(fields: EmbeddingFields) -> str:
    header = [
        ("Exam", fields.exam),
        ("Stage", fields.stage),
        ("Year", fields.year),
        ("Subject", fields.subject),
        ("Topic", fields.topic),
        ("Subtopic", fields.subtopic),
        ("Difficulty", fields.difficulty),
        ("Question Type", fields.question_type),
        ("Pattern", fields.pattern),
        ("Language", fields.language),
    ]
    lines = [f"{label}: {value}" for label, value in header if value not in (None, "")]
    lines.append("Question:")
    lines.append(fields.stem.strip())
    lines.append("Options:")
    lines.extend(f"{key}. {(value or '').strip()}" for key, value in sorted(fields.options.items()))
    return "\n".join(lines)


def text_hash(text: str) -> bytes:
    return hashlib.sha256(text.encode("utf-8")).digest()
