"""Student-facing PYQs: public paper lists, study/practice views, free-preview access, keyset
pagination, the answer-leak guarantee, and question reports under concurrency."""

import asyncio
import uuid
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.ids import uuid7
from app.core.time import utcnow
from app.modules.identity.models import User, UserStatus
from app.modules.questions.models import Question
from app.modules.questions.schemas import (
    PracticeTranslationOut,
    QuestionPracticeOut,
    ReportCreateIn,
)
from app.platform.audit import AdminAuditLog
from tests.helpers import bearer
from tests.question_helpers import failed_items, import_records, pyq_record

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")

P2024, P2023, P2022 = "SSC_CGL_2024_T1_S1", "SSC_CGL_2023_T1_S1", "SSC_CGL_2022_T1_S1"
FORBIDDEN_BEFORE_SUBMIT = {"correct_options", "explanation", "answer", "correct_answer"}


def _paper(code: str, year: int, count: int) -> list[dict[str, Any]]:
    records = []
    for n in range(1, count + 1):
        history = n % 2 == 1
        kwargs: dict[str, Any] = (
            {"subject": "history", "topic": "mauryan_empire", "subtopic": "mauryan_capital"}
            if history
            else {"subject": "polity", "topic": "fundamental_rights", "subtopic": None}
        )
        for language in ("hi", "en"):
            records.append(pyq_record(n, language=language, paper=code, year=year, **kwargs))
    return records


