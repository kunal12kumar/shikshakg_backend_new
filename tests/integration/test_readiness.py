"""Readiness against real PostgreSQL: what is collected, the daily snapshot, the privacy of
snapshots, and the exit criterion: any stored snapshot can be re-derived from its stored inputs."""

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
from app.modules.analytics.models import UserTopicMastery
from app.modules.catalog.models import Exam, ExamStage, ExamSyllabusTopic, Topic
from app.modules.identity.models import User
from app.modules.readiness.components import ReadinessInputs, ReadinessParams, compute
from app.modules.readiness.models import ReadinessSnapshot
from tests.assessment_helpers import CORRECT, answers, build_test, give_test_series_access, start
from tests.helpers import bearer
from tests.integration.test_recommendations_content import count_statements

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")

URL = "/api/v1/readiness?exam_slug=ssc-cgl"


@pytest.fixture
async def ctx(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], session_factory: Sessions
) -> dict[str, Any]:
    async with session_factory() as session:
        user_id = await session.scalar(
            select(User.id).where(User.email == student["user"]["email"])
        )
        exam_id = await session.scalar(select(Exam.id).where(Exam.slug == "ssc-cgl"))
        syllabus = (
            await session.execute(
                select(Topic.id, Topic.subject_id)
                .join(ExamSyllabusTopic, ExamSyllabusTopic.topic_id == Topic.id)
                .join(ExamStage, ExamStage.id == ExamSyllabusTopic.exam_stage_id)
                .where(ExamStage.exam_id == exam_id)
                .order_by(Topic.id)
                .limit(3)
            )
        ).all()
    assert len(syllabus) == 3
    return {
        "student": student,
        "staff": staff,
        "user_id": user_id,
        "exam_id": exam_id,
        "syllabus": syllabus,
        "sessions": session_factory,
    }


async def practise(ctx: dict[str, Any], index: int, attempted: int, right: str, total: str) -> None:
    topic_id, subject_id = ctx["syllabus"][index]
    async with ctx["sessions"]() as session, session.begin():
        session.add(
            UserTopicMastery(
                user_id=ctx["user_id"],
                exam_id=ctx["exam_id"],
                topic_id=topic_id,
                subject_id=subject_id,
                weighted_right=Decimal(right),
                weighted_total=Decimal(total),
                attempted=attempted,
                correct=int(Decimal(right)),
                last_answered_at=utcnow(),
                half_life_days=Decimal(30),
            )
        )


async def take_mock(client: AsyncClient, ctx: dict[str, Any], picks: dict[int, str]) -> uuid.UUID:
    await give_test_series_access(client, ctx["staff"], ctx["student"])
    test = await build_test(client, ctx["staff"], ctx["sessions"])
    started = await start(client, ctx["student"], test["id"])
    await client.put(
        f"/api/v1/attempts/{started['attempt_id']}/answers",
        headers=bearer(ctx["student"]),
        json=answers(started, picks),
    )
    done = await client.post(
        f"/api/v1/attempts/{started['attempt_id']}/submit", headers=bearer(ctx["student"])
    )
    assert done.status_code == 200, done.text
    return uuid.UUID(started["attempt_id"])


async def get(client: AsyncClient, user: dict[str, Any]) -> dict[str, Any]:
    response = await client.get(URL, headers=bearer(user))
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def comp(body: dict[str, Any], code: str) -> dict[str, Any]:
    return next(c for c in body["components"] if c["code"] == code)


async def snapshot_count(sessions: Sessions) -> int:
    async with sessions() as session:
        return await session.scalar(select(func.count()).select_from(ReadinessSnapshot)) or 0


async def test_it_needs_login_a_known_exam_and_a_valid_limit(
    client: AsyncClient, student: dict[str, Any]
) -> None:
    assert (await client.get(URL)).status_code == 401
    missing = await client.get("/api/v1/readiness?exam_slug=nope", headers=bearer(student))
    assert (missing.status_code, missing.json()["error"]["code"]) == (404, "exam_not_found")
    assert (
        await client.get(
            "/api/v1/readiness/history?exam_slug=ssc-cgl&limit=0", headers=bearer(student)
        )
    ).status_code == 422


def assert_components_only(body: dict[str, Any]) -> None:
    """The owner's decision: eight components, no single number, band, weights or completeness."""
    for gone in ("overall", "band", "data_completeness_pct"):
        assert gone not in body
    assert all("weight" not in c for c in body["components"])
    assert "weights" not in body["inputs"]


