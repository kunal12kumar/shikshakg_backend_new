"""Content recommendations against real PostgreSQL: lectures for weak topics, continuing a course,
practice after a lecture, the next test, and where a new student should start. The point of most
of these tests is access: a student never gets a link to content they cannot open, only a prompt to
buy the cheapest product that unlocks it, and the number of queries does not grow with the
content."""

from contextlib import contextmanager
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.time import utcnow
from app.modules.analytics.models import UserTopicMastery
from app.modules.catalog.models import Exam, Topic
from app.modules.identity.models import User
from app.modules.recommendations.cache import RecommendationCache
from tests.assessment_helpers import build_test, give_test_series_access, start
from tests.commerce_helpers import create_active_product
from tests.course_helpers import build_course, give_course_access
from tests.helpers import bearer

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")


@pytest.fixture(autouse=True)
def no_cache(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests check the ranking and access rules while changing state between requests, with
    no events delivered, so they run with the cache off. Caching has its own test module."""
    monkeypatch.setattr(app.state.recommendations, "_cache", RecommendationCache(None))


URL = "/api/v1/recommendations?exam_slug=ssc-cgl&limit=20"


def beat(position: int, watched: int, seq: int) -> dict[str, Any]:
    return {"position_seconds": position, "watched_seconds": watched, "client_seq": seq}


@pytest.fixture
async def ctx(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], session_factory: Sessions
) -> dict[str, Any]:
    async with session_factory() as session:
        user_id = await session.scalar(
            select(User.id).where(User.email == student["user"]["email"])
        )
        topic = await session.scalar(select(Topic).where(Topic.slug == "mauryan-empire"))
        exam_id = await session.scalar(select(Exam.id).where(Exam.slug == "ssc-cgl"))
    assert topic is not None
    return {
        "student": student,
        "staff": staff,
        "user_id": user_id,
        "topic": topic,
        "exam_id": exam_id,
        "sessions": session_factory,
    }


async def make_weak(ctx: dict[str, Any], topic: Topic | None = None) -> None:
    topic = topic or ctx["topic"]
    async with ctx["sessions"]() as session, session.begin():
        session.add(
            UserTopicMastery(
                user_id=ctx["user_id"],
                exam_id=ctx["exam_id"],
                topic_id=topic.id,
                subject_id=topic.subject_id,
                weighted_right=Decimal("1"),
                weighted_total=Decimal("8"),
                attempted=8,
                correct=1,
                last_answered_at=utcnow(),
                half_life_days=Decimal(30),
            )
        )


async def course_on(
    client: AsyncClient, ctx: dict[str, Any], topic: Topic | None = None, **kwargs: Any
) -> dict[str, Any]:
    topic = topic or ctx["topic"]
    built = await build_course(client, ctx["staff"], **kwargs)
    for lecture_id in built["lectures"]:
        tagged = await client.put(
            f"/api/v1/admin/lectures/{lecture_id}/topics",
            headers=bearer(ctx["staff"]),
            json={"topics": [{"topic_id": str(topic.id)}]},
        )
        assert tagged.status_code == 200, tagged.text
    return built


async def recs(client: AsyncClient, user: dict[str, Any]) -> list[dict[str, Any]]:
    response = await client.get(URL, headers=bearer(user))
    assert response.status_code == 200, response.text
    items: list[dict[str, Any]] = response.json()["items"]
    return items


def by_code(items: list[dict[str, Any]], code: str) -> list[dict[str, Any]]:
    return [i for i in items if i["reason_code"] == code]


# ── lectures and entitlement ─────────────────────────────────────────────────────────────────


async def test_a_locked_lecture_becomes_a_purchase_prompt_that_never_reveals_the_lecture(
    client: AsyncClient, ctx: dict[str, Any]
) -> None:
    await make_weak(ctx)
    built = await course_on(client, ctx)
    cheap = await create_active_product(client, ctx["staff"], code="COURSE_CHEAP", amount="499.00")
    await create_active_product(client, ctx["staff"], code="COURSE_DEAR", amount="1499.00")

    response = await client.get(URL, headers=bearer(ctx["student"]))
    (item,) = by_code(response.json()["items"], "LECTURE_FOR_WEAK_TOPIC")
    assert item["access"] == "locked"
    assert item["action"] == {
        "kind": "purchase",
        "method": "GET",
        "path": "/api/v1/products/COURSE_CHEAP",
        "body": None,
        "requires_idempotency_key": False,
    }
    assert item["cta"]["product_code"] == cheap["code"]  # the cheapest product that unlocks it
    assert Decimal(item["cta"]["amount"]) == Decimal("499.00")
    assert "Included in" in item["reason"]
    # Nothing in the whole response mentions a lecture id or a lecture path.
    for lecture_id in built["lectures"]:
        assert lecture_id not in response.text
    assert "/lectures/" not in response.text


async def test_the_same_lecture_opens_once_the_student_holds_course_access(
    client: AsyncClient, ctx: dict[str, Any]
) -> None:
    await make_weak(ctx)
    built = await course_on(client, ctx)
    await give_course_access(client, ctx["staff"], ctx["student"])

    (item,) = by_code(await recs(client, ctx["student"]), "LECTURE_FOR_WEAK_TOPIC")
    assert (item["access"], item["cta"]) == ("open", None)
    assert item["action"]["path"] == f"/api/v1/lectures/{built['lectures'][0]}"


async def test_a_free_preview_lecture_is_open_without_any_purchase(
    client: AsyncClient, ctx: dict[str, Any]
) -> None:
    await make_weak(ctx)
    built = await course_on(client, ctx, free_first=True)
    (item,) = by_code(await recs(client, ctx["student"]), "LECTURE_FOR_WEAK_TOPIC")
    assert item["access"] == "open"
    assert item["action"]["path"].endswith(built["lectures"][0])


async def test_locked_content_with_nothing_to_buy_is_left_out_not_shown_as_a_dead_end(
    client: AsyncClient, ctx: dict[str, Any]
) -> None:
    await make_weak(ctx)
    await course_on(client, ctx)  # no product exists
    assert by_code(await recs(client, ctx["student"]), "LECTURE_FOR_WEAK_TOPIC") == []


async def test_purchase_prompts_can_be_switched_off(
    client: AsyncClient,
    ctx: dict[str, Any],
    app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await make_weak(ctx)
    await course_on(client, ctx)
    await create_active_product(client, ctx["staff"], code="COURSE_ONLY")
    monkeypatch.setattr(app.state.recommendations, "_prompts", False)
    assert by_code(await recs(client, ctx["student"]), "LECTURE_FOR_WEAK_TOPIC") == []


async def test_a_draft_course_is_never_recommended(
    client: AsyncClient, ctx: dict[str, Any]
) -> None:
    await make_weak(ctx)
    await course_on(client, ctx, publish=False)
    await give_course_access(client, ctx["staff"], ctx["student"])
    assert by_code(await recs(client, ctx["student"]), "LECTURE_FOR_WEAK_TOPIC") == []


# ── continue and practice-after-lecture ──────────────────────────────────────────────────────


async def test_after_finishing_a_lecture_the_student_is_told_to_practise_it_and_to_watch_the_next(
    client: AsyncClient, ctx: dict[str, Any]
) -> None:
    built = await course_on(client, ctx)
    await give_course_access(client, ctx["staff"], ctx["student"])
    student = ctx["student"]
    first, second = built["lectures"]
    assert (
        await client.get(f"/api/v1/lectures/{first}/playback", headers=bearer(student))
    ).status_code == 200  # opening it creates the enrollment

    resume = by_code(await recs(client, student), "CONTINUE_COURSE")
    assert resume[0]["action"]["path"].endswith(first)  # not finished yet: continue it

    done = await client.put(
        f"/api/v1/lectures/{first}/progress", headers=bearer(student), json=beat(560, 540, 1)
    )
    assert done.json()["completed"] is True
    items = await recs(client, student)
    (resume,) = by_code(items, "CONTINUE_COURSE")
    assert resume["action"]["path"].endswith(second)  # now the next lecture
    (practise,) = by_code(items, "LECTURE_COMPLETED_PRACTICE_NEXT")
    assert practise["action"]["kind"] == "practice_topic"
    assert practise["action"]["body"]["topic_slug"] == "mauryan-empire"
    assert practise["access"] == "open"
    assert practise["score"] > resume["score"]  # fresh practice beats continuing


async def test_a_lapsed_entitlement_turns_continue_into_a_purchase_prompt(
    client: AsyncClient, ctx: dict[str, Any], session_factory: Sessions
) -> None:
    built = await course_on(client, ctx)
    await give_course_access(client, ctx["staff"], ctx["student"])
    student = ctx["student"]
    await client.get(f"/api/v1/lectures/{built['lectures'][0]}/playback", headers=bearer(student))
    async with session_factory() as session, session.begin():
        from sqlalchemy import update

        from app.modules.commerce.models import Entitlement

        await session.execute(update(Entitlement).values(status="expired"))
    response = await client.get(URL, headers=bearer(student))
    (item,) = by_code(response.json()["items"], "CONTINUE_COURSE")
    assert item["access"] == "locked"
    assert item["action"]["kind"] == "purchase"
    for lecture_id in built["lectures"]:
        assert lecture_id not in response.text


# ── tests and getting started ────────────────────────────────────────────────────────────────


async def test_the_next_test_is_locked_without_the_series_then_opens_and_retires_once_taken(
    client: AsyncClient, ctx: dict[str, Any]
) -> None:
    student = ctx["student"]
    test = await build_test(client, ctx["staff"], ctx["sessions"])
    await create_active_product(
        client,
        ctx["staff"],
        code="SERIES_ONLY",
        product_type="TEST_SERIES",
        entitlement_type="TEST_SERIES_ACCESS",
        amount="299.00",
    )
    response = await client.get(URL, headers=bearer(student))
    (item,) = by_code(response.json()["items"], "NEXT_TEST")
    assert (item["access"], item["cta"]["product_code"]) == ("locked", "SERIES_ONLY")
    assert test["id"] not in response.text

    await give_test_series_access(client, ctx["staff"], student)
    (item,) = by_code(await recs(client, student), "NEXT_TEST")
    assert item["access"] == "open"
    assert item["action"]["path"] == f"/api/v1/tests/{test['id']}/attempts"

    started = await start(client, student, test["id"])
    await client.post(f"/api/v1/attempts/{started['attempt_id']}/submit", headers=bearer(student))
    assert by_code(await recs(client, student), "NEXT_TEST") == []  # nothing left to take


async def test_a_new_student_is_offered_a_free_test_to_start_with(
    client: AsyncClient, ctx: dict[str, Any]
) -> None:
    test = await build_test(client, ctx["staff"], ctx["sessions"], free=True)
    items = await recs(client, ctx["student"])
    (start_here,) = by_code(items, "START_HERE")
    assert start_here["access"] == "open"
    assert start_here["action"]["path"] == f"/api/v1/tests/{test['id']}/attempts"

    started = await start(client, ctx["student"], test["id"])  # having started, they are not new
    await client.post(
        f"/api/v1/attempts/{started['attempt_id']}/submit", headers=bearer(ctx["student"])
    )
    assert by_code(await recs(client, ctx["student"]), "START_HERE") == []


async def test_staff_are_never_shown_locked_content(
    client: AsyncClient, ctx: dict[str, Any]
) -> None:
    await build_test(client, ctx["staff"], ctx["sessions"])
    await create_active_product(
        client,
        ctx["staff"],
        code="SERIES_X",
        product_type="TEST_SERIES",
        entitlement_type="TEST_SERIES_ACCESS",
    )
    items = await recs(client, ctx["staff"])
    assert items
    assert all(i["access"] == "open" for i in items)


# ── no N+1 ───────────────────────────────────────────────────────────────────────────────────


@contextmanager
def count_statements(app: FastAPI) -> Any:
    engine = app.state.engine.sync_engine
    seen: list[str] = []

    def listener(_c: Any, _cur: Any, statement: str, *_: Any) -> None:
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", listener)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", listener)


async def test_the_number_of_queries_does_not_grow_with_the_content_or_the_topics(
    client: AsyncClient, ctx: dict[str, Any], app: FastAPI
) -> None:
    student = ctx["student"]
    await create_active_product(client, ctx["staff"], code="COURSE_N1")
    await make_weak(ctx)
    await course_on(client, ctx, slug="course-small")
    await recs(client, student)  # warm anything lazy (and take the first impression insert)

    with count_statements(app) as small:
        small_items = await recs(client, student)

    # Grow everything: more weak topics, each with its own course, plus more tests and series.
    async with ctx["sessions"]() as session:
        others = list(
            await session.scalars(
                select(Topic).where(Topic.slug != "mauryan-empire").order_by(Topic.slug).limit(5)
            )
        )
    for n, topic in enumerate(others):
        await make_weak(ctx, topic)
        await course_on(client, ctx, topic, slug=f"course-grow-{n}")
    await build_test(client, ctx["staff"], ctx["sessions"], code="GROW_A", year=2023)
    await build_test(client, ctx["staff"], ctx["sessions"], code="GROW_B", year=2022)
    await recs(client, student)

    with count_statements(app) as large:
        large_items = await recs(client, student)

    assert len(large_items) > len(small_items)  # more advice, from more content
    selects = lambda s: [q for q in s if q.lstrip().upper().startswith("SELECT")]  # noqa: E731
    assert len(selects(large)) == len(selects(small)), (
        "the list got longer and the SELECT count changed: a query per item (N+1)"
    )
    assert len(selects(small)) <= 16  # a small constant, not a function of the catalogue
