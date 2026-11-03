"""Recommendations against real PostgreSQL: practice-type advice from the mistake book and topic
mastery, the actions it points at, privacy, and the impression log."""

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.time import utcnow
from app.modules.analytics import mistakes
from app.modules.analytics.models import MistakeBookEntry, UserTopicMastery
from app.modules.catalog.models import Exam, Topic
from app.modules.identity.models import User
from app.modules.recommendations.cache import RecommendationCache
from app.modules.recommendations.models import RecommendationImpression
from tests.assessment_helpers import answers, build_test, give_test_series_access, start
from tests.helpers import bearer

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")


@pytest.fixture(autouse=True)
def no_cache(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests check the ranking and access rules while changing state between requests, with
    no events delivered, so they run with the cache off. Caching has its own test module."""
    monkeypatch.setattr(app.state.recommendations, "_cache", RecommendationCache(None))


URL = "/api/v1/recommendations?exam_slug=ssc-cgl"


@pytest.fixture
async def scene(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], session_factory: Sessions
) -> dict[str, Any]:
    await give_test_series_access(client, staff, student)
    test = await build_test(client, staff, session_factory)
    async with session_factory() as session:
        user_id = await session.scalar(
            select(User.id).where(User.email == student["user"]["email"])
        )
        topic = await session.scalar(select(Topic).where(Topic.slug == "mauryan-empire"))
    assert topic is not None
    return {
        "test_id": test["id"],
        "student": student,
        "staff": staff,
        "user_id": user_id,
        "topic": topic,
    }


async def make_weak(sessions: Sessions, scene: dict[str, Any]) -> None:
    """Mastery about 25 % on 8 weighted answers: weak, with enough evidence."""
    async with sessions() as session, session.begin():
        exam_id = await session.scalar(select(Exam.id).where(Exam.slug == "ssc-cgl"))
        topic = scene["topic"]
        session.add(
            UserTopicMastery(
                user_id=scene["user_id"],
                exam_id=exam_id,
                topic_id=topic.id,
                subject_id=topic.subject_id,
                weighted_right=Decimal("1"),
                weighted_total=Decimal("8"),
                attempted=8,
                correct=1,
                last_answered_at=utcnow(),
                half_life_days=Decimal(30),
            )
        )


async def make_due_mistake(client: AsyncClient, scene: dict[str, Any], sessions: Sessions) -> None:
    student = scene["student"]
    started = await start(client, student, scene["test_id"])
    await client.put(
        f"/api/v1/attempts/{started['attempt_id']}/answers",
        headers=bearer(student),
        json=answers(started, {1: "A", 2: "A"}),
    )
    await client.post(f"/api/v1/attempts/{started['attempt_id']}/submit", headers=bearer(student))
    async with sessions() as session, session.begin():
        await mistakes.apply_attempt(session, uuid.UUID(started["attempt_id"]))
        await session.execute(
            update(MistakeBookEntry).values(next_review_at=utcnow() - timedelta(days=1))
        )


async def impressions(sessions: Sessions) -> int:
    async with sessions() as session:
        return await session.scalar(select(func.count()).select_from(RecommendationImpression)) or 0


async def test_it_needs_login_a_known_exam_and_a_sane_limit(
    client: AsyncClient, student: dict[str, Any]
) -> None:
    assert (await client.get(URL)).status_code == 401
    missing = await client.get("/api/v1/recommendations?exam_slug=nope", headers=bearer(student))
    assert (missing.status_code, missing.json()["error"]["code"]) == (404, "exam_not_found")
    assert (await client.get(URL + "&limit=0", headers=bearer(student))).status_code == 422
    assert (await client.get(URL + "&limit=21", headers=bearer(student))).status_code == 422


async def test_a_student_with_no_history_is_pointed_at_where_to_start(
    client: AsyncClient, scene: dict[str, Any], session_factory: Sessions
) -> None:
    body = (await client.get(URL, headers=bearer(scene["student"]))).json()
    assert body["algorithm_version"] == 2
    codes = {i["reason_code"] for i in body["items"]}
    assert codes <= {"START_HERE", "NEXT_TEST"}  # no practice advice without any practice
    assert codes
    assert await impressions(session_factory) == len(body["items"])


async def test_revision_comes_first_then_the_weak_topic_each_with_a_usable_action(
    client: AsyncClient, scene: dict[str, Any], session_factory: Sessions
) -> None:
    student = scene["student"]
    await make_weak(session_factory, scene)
    await make_due_mistake(client, scene, session_factory)

    body = (await client.get(URL, headers=bearer(student))).json()
    first, second = body["items"][:2]  # content items (next test) rank below these two
    assert (first["reason_code"], second["reason_code"]) == ("REVISION_DUE", "LOW_MASTERY")
    assert Decimal(first["score"]) > Decimal(second["score"])
    assert first["facts"]["due_count"] == 2
    assert second["facts"]["topic_name"] == scene["topic"].name
    assert scene["topic"].name in second["title"]

    for item, path in (
        (first, "/analytics/practice/mistakes"),
        (second, "/ai/practice-tests"),
    ):
        action = item["action"]
        assert (action["method"], action["path"]) == ("POST", "/api/v1" + path)
        assert action["body"]["exam_slug"] == "ssc-cgl"
        assert action["requires_idempotency_key"] is True

    # The advice is actionable: the revision action really builds a test of those mistakes.
    action = first["action"]
    made = await client.post(
        action["path"],
        headers=bearer(student) | {"Idempotency-Key": "rec-1"},
        json=action["body"] | {"language": "bilingual"},
    )
    assert made.status_code == 201, made.text
    assert made.json()["selected"] == 2


async def test_a_hindi_student_gets_hindi_wording(
    client: AsyncClient, scene: dict[str, Any], session_factory: Sessions
) -> None:
    await make_due_mistake(client, scene, session_factory)
    async with session_factory() as session, session.begin():
        await session.execute(
            update(User).where(User.id == scene["user_id"]).values(preferred_language="hi")
        )
    item = (await client.get(URL, headers=bearer(scene["student"]))).json()["items"][0]
    assert any("ऀ" <= ch <= "ॿ" for ch in item["title"])
    assert item["action"]["body"]["language"] == "hi"


async def test_recommendations_are_private(
    client: AsyncClient, scene: dict[str, Any], session_factory: Sessions
) -> None:
    await make_weak(session_factory, scene)
    await make_due_mistake(client, scene, session_factory)
    codes = {
        i["reason_code"]
        for i in (await client.get(URL, headers=bearer(scene["staff"]))).json()["items"]
    }
    assert not codes & {"REVISION_DUE", "LOW_MASTERY"}  # none of the student's own advice


async def test_the_same_list_is_logged_once_and_a_changed_list_gets_a_new_batch(
    client: AsyncClient, scene: dict[str, Any], session_factory: Sessions
) -> None:
    student = scene["student"]
    await make_weak(session_factory, scene)
    first = (await client.get(URL, headers=bearer(student))).json()
    n_first = len(first["items"])
    assert n_first >= 2
    assert await impressions(session_factory) == n_first

    again = (await client.get(URL, headers=bearer(student))).json()
    assert again["batch_id"] == first["batch_id"]
    assert await impressions(session_factory) == n_first  # unchanged list: not logged again

    # Taking the test adds a revision item and retires the "start here" and "next test" items.
    await make_due_mistake(client, scene, session_factory)
    changed = (await client.get(URL, headers=bearer(student))).json()
    assert changed["batch_id"] != first["batch_id"]
    assert [i["reason_code"] for i in changed["items"]] == ["REVISION_DUE", "LOW_MASTERY"]
    assert await impressions(session_factory) == n_first + len(changed["items"])

    async with session_factory() as session:
        rows = (
            await session.scalars(
                select(RecommendationImpression)
                .where(RecommendationImpression.batch_id == uuid.UUID(changed["batch_id"]))
                .order_by(RecommendationImpression.position)
            )
        ).all()
    assert [r.reason_code for r in rows][:2] == ["REVISION_DUE", "LOW_MASTERY"]
    assert [r.position for r in rows] == list(range(len(rows)))
    assert all(r.outcome is None and r.algorithm_version == 2 for r in rows)