async def test_a_new_student_has_no_score_and_every_component_says_what_it_lacks(
    client: AsyncClient, ctx: dict[str, Any]
) -> None:
    body = await get(client, ctx["student"])
    assert_components_only(body)
    assert body["components_with_evidence"] == 1  # only coverage had data
    assert body["components_total"] == 8
    assert "not a prediction" in body["disclaimer"]
    assert len(body["components"]) == 8
    assert [c["code"] for c in body["components"] if c["available"]] == ["syllabus_coverage"]
    assert Decimal(comp(body, "syllabus_coverage")["score"]) == 0  # a true 0: nothing practised
    assert comp(body, "pyq_accuracy")["evidence"] == {"answered": 0, "needed": 30}
    assert len(body["inputs"]["topics"]) > 3  # the whole syllabus is in the inputs


async def test_practice_mastery_and_a_mock_make_components_available_with_their_inputs(
    client: AsyncClient, ctx: dict[str, Any]
) -> None:
    await practise(ctx, 0, 8, "6", "8")
    await practise(ctx, 1, 4, "1", "4")
    attempt_id = await take_mock(client, ctx, {1: CORRECT, 2: CORRECT, 3: "A"})

    body = await get(client, ctx["student"])
    n_topics = len(body["inputs"]["topics"])
    coverage = comp(body, "syllabus_coverage")
    assert coverage["available"]
    assert Decimal(coverage["score"]) == (Decimal(100) / n_topics).quantize(
        Decimal("0.1")
    )  # 1 topic >= 5 answers
    assert coverage["evidence"]["covered_topics"] == 1
    mastery = comp(body, "topic_mastery")
    assert mastery["available"]
    assert mastery["evidence"]["practised_topics"] == 2
    mock = comp(body, "mock_performance")
    assert mock["available"]
    assert mock["evidence"]["attempt_ids"] == [str(attempt_id)]
    assert not comp(body, "accuracy")["available"]  # 3 answers, 30 needed
    assert_components_only(body)
    assert body["components_with_evidence"] == sum(c["available"] for c in body["components"])
    assert body["components_with_evidence"] > 1


async def test_the_response_is_reproducible_from_its_own_inputs(
    client: AsyncClient, ctx: dict[str, Any]
) -> None:
    await practise(ctx, 0, 8, "6", "8")
    await take_mock(client, ctx, {1: CORRECT, 2: "A"})
    body = await get(client, ctx["student"])
    rebuilt = compute(ReadinessInputs.from_json(body["inputs"]), ReadinessParams())
    assert rebuilt.with_evidence == body["components_with_evidence"]
    assert [str(c.score) if c.score is not None else None for c in rebuilt.components] == [
        c["score"] for c in body["components"]
    ]


async def test_verify_reproduces_the_stored_snapshot_and_catches_a_tampered_one(
    client: AsyncClient, ctx: dict[str, Any], session_factory: Sessions
) -> None:
    await practise(ctx, 0, 8, "6", "8")
    body = await get(client, ctx["student"])
    url = f"/api/v1/readiness/snapshots/{body['snapshot_id']}/verify"

    ok = (await client.get(url, headers=bearer(ctx["student"]))).json()
    assert ok["reproducible"] is True
    assert ok["differences"] == []
    assert set(ok) == {"snapshot_id", "reproducible", "algorithm_version", "differences"}

    async with session_factory() as session, session.begin():  # someone edits the stored result
        snapshot = await session.get(ReadinessSnapshot, uuid.UUID(body["snapshot_id"]))
        assert snapshot is not None
        result = dict(snapshot.result)
        result["components"] = [dict(c) for c in result["components"]]
        result["components"][1]["score"] = "99.9"
        await session.execute(
            update(ReadinessSnapshot)
            .where(ReadinessSnapshot.id == snapshot.id)
            .values(result=result)
        )
    bad = (await client.get(url, headers=bearer(ctx["student"]))).json()
    assert bad["reproducible"] is False
    assert any("topic_mastery" in d for d in bad["differences"])


async def test_snapshots_are_private(client: AsyncClient, ctx: dict[str, Any]) -> None:
    body = await get(client, ctx["student"])
    url = f"/api/v1/readiness/snapshots/{body['snapshot_id']}/verify"
    assert (await client.get(url)).status_code == 401
    assert (await client.get(url, headers=bearer(ctx["staff"]))).status_code == 404
    assert (
        await client.get(
            f"/api/v1/readiness/snapshots/{uuid.uuid4()}/verify", headers=bearer(ctx["student"])
        )
    ).status_code == 404
    assert (await get(client, ctx["staff"]))["snapshot_id"] != body["snapshot_id"]


