"""Topic mastery against real PostgreSQL: built by the consumer's function, rebuilt identically
from nothing, private to the student, and served weakest first."""

import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.analytics.mastery import MasteryParams, apply_attempt
from app.modules.analytics.models import UserTopicMastery
from tests.assessment_helpers import CORRECT, answers, build_test, give_test_series_access, start
from tests.helpers import bearer

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")

PARAMS = MasteryParams()
URL = "/api/v1/analytics/mastery?exam_slug=ssc-cgl"


async def submit(
    client: AsyncClient, user: dict[str, Any], test_id: str, picks: dict[int, str]
) -> uuid.UUID:
    started = await start(client, user, test_id)
    await client.put(
        f"/api/v1/attempts/{started['attempt_id']}/answers",
        headers=bearer(user),
        json=answers(started, picks),
    )
    done = await client.post(
        f"/api/v1/attempts/{started['attempt_id']}/submit", headers=bearer(user)
    )
    assert done.status_code == 200, done.text
    return uuid.UUID(started["attempt_id"])


async def apply(sessions: Sessions, attempt_id: uuid.UUID) -> int:
    async with sessions() as session, session.begin():
        return await apply_attempt(session, attempt_id, PARAMS)


async def table(sessions: Sessions) -> dict[tuple[Any, ...], tuple[Any, ...]]:
    async with sessions() as session:
        rows = (await session.scalars(select(UserTopicMastery))).all()
    return {
        (r.user_id, r.topic_id): (
            r.weighted_right,
            r.weighted_total,
            r.attempted,
            r.correct,
            r.last_answered_at,
        )
        for r in rows
    }


@pytest.fixture
async def scene(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], session_factory: Sessions
) -> dict[str, Any]:
    await give_test_series_access(client, staff, student)
    test = await build_test(client, staff, session_factory)
    return {"test_id": test["id"], "student": student, "staff": staff}


async def test_an_attempt_builds_evidence_per_topic(
    client: AsyncClient, scene: dict[str, Any], session_factory: Sessions
) -> None:
    # Odd positions are History (mauryan_empire), even are Polity (fundamental_rights).
    attempt_id = await submit(
        client, scene["student"], scene["test_id"], {1: CORRECT, 2: "A", 3: CORRECT, 4: "A", 5: ""}
    )
    assert await apply(session_factory, attempt_id) == 2  # position 5 was skipped; still 2 topics
    rows = list((await table(session_factory)).values())
    assert sorted((r[2], r[3]) for r in rows) == [(2, 0), (2, 2)]  # attempted, correct per topic


async def test_replaying_out_of_order_rebuilds_the_same_table(
    client: AsyncClient, scene: dict[str, Any], session_factory: Sessions
) -> None:
    attempts = [
        await submit(client, scene["student"], scene["test_id"], {1: "A", 2: CORRECT}),
        await submit(client, scene["student"], scene["test_id"], {1: CORRECT, 2: "A", 3: CORRECT}),
        await submit(client, scene["student"], scene["test_id"], {1: CORRECT, 2: CORRECT}),
    ]
    for attempt_id in attempts:
        await apply(session_factory, attempt_id)
    before = await table(session_factory)
    assert len(before) == 2

    async with session_factory() as session, session.begin():
        await session.execute(text("DELETE FROM user_topic_mastery"))
    for attempt_id in (attempts[1], attempts[2], attempts[0], attempts[1]):  # any order, repeats
        await apply(session_factory, attempt_id)
    assert await table(session_factory) == before


async def test_the_api_is_private_and_lists_the_weakest_topic_first(
    client: AsyncClient, scene: dict[str, Any], session_factory: Sessions
) -> None:
    student, staff = scene["student"], scene["staff"]
    assert (await client.get(URL)).status_code == 401
    missing = await client.get("/api/v1/analytics/mastery?exam_slug=nope", headers=bearer(student))
    assert (missing.status_code, missing.json()["error"]["code"]) == (404, "exam_not_found")
    assert (await client.get(URL, headers=bearer(student))).json()["topics"] == []

    attempt_id = await submit(
        client, scene["student"], scene["test_id"], {1: CORRECT, 2: "A", 3: CORRECT, 4: "A"}
    )
    await apply(session_factory, attempt_id)

    body = (await client.get(URL, headers=bearer(student))).json()
    assert body["algorithm_version"] == 1
    weakest, strongest = body["topics"]
    assert float(weakest["mastery_pct"]) < float(strongest["mastery_pct"])
    assert weakest["attempted"] == 2
    assert weakest["evidence"] == "low"  # two answers never read as settled
    assert (await client.get(URL, headers=bearer(staff))).json()["topics"] == []  # not shared
