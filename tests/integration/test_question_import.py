"""JSON import: bilingual merge, idempotent re-import, per-record report, resume and leases,
and concurrent imports of overlapping files (plan Phase 2a exit criteria)."""

import asyncio
import json
import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.catalog.models import GENERAL_PRACTICE_EXAM_SLUG, Exam, Topic
from app.modules.questions.imports import RunSettings, run_import_job
from app.modules.questions.models import (
    ExamPaper,
    ImportStatus,
    Question,
    QuestionImportJob,
    QuestionTranslation,
)
from app.platform.outbox.models import OutboxEvent
from tests.helpers import bearer
from tests.question_helpers import (
    PAPER,
    bilingual,
    failed_items,
    import_records,
    pyq_record,
    run_job,
    upload,
    with_changes,
)

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")


async def _count(session_factory: Sessions, model: Any) -> int:
    async with session_factory() as session:
        return int(await session.scalar(select(func.count()).select_from(model)) or 0)


async def test_bilingual_records_merge_into_one_question(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    job = await import_records(client, staff, session_factory, bilingual(range(1, 4)))
    assert job["status"] == "completed"
    assert (job["total_records"], job["processed_records"]) == (6, 6)
    # Hindi record creates each question, the English one adds its translation.
    assert (job["created_count"], job["updated_count"], job["failed_count"]) == (3, 3, 0)
    assert await _count(session_factory, Question) == 3
    assert await _count(session_factory, QuestionTranslation) == 6

    async with session_factory() as session:
        question = await session.scalar(select(Question).where(Question.question_number == 1))
        assert question is not None
        paper = await session.get_one(ExamPaper, question.paper_id)
        languages = set(
            await session.scalars(
                select(QuestionTranslation.language).where(
                    QuestionTranslation.question_id == question.id
                )
            )
        )
    assert (paper.paper_code, paper.year, paper.status) == (PAPER, 2024, "draft")
    assert question.correct_options == ["D"]
    assert (question.status, question.source_type, question.year) == ("in_review", "PYQ", 2024)
    assert question.external_id == f"{PAPER.lower()}_1_hi"
    assert languages == {"hi", "en"}


async def test_importing_the_same_file_twice_changes_nothing(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    records = bilingual(range(1, 6))
    await import_records(client, staff, session_factory, records)
    async with session_factory() as session:
        before = (
            await session.execute(text("SELECT id, version, updated_at FROM questions"))
        ).all()

    again = await import_records(client, staff, session_factory, records)
    assert again["unchanged_count"] == 10
    assert again["created_count"] == again["updated_count"] == again["failed_count"] == 0
    async with session_factory() as session:
        after = (await session.execute(text("SELECT id, version, updated_at FROM questions"))).all()
    assert sorted(after) == sorted(before)  # not even a version bump
    assert await _count(session_factory, ExamPaper) == 1


async def test_a_double_clicked_upload_returns_the_running_job(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    records = bilingual(range(1, 3))
    first, second = await asyncio.gather(
        upload(client, staff, records), upload(client, staff, records)
    )
    assert {first.status_code, second.status_code} == {202}
    assert first.json()["id"] == second.json()["id"]
    assert sorted([first.json()["deduplicated"], second.json()["deduplicated"]]) == [False, True]
    assert await _count(session_factory, QuestionImportJob) == 1
    async with session_factory() as session:
        events = await session.scalar(
            select(func.count())
            .select_from(OutboxEvent)
            .where(OutboxEvent.event_type == "questions.import_requested")
        )
    assert events == 1


async def test_languages_that_disagree_fail_with_precise_errors(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    records = [
        pyq_record(1, language="hi"),
        pyq_record(1, language="en", answer="C"),  # different answer key
        pyq_record(2, language="hi"),
        pyq_record(2, language="en", difficulty="hard"),  # different classification
        pyq_record(3, language="hi"),
        with_changes(
            pyq_record(3, language="en"),
            content__options={"A": "Taxila", "B": "Ujjain", "C": "Mathura"},
            content__answer="A",
        ),
    ]
    records[5]["content"]["answer"] = "A"
    job = await import_records(client, staff, session_factory, records)
    assert (job["created_count"], job["failed_count"]) == (3, 3)
    failures = {
        item["record_index"]: item["error"] for item in await failed_items(client, staff, job["id"])
    }
    assert failures[1]["code"] == "answer_key_mismatch"
    assert failures[1]["details"] == {"stored": ["D"], "record": ["C"]}
    assert failures[3]["code"] == "metadata_mismatch"
    assert failures[3]["details"] == {"fields": ["difficulty"]}
    # Record 5 fails on its answer first (A exists in both, so the key check runs first).
    assert failures[5]["code"] in {"answer_key_mismatch", "option_keys_mismatch"}
    async with session_factory() as session:
        stored = await session.scalar(
            select(Question.correct_options).where(Question.question_number == 1)
        )
    assert stored == ["D"]  # the failed record changed nothing


async def test_option_sets_must_match_across_languages(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    english = with_changes(
        pyq_record(1, language="en"),
        content__options={
            "A": "Taxila",
            "B": "Ujjain",
            "C": "Mathura",
            "D": "Pataliputra",
            "E": "Rajgir",
        },
    )
    job = await import_records(
        client, staff, session_factory, [pyq_record(1, language="hi"), english]
    )
    [failure] = await failed_items(client, staff, job["id"])
    assert failure["error"]["code"] == "option_keys_mismatch"


async def test_unknown_references_fail_unless_taxonomy_creation_is_allowed(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    records = [
        pyq_record(1, topic="stone_age", subtopic=None, topic_name="Stone Age"),
        with_changes(pyq_record(2), metadata__exam_id="not_an_exam"),
        with_changes(pyq_record(3), metadata__exam_stage="tier_9"),
        pyq_record(4, subject="astrology", topic=None, subtopic=None),
    ]
    job = await import_records(client, staff, session_factory, records)
    codes = {
        i["record_index"]: i["error"]["code"] for i in await failed_items(client, staff, job["id"])
    }
    assert codes == {
        0: "unknown_topic",
        1: "unknown_exam",
        2: "unknown_stage",
        3: "unknown_subject",
    }

    retry = await import_records(
        client, staff, session_factory, [records[0]], create_missing_taxonomy=True
    )
    assert retry["created_count"] == 1
    async with session_factory() as session:
        topic = await session.scalar(select(Topic).where(Topic.slug == "stone-age"))
    assert topic is not None
    assert topic.name == "Stone Age"


async def test_records_with_no_known_exam_become_general_practice_questions(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    unknown = with_changes(
        pyq_record(1, topic=None, subtopic=None),
        metadata__exam_id="bihar-unknown",
        metadata__paper_id="UNKNOWN_NA",
    )
    unknown["question_id"] = "unk-1"
    blank = with_changes(pyq_record(2, topic=None, subtopic=None), metadata__exam_id="")
    blank["question_id"] = "unk-2"
    typo = with_changes(pyq_record(3), metadata__exam_id="ssc_cglx")  # a real-looking slug
    job = await import_records(client, staff, session_factory, [unknown, blank, typo])
    assert job["created_count"] == 2
    codes = {
        i["record_index"]: i["error"]["code"] for i in await failed_items(client, staff, job["id"])
    }
    assert codes == {2: "unknown_exam"}  # a typo is an error, never silently re-homed
    async with session_factory() as session:
        rows = (
            await session.execute(
                select(Question.source_type, Question.paper_id, Question.year, Exam.slug)
                .join(Exam, Exam.id == Question.exam_id)
                .where(Question.external_id.in_(["unk-1", "unk-2"]))
            )
        ).all()
        exam = await session.scalar(select(Exam).where(Exam.slug == GENERAL_PRACTICE_EXAM_SLUG))
    assert {tuple(r) for r in rows} == {("ADMIN_CREATED", None, None, GENERAL_PRACTICE_EXAM_SLUG)}
    assert exam is not None
    assert not exam.is_active

    again = await import_records(client, staff, session_factory, [unknown, blank])
    assert again["unchanged_count"] == 2


async def test_failure_summary_groups_records_by_cause(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    records = [
        with_changes(pyq_record(n), metadata__exam_id="not-a-real-exam") for n in (1, 2, 3)
    ] + [
        with_changes(pyq_record(4), metadata__exam_id="another-fake-exam"),
        pyq_record(5),
    ]
    job = await import_records(client, staff, session_factory, records)
    response = await client.get(
        f"/api/v1/admin/question-imports/{job['id']}/failure-summary", headers=bearer(staff)
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["failed_count"] == 4
    assert [(g["details"], g["count"]) for g in body["groups"]] == [
        ({"exam": "not-a-real-exam"}, 3),
        ({"exam": "another-fake-exam"}, 1),
    ]
    assert body["groups"][0]["sample_record_indexes"] == [0, 1, 2]
    missing = await client.get(
        f"/api/v1/admin/question-imports/{uuid.uuid4()}/failure-summary", headers=bearer(staff)
    )
    assert missing.status_code == 404


async def test_publish_option_publishes_classified_questions_only(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    records = [pyq_record(1), pyq_record(2, topic=None, subtopic=None)]
    job = await import_records(client, staff, session_factory, records, publish=True)
    assert job["created_count"] == 2
    async with session_factory() as session:
        statuses = dict(
            (await session.execute(select(Question.question_number, Question.status))).all()
        )
    assert statuses == {1: "published", 2: "in_review"}
    items = await client.get(
        f"/api/v1/admin/question-imports/{job['id']}/items", headers=bearer(staff)
    )
    warnings = {i["record_index"]: i["warnings"] for i in items.json()["items"]}
    assert {"code": "left_in_review_unclassified"} in warnings[1]


async def test_reimport_never_silently_edits_a_published_question(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    await import_records(client, staff, session_factory, [pyq_record(1)], publish=True)
    edited = with_changes(pyq_record(1), content__explanation="A new explanation.")
    job = await import_records(client, staff, session_factory, [edited])
    [failure] = await failed_items(client, staff, job["id"])
    assert failure["error"]["code"] == "published_question_changed"

    # Adding a missing language to a published question is allowed (it changes no answer).
    job = await import_records(client, staff, session_factory, [pyq_record(1, language="hi")])
    assert job["updated_count"] == 1


async def test_draft_questions_are_updated_by_a_corrected_file(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    await import_records(client, staff, session_factory, [pyq_record(1)])
    corrected = with_changes(
        pyq_record(1), metadata__difficulty="hard", content__explanation="Fixed."
    )
    job = await import_records(client, staff, session_factory, [corrected])
    assert job["updated_count"] == 1
    async with session_factory() as session:
        question = await session.scalar(select(Question))
        explanation = await session.scalar(select(QuestionTranslation.explanation))
    assert question is not None
    assert (question.difficulty, question.version) == ("hard", 2)
    assert explanation == "Fixed."


async def test_possible_duplicates_are_flagged_not_rejected(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    # The same question asked again in a later paper is legitimate; it is flagged for review.
    first = pyq_record(1)
    repeat = with_changes(
        pyq_record(1, paper="SSC_CGL_2025_T1_S1", year=2025),
        content__question=first["content"]["question"],
    )
    job = await import_records(client, staff, session_factory, [first, repeat])
    assert job["created_count"] == 2
    items = await client.get(
        f"/api/v1/admin/question-imports/{job['id']}/items", headers=bearer(staff)
    )
    codes = [w["code"] for w in items.json()["items"][1]["warnings"]]
    assert "possible_duplicate" in codes


async def test_an_import_resumes_where_it_stopped(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    created = await upload(client, staff, bilingual(range(1, 6)))
    job_id = uuid.UUID(created.json()["id"])
    ticks = iter([0.0, 0.0, 100.0])  # the budget runs out after the first batch

    outcome = await run_import_job(
        session_factory,
        job_id,
        RunSettings(batch_size=4, time_budget_seconds=10),
        clock=lambda: next(ticks, 100.0),
    )
    assert outcome == "partial"
    progress = await client.get(f"/api/v1/admin/question-imports/{job_id}", headers=bearer(staff))
    assert (progress.json()["status"], progress.json()["processed_records"]) == ("processing", 4)

    assert await run_job(session_factory, job_id) == "completed"
    done = await client.get(f"/api/v1/admin/question-imports/{job_id}", headers=bearer(staff))
    assert done.json()["processed_records"] == 10
    assert done.json()["runs"] == 2
    assert await _count(session_factory, Question) == 5


async def test_a_live_lease_blocks_a_second_runner_until_it_expires(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    created = await upload(client, staff, bilingual(range(1, 3)))
    job_id = uuid.UUID(created.json()["id"])
    async with session_factory() as session, session.begin():
        await session.execute(
            update(QuestionImportJob)
            .where(QuestionImportJob.id == job_id)
            .values(
                status=ImportStatus.PROCESSING,
                lease_token=uuid.uuid4(),
                locked_until=func.now() + text("interval '5 minutes'"),
            )
        )
    assert await run_job(session_factory, job_id) == "skipped"

    async with session_factory() as session, session.begin():  # the other worker died
        await session.execute(
            update(QuestionImportJob)
            .where(QuestionImportJob.id == job_id)
            .values(locked_until=func.now() - text("interval '1 second'"))
        )
    assert await run_job(session_factory, job_id) == "completed"
    assert await run_job(session_factory, job_id) == "skipped"  # already finished


async def test_concurrent_imports_of_overlapping_files_create_each_question_once(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    records = bilingual(range(1, 21))
    jobs = []
    for variant in (records, list(reversed(records)), records[::2] + records[1::2]):
        response = await upload(client, staff, variant)  # three different files
        assert response.status_code == 202
        jobs.append(response.json()["id"])

    outcomes = await asyncio.gather(*(run_job(session_factory, job_id) for job_id in jobs))
    assert outcomes == ["completed"] * 3
    assert await _count(session_factory, Question) == 20
    assert await _count(session_factory, QuestionTranslation) == 40
    assert await _count(session_factory, ExamPaper) == 1
    for job_id in jobs:
        job = (
            await client.get(f"/api/v1/admin/question-imports/{job_id}", headers=bearer(staff))
        ).json()
        assert job["failed_count"] == 0, await failed_items(client, staff, job_id)


@pytest.mark.parametrize(
    ("body", "status", "code"),
    [
        (b"{not json", 400, "invalid_json"),
        (b"[]", 400, "empty_import"),
        (b'{"records": []}', 400, "invalid_import_shape"),
        (b'"text"', 400, "invalid_import_shape"),
    ],
)
async def test_malformed_files_are_rejected_up_front(
    client: AsyncClient, staff: dict[str, Any], body: bytes, status: int, code: str
) -> None:
    response = await upload(client, staff, body)
    assert response.status_code == status
    assert response.json()["error"]["code"] == code


async def test_an_object_with_a_questions_array_is_accepted(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    body = json.dumps({"questions": [pyq_record(1)]}).encode()
    response = await upload(client, staff, body)
    assert response.status_code == 202
    assert response.json()["total_records"] == 1


async def test_upload_limits_and_content_type(
    app: Any, client: AsyncClient, staff: dict[str, Any]
) -> None:
    app.state.settings.QUESTION_IMPORT_MAX_BYTES = 2048
    try:
        big = json.dumps([pyq_record(n) for n in range(1, 20)]).encode()
        response = await upload(client, staff, big)
        assert response.status_code == 413
        assert response.json()["error"]["code"] == "file_too_large"
    finally:
        app.state.settings.QUESTION_IMPORT_MAX_BYTES = 25 * 1024 * 1024
    wrong_type = await client.post(
        "/api/v1/admin/question-imports",
        content=b"[]",
        headers={**bearer(staff), "Content-Type": "text/csv"},
    )
    assert wrong_type.json()["error"]["code"] == "unsupported_media_type"


async def test_imports_are_staff_only(
    client: AsyncClient, student: dict[str, Any], staff: dict[str, Any]
) -> None:
    assert (await upload(client, student, [pyq_record(1)])).status_code == 403
    assert (await client.get("/api/v1/admin/question-imports")).status_code == 401
    listing = await client.get("/api/v1/admin/question-imports", headers=bearer(staff))
    assert listing.status_code == 200


async def test_resume_queues_another_run_for_unfinished_jobs_only(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    created = await upload(client, staff, [pyq_record(1)])
    job_id = created.json()["id"]
    resumed = await client.post(
        f"/api/v1/admin/question-imports/{job_id}/resume", headers=bearer(staff)
    )
    assert resumed.status_code == 202
    await run_job(session_factory, job_id)
    finished = await client.post(
        f"/api/v1/admin/question-imports/{job_id}/resume", headers=bearer(staff)
    )
    assert finished.status_code == 409
    assert finished.json()["error"]["code"] == "import_finished"
