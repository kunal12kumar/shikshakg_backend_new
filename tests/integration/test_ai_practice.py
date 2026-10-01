"""AI practice tests end to end against real PostgreSQL and Redis: authorisation, atomic quota,
idempotent requests, bank-first assembly, shortfall handling, refunds, and the races."""

import asyncio
import uuid
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.ai.models import AiGenerationRun, AiQuotaCounter
from app.modules.ai.policy import PolicyValues
from app.modules.ai.practice import run_practice_job, stale_practice_job_ids
from app.modules.assessments.models import Test, TestQuestion
from app.platform.outbox.models import OutboxEvent
from tests.ai_helpers import make_question
from tests.assessment_helpers import give_test_series_access, import_paper
from tests.helpers import bearer

Sessions = async_sessionmaker[AsyncSession]
URL = "/api/v1/ai/practice-tests"
pytestmark = pytest.mark.usefixtures("seeded")


def body(count: int = 2, **overrides: Any) -> dict[str, Any]:
    return {"exam_slug": "ssc-cgl", "topic_slug": "mauryan-empire", "count": count, **overrides}


async def post(
    client: AsyncClient, user: dict[str, Any], key: str | None = "k1", **overrides: Any
) -> Any:
    headers = bearer(user) | ({"Idempotency-Key": key} if key else {})
    return await client.post(URL, headers=headers, json=body(**overrides))


async def process(app: FastAPI, job_id: str) -> str:
    return await run_practice_job(
        app.state.session_factory,
        uuid.UUID(job_id),
        policies=app.state.ai_policies,
        quota=app.state.ai_quota,
        seconds_per_question=60,
        correct_marks=Decimal(1),
        negative_marks=Decimal("0.25"),
    )


async def publish_ai(sessions: Sessions, n: int, *, status: str = "published") -> list[uuid.UUID]:
    ids = []
    for i in range(n):
        async with sessions() as session, session.begin():
            ids.append(
                await make_question(
                    session, status=status, translations={"hi": f"गुप्त काल प्रश्न संख्या {i}"}
                )
            )
    return ids


async def used(sessions: Sessions) -> int:
    async with sessions() as session:
        return await session.scalar(select(func.coalesce(func.sum(AiQuotaCounter.used), 0))) or 0


async def test_requires_sign_in_and_an_idempotency_key(
    client: AsyncClient, student: dict[str, Any]
) -> None:
    assert (await client.post(URL, json=body())).status_code == 401
    missing = await post(client, student, key=None)
    assert (missing.status_code, missing.json()["error"]["code"]) == (
        400,
        "idempotency_key_required",
    )


async def test_request_returns_202_and_a_pending_job_with_a_generating_test(
    client: AsyncClient, student: dict[str, Any], session_factory: Sessions
) -> None:
    response = await post(client, student)
    assert response.status_code == 202, response.text
    job = response.json()
    assert (job["status"], job["test_status"], job["requested"]) == ("pending", "generating", 2)
    assert await used(session_factory) == 1
    async with session_factory() as session:
        event = await session.scalar(
            select(OutboxEvent).where(OutboxEvent.event_type == "ai.practice_requested")
        )
    assert event is not None
    assert event.payload == {"run_id": job["job_id"]}


async def test_full_flow_builds_a_test_the_student_can_attempt(
    app: FastAPI, client: AsyncClient, student: dict[str, Any], session_factory: Sessions
) -> None:
    await publish_ai(session_factory, 3)
    job = (await post(client, student, count=2)).json()
    assert await process(app, job["job_id"]) == "done"

    done = (await client.get(f"{URL}/{job['job_id']}", headers=bearer(student))).json()
    assert (done["status"], done["test_status"], done["selected"]) == ("succeeded", "ready", 2)
    started = await client.post(
        f"/api/v1/tests/{done['test_id']}/attempts", headers=bearer(student)
    )
    assert started.status_code == 200, started.text
    text = started.text
    assert "correct_options" not in text  # answers stay hidden until submit


