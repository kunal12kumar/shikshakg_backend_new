"""Phase 9 hardening against real PostgreSQL: an Idempotency-Key cannot be replayed against another
exam, and the readiness snapshot and task ticks hold up under simultaneous requests."""

import asyncio
import uuid
from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.time import utcnow
from app.modules.ai.quota import IST
from app.modules.analytics import mistakes
from app.modules.catalog.models import Exam
from app.modules.readiness.models import ReadinessSnapshot
from tests.ai_helpers import make_question
from tests.assessment_helpers import answers, build_test, give_test_series_access, start
from tests.helpers import bearer

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")


@pytest.fixture
async def other_exam(session_factory: Sessions) -> str:
    async with session_factory() as session:
        slug = await session.scalar(
            select(Exam.slug).where(Exam.slug != "ssc-cgl").order_by(Exam.slug)
        )
    assert slug
    return str(slug)


def exam_date(days: int = 30) -> str:
    return (utcnow().astimezone(IST).date() + timedelta(days=days)).isoformat()


async def error_code(response: Any) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["code"]


async def test_a_study_plan_key_cannot_be_replayed_against_another_exam(
    client: AsyncClient, student: dict[str, Any], other_exam: str
) -> None:
    headers = bearer(student) | {"Idempotency-Key": "plan-key"}
    first = await client.post(
        "/api/v1/study-plans",
        headers=headers,
        json={"exam_slug": "ssc-cgl", "exam_date": exam_date()},
    )
    assert first.status_code == 201, first.text
    clash = await client.post(
        "/api/v1/study-plans",
        headers=headers,
        json={"exam_slug": other_exam, "exam_date": exam_date()},
    )
    assert await error_code(clash) == (409, "idempotency_key_reused")
    again = await client.post(
        "/api/v1/study-plans",
        headers=headers,
        json={"exam_slug": "ssc-cgl", "exam_date": exam_date()},
    )
    assert (again.status_code, again.json()["plan_id"]) == (
        200,
        first.json()["plan_id"],
    )  # same exam: still a replay


async def test_an_adaptive_practice_key_cannot_be_replayed_against_another_exam(
    client: AsyncClient, student: dict[str, Any], session_factory: Sessions, other_exam: str
) -> None:
    for i in range(3):
        async with session_factory() as session, session.begin():
            await make_question(
                session, translations={"hi": f"गुप्त काल प्रश्न {i} {uuid.uuid4().hex[:5]}"}
            )
    headers = bearer(student) | {"Idempotency-Key": "adaptive-key"}
    body = {"exam_slug": "ssc-cgl", "count": 2, "language": "hi"}
    first = await client.post("/api/v1/analytics/practice/adaptive", headers=headers, json=body)
    assert first.status_code == 201, first.text
    clash = await client.post(
        "/api/v1/analytics/practice/adaptive",
        headers=headers,
        json=body | {"exam_slug": other_exam},
    )
    assert await error_code(clash) == (409, "idempotency_key_reused")
    again = await client.post("/api/v1/analytics/practice/adaptive", headers=headers, json=body)
    assert (again.status_code, again.json()["test_id"]) == (200, first.json()["test_id"])


async def test_a_mistake_practice_key_cannot_be_replayed_against_another_exam(
    client: AsyncClient,
    staff: dict[str, Any],
    student: dict[str, Any],
    session_factory: Sessions,
    other_exam: str,
) -> None:
    await give_test_series_access(client, staff, student)
    test = await build_test(client, staff, session_factory)
    started = await start(client, student, test["id"])
    await client.put(
        f"/api/v1/attempts/{started['attempt_id']}/answers",
        headers=bearer(student),
        json=answers(started, {1: "A", 2: "A"}),
    )
    await client.post(f"/api/v1/attempts/{started['attempt_id']}/submit", headers=bearer(student))
    async with session_factory() as session, session.begin():
        await mistakes.apply_attempt(session, uuid.UUID(started["attempt_id"]))

    headers = bearer(student) | {"Idempotency-Key": "mistake-key"}
    body = {"exam_slug": "ssc-cgl", "language": "bilingual"}
    first = await client.post("/api/v1/analytics/practice/mistakes", headers=headers, json=body)
    assert first.status_code == 201, first.text
    clash = await client.post(
        "/api/v1/analytics/practice/mistakes",
        headers=headers,
        json=body | {"exam_slug": other_exam},
    )
    assert await error_code(clash) == (409, "idempotency_key_reused")


async def test_simultaneous_readiness_requests_share_one_snapshot(
    client: AsyncClient, student: dict[str, Any], session_factory: Sessions
) -> None:
    responses = await asyncio.gather(
        *(
            client.get("/api/v1/readiness?exam_slug=ssc-cgl", headers=bearer(student))
            for _ in range(8)
        )
    )
    assert all(r.status_code == 200 for r in responses)
    assert len({r.json()["snapshot_id"] for r in responses}) == 1
    async with session_factory() as session:
        count = await session.scalar(select(func.count()).select_from(ReadinessSnapshot))
    assert count == 1  # the unique day-key and the upsert made the race harmless


async def test_ticking_the_same_task_many_times_at_once_is_safe_and_idempotent(
    client: AsyncClient, student: dict[str, Any]
) -> None:
    plan = (
        await client.post(
            "/api/v1/study-plans",
            headers=bearer(student) | {"Idempotency-Key": "tick-race"},
            json={"exam_slug": "ssc-cgl", "exam_date": exam_date()},
        )
    ).json()
    key = plan["days"][0]["tasks"][0]["key"]
    url = f"/api/v1/study-plans/{plan['plan_id']}/tasks/{key}"

    done = await asyncio.gather(
        *(client.put(url, headers=bearer(student), json={"done": True}) for _ in range(10))
    )
    assert all(r.status_code == 200 for r in done)
    assert {r.json()["progress"]["done_tasks"] for r in done} == {1}

    mixed = await asyncio.gather(
        *(client.put(url, headers=bearer(student), json={"done": i % 2 == 0}) for i in range(10))
    )
    assert all(r.status_code == 200 for r in mixed)  # no 500s, whatever order they landed in
    final = (
        await client.get(f"/api/v1/study-plans/{plan['plan_id']}", headers=bearer(student))
    ).json()
    assert final["progress"]["done_tasks"] in (0, 1)
    assert final["days"][0]["tasks"][0]["done"] is (final["progress"]["done_tasks"] == 1)
