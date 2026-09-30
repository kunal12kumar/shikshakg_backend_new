"""PDF extraction end to end on generated PDFs (real text layers; OCR and AI faked): upload,
the leased pipeline, source → exam/paper resolution, review rules, import into the bank.
Nothing is ever published automatically."""

import uuid
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.pdf_extraction.models import PdfDocument
from app.modules.pdf_extraction.pipeline import PipelineDeps, PipelineSettings, run_document
from app.modules.questions.models import ExamPaper, Question, QuestionStatus
from app.platform.outbox.models import OutboxEvent
from tests.helpers import bearer
from tests.pdf_helpers import (
    EmptyOcr,
    FakeAssistant,
    ScriptedOcr,
    make_pdf,
    ocr_words,
    question_lines,
)
from tests.question_helpers import run_job

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")
OPTIONS = ["Alpha", "Beta", "Gamma", "Delta"]
HEADER = (40.0, 30.0, "Test PYQ Book", 10.0)


def book() -> bytes:
    """Page 1: Q1-3 (col 1), Q4-5 (col 2). Page 2: Q6 and the answer key."""
    col1: list[Any] = []
    y = 80.0
    for n, source in (
        (1, "(BSSC Auditor Exam, 07.10.2012)"),
        (2, "(BSSC Auditor Exam, 07.10.2012)"),
        (3, "(BSSC Stenographer Exam, 07.10.2012)"),  # same day, another sitting
    ):
        lines, y = question_lines(n, 40, y, f"Question {n} about the Buddh era?", OPTIONS, source)
        col1 += lines
    col2: list[Any] = []
    y = 80.0
    for n, source in (
        (4, "(CSBC Constable Exam, 09.12.2012 Shift 1)"),
        (5, "(DRDA Clerk Exam, 05.05.2015)"),  # no alias: exam unknown
    ):
        lines, y = question_lines(n, 310, y, f"Question {n} on Mauryan rule?", OPTIONS, source)
        col2 += lines
    q6, _ = question_lines(
        6, 40, 80, "Question 6 on the Guptas?", OPTIONS, "(BSSC Auditor Exam, 07.10.2012)"
    )
    key = [(40.0, 700.0, "1. (1) 2. (4) 3. (2) 4. (3) 5. (1) 6. (2)", 9.0)]
    return make_pdf([[HEADER, *col1, *col2], [HEADER, *q6, *key]])


async def upload(client: AsyncClient, staff: dict[str, Any], data: bytes, **params: Any) -> Any:
    return await client.post(
        "/api/v1/admin/pdf-documents",
        content=data,
        params={"subject": "history", "filename": "book.pdf", **params},
        headers={**bearer(staff), "Content-Type": "application/pdf"},
    )


def deps(app: FastAPI, session_factory: Sessions, **kwargs: Any) -> PipelineDeps:
    return PipelineDeps(
        session_factory=session_factory,
        storage=app.state.storage,
        ocr=kwargs.pop("ocr", EmptyOcr()),
        assistant=kwargs.pop("assistant", FakeAssistant(answers={"Question 2 ": "B"})),
        settings=PipelineSettings(batch_size=2, **kwargs),
    )


async def questions(
    client: AsyncClient, staff: dict[str, Any], doc_id: str, **params: Any
) -> list[Any]:
    response = await client.get(
        f"/api/v1/admin/pdf-documents/{doc_id}/questions",
        params={"limit": 100, **params},
        headers=bearer(staff),
    )
    assert response.status_code == 200, response.text
    items: list[Any] = response.json()["items"]
    return items