async def test_only_published_questions_are_ever_served(
    app: FastAPI, client: AsyncClient, student: dict[str, Any], session_factory: Sessions
) -> None:
    await publish_ai(session_factory, 3, status="in_review")
    await publish_ai(session_factory, 2, status="draft")
    job = (await post(client, student)).json()
    assert await process(app, job["job_id"]) == "failed"
    failed = (await client.get(f"{URL}/{job['job_id']}", headers=bearer(student))).json()
    assert (failed["status"], failed["error_code"], failed["test_status"]) == (
        "failed",
        "no_questions_available",
        "failed",
    )
    assert await used(session_factory) == 0  # refunded


async def test_replaying_a_request_returns_the_same_job_and_charges_once(
    client: AsyncClient, student: dict[str, Any], session_factory: Sessions
) -> None:
    first = (await post(client, student, key="same")).json()
    again = await post(client, student, key="same")
    assert again.status_code == 202
    assert again.json()["job_id"] == first["job_id"]
    assert await used(session_factory) == 1
    other = (await post(client, student, key="different")).json()
    assert other["job_id"] != first["job_id"]
    assert await used(session_factory) == 2


async def test_free_quota_runs_out_with_a_clear_429(
    client: AsyncClient, student: dict[str, Any]
) -> None:
    for i in range(3):  # placeholder policy: 3 free requests a month
        assert (await post(client, student, key=f"r{i}")).status_code == 202
    refused = await post(client, student, key="r3")
    assert refused.status_code == 429
    error = refused.json()["error"]
    assert error["code"] == "ai_quota_exceeded"
    assert error["details"]["limit"] == 3
    assert "resets_at" in error["details"]


async def test_quota_endpoint_shows_free_then_exam_daily_after_purchase(
    client: AsyncClient, student: dict[str, Any], staff: dict[str, Any]
) -> None:
    free = (await client.get("/api/v1/ai/quota?exam_slug=ssc-cgl", headers=bearer(student))).json()
    assert (free["quota"], free["limit"], free["remaining"]) == ("free_monthly", 3, 3)
    await give_test_series_access(client, staff, student)
    paid = (await client.get("/api/v1/ai/quota?exam_slug=ssc-cgl", headers=bearer(student))).json()
    assert (paid["quota"], paid["limit"]) == ("exam_daily", 10)


async def test_shortfall_is_filled_with_pyqs_for_a_paying_student(
    app: FastAPI,
    client: AsyncClient,
    student: dict[str, Any],
    staff: dict[str, Any],
    session_factory: Sessions,
) -> None:
    await import_paper(client, staff, session_factory, count=6)  # 3 History PYQs per language
    await give_test_series_access(client, staff, student)
    await publish_ai(session_factory, 1)
    job = (await post(client, student, count=4, language="en")).json()
    assert await process(app, job["job_id"]) == "done"
    async with session_factory() as session:
        run = await session.get(AiGenerationRun, uuid.UUID(job["job_id"]))
        assert run is not None
        test = await session.get(Test, uuid.UUID(job["test_id"]))
        assert test is not None
        assert test.selection_config["requested"] == 4
        assert test.selection_config["selected"] == test.total_questions
        assert test.selection_config["pyq_fill"] >= 1
        assert run.status in ("succeeded", "partial")


async def test_free_students_only_get_free_preview_pyqs(
    app: FastAPI,
    client: AsyncClient,
    student: dict[str, Any],
    staff: dict[str, Any],
    session_factory: Sessions,
) -> None:
    await import_paper(client, staff, session_factory, count=6)  # paper is not a free preview
    job = (await post(client, student, count=3, language="en")).json()
    assert await process(app, job["job_id"]) == "failed"  # nothing they may study, no AI questions
    assert await used(session_factory) == 0