@pytest.fixture
async def bank(
    seeded: None, client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> dict[str, Any]:
    """2024 (6 questions, paid), 2023 (4 questions, free preview), 2022 (draft paper), plus one
    unclassified 2024 question that stays in review."""
    records = _paper(P2024, 2024, 6) + _paper(P2023, 2023, 4) + _paper(P2022, 2022, 2)
    records.append(pyq_record(7, paper=P2024, topic=None, subtopic=None))
    records.append(  # English only: exercises the language fallback
        pyq_record(5, paper=P2023, year=2023, language="en")
    )
    job = await import_records(client, staff, session_factory, records, publish=True)
    assert job["failed_count"] == 0, [
        i["error"] for i in await failed_items(client, staff, job["id"])
    ][:3]
    for code in (P2024, P2023):
        published = await client.post(f"/api/v1/admin/papers/{code}/publish", headers=bearer(staff))
        assert published.status_code == 200, published.text
    free = await client.patch(
        f"/api/v1/admin/papers/{P2023}", json={"is_free_preview": True}, headers=bearer(staff)
    )
    assert free.status_code == 200
    return job


def _walk_keys(value: Any) -> set[str]:
    if isinstance(value, dict):
        keys = set(value)
        for child in value.values():
            keys |= _walk_keys(child)
        return keys
    if isinstance(value, list):
        return set().union(*(_walk_keys(child) for child in value)) if value else set()
    return set()


async def _all_pages(
    client: AsyncClient, url: str, headers: dict[str, str], **params: Any
) -> list[Any]:
    items: list[Any] = []
    cursor = None
    while True:
        response = await client.get(
            url, params={**params, **({"cursor": cursor} if cursor else {})}, headers=headers
        )
        assert response.status_code == 200, response.text
        body = response.json()
        items.extend(body["items"])
        if not body["has_more"]:
            assert body["next_cursor"] is None
            return items
        cursor = body["next_cursor"]


@pytest.mark.usefixtures("bank")
async def test_public_paper_list(client: AsyncClient) -> None:
    response = await client.get("/api/v1/exams/ssc-cgl/pyq/papers")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "public, max-age=60"
    papers = response.json()["items"]
    assert [p["paper_code"] for p in papers] == [P2024, P2023]  # the draft 2022 paper is hidden
    assert papers[0]["stage"] == {"slug": "tier-1", "name": "Tier 1"}
    assert papers[0]["total_questions"] == 6
    assert [p["is_free_preview"] for p in papers] == [False, True]

    paged = await _all_pages(client, "/api/v1/exams/ssc-cgl/pyq/papers", {}, limit=1)
    assert [p["paper_code"] for p in paged] == [P2024, P2023]
    only_2023 = await client.get("/api/v1/exams/ssc-cgl/pyq/papers", params={"year": 2023})
    assert [p["paper_code"] for p in only_2023.json()["items"]] == [P2023]
    tier_2 = await client.get("/api/v1/exams/ssc-cgl/pyq/papers", params={"stage": "tier-2"})
    assert tier_2.json()["items"] == []
    assert (await client.get("/api/v1/exams/nope/pyq/papers")).status_code == 404


@pytest.mark.usefixtures("bank")
async def test_public_paper_detail(client: AsyncClient) -> None:
    detail = await client.get(f"/api/v1/exams/ssc-cgl/pyq/papers/{P2024.lower()}")
    assert detail.status_code == 200
    assert detail.json()["published_questions"] == 6  # the in-review question isn't counted
    assert (await client.get(f"/api/v1/exams/ssc-cgl/pyq/papers/{P2022}")).status_code == 404
    other_exam = await client.get(f"/api/v1/exams/ssc-chsl/pyq/papers/{P2024}")
    assert other_exam.status_code == 404


@pytest.mark.usefixtures("bank")
async def test_paper_questions_need_a_sign_in_and_access(
    client: AsyncClient, student: dict[str, Any], staff: dict[str, Any]
) -> None:
    url = f"/api/v1/exams/ssc-cgl/pyq/papers/{P2024}/questions"
    assert (await client.get(url)).status_code == 401
    locked = await client.get(url, headers=bearer(student))
    assert locked.status_code == 403
    assert locked.json()["error"]["code"] == "entitlement_required"
    assert locked.json()["error"]["details"] == {"exam_slug": "ssc-cgl", "paper_code": P2024}

    full = await client.get(url, headers=bearer(staff))
    assert full.json()["access"] == "full"
    assert [q["question_number"] for q in full.json()["items"]] == [1, 2, 3, 4, 5, 6]

    free = await client.get(
        f"/api/v1/exams/ssc-cgl/pyq/papers/{P2023}/questions", headers=bearer(student)
    )
    assert free.status_code == 200
    body = free.json()
    assert (body["access"], body["view"]) == ("free_preview", "study")
    first = body["items"][0]
    assert first["correct_options"] == ["D"]
    assert first["subject"] == {"slug": "history", "name": "History"}
    assert first["topic"]["slug"] == "mauryan-empire"
    assert first["subtopic"]["slug"] == "mauryan-capital"
    assert [t["language"] for t in first["translations"]] == ["en", "hi"]
    assert first["translations"][0]["explanation"] == "Pataliputra was the Mauryan capital."


@pytest.mark.usefixtures("bank")
async def test_paper_questions_paginate_by_question_number(
    client: AsyncClient, staff: dict[str, Any]
) -> None:
    items = await _all_pages(
        client, f"/api/v1/exams/ssc-cgl/pyq/papers/{P2024}/questions", bearer(staff), limit=4
    )
    assert [q["question_number"] for q in items] == [1, 2, 3, 4, 5, 6]


@pytest.mark.usefixtures("bank")
async def test_topic_subject_and_year_wise_pyqs(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any]
) -> None:
    url = "/api/v1/exams/ssc-cgl/pyq/questions"
    topic = {"subject": "history", "topic": "mauryan-empire"}
    everything = await _all_pages(client, url, bearer(staff), limit=2, **topic)
    # 2024: q1, q3, q5 · 2023: q1, q3, q5 · the draft 2022 paper is excluded. Newest first.
    assert [(q["year"], q["paper_code"]) for q in everything] == [(2024, P2024)] * 3 + [
        (2023, P2023)
    ] * 3
    assert len({q["id"] for q in everything}) == 6
    ids_2024 = [q["id"] for q in everything if q["year"] == 2024]
    assert ids_2024 == sorted(ids_2024, reverse=True)

    preview = await client.get(url, params=topic, headers=bearer(student))
    assert preview.json()["access"] == "free_preview"
    assert {q["paper_code"] for q in preview.json()["items"]} == {P2023}

    polity = await _all_pages(client, url, bearer(staff), subject="polity")
    assert len(polity) == 5  # 2024: q2, q4, q6 · 2023: q2, q4
    in_2023 = await _all_pages(client, url, bearer(staff), year=2023)
    assert {q["question_number"] for q in in_2023} == {1, 2, 3, 4, 5}
    subtopic = await _all_pages(client, url, bearer(staff), subtopic="mauryan-capital", **topic)
    assert len(subtopic) == 6

    missing_subject = await client.get(
        url, params={"topic": "mauryan-empire"}, headers=bearer(staff)
    )
    assert missing_subject.json()["error"]["code"] == "subject_required"
    unknown = await client.get(
        url, params={"subject": "history", "topic": "no-such-topic"}, headers=bearer(staff)
    )
    assert unknown.status_code == 404


@pytest.mark.usefixtures("bank")
async def test_language_selection_falls_back_to_what_exists(
    client: AsyncClient, staff: dict[str, Any]
) -> None:
    url = f"/api/v1/exams/ssc-cgl/pyq/papers/{P2023}/questions"
    hindi = (await client.get(url, params={"lang": "hi"}, headers=bearer(staff))).json()["items"]
    by_number = {q["question_number"]: q for q in hindi}
    assert [t["language"] for t in by_number[1]["translations"]] == ["hi"]
    assert [t["language"] for t in by_number[5]["translations"]] == ["en"]  # English only


