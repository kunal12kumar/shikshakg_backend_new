"""Adaptive practice against real PostgreSQL: it aims at the student's weak topics, serves overdue
mistakes first, explains itself, charges the shared AI quota once and stays private."""

import asyncio
import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.time import utcnow
from app.modules.analytics import mistakes
from app.modules.analytics.models import MistakeBookEntry, UserTopicMastery
from app.modules.catalog.models import Topic
from app.modules.identity.models import User
from tests.ai_helpers import make_question
from tests.assessment_helpers import answers, build_test, give_test_series_access, start
from tests.helpers import bearer

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")

URL = "/api/v1/analytics/practice/adaptive"
QUOTA = "/api/v1/ai/quota?exam_slug=ssc-cgl"


def post(client: AsyncClient, user: dict[str, Any], key: str | None = "k1", **body: Any) -> Any:
    headers = bearer(user) | ({"Idempotency-Key": key} if key else {})
    return client.post(URL, headers=headers, json={"exam_slug": "ssc-cgl", **body})


@pytest.fixture
async def scene(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], session_factory: Sessions
) -> dict[str, Any]:
    await give_test_series_access(client, staff, student)
    test = await build_test(client, staff, session_factory)  # 3 history + 3 polity PYQs
    async with session_factory() as session:
        user_id = await session.scalar(
            select(User.id).where(User.email == student["user"]["email"])
        )
        topics = {
            t.slug: t
            for t in await session.scalars(
                select(Topic).where(Topic.slug.in_(["mauryan-empire", "fundamental-rights"]))
            )
        }
    return {
        "test_id": test["id"],
        "student": student,
        "staff": staff,
        "user_id": user_id,
        "history": topics["mauryan-empire"],
        "polity": topics["fundamental-rights"],
    }


async def set_mastery(
    sessions: Sessions, scene: dict[str, Any], topic: Topic, *, right: str, total: str
) -> None:
    from app.modules.catalog.models import Exam

    async with sessions() as session, session.begin():
        exam_id = await session.scalar(select(Exam.id).where(Exam.slug == "ssc-cgl"))
        session.add(
            UserTopicMastery(
                user_id=scene["user_id"],
                exam_id=exam_id,
                topic_id=topic.id,
                subject_id=topic.subject_id,
                weighted_right=Decimal(right),
                weighted_total=Decimal(total),
                attempted=int(Decimal(total)),
                correct=int(Decimal(right)),
                last_answered_at=utcnow(),
                half_life_days=Decimal(30),
            )
        )


async def question_topics(sessions: Sessions, test_id: str) -> list[str]:
    from app.modules.assessments.models import TestQuestion
    from app.modules.questions.models import Question

    async with sessions() as session:
        rows = await session.execute(
            select(Topic.slug)
            .join(Question, Question.topic_id == Topic.id)
            .join(TestQuestion, TestQuestion.question_id == Question.id)
            .where(TestQuestion.test_id == uuid.UUID(test_id))
        )
    return [r[0] for r in rows.all()]


async def test_it_needs_login_a_key_a_known_exam_and_a_sensible_count(
    client: AsyncClient, scene: dict[str, Any]
) -> None:
    student = scene["student"]
    assert (await client.post(URL, json={"exam_slug": "ssc-cgl"})).status_code == 401
    no_key = await post(client, student, key=None)
    assert (no_key.status_code, no_key.json()["error"]["code"]) == (400, "idempotency_key_required")
    assert (await post(client, student, exam_slug="nope")).status_code == 404
    assert (await post(client, student, count=0)).status_code == 422
    too_many = await post(client, student, count=100)
    assert (too_many.status_code, too_many.json()["error"]["code"]) == (400, "count_too_large")


async def test_the_weakest_topic_gets_the_places_and_the_rest_fill_the_shortfall(
    client: AsyncClient, scene: dict[str, Any], session_factory: Sessions
) -> None:
    student = scene["student"]
    await set_mastery(session_factory, scene, scene["history"], right="1", total="5")  # weak
    await set_mastery(session_factory, scene, scene["polity"], right="9", total="10")  # strong

    response = await post(client, student, count=4, language="bilingual")
    assert response.status_code == 201, response.text
    body = response.json()
    assert (body["requested"], body["selected"], body["shortfall"], body["reused"]) == (
        4,
        4,
        0,
        False,
    )

    topics = await question_topics(session_factory, body["test_id"])
    assert topics.count("mauryan-empire") == 3  # all the history there is
    assert topics.count("fundamental-rights") == 1  # the shortfall spills to the next topic

    why = {t["topic_name"]: t for t in body["topics"]}
    history = next(t for t in body["topics"] if t["topic_id"] == str(scene["history"].id))
    polity = next(t for t in body["topics"] if t["topic_id"] == str(scene["polity"].id))
    assert Decimal(history["priority"]) > Decimal(polity["priority"])
    assert (history["level"], history["target_difficulty"]) == ("easy", "medium")
    assert (polity["level"], polity["target_difficulty"]) == ("hard", "hard")
    assert history["selected"] == 3
    assert why  # the rationale is returned, not just implied

    attempt = await start(client, student, body["test_id"])  # an ordinary owner test
    assert len(attempt["questions"]) == 4


