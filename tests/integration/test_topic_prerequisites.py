"""The prerequisite graph over HTTP against real PostgreSQL: staff edit it, anyone signed in reads
it, a circle is refused (even when two edits race), and every edit is audited."""

import asyncio
import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.catalog.models import Exam, ExamStage, ExamSyllabusTopic, Topic, TopicPrerequisite
from app.platform.audit.models import AdminAuditLog
from tests.helpers import bearer

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")


@pytest.fixture
async def topics(session_factory: Sessions) -> dict[str, Any]:
    async with session_factory() as session:
        exam_id = await session.scalar(select(Exam.id).where(Exam.slug == "ssc-cgl"))
        in_syllabus = list(
            (
                await session.execute(
                    select(Topic.id, Topic.name)
                    .join(ExamSyllabusTopic, ExamSyllabusTopic.topic_id == Topic.id)
                    .join(ExamStage, ExamStage.id == ExamSyllabusTopic.exam_stage_id)
                    .where(ExamStage.exam_id == exam_id)
                    .order_by(Topic.id)
                    .distinct()
                    .limit(4)
                )
            ).all()
        )
        syllabus_ids = set(
            await session.scalars(
                select(ExamSyllabusTopic.topic_id)
                .join(ExamStage, ExamStage.id == ExamSyllabusTopic.exam_stage_id)
                .where(ExamStage.exam_id == exam_id)
            )
        )
        outside = await session.scalar(
            select(Topic.id).where(Topic.id.not_in(syllabus_ids)).limit(1)
        )
    assert len(in_syllabus) == 4
    a, b, c, d = (str(row[0]) for row in in_syllabus)
    return {"a": a, "b": b, "c": c, "d": d, "outside": str(outside) if outside else None}


def put(client: AsyncClient, user: dict[str, Any], topic: str, ids: list[str]) -> Any:
    return client.put(
        f"/api/v1/admin/topics/{topic}/prerequisites",
        headers=bearer(user),
        json={"prerequisite_ids": ids},
    )


async def read(client: AsyncClient, user: dict[str, Any], topic: str) -> dict[str, Any]:
    response = await client.get(f"/api/v1/topics/{topic}/prerequisites", headers=bearer(user))
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def edge_count(sessions: Sessions) -> int:
    async with sessions() as session:
        return await session.scalar(select(func.count()).select_from(TopicPrerequisite)) or 0


async def test_only_staff_can_edit_and_only_signed_in_users_can_read(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], topics: dict[str, Any]
) -> None:
    assert (
        await client.put(
            f"/api/v1/admin/topics/{topics['b']}/prerequisites", json={"prerequisite_ids": []}
        )
    ).status_code == 401
    assert (await put(client, student, topics["b"], [topics["a"]])).status_code == 403
    assert (await client.get(f"/api/v1/topics/{topics['b']}/prerequisites")).status_code == 401
    assert (await client.get("/api/v1/exams/ssc-cgl/topic-graph")).status_code == 401
    assert (await put(client, staff, topics["b"], [topics["a"]])).status_code == 200


async def test_a_chain_reads_back_in_learning_order_with_what_it_unlocks(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], topics: dict[str, Any]
) -> None:
    assert (await put(client, staff, topics["b"], [topics["a"]])).status_code == 200
    assert (await put(client, staff, topics["c"], [topics["b"]])).status_code == 200

    c = await read(client, student, topics["c"])
    assert [t["topic_id"] for t in c["prerequisites"]] == [topics["b"]]  # direct only
    assert [t["topic_id"] for t in c["learning_order"]] == [
        topics["a"],
        topics["b"],
    ]  # foundations first
    assert c["unlocks"] == []
    a = await read(client, student, topics["a"])
    assert [t["topic_id"] for t in a["unlocks"]] == [topics["b"]]
    assert a["prerequisites"] == []


async def test_a_replace_is_a_full_replace_deduplicates_and_can_clear(
    client: AsyncClient, staff: dict[str, Any], topics: dict[str, Any], session_factory: Sessions
) -> None:
    body = (await put(client, staff, topics["d"], [topics["a"], topics["b"], topics["a"]])).json()
    assert sorted(t["topic_id"] for t in body["prerequisites"]) == sorted(
        [topics["a"], topics["b"]]
    )
    assert await edge_count(session_factory) == 2

    body = (await put(client, staff, topics["d"], [topics["c"]])).json()
    assert [t["topic_id"] for t in body["prerequisites"]] == [topics["c"]]
    assert await edge_count(session_factory) == 1

    assert (await put(client, staff, topics["d"], [])).json()["prerequisites"] == []
    assert await edge_count(session_factory) == 0


