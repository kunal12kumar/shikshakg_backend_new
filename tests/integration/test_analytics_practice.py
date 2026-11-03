"""Practice my mistakes, error classes and the revision schedule against real PostgreSQL."""

import asyncio
import uuid
from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.time import utcnow
from app.modules.analytics import mistakes, signals
from app.modules.analytics.models import MistakeBookEntry
from app.modules.assessments.models import AttemptAnswer
from tests.assessment_helpers import CORRECT, answers, build_test, give_test_series_access, start
from tests.helpers import bearer

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")

PRACTICE = "/api/v1/analytics/practice/mistakes"
BOOK = "/api/v1/analytics/mistakes?exam_slug=ssc-cgl"


async def submit(
    client: AsyncClient,
    user: dict[str, Any],
    sessions: Sessions,
    test_id: str,
    picks: dict[int, str],
) -> tuple[uuid.UUID, dict[int, uuid.UUID]]:
    """Submit an attempt and run the analytics the consumer would run."""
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
    attempt_id = uuid.UUID(started["attempt_id"])
    async with sessions() as session, session.begin():
        await mistakes.apply_attempt(session, attempt_id)
        await signals.apply_attempt(session, attempt_id, min_attempts=30)
    return attempt_id, {q["position"]: uuid.UUID(q["question_id"]) for q in started["questions"]}


@pytest.fixture
async def scene(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], session_factory: Sessions
) -> dict[str, Any]:
    await give_test_series_access(client, staff, student)
    test = await build_test(client, staff, session_factory)
    return {"test_id": test["id"], "student": student, "staff": staff}


def post(client: AsyncClient, user: dict[str, Any], key: str | None = "k1", **body: Any) -> Any:
    headers = bearer(user) | ({"Idempotency-Key": key} if key else {})
    return client.post(PRACTICE, headers=headers, json={"exam_slug": "ssc-cgl", **body})


async def test_it_needs_login_a_key_and_a_known_exam(
    client: AsyncClient, scene: dict[str, Any]
) -> None:
    student = scene["student"]
    assert (await client.post(PRACTICE, json={"exam_slug": "ssc-cgl"})).status_code == 401
    no_key = await post(client, student, key=None)
    assert (no_key.status_code, no_key.json()["error"]["code"]) == (
        400,
        "idempotency_key_required",
    )
    assert (await post(client, student, exam_slug="nope")).status_code == 404
    assert (await post(client, student, count=0)).status_code == 422
    assert (await post(client, student, count=51)).status_code == 422


async def test_with_no_mistakes_there_is_nothing_to_practise(
    client: AsyncClient, scene: dict[str, Any]
) -> None:
    response = await post(client, scene["student"])
    assert (response.status_code, response.json()["error"]["code"]) == (
        404,
        "no_mistakes_to_practise",
    )


async def test_the_test_holds_only_open_mistakes_due_first_and_feeds_the_ladder(
    client: AsyncClient, scene: dict[str, Any], session_factory: Sessions
) -> None:
    student = scene["student"]
    _, q = await submit(
        client, student, session_factory, scene["test_id"], {1: "A", 2: "A", 3: CORRECT}
    )
    async with session_factory() as session, session.begin():  # Q2's revision is overdue
        await session.execute(
            update(MistakeBookEntry)
            .where(MistakeBookEntry.question_id == q[2])
            .values(next_review_at=utcnow() - timedelta(days=1))
        )

    made = await post(client, student, language="bilingual")
    assert made.status_code == 201, made.text
    body = made.json()
    assert (body["selected"], body["due_included"], body["reused"]) == (2, 1, False)

    started = await start(client, student, body["test_id"])
    order = [
        uuid.UUID(x["question_id"])
        for x in sorted(started["questions"], key=lambda x: x["position"])
    ]
    assert order == [q[2], q[1]]  # the overdue one first; Q3 (answered right) is not in it

    # Answering the due one correctly climbs its ladder; the other stays untouched.
    await client.put(
        f"/api/v1/attempts/{started['attempt_id']}/answers",
        headers=bearer(student),
        json=answers(started, {1: CORRECT, 2: "A"}),
    )
    await client.post(f"/api/v1/attempts/{started['attempt_id']}/submit", headers=bearer(student))
    async with session_factory() as session, session.begin():
        await mistakes.apply_attempt(session, uuid.UUID(started["attempt_id"]))
        rows = {r.question_id: r for r in await session.scalars(select(MistakeBookEntry))}
    assert (rows[q[2]].correct_streak, rows[q[2]].step, rows[q[2]].wrong_count) == (1, 1, 1)
    assert (rows[q[1]].correct_streak, rows[q[1]].wrong_count) == (0, 2)  # wrong again


