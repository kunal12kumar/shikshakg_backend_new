"""The mistake-book read API against real PostgreSQL. Rows are written by `apply_attempt`, the
function the attempt-submitted consumer calls."""

import uuid
from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.time import utcnow
from app.modules.analytics.mistakes import apply_attempt
from app.modules.analytics.models import MistakeBookEntry
from tests.assessment_helpers import CORRECT, answers, build_test, give_test_series_access, start
from tests.helpers import bearer

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")

URL = "/api/v1/analytics/mistakes?exam_slug=ssc-cgl"


async def submit_and_apply(
    client: AsyncClient,
    user: dict[str, Any],
    session_factory: Sessions,
    test_id: str,
    picks: dict[int, str],
) -> None:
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
    async with session_factory() as session, session.begin():
        await apply_attempt(session, uuid.UUID(started["attempt_id"]))


async def test_requires_login_and_a_known_exam(
    client: AsyncClient, student: dict[str, Any]
) -> None:
    assert (await client.get(URL)).status_code == 401
    missing = await client.get("/api/v1/analytics/mistakes?exam_slug=nope", headers=bearer(student))
    assert (missing.status_code, missing.json()["error"]["code"]) == (404, "exam_not_found")


async def test_an_empty_book_is_an_empty_list(client: AsyncClient, student: dict[str, Any]) -> None:
    body = (await client.get(URL, headers=bearer(student))).json()
    assert (body["open_count"], body["due_count"], body["resolved_count"], body["items"]) == (
        0,
        0,
        0,
        [],
    )


async def test_the_book_lists_only_the_callers_wrong_answers_with_due_flags(
    client: AsyncClient,
    staff: dict[str, Any],
    student: dict[str, Any],
    session_factory: Sessions,
) -> None:
    await give_test_series_access(client, staff, student)
    test = await build_test(client, staff, session_factory)
    await submit_and_apply(client, student, session_factory, test["id"], {1: "A", 2: CORRECT})

    body = (await client.get(URL, headers=bearer(student))).json()
    assert (body["open_count"], body["due_count"]) == (1, 0)  # due from the next IST midnight
    item = body["items"][0]
    assert (item["status"], item["wrong_count"], item["due"]) == ("open", 1, False)
    assert item["topic_name"]

    assert (await client.get(URL, headers=bearer(staff))).json()["items"] == []  # not shared

    async with session_factory() as session, session.begin():  # time passes
        await session.execute(
            update(MistakeBookEntry).values(next_review_at=utcnow() - timedelta(hours=1))
        )
    due = (await client.get(URL + "&due_only=true", headers=bearer(student))).json()
    assert (due["due_count"], len(due["items"]), due["items"][0]["due"]) == (1, 1, True)
    resolved = (await client.get(URL + "&status=resolved", headers=bearer(student))).json()
    assert resolved["items"] == []