async def test_overdue_mistakes_come_first_and_count_as_revision(
    client: AsyncClient, scene: dict[str, Any], session_factory: Sessions
) -> None:
    student = scene["student"]
    started = await start(client, student, scene["test_id"])
    await client.put(
        f"/api/v1/attempts/{started['attempt_id']}/answers",
        headers=bearer(student),
        json=answers(started, {1: "A"}),
    )
    await client.post(f"/api/v1/attempts/{started['attempt_id']}/submit", headers=bearer(student))
    async with session_factory() as session, session.begin():
        await mistakes.apply_attempt(session, uuid.UUID(started["attempt_id"]))
        await session.execute(
            update(MistakeBookEntry).values(next_review_at=utcnow() - timedelta(days=2))
        )
    wrong = next(q["question_id"] for q in started["questions"] if q["position"] == 1)

    body = (await post(client, student, count=4, language="bilingual")).json()
    assert body["due_included"] == 1
    again = await start(client, student, body["test_id"])
    assert wrong in {q["question_id"] for q in again["questions"]}


async def test_a_retry_returns_the_same_test_and_charges_the_quota_once(
    client: AsyncClient, scene: dict[str, Any]
) -> None:
    student = scene["student"]
    before = (await client.get(QUOTA, headers=bearer(student))).json()["used"]
    responses = await asyncio.gather(
        *(post(client, student, key="same", count=3, language="bilingual") for _ in range(6))
    )
    assert {r.status_code for r in responses} <= {200, 201}
    assert len({r.json()["test_id"] for r in responses}) == 1
    assert [r.status_code for r in responses].count(201) == 1
    after = (await client.get(QUOTA, headers=bearer(student))).json()["used"]
    assert after == before + 1


async def test_a_new_key_is_a_new_test_and_a_second_charge(
    client: AsyncClient, scene: dict[str, Any]
) -> None:
    student = scene["student"]
    first = (await post(client, student, key="a", count=2, language="bilingual")).json()
    second = (await post(client, student, key="b", count=2, language="bilingual")).json()
    assert first["test_id"] != second["test_id"]
    assert (await client.get(QUOTA, headers=bearer(student))).json()["used"] == 2


async def test_the_test_is_private_to_its_owner(client: AsyncClient, scene: dict[str, Any]) -> None:
    body = (await post(client, scene["student"], count=2, language="bilingual")).json()
    stolen = await client.post(
        f"/api/v1/tests/{body['test_id']}/attempts", headers=bearer(scene["staff"])
    )
    assert stolen.status_code == 404


async def test_an_exhausted_free_quota_is_a_429_and_a_failed_search_is_not_charged(
    client: AsyncClient, student: dict[str, Any], session_factory: Sessions
) -> None:
    # No questions at all: nothing is found, so nothing is charged (the debit rolls back).
    empty = await post(client, student, key="e", count=1, language="hi")
    assert (empty.status_code, empty.json()["error"]["code"]) == (404, "no_questions_available")
    assert (await client.get(QUOTA, headers=bearer(student))).json()["used"] == 0

    for i in range(5):
        async with session_factory() as session, session.begin():
            await make_question(session, translations={"hi": f"गुप्त काल प्रश्न संख्या {i}"})
    async with session_factory() as session:
        user_id = await session.scalar(
            select(User.id).where(User.email == student["user"]["email"])
        )
        topic = await session.scalar(select(Topic).where(Topic.slug == "mauryan-empire"))
    assert topic is not None
    await set_mastery(session_factory, {"user_id": user_id}, topic, right="1", total="5")

    for i in range(3):  # placeholder policy: 3 free requests a month
        ok = await post(client, student, key=f"r{i}", count=1, language="hi")
        assert ok.status_code == 201, ok.text
    refused = await post(client, student, key="r3", count=1, language="hi")
    assert refused.status_code == 429
    assert refused.json()["error"]["code"] == "ai_quota_exceeded"
