"""The shared test-content cache against a real database and Redis, through the HTTP API:
a rush of students starting one test loads its content once, every student gets the same
questions, and an edit to a question reaches students who start afterwards."""

import asyncio
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.assessments.service import AssessmentService
from tests.assessment_helpers import build_test, start
from tests.helpers import Mailbox, bearer, register_and_activate, unique_email

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")


@pytest.fixture
async def free_test(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> dict[str, Any]:
    # A free preview needs no purchase, so many students can start it.
    return await build_test(client, staff, session_factory, free=True)


@pytest.fixture
def loads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every time the database is asked for a test's content, counted."""
    seen: list[str] = []
    original = AssessmentService._load_attempt_content

    async def counting(self: AssessmentService, session: Any, test: Any, language: str) -> Any:
        seen.append(f"{test.id}:{language}")
        return await original(self, session, test, language)

    monkeypatch.setattr(AssessmentService, "_load_attempt_content", counting)
    return seen


async def _students(client: AsyncClient, mailbox: Mailbox, count: int) -> list[dict[str, Any]]:
    return [
        await register_and_activate(client, mailbox, unique_email("rush")) for _ in range(count)
    ]


async def test_a_rush_of_students_loads_the_content_once(
    client: AsyncClient, mailbox: Mailbox, free_test: dict[str, Any], loads: list[str]
) -> None:
    students = await _students(client, mailbox, 8)
    attempts = await asyncio.gather(*(start(client, s, free_test["id"]) for s in students))
    assert len(loads) == 1
    assert len({a["attempt_id"] for a in attempts}) == 8  # each student has an attempt of their own
    first = attempts[0]["questions"]
    assert [q["position"] for q in first] == [1, 2, 3, 4, 5, 6]
    for attempt in attempts:
        assert attempt["questions"] == first
        assert attempt["answers"] == []
        assert attempt["resumed"] is False


async def test_resuming_and_reloading_use_the_cached_content(
    client: AsyncClient, mailbox: Mailbox, free_test: dict[str, Any], loads: list[str]
) -> None:
    [student] = await _students(client, mailbox, 1)
    first = await start(client, student, free_test["id"])
    again = await start(client, student, free_test["id"])
    fetched = await client.get(f"/api/v1/attempts/{first['attempt_id']}", headers=bearer(student))
    assert again["resumed"] is True
    assert again["questions"] == first["questions"] == fetched.json()["questions"]
    assert len(loads) == 1


async def test_per_student_state_is_never_shared(
    client: AsyncClient, mailbox: Mailbox, free_test: dict[str, Any]
) -> None:
    one, two = await _students(client, mailbox, 2)
    first = await start(client, one, free_test["id"])
    question = first["questions"][0]["question_id"]
    saved = await client.put(
        f"/api/v1/attempts/{first['attempt_id']}/answers",
        headers=bearer(one),
        json=[
            {
                "question_id": question,
                "selected_options": ["B"],
                "time_spent_ms": 1000,
                "marked_for_review": True,
                "client_seq": 1,
            }
        ],
    )
    assert saved.status_code == 200, saved.text
    other = await start(client, two, free_test["id"])
    assert other["answers"] == []
    resumed = await start(client, one, free_test["id"])
    assert [a["selected_options"] for a in resumed["answers"]] == [["B"]]
    assert resumed["deadline_at"] != other["deadline_at"] or resumed["attempt_id"] != other["attempt_id"]


async def test_an_edited_question_reaches_students_who_start_afterwards(
    client: AsyncClient,
    mailbox: Mailbox,
    staff: dict[str, Any],
    free_test: dict[str, Any],
    loads: list[str],
) -> None:
    one, two = await _students(client, mailbox, 2)
    first = await start(client, one, free_test["id"])
    target = first["questions"][0]
    old_stem = next(t["stem"] for t in target["translations"] if t["language"] == "en")
    options = next(t["options"] for t in target["translations"] if t["language"] == "en")

    url = f"/api/v1/admin/questions/{target['question_id']}"
    version = (await client.get(url, headers=bearer(staff))).json()["version"]
    edited = await client.patch(
        url,
        headers=bearer(staff),
        json={
            "expected_version": version,
            "translations": [{"language": "en", "stem": "A corrected stem", "options": options}],
        },
    )
    assert edited.status_code == 200, edited.text

    later = await start(client, two, free_test["id"])
    new_stem = next(
        t["stem"] for t in later["questions"][0]["translations"] if t["language"] == "en"
    )
    assert new_stem == "A corrected stem" != old_stem
    assert len(loads) == 2  # the edit retired the shared copy; the next start rebuilt it once


async def test_redis_being_empty_only_costs_a_reload(
    app: FastAPI,
    client: AsyncClient,
    mailbox: Mailbox,
    free_test: dict[str, Any],
    redis_client: Redis,
    loads: list[str],
) -> None:
    one, two = await _students(client, mailbox, 2)
    await start(client, one, free_test["id"])
    await redis_client.flushdb()
    app.state.container.assessments._content_cache._local.clear()  # a different task, cold memory
    again = await start(client, two, free_test["id"])
    assert len(again["questions"]) == 6
    assert len(loads) == 2
