"""Adaptive practice, 9.3: a weak topic shares its places with its weak foundations, and within a
topic the questions chosen are the ones nearest the target difficulty by what students actually
achieved (not just the author's label), with suspicious questions used last."""

import uuid
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.time import utcnow
from app.modules.analytics.models import QuestionStat, UserTopicMastery
from app.modules.catalog.models import Exam, Topic
from app.modules.identity.models import User
from tests.ai_helpers import make_question
from tests.assessment_helpers import start
from tests.helpers import bearer

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")

URL = "/api/v1/analytics/practice/adaptive"


@pytest.fixture
async def ctx(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], session_factory: Sessions
) -> dict[str, Any]:
    async with session_factory() as session:
        user_id = await session.scalar(
            select(User.id).where(User.email == student["user"]["email"])
        )
        exam_id = await session.scalar(select(Exam.id).where(Exam.slug == "ssc-cgl"))
        topics = {
            t.slug: t
            for t in await session.scalars(
                select(Topic).where(Topic.slug.in_(["mauryan-empire", "fundamental-rights"]))
            )
        }
    return {
        "student": student,
        "staff": staff,
        "sessions": session_factory,
        "user_id": user_id,
        "exam_id": exam_id,
        "a": topics["mauryan-empire"],  # the weak topic
        "b": topics["fundamental-rights"],  # its foundation
    }


def post(client: AsyncClient, user: dict[str, Any], key: str, count: int) -> Any:
    return client.post(
        URL,
        headers=bearer(user) | {"Idempotency-Key": key},
        json={"exam_slug": "ssc-cgl", "count": count, "language": "hi"},
    )


async def questions(
    ctx: dict[str, Any], topic: Topic, n: int, difficulty: str = "medium"
) -> list[uuid.UUID]:
    made = []
    for i in range(n):
        async with ctx["sessions"]() as session, session.begin():
            made.append(
                await make_question(
                    session,
                    topic_slug=topic.slug,
                    translations={"hi": f"{topic.slug} प्रश्न {i} {uuid.uuid4().hex[:6]}"},
                    difficulty=difficulty,
                )
            )
    return made


async def weak(ctx: dict[str, Any], topic: Topic, right: str, total: str) -> None:
    async with ctx["sessions"]() as session, session.begin():
        session.add(
            UserTopicMastery(
                user_id=ctx["user_id"],
                exam_id=ctx["exam_id"],
                topic_id=topic.id,
                subject_id=topic.subject_id,
                weighted_right=Decimal(right),
                weighted_total=Decimal(total),
                attempted=int(Decimal(total)),
                correct=int(Decimal(right)),
                last_answered_at=utcnow(),
                half_life_days=Decimal(30),
            )
        )


async def chosen(client: AsyncClient, ctx: dict[str, Any], test_id: str) -> set[str]:
    started = await start(client, ctx["student"], test_id)
    return {q["question_id"] for q in started["questions"]}


def rationale(body: dict[str, Any], topic: Topic) -> dict[str, Any]:
    return next(t for t in body["topics"] if t["topic_id"] == str(topic.id))


async def test_a_weak_topic_shares_places_with_its_foundation_and_says_why(
    client: AsyncClient, ctx: dict[str, Any]
) -> None:
    a, b = ctx["a"], ctx["b"]
    await weak(ctx, a, "1", "8")  # A is badly weak; B was never practised
    ids_a = {str(q) for q in await questions(ctx, a, 30)}
    ids_b = {str(q) for q in await questions(ctx, b, 30)}

    before = (await post(client, ctx["student"], "without", 10)).json()
    without = await chosen(client, ctx, before["test_id"])
    assert rationale(before, a)["foundation_for"] is None
    from_b_before = len(without & ids_b)

    put = await client.put(
        f"/api/v1/admin/topics/{a.id}/prerequisites",
        headers=bearer(ctx["staff"]),
        json={"prerequisite_ids": [str(b.id)]},
    )
    assert put.status_code == 200, put.text

    after = (await post(client, ctx["student"], "with", 10)).json()
    with_graph = await chosen(client, ctx, after["test_id"])
    from_b_after = len(with_graph & ids_b)
    entry = rationale(after, b)
    assert entry["foundation_for"] == str(a.id)  # B is here because A needs it
    assert from_b_after > from_b_before  # the foundation really received places
    # It received what A gave up: its planned places are A's share moved, and they were filled.
    assert entry["planned"] >= 1
    assert entry["selected"] >= entry["planned"]
    assert len(with_graph) == 10  # the test is the same size: places moved, none added
    assert len(with_graph & ids_a) > 0  # and A is still practised


