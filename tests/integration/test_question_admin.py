"""Admin question tools (editor, review workflow, papers, reports) and the invariants PostgreSQL
enforces on its own, independently of the service layer."""

import asyncio
import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.questions.models import ExamPaper, Question
from app.platform.audit import AdminAuditLog
from tests.helpers import bearer

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")
PAPER = "SSC_CGL_2021_T1_S2"


def _translation(language: str = "en", keys: str = "ABCD", **extra: Any) -> dict[str, Any]:
    return {
        "language": language,
        "stem": f"Who wrote the Arthashastra? ({language})",
        "options": {key: f"Option {key} ({language})" for key in keys},
        **extra,
    }


def _question(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "source_type": "PYQ",
        "exam_slug": "ssc-cgl",
        "paper_code": PAPER,
        "question_number": 1,
        "subject_slug": "history",
        "topic_slug": "mauryan-empire",
        "difficulty": "medium",
        "question_type": "direct_fact",
        "correct_options": ["B"],
        "translations": [_translation("en", explanation="Kautilya."), _translation("hi")],
    }
    body.update(overrides)
    return body


@pytest.fixture
async def paper(seeded: None, client: AsyncClient, staff: dict[str, Any]) -> dict[str, Any]:
    response = await client.post(
        "/api/v1/admin/papers",
        json={
            "exam_slug": "ssc-cgl",
            "stage_slug": "tier-1",
            "paper_code": PAPER.lower(),
            "year": 2021,
            "exam_date": "2021-08-14",
            "shift": "Shift 2",
            "title": "SSC CGL 2021 Tier 1 (14 Aug, Shift 2)",
            "duration_seconds": 3600,
            "marking": {"correct": 2, "wrong": -0.5},
        },
        headers=bearer(staff),
    )
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