async def test_a_retry_with_the_same_key_returns_the_same_test_even_when_concurrent(
    client: AsyncClient, scene: dict[str, Any], session_factory: Sessions
) -> None:
    student = scene["student"]
    await submit(client, student, session_factory, scene["test_id"], {1: "A", 2: "A"})
    responses = await asyncio.gather(*(post(client, student, key="same") for _ in range(8)))
    assert {r.status_code for r in responses} <= {200, 201}
    assert len({r.json()["test_id"] for r in responses}) == 1
    assert [r.status_code for r in responses].count(201) == 1
    other = await post(client, student, key="different")
    assert other.json()["test_id"] != responses[0].json()["test_id"]


async def test_the_test_is_private_to_its_owner(
    client: AsyncClient, scene: dict[str, Any], session_factory: Sessions
) -> None:
    student, staff = scene["student"], scene["staff"]
    await submit(client, student, session_factory, scene["test_id"], {1: "A"})
    test_id = (await post(client, student)).json()["test_id"]
    stolen = await client.post(f"/api/v1/tests/{test_id}/attempts", headers=bearer(staff))
    assert stolen.status_code == 404
    other_book = await post(client, staff)  # staff has no mistakes of their own
    assert other_book.status_code == 404


async def test_a_topic_filter_narrows_the_selection(
    client: AsyncClient, scene: dict[str, Any], session_factory: Sessions
) -> None:
    student = scene["student"]
    await submit(client, student, session_factory, scene["test_id"], {1: "A", 2: "A"})
    history = await post(
        client, student, key="h", topic_slug="mauryan-empire", language="bilingual"
    )
    assert history.json()["selected"] == 1
    none = await post(client, student, key="x", topic_slug="no_such_topic")
    assert (none.status_code, none.json()["error"]["code"]) == (400, "unknown_topic")


async def test_wrong_answers_get_an_error_class_and_right_ones_do_not(
    client: AsyncClient, scene: dict[str, Any], session_factory: Sessions
) -> None:
    student = scene["student"]
    started = await start(client, student, scene["test_id"])
    await client.put(
        f"/api/v1/attempts/{started['attempt_id']}/answers",
        headers=bearer(student),
        json=answers(started, {1: CORRECT, 2: "A", 3: "A"}),
    )
    await client.post(f"/api/v1/attempts/{started['attempt_id']}/submit", headers=bearer(student))
    attempt_id = uuid.UUID(started["attempt_id"])
    by_position = {q["position"]: uuid.UUID(q["question_id"]) for q in started["questions"]}
    async with session_factory() as session, session.begin():
        await session.execute(  # Q2 slow, Q3 changed twice
            update(AttemptAnswer)
            .where(
                AttemptAnswer.attempt_id == attempt_id, AttemptAnswer.question_id == by_position[2]
            )
            .values(time_spent_ms=10_000_000)
        )
        await session.execute(
            update(AttemptAnswer)
            .where(
                AttemptAnswer.attempt_id == attempt_id, AttemptAnswer.question_id == by_position[3]
            )
            .values(change_count=3)
        )
        await signals.apply_attempt(session, attempt_id, min_attempts=30)

    body = (
        await client.get(
            f"/api/v1/analytics/attempts/{attempt_id}/signals", headers=bearer(student)
        )
    ).json()
    by_q = {uuid.UUID(i["question_id"]): i for i in body["items"]}
    assert by_q[by_position[1]]["error_class"] is None
    assert by_q[by_position[2]]["error_class"] in ("knowledge_gap", "hard_question")
    assert by_q[by_position[3]]["error_class"] == "changed_mind"
    assert sum(body["error_counts"].values()) == 2
    assert set(body["error_counts"]) == {
        "changed_mind",
        "careless",
        "likely_guess",
        "hard_question",
        "knowledge_gap",
    }


async def test_the_book_shows_what_falls_due_over_the_next_week(
    client: AsyncClient, scene: dict[str, Any], session_factory: Sessions
) -> None:
    student = scene["student"]
    await submit(client, student, session_factory, scene["test_id"], {1: "A", 2: "A", 3: "A"})
    async with session_factory() as session, session.begin():
        ids = list(
            await session.scalars(
                select(MistakeBookEntry.question_id).order_by(MistakeBookEntry.question_id)
            )
        )
        for offset, question_id in zip((3, 3, 20), ids, strict=True):
            await session.execute(
                update(MistakeBookEntry)
                .where(MistakeBookEntry.question_id == question_id)
                .values(next_review_at=utcnow() + timedelta(days=offset))
            )
    body = (await client.get(BOOK, headers=bearer(student))).json()
    assert (
        sum(day["count"] for day in body["upcoming"]) == 2
    )  # the one 20 days out is beyond the week
    assert max(day["count"] for day in body["upcoming"]) == 2
    assert body["open_count"] == 3