@pytest.fixture
async def extracted(
    app: FastAPI, client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> str:
    created = await upload(client, staff, book())
    assert created.status_code == 202, created.text
    doc_id: str = created.json()["id"]
    assert await run_document(deps(app, session_factory), uuid.UUID(doc_id)) == "completed"
    return doc_id


async def test_upload_queues_the_worker_and_extraction_finds_every_question(
    extracted: str,
    client: AsyncClient,
    staff: dict[str, Any],
    session_factory: Sessions,
    app: FastAPI,
) -> None:
    async with session_factory() as session:
        events = await session.scalar(
            select(func.count())
            .select_from(OutboxEvent)
            .where(OutboxEvent.event_type == "pdf.document_uploaded")
        )
    assert events == 1
    doc = (
        await client.get(f"/api/v1/admin/pdf-documents/{extracted}", headers=bearer(staff))
    ).json()
    assert (doc["status"], doc["page_count"]) == ("extracted", 2)
    assert [(p["page_no"], p["kind"], p["layout_source"]) for p in doc["pages"]] == [
        (1, "questions", "text_layer"),
        (2, "answer_key", "text_layer"),
    ]
    assert doc["stats"]["questions"] == 6
    items = await questions(client, staff, extracted)
    assert [q["number"] for q in items] == [1, 2, 3, 4, 5, 6]
    q1 = items[0]
    assert q1["options"] == {"A": "Alpha", "B": "Beta", "C": "Gamma", "D": "Delta"}
    assert q1["stem"] == "Question 1 about the Buddha era?"  # fixed by (guarded) AI fusion
    assert q1["ocr_text"]["stem"] == "Question 1 about the Buddh era?"  # the reading is kept
    assert q1["corrected_fields"] == ["stem"]
    assert [q["answer"] for q in items] == ["A", "D", "B", "C", "A", "B"]  # the book's key
    assert "Test PYQ Book" not in q1["stem"]  # running header dropped


async def test_sources_resolve_to_exams_and_papers(
    extracted: str, client: AsyncClient, staff: dict[str, Any]
) -> None:
    by_number = {q["number"]: q for q in await questions(client, staff, extracted)}
    assert by_number[1]["exam_slug"] == "bssc"
    assert by_number[1]["stage_slug"] == "written"
    assert (
        by_number[1]["paper_code"]
        == by_number[2]["paper_code"]
        == by_number[6]["paper_code"]
        == "BSSC_2012_10_07"
    )
    assert by_number[3]["paper_code"] == "BSSC_2012_10_07_B"  # a different sitting that day
    assert by_number[3]["paper_title"] == "BSSC Stenographer Exam, 07.10.2012"
    assert (by_number[4]["exam_slug"], by_number[4]["paper_code"]) == (
        "bihar-police",
        "BIHAR_POLICE_2012_12_09_S1",
    )
    assert by_number[5]["exam_slug"] is None
    assert "source_exam_unknown" in by_number[5]["issues"]
    assert by_number[2]["solver_answer"] == "B"
    assert "answer_disputed" in by_number[2]["issues"]  # the AI disagrees with the key
    assert by_number[1]["topic_slug"] is not None  # suggested from the subject's topics


async def test_review_rules_and_optimistic_concurrency(
    extracted: str, client: AsyncClient, staff: dict[str, Any]
) -> None:
    q5 = next(q for q in await questions(client, staff, extracted) if q["number"] == 5)
    url = f"/api/v1/admin/pdf-questions/{q5['id']}"
    blocked = await client.post(f"{url}/review", json={"status": "approved"}, headers=bearer(staff))
    assert blocked.status_code == 409
    assert blocked.json()["error"]["details"] == {"issues": ["source_exam_unknown"]}
    fixed = await client.patch(
        url,
        json={
            "expected_version": q5["version"],
            "exam_slug": "bssc",
            "paper_code": "BSSC_2015_05_05",
            "paper_title": "DRDA Clerk Exam, 05.05.2015",
            "options": {"B": "Beta (corrected)"},
        },
        headers=bearer(staff),
    )
    assert fixed.status_code == 200, fixed.text
    assert fixed.json()["stage_slug"] == "written"  # the exam's only stage
    assert "source_exam_unknown" not in fixed.json()["issues"]
    assert fixed.json()["options"]["B"] == "Beta (corrected)"
    stale = await client.patch(
        url, json={"expected_version": q5["version"], "answer": "C"}, headers=bearer(staff)
    )
    assert stale.json()["error"]["code"] == "stale_version"
    approved = await client.post(
        f"{url}/review", json={"status": "approved"}, headers=bearer(staff)
    )
    assert approved.json()["review_status"] == "approved"


async def test_approve_import_and_nothing_is_published(
    extracted: str, client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    bulk = await client.post(
        f"/api/v1/admin/pdf-documents/{extracted}/approve-all", headers=bearer(staff)
    )
    assert bulk.json() == {"approved": 5, "still_pending": 1}  # Q5 needs a human fix
    started = await client.post(
        f"/api/v1/admin/pdf-documents/{extracted}/import", headers=bearer(staff)
    )
    assert started.status_code == 202
    assert started.json()["questions"] == 5
    assert await run_job(session_factory, started.json()["import_job_id"]) == "completed"
    async with session_factory() as session:
        imported = (await session.scalars(select(Question).order_by(Question.created_at))).all()
        paper = await session.scalar(
            select(ExamPaper).where(ExamPaper.paper_code == "BSSC_2012_10_07")
        )
    assert len(imported) == 5
    assert all(q.status == QuestionStatus.IN_REVIEW for q in imported)  # never auto-published
    assert all(q.question_number is None and q.paper_is_partial for q in imported)
    assert paper is not None
    assert paper.is_partial
    assert paper.status == "draft"
    assert paper.title == "BSSC Auditor Exam, 07.10.2012"
    assert imported[0].source_reference == "book.pdf, Q1"
    doc = (
        await client.get(f"/api/v1/admin/pdf-documents/{extracted}", headers=bearer(staff))
    ).json()
    linked = [q for q in await questions(client, staff, extracted) if q["imported_question_id"]]
    assert len(linked) == 5
    assert doc["review_counts"] == {"approved": 5, "pending": 1}
    again = await client.post(
        f"/api/v1/admin/pdf-documents/{extracted}/import", headers=bearer(staff)
    )
    assert again.json() == {"import_job_id": None, "questions": 0}
    edit = await client.patch(
        f"/api/v1/admin/pdf-questions/{linked[0]['id']}",
        json={"expected_version": linked[0]["version"], "answer": "B"},
        headers=bearer(staff),
    )
    assert edit.json()["error"]["code"] == "already_imported"


async def test_page_images_rerun_and_resolve_sources(
    extracted: str,
    app: FastAPI,
    client: AsyncClient,
    staff: dict[str, Any],
    session_factory: Sessions,
) -> None:
    image = await client.get(
        f"/api/v1/admin/pdf-documents/{extracted}/pages/1/image", headers=bearer(staff)
    )
    assert image.status_code == 200
    assert image.content.startswith(b"\x89PNG")
    assert (
        await client.get(
            f"/api/v1/admin/pdf-documents/{extracted}/pages/9/image", headers=bearer(staff)
        )
    ).status_code == 404
    assert await run_document(deps(app, session_factory), uuid.UUID(extracted)) == "skipped"
    alias = await client.post(
        "/api/v1/admin/exam-source-aliases",
        json={"alias": "DRDA", "exam_slug": "bssc", "stage_slug": "written"},
        headers=bearer(staff),
    )
    assert alias.status_code == 201
    resolved = await client.post(
        f"/api/v1/admin/pdf-documents/{extracted}/resolve-sources", headers=bearer(staff)
    )
    assert resolved.json() == {"questions": 6, "changed": 1}
    q5 = next(q for q in await questions(client, staff, extracted) if q["number"] == 5)
    assert (q5["exam_slug"], q5["paper_code"]) == ("bssc", "BSSC_2015_05_05")
    unknown = await questions(client, staff, extracted, issue="source_exam_unknown")
    assert unknown == []


async def test_ai_failure_never_stops_extraction(
    app: FastAPI, client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    doc_id = (await upload(client, staff, book())).json()["id"]
    outcome = await run_document(
        deps(app, session_factory, assistant=FakeAssistant(fail=True)), uuid.UUID(doc_id)
    )
    assert outcome == "completed"
    items = await questions(client, staff, doc_id)
    assert all("assist_unavailable" in q["issues"] for q in items)
    assert items[0]["stem"] == "Question 1 about the Buddh era?"  # the OCR reading, unchanged


async def test_a_run_stops_at_its_budget_and_resumes(
    app: FastAPI, client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    doc_id = uuid.UUID((await upload(client, staff, book())).json()["id"])
    ticks = iter([0.0, 0.0, 100.0])
    first = await run_document(
        deps(app, session_factory, time_budget_seconds=10), doc_id, clock=lambda: next(ticks, 100.0)
    )
    assert first == "partial"
    assert await run_document(deps(app, session_factory), doc_id) == "completed"
    async with session_factory() as session:
        doc = await session.get_one(PdfDocument, doc_id)
    assert (doc.status, doc.runs) == ("extracted", 2)


async def test_scanned_pages_are_laid_out_from_page_ocr(
    app: FastAPI, client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    scanned = make_pdf([[]], scanned={1})
    doc_id = (await upload(client, staff, scanned)).json()["id"]
    words = ocr_words(
        [
            (40, 80, "1. Who built Sanchi?"),
            (58, 96, "(1) Ashoka"),
            (58, 112, "(2) Kanishka"),
            (58, 128, "(3) Harsha"),
            (58, 144, "(4) Akbar"),
            (58, 160, "(BSSC Auditor Exam, 07.10.2012)"),
            (40, 190, "2. Next question here?"),
            (58, 206, "(1) a"),
            (58, 222, "(2) b"),
            (58, 238, "(3) c"),
            (58, 254, "(4) d"),
        ]
    )
    outcome = await run_document(
        deps(app, session_factory, ocr=ScriptedOcr(words), assistant=None), uuid.UUID(doc_id)
    )
    assert outcome == "completed"
    doc = (await client.get(f"/api/v1/admin/pdf-documents/{doc_id}", headers=bearer(staff))).json()
    assert doc["pages"][0]["layout_source"] == "ocr"
    items = await questions(client, staff, doc_id)
    assert [q["number"] for q in items] == [1, 2]
    assert items[0]["stem"] == "Who built Sanchi?"
    assert items[0]["options"]["A"] == "Ashoka"
    assert items[0]["paper_code"] == "BSSC_2012_10_07"
    assert "answer_missing" in items[0]["issues"]  # no key in this document


async def test_upload_validation(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any]
) -> None:
    not_pdf = await upload(client, staff, b"hello")
    assert not_pdf.json()["error"]["code"] == "invalid_pdf"
    paper_mode = await upload(client, staff, book(), mode="paper")
    assert paper_mode.json()["error"]["code"] == "invalid_settings"
    subject = await upload(client, staff, book(), subject="astrology")
    assert subject.json()["error"]["code"] == "subject_not_found"
    wrong_type = await client.post(
        "/api/v1/admin/pdf-documents",
        content=book(),
        params={"subject": "history"},
        headers={**bearer(staff), "Content-Type": "text/plain"},
    )
    assert wrong_type.json()["error"]["code"] == "unsupported_media_type"
    assert (await upload(client, student, book())).status_code == 403
    data = book()  # the same bytes twice (each generated PDF carries a fresh file id)
    first = await upload(client, staff, data)
    second = await upload(client, staff, data)
    assert second.json()["id"] == first.json()["id"]
    assert second.json()["deduplicated"] is True