@pytest.mark.usefixtures("bank")
async def test_practice_view_never_contains_answers_or_explanations(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any]
) -> None:
    """The answer-leak test (plan §15.5): serialise every pre-submission response and fail on
    any answer or explanation field, at any depth."""
    responses = [
        await client.get(
            f"/api/v1/exams/ssc-cgl/pyq/papers/{P2024}/questions",
            params={"view": "practice"},
            headers=bearer(staff),
        ),
        await client.get(
            f"/api/v1/exams/ssc-cgl/pyq/papers/{P2023}/questions",
            params={"view": "practice", "lang": "hi"},
            headers=bearer(student),
        ),
        await client.get(
            "/api/v1/exams/ssc-cgl/pyq/questions",
            params={"view": "practice", "subject": "history"},
            headers=bearer(staff),
        ),
        await client.get(
            "/api/v1/exams/ssc-cgl/pyq/questions",
            params={"view": "practice", "year": 2023},
            headers=bearer(student),
        ),
    ]
    for response in responses:
        assert response.status_code == 200
        body = response.json()
        assert body["items"], "the leak check needs something to inspect"
        assert body["view"] == "practice"
        assert not _walk_keys(body) & FORBIDDEN_BEFORE_SUBMIT
        assert "Pataliputra was the Mauryan capital" not in response.text
    # Structural: the practice classes have no such fields to fill in the first place.
    fields = set(QuestionPracticeOut.model_fields) | set(PracticeTranslationOut.model_fields)
    assert not fields & FORBIDDEN_BEFORE_SUBMIT


async def test_unpublished_questions_and_papers_stay_hidden(
    bank: dict[str, Any], client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    async with session_factory() as session:
        question_id = await session.scalar(
            select(Question.id).where(Question.question_number == 1, Question.year == 2024)
        )
    retired = await client.post(
        f"/api/v1/admin/questions/{question_id}/status",
        json={"status": "retired"},
        headers=bearer(staff),
    )
    assert retired.status_code == 200
    items = await _all_pages(
        client, f"/api/v1/exams/ssc-cgl/pyq/papers/{P2024}/questions", bearer(staff)
    )
    assert 1 not in [q["question_number"] for q in items]

    await client.post(f"/api/v1/admin/papers/{P2023}/unpublish", headers=bearer(staff))
    years = await _all_pages(
        client, "/api/v1/exams/ssc-cgl/pyq/questions", bearer(staff), subject="history"
    )
    assert {q["year"] for q in years} == {2024}


async def test_reporting_a_question(
    bank: dict[str, Any], client: AsyncClient, student: dict[str, Any], session_factory: Sessions
) -> None:
    async with session_factory() as session:
        question_id = await session.scalar(
            select(Question.id).where(Question.status == "published").limit(1)
        )
    url = f"/api/v1/questions/{question_id}/report"
    first = await client.post(
        url, json={"reason": "wrong_answer", "details": "It's C."}, headers=bearer(student)
    )
    assert first.status_code == 200
    assert first.json()["created"] is True
    again = await client.post(url, json={"reason": "typo"}, headers=bearer(student))
    assert again.json() == {"report_id": None, "created": False}
    missing = await client.post(
        f"/api/v1/questions/{uuid.uuid4()}/report", json={"reason": "typo"}, headers=bearer(student)
    )
    assert missing.status_code == 404
    assert (
        await client.post(url, json={"reason": "spam"}, headers=bearer(student))
    ).status_code == 422


async def test_concurrent_reports_pull_a_question_into_review_exactly_once(
    bank: dict[str, Any], app: FastAPI, session_factory: Sessions
) -> None:
    async with session_factory() as session, session.begin():
        question_id = await session.scalar(
            select(Question.id).where(Question.status == "published").limit(1)
        )
        users = [
            User(
                id=uuid7(),
                email=f"reporter-{i}-{uuid.uuid4().hex[:6]}@example.com",
                full_name=f"Reporter {i}",
                status=UserStatus.ACTIVE,
                email_verified_at=utcnow(),
            )
            for i in range(12)
        ]
        session.add_all(users)
    assert question_id is not None

    service = app.state.questions
    results = await asyncio.gather(
        *(
            service.report_question(user, question_id, ReportCreateIn(reason="wrong_answer"))
            for user in users
        )
    )
    assert all(result.created for result in results)
    async with session_factory() as session:
        question = await session.get_one(Question, question_id)
        pulls = await session.scalar(
            select(func.count())
            .select_from(AdminAuditLog)
            .where(AdminAuditLog.action == "questions.pulled_for_review_after_reports")
        )
    assert question.report_count == 12
    assert question.status == "in_review"
    assert pulls == 1