async def test_without_any_prerequisites_nothing_changes(
    client: AsyncClient, ctx: dict[str, Any]
) -> None:
    await weak(ctx, ctx["a"], "1", "8")
    await questions(ctx, ctx["a"], 12)
    body = (await post(client, ctx["student"], "plain", 6)).json()
    assert all(t["foundation_for"] is None for t in body["topics"])


async def test_questions_are_chosen_by_measured_difficulty_and_suspicious_ones_last(
    client: AsyncClient, ctx: dict[str, Any]
) -> None:
    a = ctx["a"]
    await weak(ctx, a, "3", "8")  # mastery ~42 %: level medium, so the target is hard
    q1 = (await questions(ctx, a, 1, "easy"))[0]  # authored easy, measured hard
    q2 = (await questions(ctx, a, 1, "medium"))[0]  # authored medium, measured hard
    q3 = (await questions(ctx, a, 1, "hard"))[0]  # authored hard, measured easy
    q4 = (await questions(ctx, a, 1, "easy"))[0]  # authored easy, only 10 answers so far
    q5 = (await questions(ctx, a, 1, "hard"))[0]  # measured hard but suspicious
    q6 = (await questions(ctx, a, 1, "medium"))[0]  # no statistics at all

    def stat(
        q: uuid.UUID, rate: str, attempts: int, *, enough: bool, suspicious: bool = False
    ) -> QuestionStat:
        return QuestionStat(
            question_id=q,
            attempts=attempts,
            correct=int(attempts * Decimal(rate)),
            correct_rate=Decimal(rate),
            p50_time_ms=30000,
            empirical_difficulty=(1 - Decimal(rate)) if enough else None,  # NULL: too few answers
            suspicious=suspicious,
        )

    async with ctx["sessions"]() as session, session.begin():
        session.add_all(
            [
                stat(q1, "0.2000", 40, enough=True),
                stat(q2, "0.3000", 40, enough=True),
                stat(q3, "0.9000", 40, enough=True),
                stat(q4, "0.1000", 10, enough=False),  # thin evidence: must be ignored
                stat(q5, "0.0500", 40, enough=True, suspicious=True),
            ]
        )

    body = (await post(client, ctx["student"], "measured", 3)).json()
    picked = await chosen(client, ctx, body["test_id"])
    # Nearest "hard" by measurement: q1 and q2 (measured hard) then q6 (medium, no statistics).
    # q3 (measured easy despite its label), q4 (thin stats, still easy), q5 (suspicious) wait.
    assert picked == {str(q1), str(q2), str(q6)}


async def test_a_suspicious_question_is_still_used_when_nothing_else_is_left(
    client: AsyncClient, ctx: dict[str, Any]
) -> None:
    a = ctx["a"]
    await weak(ctx, a, "3", "8")
    fine = (await questions(ctx, a, 1, "medium"))[0]
    odd = (await questions(ctx, a, 1, "hard"))[0]
    async with ctx["sessions"]() as session, session.begin():
        session.add(
            QuestionStat(
                question_id=odd,
                attempts=40,
                correct=2,
                correct_rate=Decimal("0.0500"),
                p50_time_ms=30000,
                empirical_difficulty=Decimal("0.9500"),
                suspicious=True,
            )
        )
    body = (await post(client, ctx["student"], "scarce", 2)).json()
    assert await chosen(client, ctx, body["test_id"]) == {
        str(fine),
        str(odd),
    }  # supply beats purity