async def test_a_short_test_is_still_delivered_and_the_shortfall_recorded(
    app: FastAPI, client: AsyncClient, student: dict[str, Any], session_factory: Sessions
) -> None:
    await publish_ai(session_factory, 2)
    job = (await post(client, student, count=5)).json()
    await process(app, job["job_id"])
    done = (await client.get(f"{URL}/{job['job_id']}", headers=bearer(student))).json()
    assert (done["status"], done["selected"], done["test_status"]) == ("partial", 2, "ready")
    async with session_factory() as session:
        test = await session.get(Test, uuid.UUID(job["test_id"]))
        assert test is not None
        assert (test.total_questions, test.selection_config["shortfall"]) == (2, 3)


async def test_recently_seen_questions_are_not_repeated(
    app: FastAPI, client: AsyncClient, student: dict[str, Any], session_factory: Sessions
) -> None:
    await publish_ai(session_factory, 4)
    first = (await post(client, student, key="a")).json()
    await process(app, first["job_id"])
    second = (await post(client, student, key="b")).json()
    await process(app, second["job_id"])
    async with session_factory() as session:
        sets = []
        for job in (first, second):
            sets.append(
                set(
                    await session.scalars(
                        select(TestQuestion.question_id).where(
                            TestQuestion.test_id == uuid.UUID(job["test_id"])
                        )
                    )
                )
            )
    assert len(sets[0]) == len(sets[1]) == 2
    assert sets[0].isdisjoint(sets[1])


async def test_jobs_and_tests_belong_to_their_owner(
    app: FastAPI,
    client: AsyncClient,
    student: dict[str, Any],
    staff: dict[str, Any],
    session_factory: Sessions,
) -> None:
    await publish_ai(session_factory, 2)
    job = (await post(client, student)).json()
    await process(app, job["job_id"])
    assert (await client.get(f"{URL}/{job['job_id']}", headers=bearer(staff))).status_code == 404
    assert (await client.get(f"{URL}/{uuid.uuid4()}", headers=bearer(student))).status_code == 404
    other = await client.post(f"/api/v1/tests/{job['test_id']}/attempts", headers=bearer(staff))
    assert other.status_code == 404


async def test_running_a_job_twice_does_nothing_the_second_time(
    app: FastAPI, client: AsyncClient, student: dict[str, Any], session_factory: Sessions
) -> None:
    await publish_ai(session_factory, 2)
    job = (await post(client, student)).json()
    assert await process(app, job["job_id"]) == "done"
    assert await process(app, job["job_id"]) == "skipped"
    async with session_factory() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(TestQuestion)
            .where(TestQuestion.test_id == uuid.UUID(job["test_id"]))
        )
    assert count == 2


async def test_concurrent_workers_build_the_test_once(
    app: FastAPI, client: AsyncClient, student: dict[str, Any], session_factory: Sessions
) -> None:
    await publish_ai(session_factory, 2)
    job = (await post(client, student)).json()
    outcomes = await asyncio.gather(*(process(app, job["job_id"]) for _ in range(6)))
    assert sorted(outcomes).count("done") == 1
    async with session_factory() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(TestQuestion)
            .where(TestQuestion.test_id == uuid.UUID(job["test_id"]))
        )
    assert count == 2


async def test_a_crashing_job_fails_the_test_and_refunds_the_quota(
    app: FastAPI,
    client: AsyncClient,
    student: dict[str, Any],
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.modules.ai import practice

    async def boom(*_a: Any, **_k: Any) -> str:
        raise RuntimeError("database exploded")

    job = (await post(client, student)).json()
    assert await used(session_factory) == 1
    monkeypatch.setattr(practice, "_assemble", boom)
    assert await process(app, job["job_id"]) == "failed"
    failed = (await client.get(f"{URL}/{job['job_id']}", headers=bearer(student))).json()
    assert (failed["status"], failed["error_code"], failed["test_status"]) == (
        "failed",
        "internal_error",
        "failed",
    )
    assert await used(session_factory) == 0


async def test_concurrent_requests_cannot_exceed_the_quota(
    client: AsyncClient, student: dict[str, Any], session_factory: Sessions
) -> None:
    results = await asyncio.gather(*(post(client, student, key=f"race-{i}") for i in range(8)))
    codes = sorted(r.status_code for r in results)
    assert codes.count(202) == 3
    assert codes.count(429) + codes.count(202) == 8
    assert await used(session_factory) == 3
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(AiGenerationRun)) == 3
        assert await session.scalar(select(func.count()).select_from(Test)) == 3