async def test_bad_edits_are_refused_and_change_nothing(
    client: AsyncClient, staff: dict[str, Any], topics: dict[str, Any], session_factory: Sessions
) -> None:
    await put(client, staff, topics["b"], [topics["a"]])
    before = await edge_count(session_factory)

    own = await put(client, staff, topics["b"], [topics["b"]])
    assert (own.status_code, own.json()["error"]["code"]) == (400, "self_prerequisite")
    ghost = await put(client, staff, topics["b"], [str(uuid.uuid4())])
    assert (ghost.status_code, ghost.json()["error"]["code"]) == (400, "unknown_topic")
    no_topic = await put(client, staff, str(uuid.uuid4()), [topics["a"]])
    assert (no_topic.status_code, no_topic.json()["error"]["code"]) == (404, "topic_not_found")
    too_many = await put(client, staff, topics["c"], [str(uuid.uuid4()) for _ in range(11)])
    assert too_many.status_code == 422

    assert await edge_count(session_factory) == before


async def test_a_circle_is_refused_with_the_cycle_and_the_graph_is_untouched(
    client: AsyncClient, staff: dict[str, Any], topics: dict[str, Any], session_factory: Sessions
) -> None:
    await put(client, staff, topics["b"], [topics["a"]])  # a -> b
    await put(client, staff, topics["c"], [topics["b"]])  # b -> c
    closing = await put(client, staff, topics["a"], [topics["c"]])  # c -> a would close it
    assert (closing.status_code, closing.json()["error"]["code"]) == (409, "prerequisite_cycle")
    cycle = closing.json()["error"]["details"]["cycle"]
    assert cycle[0] == cycle[-1]
    assert {topics["a"], topics["b"], topics["c"]} <= set(cycle)
    assert await edge_count(session_factory) == 2
    assert (await read(client, staff, topics["a"]))["prerequisites"] == []


async def test_two_edits_that_would_only_together_make_a_circle_cannot_both_succeed(
    client: AsyncClient, staff: dict[str, Any], topics: dict[str, Any], session_factory: Sessions
) -> None:
    first, second = await asyncio.gather(
        put(client, staff, topics["a"], [topics["b"]]),  # b -> a
        put(client, staff, topics["b"], [topics["a"]]),  # a -> b
    )
    assert sorted([first.status_code, second.status_code]) == [200, 409]
    assert await edge_count(session_factory) == 1  # exactly one edge survived: still acyclic


async def test_every_edit_is_audited(
    client: AsyncClient, staff: dict[str, Any], topics: dict[str, Any], session_factory: Sessions
) -> None:
    await put(client, staff, topics["b"], [topics["a"]])
    await put(client, staff, topics["b"], [topics["c"]])
    async with session_factory() as session:
        rows = (
            await session.scalars(
                select(AdminAuditLog)
                .where(AdminAuditLog.action == "catalog.topic_prerequisites_replaced")
                .order_by(AdminAuditLog.created_at)
            )
        ).all()
    assert len(rows) == 2
    assert rows[1].before == {"prerequisite_ids": [topics["a"]]}
    assert rows[1].after == {"prerequisite_ids": [topics["c"]]}


async def test_the_exam_graph_lists_syllabus_topics_in_learning_order_and_only_inside_edges(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], topics: dict[str, Any]
) -> None:
    await put(client, staff, topics["a"], [topics["c"]])  # c -> a
    await put(client, staff, topics["b"], [topics["a"]])  # a -> b
    if topics["outside"]:
        await put(client, staff, topics["d"], [topics["outside"]])  # an edge leaving the syllabus

    response = await client.get("/api/v1/exams/ssc-cgl/topic-graph", headers=bearer(student))
    assert response.status_code == 200, response.text
    body = response.json()
    order = [t["topic_id"] for t in body["topics"]]
    assert order.index(topics["c"]) < order.index(topics["a"]) < order.index(topics["b"])
    pairs = {(e["prerequisite_id"], e["topic_id"]) for e in body["edges"]}
    assert pairs == {(topics["c"], topics["a"]), (topics["a"], topics["b"])}
    assert (
        await client.get("/api/v1/exams/nope/topic-graph", headers=bearer(student))
    ).status_code == 404
    assert (
        await client.get(f"/api/v1/topics/{uuid.uuid4()}/prerequisites", headers=bearer(student))
    ).status_code == 404
