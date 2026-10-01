"""Performance insights against real PostgreSQL with a fake model: facts come from the student's
own submitted attempts, the model only verbalises, and bad output falls back to a template."""

import json
import re
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.platform.llm.bedrock import LLMError, LLMUsage
from tests.assessment_helpers import answers, build_test, give_test_series_access, start
from tests.helpers import bearer

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")

URL = "/api/v1/ai/insights?exam_slug=ssc-cgl"


class FakeModel:
    """Stands in for BedrockClient.converse_text; reads the FACTS JSON it was given."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.mode = "ok"

    def converse_text(self, **kwargs: Any) -> Any:
        prompt: str = kwargs["user_text"]
        self.calls.append(prompt)
        if self.mode == "raise":
            raise LLMError("provider down")
        facts = json.loads(re.search(r"FACTS:\n(.*?)\n\nOutput format", prompt, re.S).group(1))  # type: ignore[union-attr]
        correct = facts["overall"]["correct"]
        attempted = facts["overall"]["attempted"]
        topic = facts["topics"][0]["topic"]
        text = (
            f"<strengths>You got {correct} of {attempted} right.</strengths>"
            f"<focus>{topic} needs the most work.</focus>"
            f"<next_step>Review {topic} and retry.</next_step>"
        )
        if self.mode == "invented":
            text = text.replace("Review", "Aim for 97 percent in")
        if self.mode == "garbage":
            text = "You are doing great!"
        if self.mode == "link":
            text = text.replace("and retry.", "and retry at https://evil.example/buy.")
        return SimpleNamespace(
            text=text, usage=LLMUsage(400, 80, 0, 0, 5), stop_reason="end_turn", model_id="m"
        )


@pytest.fixture
async def model(app: FastAPI) -> FakeModel:
    fake = FakeModel()
    app.state.ai_insights._bedrock = fake
    redis = app.state.ai_insights._redis
    async for key in redis.scan_iter("ai:insight:*"):  # the cache outlives a test's database
        await redis.delete(key)
    return fake


async def submitted(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], session_factory: Sessions
) -> None:
    """One submitted attempt: Q1 correct, Q2 wrong, Q3 skipped (keys are all D)."""
    await give_test_series_access(client, staff, student)
    test = await build_test(client, staff, session_factory, count=6)
    started = await start(client, student, test["id"], language="hi")
    await client.put(
        f"/api/v1/attempts/{started['attempt_id']}/answers",
        headers=bearer(student),
        json=answers(started, {1: "D", 2: "A", 3: ""}),
    )
    done = await client.post(
        f"/api/v1/attempts/{started['attempt_id']}/submit", headers=bearer(student)
    )
    assert done.status_code == 200, done.text


async def test_requires_login(client: AsyncClient) -> None:
    assert (await client.get(URL)).status_code == 401


async def test_unknown_exam_and_no_attempts(
    client: AsyncClient, student: dict[str, Any], model: FakeModel
) -> None:
    missing = await client.get("/api/v1/ai/insights?exam_slug=nope", headers=bearer(student))
    assert (missing.status_code, missing.json()["error"]["code"]) == (404, "exam_not_found")
    empty = await client.get(URL, headers=bearer(student))
    assert (empty.status_code, empty.json()["error"]["code"]) == (404, "no_attempts")
    assert model.calls == []


async def test_insight_is_built_from_the_students_own_stats(
    client: AsyncClient,
    staff: dict[str, Any],
    student: dict[str, Any],
    session_factory: Sessions,
    model: FakeModel,
) -> None:
    await submitted(client, staff, student, session_factory)
    response = await client.get(URL, headers=bearer(student))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["source"] == "ai"
    assert (body["attempt_count"], body["language"]) == (1, "hi")
    assert body["strengths"].startswith("You got 1 of 2")
    assert response.headers["cache-control"] == "private, no-store"
    # The model saw facts, not identifiers.
    sent = model.calls[0]
    assert "Hindi" in sent
    assert "ssc-cgl" in sent
    assert "user_id" not in sent
    assert "attempt_id" not in sent


async def test_language_override(
    client: AsyncClient,
    staff: dict[str, Any],
    student: dict[str, Any],
    session_factory: Sessions,
    model: FakeModel,
) -> None:
    await submitted(client, staff, student, session_factory)
    body = (await client.get(URL + "&language=en", headers=bearer(student))).json()
    assert body["language"] == "en"
    assert "Language to write in: English" in model.calls[0]


async def test_another_students_attempts_are_never_used(
    client: AsyncClient,
    staff: dict[str, Any],
    student: dict[str, Any],
    session_factory: Sessions,
    model: FakeModel,
) -> None:
    await submitted(client, staff, student, session_factory)
    assert (
        await client.get(URL, headers=bearer(staff))
    ).status_code == 404  # a user with no attempts
    assert model.calls == []


@pytest.mark.parametrize("mode", ["invented", "garbage"])
async def test_bad_output_is_retried_once_then_falls_back_to_the_template(
    client: AsyncClient,
    staff: dict[str, Any],
    student: dict[str, Any],
    session_factory: Sessions,
    model: FakeModel,
    mode: str,
) -> None:
    await submitted(client, staff, student, session_factory)
    model.mode = mode
    body = (await client.get(URL, headers=bearer(student))).json()
    assert body["source"] == "template"
    assert len(model.calls) == 2
    assert all(body[k] for k in ("strengths", "focus", "next_step"))
    assert "97" not in json.dumps(body)


async def test_provider_failure_falls_back_to_the_template(
    client: AsyncClient,
    staff: dict[str, Any],
    student: dict[str, Any],
    session_factory: Sessions,
    model: FakeModel,
) -> None:
    await submitted(client, staff, student, session_factory)
    model.mode = "raise"
    response = await client.get(URL, headers=bearer(student))
    assert (response.status_code, response.json()["source"]) == (200, "template")


async def test_no_model_configured_still_answers(
    client: AsyncClient,
    staff: dict[str, Any],
    student: dict[str, Any],
    session_factory: Sessions,
    app: FastAPI,
) -> None:
    await submitted(client, staff, student, session_factory)
    app.state.ai_insights._bedrock = None
    assert (await client.get(URL, headers=bearer(student))).json()["source"] == "template"


async def test_unchanged_performance_is_served_from_cache_and_new_results_are_not(
    client: AsyncClient,
    staff: dict[str, Any],
    student: dict[str, Any],
    session_factory: Sessions,
    model: FakeModel,
) -> None:
    await submitted(client, staff, student, session_factory)
    first = (await client.get(URL, headers=bearer(student))).json()
    second = (await client.get(URL, headers=bearer(student))).json()
    assert first == second
    assert len(model.calls) == 1
    await client.get(URL + "&language=en", headers=bearer(student))
    assert len(model.calls) == 2  # another language is another note


async def test_a_template_is_never_cached(
    client: AsyncClient,
    staff: dict[str, Any],
    student: dict[str, Any],
    session_factory: Sessions,
    model: FakeModel,
) -> None:
    await submitted(client, staff, student, session_factory)
    model.mode = "garbage"
    assert (await client.get(URL, headers=bearer(student))).json()["source"] == "template"
    model.mode = "ok"
    assert (await client.get(URL, headers=bearer(student))).json()["source"] == "ai"


async def test_a_link_in_the_note_is_refused_and_the_template_is_served(
    client: AsyncClient,
    staff: dict[str, Any],
    student: dict[str, Any],
    session_factory: Sessions,
    model: FakeModel,
) -> None:
    await submitted(client, staff, student, session_factory)
    model.mode = "link"
    body = (await client.get(URL, headers=bearer(student))).json()
    assert body["source"] == "template"
    assert "evil.example" not in json.dumps(body)
    assert len(model.calls) == 2