async def test_there_is_one_snapshot_per_day_and_history_lists_them_newest_first(
    client: AsyncClient, ctx: dict[str, Any], session_factory: Sessions
) -> None:
    first = await get(client, ctx["student"])
    again = await get(client, ctx["student"])
    assert again["snapshot_id"] == first["snapshot_id"]  # the same day updates the same row
    assert await snapshot_count(session_factory) == 1

    async with session_factory() as session, session.begin():  # that snapshot becomes yesterday's
        await session.execute(
            update(ReadinessSnapshot).values(
                snapshot_date=ReadinessSnapshot.snapshot_date - timedelta(days=1)
            )
        )
    await practise(ctx, 0, 8, "6", "8")
    today = await get(client, ctx["student"])
    assert today["snapshot_id"] != first["snapshot_id"]
    history = (
        await client.get(
            "/api/v1/readiness/history?exam_slug=ssc-cgl", headers=bearer(ctx["student"])
        )
    ).json()
    assert [h["snapshot_id"] for h in history] == [today["snapshot_id"], first["snapshot_id"]]
    assert history[0]["components_with_evidence"] > history[1]["components_with_evidence"]
    assert all(
        set(h) == {"snapshot_id", "snapshot_date", "components_with_evidence", "scores"}
        for h in history
    )
    assert set(history[0]["scores"]) == {c["code"] for c in today["components"]}


async def test_the_number_of_queries_does_not_grow_with_the_data(
    client: AsyncClient, ctx: dict[str, Any], app: FastAPI
) -> None:
    await get(client, ctx["student"])
    with count_statements(app) as small:
        await get(client, ctx["student"])

    for index in range(3):
        await practise(ctx, index, 8, "6", "8")
    await take_mock(client, ctx, {1: CORRECT, 2: "A", 3: CORRECT})
    await get(client, ctx["student"])
    with count_statements(app) as large:
        await get(client, ctx["student"])

    selects = lambda s: [q for q in s if q.lstrip().upper().startswith("SELECT")]  # noqa: E731
    assert len(selects(large)) == len(selects(small))
    assert len(selects(small)) <= 12


async def test_the_migration_rewrites_a_legacy_snapshot_so_it_still_verifies(
    client: AsyncClient, ctx: dict[str, Any], session_factory: Sessions
) -> None:
    """A version-1 snapshot (with weights, an overall and a band in its JSON) is rewritten into
    the components-only shape by the migration's SQL, and then still reproduces."""
    import glob
    import importlib.util

    from sqlalchemy import text

    await practise(ctx, 0, 8, "6", "8")
    body = await get(client, ctx["student"])
    path = next(iter(glob.glob("migrations/versions/*_readiness_components_only.py")))
    spec = importlib.util.spec_from_file_location("readiness_components_only", path)
    assert spec is not None
    assert spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    async with session_factory() as session, session.begin():
        snapshot = await session.get(ReadinessSnapshot, uuid.UUID(body["snapshot_id"]))
        assert snapshot is not None
        weights = {c["code"]: "0.125" for c in body["components"]}
        legacy_components = [
            {
                "code": c["code"],
                "label": c["label"],
                "weight": "0.125",
                "score": c["score"],
                "evidence": c["evidence"],
            }
            for c in body["components"]
        ]
        snapshot.algorithm_version = 1
        snapshot.params = {**snapshot.params, "weights": weights}
        snapshot.result = {
            "overall": "50.0",
            "band": "developing",
            "data_completeness_pct": "40.0",
            "components": legacy_components,
        }

    async with session_factory() as session, session.begin():
        await session.execute(text(migration._REWRITE))

    async with session_factory() as session:
        snapshot = await session.get(ReadinessSnapshot, uuid.UUID(body["snapshot_id"]))
        assert snapshot is not None
        assert snapshot.algorithm_version == 2
        assert "weights" not in snapshot.params
        assert set(snapshot.result) == {
            "components",
            "components_with_evidence",
            "components_total",
        }
        assert all("weight" not in c for c in snapshot.result["components"])

    response = await client.get(
        f"/api/v1/readiness/snapshots/{body['snapshot_id']}/verify", headers=bearer(ctx["student"])
    )
    assert response.json()["reproducible"] is True, response.json()