async def test_concurrent_replays_of_one_key_create_one_job(
    client: AsyncClient, student: dict[str, Any], session_factory: Sessions
) -> None:
    results = await asyncio.gather(*(post(client, student, key="one") for _ in range(6)))
    assert {r.status_code for r in results} == {202}
    assert len({r.json()["job_id"] for r in results}) == 1
    assert await used(session_factory) == 1


async def test_bad_requests(client: AsyncClient, student: dict[str, Any]) -> None:
    too_many = await post(client, student, count=99)
    assert too_many.json()["error"]["code"] == "count_too_large"  # policy cap 30
    assert (await post(client, student, topic_slug="no-such-topic")).json()["error"][
        "code"
    ] == "unknown_topic"
    assert (await post(client, student, exam_slug="no-such-exam")).status_code == 404
    assert (await post(client, student, count=0)).status_code == 422
    assert (await post(client, student, language="fr")).status_code == 422


async def test_stale_jobs_are_found_for_redelivery(
    client: AsyncClient, student: dict[str, Any], session_factory: Sessions
) -> None:
    job = (await post(client, student)).json()
    assert await stale_practice_job_ids(session_factory) == []  # fresh: leave it to its event
    async with session_factory() as session, session.begin():
        await session.execute(
            update(AiGenerationRun)
            .where(AiGenerationRun.id == uuid.UUID(job["job_id"]))
            .values(created_at=func.now() - func.make_interval(0, 0, 0, 0, 0, 10))
        )
    assert await stale_practice_job_ids(session_factory) == [uuid.UUID(job["job_id"])]


async def _enable_bank_fill(app: FastAPI) -> None:
    await app.state.ai_policies.publish_version(
        None, exam_id=None, values=PolicyValues(bank_fill_enabled=True, bank_fill_cooldown_hours=6)
    )


async def _bank_fill_events(sessions: Sessions) -> int:
    async with sessions() as session:
        return (
            await session.scalar(
                select(func.count())
                .select_from(OutboxEvent)
                .where(OutboxEvent.event_type == "ai.bank_fill_requested")
            )
            or 0
        )


async def test_bank_fill_is_off_by_default(
    app: FastAPI, client: AsyncClient, student: dict[str, Any], session_factory: Sessions
) -> None:
    await publish_ai(session_factory, 1)
    job = (await post(client, student, count=4)).json()
    await process(app, job["job_id"])
    assert await _bank_fill_events(session_factory) == 0


async def test_shortfall_queues_one_bank_fill_per_cooldown(
    app: FastAPI, client: AsyncClient, student: dict[str, Any], session_factory: Sessions
) -> None:
    await _enable_bank_fill(app)
    await publish_ai(session_factory, 1)
    first = (await post(client, student, key="a", count=4)).json()
    await process(app, first["job_id"])
    assert await _bank_fill_events(session_factory) == 1
    second = (await post(client, student, key="b", count=4)).json()
    await process(app, second["job_id"])
    assert await _bank_fill_events(session_factory) == 1  # still cooling down for this topic


async def test_no_shortfall_means_no_bank_fill(
    app: FastAPI, client: AsyncClient, student: dict[str, Any], session_factory: Sessions
) -> None:
    await _enable_bank_fill(app)
    await publish_ai(session_factory, 3)
    job = (await post(client, student, count=2)).json()
    await process(app, job["job_id"])
    assert await _bank_fill_events(session_factory) == 0
