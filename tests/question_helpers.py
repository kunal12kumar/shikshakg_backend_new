"""Builders for spec §16 question records and shortcuts for driving imports in tests."""

import copy
import json
import uuid
from typing import Any

from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.questions.imports import RunOutcome, RunSettings, run_import_job
from tests.helpers import bearer

PAPER = "SSC_CGL_2024_T1_S1"

_HINDI = {
    "stem": "मौर्य साम्राज्य की राजधानी कौन सा नगर था? (प्रश्न {n})",
    "options": {"A": "तक्षशिला", "B": "उज्जैन", "C": "मथुरा", "D": "पाटलिपुत्र"},
    "explanation": "पाटलिपुत्र मौर्य साम्राज्य की राजधानी थी।",
}
_ENGLISH = {
    "stem": "Which city was the capital of the Mauryan Empire? (question {n})",
    "options": {"A": "Taxila", "B": "Ujjain", "C": "Mathura", "D": "Pataliputra"},
    "explanation": "Pataliputra was the Mauryan capital.",
}


def pyq_record(
    number: int,
    *,
    language: str = "en",
    answer: str = "D",
    paper: str = PAPER,
    year: int = 2024,
    subject: str = "history",
    topic: str | None = "mauryan_empire",
    subtopic: str | None = "mauryan_capital",
    difficulty: str = "easy",
    **metadata: Any,
) -> dict[str, Any]:
    """A PYQ record in the canonical import format (ids in the file's underscore style)."""
    text = _HINDI if language == "hi" else _ENGLISH
    record: dict[str, Any] = {
        "question_id": f"{paper.lower()}_{number}_{language}",
        "content": {
            "question": text["stem"].format(n=number),
            "options": dict(text["options"]),
            "answer": answer,
            "explanation": text["explanation"],
        },
        "embedding_text": "ignored by the importer",
        "metadata": {
            "source_type": "PYQ",
            "exam_id": "ssc_cgl",
            "exam_stage": "tier_1",
            "paper_id": paper,
            "year": year,
            "date": f"{year}-09-10",
            "question_number": number,
            "subject_id": subject,
            "topic_id": topic,
            "subtopic_id": subtopic,
            "language": language,
            "difficulty": difficulty,
            "question_type": "direct_fact",
            "pattern": "single_correct_mcq",
            **metadata,
        },
    }
    return record


def bilingual(numbers: range, **kwargs: Any) -> list[dict[str, Any]]:
    """Hindi and English records for each question number, interleaved as real files are."""
    return [pyq_record(n, language=lang, **kwargs) for n in numbers for lang in ("hi", "en")]


def with_changes(record: dict[str, Any], **changes: Any) -> dict[str, Any]:
    """Copy a record, overriding `content.*` or `metadata.*` keys (e.g. content__answer="A")."""
    result = copy.deepcopy(record)
    for key, value in changes.items():
        section, _, name = key.partition("__")
        result[section][name] = value
    return result


async def upload(
    client: AsyncClient,
    staff: dict[str, Any],
    records: Any,
    *,
    filename: str = "pyq.json",
    **params: Any,
) -> Response:
    body = (
        records if isinstance(records, bytes) else json.dumps(records, ensure_ascii=False).encode()
    )
    return await client.post(
        "/api/v1/admin/question-imports",
        content=body,
        params={"filename": filename, **{k: str(v).lower() for k, v in params.items()}},
        headers={**bearer(staff), "Content-Type": "application/json"},
    )


async def run_job(
    session_factory: async_sessionmaker[AsyncSession],
    job_id: str | uuid.UUID,
    settings: RunSettings | None = None,
) -> RunOutcome:
    return await run_import_job(
        session_factory, uuid.UUID(str(job_id)), settings or RunSettings(batch_size=3)
    )


async def import_records(
    client: AsyncClient,
    staff: dict[str, Any],
    session_factory: async_sessionmaker[AsyncSession],
    records: list[dict[str, Any]],
    **params: Any,
) -> dict[str, Any]:
    """Upload, process to completion, and return the finished job."""
    created = await upload(client, staff, records, **params)
    assert created.status_code == 202, created.text
    assert await run_job(session_factory, created.json()["id"]) == "completed"
    job = await client.get(
        f"/api/v1/admin/question-imports/{created.json()['id']}", headers=bearer(staff)
    )
    body: dict[str, Any] = job.json()
    return body


async def failed_items(client: AsyncClient, staff: dict[str, Any], job_id: str) -> list[Any]:
    response = await client.get(
        f"/api/v1/admin/question-imports/{job_id}/items",
        params={"status": "failed", "limit": 100},
        headers=bearer(staff),
    )
    assert response.status_code == 200, response.text
    items: list[Any] = response.json()["items"]
    return items