async def _create(client: AsyncClient, staff: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    response = await client.post(
        "/api/v1/admin/questions", json=_question(**overrides), headers=bearer(staff)
    )
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


async def _status(client: AsyncClient, staff: dict[str, Any], question_id: str, status: str) -> Any:
    return await client.post(
        f"/api/v1/admin/questions/{question_id}/status",
        json={"status": status},
        headers=bearer(staff),
    )


async def test_papers_are_created_normalised_and_unique(
    paper: dict[str, Any], client: AsyncClient, staff: dict[str, Any], student: dict[str, Any]
) -> None:
    assert paper["paper_code"] == PAPER
    assert (paper["status"], paper["stage"]["slug"], paper["question_counts"]) == (
        "draft",
        "tier-1",
        {},
    )
    duplicate = await client.post(
        "/api/v1/admin/papers",
        json={
            "exam_slug": "ssc-cgl",
            "stage_slug": "tier-1",
            "paper_code": PAPER,
            "year": 2021,
            "title": "Again",
        },
        headers=bearer(staff),
    )
    assert duplicate.status_code == 409
    assert (
        await client.get("/api/v1/admin/papers?exam=ssc-cgl", headers=bearer(student))
    ).status_code == 403
    listed = await client.get(
        "/api/v1/admin/papers", params={"exam": "ssc-cgl"}, headers=bearer(staff)
    )
    assert [p["paper_code"] for p in listed.json()["items"]] == [PAPER]


@pytest.mark.usefixtures("paper")
async def test_create_and_read_a_question(client: AsyncClient, staff: dict[str, Any]) -> None:
    created = await _create(client, staff)
    assert (created["status"], created["version"], created["year"]) == ("draft", 1, 2021)
    assert (created["paper_code"], created["stage_slug"]) == (PAPER, "tier-1")
    assert created["correct_options"] == ["B"]
    assert [t["language"] for t in created["translations"]] == ["en", "hi"]
    fetched = await client.get(f"/api/v1/admin/questions/{created['id']}", headers=bearer(staff))
    assert fetched.json()["translations"][0]["explanation"] == "Kautilya."

    duplicate = await client.post(
        "/api/v1/admin/questions", json=_question(), headers=bearer(staff)
    )
    assert duplicate.status_code == 409  # same paper and question number
    admin_made = await _create(
        client,
        staff,
        source_type="ADMIN_CREATED",
        paper_code=None,
        question_number=None,
        external_id="history-practice-1",
    )
    assert (admin_made["paper_code"], admin_made["year"]) == (None, None)


@pytest.mark.usefixtures("paper")
@pytest.mark.parametrize(
    ("overrides", "status", "code"),
    [
        (
            {"translations": [_translation("en"), _translation("hi", keys="ABC")]},
            400,
            "option_keys_mismatch",
        ),
        ({"correct_options": ["E"]}, 400, "answer_not_in_options"),
        ({"correct_options": ["A", "B"]}, 400, "answer_pattern_mismatch"),
        ({"translations": [_translation("en"), _translation("en")]}, 400, "duplicate_language"),
        ({"paper_code": None}, 400, "pyq_fields_missing"),
        ({"exam_slug": "ssc-chsl"}, 400, "paper_mismatch"),
        ({"topic_slug": "fundamental-rights"}, 404, "topic_not_found"),
        ({"source_type": "ADMIN_CREATED"}, 400, "paper_only_for_pyq"),
        ({"paper_code": "NO_SUCH_PAPER"}, 404, "paper_not_found"),
        ({"correct_options": ["Z"]}, 422, "validation_error"),
    ],
)
async def test_invalid_questions_are_rejected(
    client: AsyncClient, staff: dict[str, Any], overrides: dict[str, Any], status: int, code: str
) -> None:
    response = await client.post(
        "/api/v1/admin/questions", json=_question(**overrides), headers=bearer(staff)
    )
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code


@pytest.mark.usefixtures("paper")
async def test_editing_uses_optimistic_concurrency(
    client: AsyncClient, staff: dict[str, Any]
) -> None:
    question = await _create(client, staff)
    url = f"/api/v1/admin/questions/{question['id']}"
    edited = await client.patch(
        url, json={"expected_version": 1, "correct_options": ["C"]}, headers=bearer(staff)
    )
    assert edited.status_code == 200
    assert (edited.json()["correct_options"], edited.json()["version"]) == (["C"], 2)
    stale = await client.patch(
        url, json={"expected_version": 1, "difficulty": "hard"}, headers=bearer(staff)
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "stale_version"
    assert stale.json()["error"]["details"] == {"current_version": 2}

    # Two editors saving at the same moment: exactly one wins.
    racing = await asyncio.gather(
        *(
            client.patch(url, json={"expected_version": 2, "difficulty": d}, headers=bearer(staff))
            for d in ("easy", "hard")
        )
    )
    assert sorted(r.status_code for r in racing) == [200, 409]


@pytest.mark.usefixtures("paper")
async def test_editing_classification_and_translations(
    client: AsyncClient, staff: dict[str, Any]
) -> None:
    question = await _create(client, staff, subtopic_slug="mauryan-capital")
    url = f"/api/v1/admin/questions/{question['id']}"

    same_subject = await client.patch(
        url, json={"expected_version": 1, "difficulty": "easy"}, headers=bearer(staff)
    )
    assert same_subject.json()["subtopic"]["slug"] == "mauryan-capital"  # untouched

    moved = await client.patch(
        url,
        json={"expected_version": 2, "subject_slug": "polity", "topic_slug": "fundamental-rights"},
        headers=bearer(staff),
    )
    assert moved.status_code == 200, moved.text
    body = moved.json()
    assert (body["subject"]["slug"], body["topic"]["slug"], body["subtopic"]) == (
        "polity",
        "fundamental-rights",
        None,  # the old subtopic belonged to the old topic
    )

    retranslated = await client.patch(
        url,
        json={
            "expected_version": 3,
            "translations": [_translation("en", explanation="Updated.")],
            "remove_languages": ["hi"],
        },
        headers=bearer(staff),
    )
    assert [t["language"] for t in retranslated.json()["translations"]] == ["en"]
    assert retranslated.json()["translations"][0]["explanation"] == "Updated."

    nothing_left = await client.patch(
        url, json={"expected_version": 4, "remove_languages": ["en"]}, headers=bearer(staff)
    )
    assert nothing_left.json()["error"]["code"] == "translation_required"
    mismatch = await client.patch(
        url,
        json={"expected_version": 4, "translations": [_translation("hi", keys="ABC")]},
        headers=bearer(staff),
    )
    assert mismatch.json()["error"]["code"] == "option_keys_mismatch"
    wrong_answer = await client.patch(
        url, json={"expected_version": 4, "correct_options": ["E"]}, headers=bearer(staff)
    )
    assert wrong_answer.json()["error"]["code"] == "answer_not_in_options"


@pytest.mark.usefixtures("paper")
async def test_review_workflow_transitions(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    question = await _create(client, staff, topic_slug=None)
    qid = question["id"]
    not_ready = await _status(client, staff, qid, "published")
    assert not_ready.status_code == 409
    assert not_ready.json()["error"]["code"] == "not_publishable"
    invalid = await _status(client, staff, qid, "retired")
    assert invalid.json()["error"]["code"] == "invalid_transition"

    await client.patch(
        f"/api/v1/admin/questions/{qid}",
        json={"expected_version": 1, "topic_slug": "mauryan-empire"},
        headers=bearer(staff),
    )
    assert (await _status(client, staff, qid, "in_review")).json()["status"] == "in_review"
    queue = await client.get(
        "/api/v1/admin/questions", params={"status": "in_review"}, headers=bearer(staff)
    )
    assert [q["id"] for q in queue.json()["items"]] == [qid]
    published = await _status(client, staff, qid, "published")
    assert published.status_code == 200
    first_published_at = published.json()["published_at"]
    assert (await _status(client, staff, qid, "retired")).json()["status"] == "retired"
    restored = await _status(client, staff, qid, "published")
    assert restored.json()["published_at"] == first_published_at  # original date is kept

    async with session_factory() as session:
        actions = list(
            await session.scalars(
                select(AdminAuditLog.action)
                .where(AdminAuditLog.entity_id == qid)
                .order_by(AdminAuditLog.id)
            )
        )
    assert actions == [
        "questions.question_created",
        "questions.question_updated",
        *["questions.status_changed"] * 4,
    ]


@pytest.mark.usefixtures("paper")
async def test_bulk_status_changes_only_eligible_questions(
    client: AsyncClient, staff: dict[str, Any]
) -> None:
    ready = [(await _create(client, staff, question_number=n))["id"] for n in (1, 2, 3)]
    unclassified = (await _create(client, staff, question_number=4, topic_slug=None))["id"]
    response = await client.post(
        "/api/v1/admin/questions/bulk-status",
        json={"ids": [*ready, unclassified, str(uuid.uuid4())], "status": "published"},
        headers=bearer(staff),
    )
    assert response.status_code == 200
    assert response.json()["changed"] == ready
    assert len(response.json()["unchanged"]) == 2


async def test_papers_publish_only_with_published_questions(
    paper: dict[str, Any], client: AsyncClient, staff: dict[str, Any]
) -> None:
    empty = await client.post(f"/api/v1/admin/papers/{PAPER}/publish", headers=bearer(staff))
    assert empty.json()["error"]["code"] == "paper_has_no_published_questions"
    question = await _create(client, staff)
    await _status(client, staff, question["id"], "published")
    published = await client.post(f"/api/v1/admin/papers/{PAPER}/publish", headers=bearer(staff))
    assert published.status_code == 200
    body = published.json()
    assert (body["status"], body["total_questions"], body["question_counts"]) == (
        "published",
        1,
        {"published": 1},
    )
    unpublished = await client.post(
        f"/api/v1/admin/papers/{PAPER}/unpublish", headers=bearer(staff)
    )
    assert (unpublished.json()["status"], unpublished.json()["published_at"]) == ("draft", None)


@pytest.mark.usefixtures("paper")
async def test_report_queue_and_resolution(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any]
) -> None:
    question = await _create(client, staff)
    await _status(client, staff, question["id"], "published")
    await client.post(
        f"/api/v1/questions/{question['id']}/report",
        json={"reason": "wrong_answer"},
        headers=bearer(student),
    )
    queue = await client.get("/api/v1/admin/question-reports", headers=bearer(staff))
    [report] = queue.json()["items"]
    assert (report["question_id"], report["reason"], report["status"]) == (
        question["id"],
        "wrong_answer",
        "open",
    )
    url = f"/api/v1/admin/question-reports/{report['id']}/resolve"
    resolved = await client.post(
        url, json={"status": "resolved", "note": "Key fixed."}, headers=bearer(staff)
    )
    assert resolved.json()["status"] == "resolved"
    again = await client.post(url, json={"status": "dismissed"}, headers=bearer(staff))
    assert again.json()["error"]["code"] == "report_closed"
    empty = await client.get("/api/v1/admin/question-reports", headers=bearer(staff))
    assert empty.json()["items"] == []
    missing = await client.post(
        f"/api/v1/admin/question-reports/{uuid.uuid4()}/resolve",
        json={"status": "resolved"},
        headers=bearer(staff),
    )
    assert missing.status_code == 404


# ── invariants enforced by PostgreSQL itself ─────────────────────────────────────────────────


async def _raw_update(session_factory: Sessions, sql: str, **params: Any) -> None:
    async with session_factory() as session, session.begin():
        await session.execute(text(sql), params)


@pytest.mark.usefixtures("paper")
@pytest.mark.parametrize(
    ("sql", "constraint"),
    [
        (
            "UPDATE questions SET topic_id = NULL, status = 'published', published_at = now()",
            "ck_questions_published_classified",
        ),
        (
            "UPDATE questions SET correct_options = ARRAY['A','B']",
            "ck_questions_single_correct_has_one_answer",
        ),
        ("UPDATE questions SET correct_options = ARRAY['Z']", "ck_questions_correct_options_valid"),
        (
            "UPDATE questions SET paper_id = NULL, paper_is_partial = NULL",
            "ck_questions_pyq_fields",
        ),
        ("UPDATE questions SET paper_is_partial = NULL", "ck_questions_paper_flag_with_paper"),
        ("UPDATE questions SET question_number = NULL", "ck_questions_number_unless_partial"),
        ("UPDATE questions SET year = 2020", "fk_questions_paper_exam_papers"),
        (
            "UPDATE questions SET exam_id = (SELECT id FROM exams WHERE slug = 'ssc-chsl')",
            "fk_questions_stage_exam_exam_stages",
        ),
        (
            "UPDATE questions SET topic_id = (SELECT id FROM topics WHERE slug = 'fundamental-rights')",
            "fk_questions_topic_subject_topics",
        ),
        (
            "UPDATE question_translations SET options = '[]'::jsonb",
            "ck_question_translations_options_is_object",
        ),
    ],
)
async def test_the_database_rejects_inconsistent_questions(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions, sql: str, constraint: str
) -> None:
    await _create(client, staff, subtopic_slug=None)
    with pytest.raises(IntegrityError, match=constraint):
        await _raw_update(session_factory, sql)


async def test_changing_a_paper_cascades_to_its_questions(
    paper: dict[str, Any], client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    question = await _create(client, staff)
    async with session_factory() as session, session.begin():
        await session.execute(
            update(ExamPaper).where(ExamPaper.paper_code == PAPER).values(year=2020)
        )
    async with session_factory() as session:
        year = await session.scalar(
            select(Question.year).where(Question.id == uuid.UUID(question["id"]))
        )
    assert year == 2020


async def test_a_topic_with_questions_cannot_be_deleted(
    paper: dict[str, Any], client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    topic = await client.post(
        "/api/v1/admin/subjects/history/topics",
        json={"slug": "stone-age", "name": "Stone Age"},
        headers=bearer(staff),
    )
    assert topic.status_code == 201, topic.text
    await _create(client, staff, topic_slug="stone-age", subtopic_slug=None)
    with pytest.raises(IntegrityError, match="fk_questions_topic_subject_topics"):
        await _raw_update(session_factory, "DELETE FROM topics WHERE slug = 'stone-age'")
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Question)) == 1
