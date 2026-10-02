"""Recommendation caching, event-driven invalidation, feedback and housekeeping against real
PostgreSQL and Redis. The headline: a cached list is served without touching the catalogue, and
every change that matters (an attempt analysed, a lecture completed, an entitlement changed, a
dismissal) retires it, so the student never sees advice that contradicts what they just did."""

import asyncio
import uuid
from collections.abc import Iterator
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.time import utcnow
from app.modules.analytics.models import UserTopicMastery
from app.modules.catalog.models import Exam, Topic
from app.modules.identity.models import User
from app.modules.recommendations.models import RecommendationImpression
from app.platform.outbox.models import OutboxEvent
from app.workers import runner
from app.workers.tasks.recommendations import (
    bump_recommendations,
    handle_entitlement_changed,
    handle_lecture_completed,
    purge_impressions,
)
from tests.commerce_helpers import create_active_product
from tests.course_helpers import build_course, give_course_access
from tests.helpers import bearer
from tests.integration.test_recommendations_content import count_statements

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")

URL = "/api/v1/recommendations?exam_slug=ssc-cgl"
FEEDBACK = "/api/v1/recommendations/feedback"
CATALOGUE_TABLES = ("mistake_book", "user_topic_mastery", "lectures", "products", "tests")


@pytest.fixture
def worker_runtime(monkeypatch: pytest.MonkeyPatch, app_settings: Settings) -> Iterator[None]:
    monkeypatch.setattr(runner, "get_settings", lambda: app_settings)
    monkeypatch.setattr(runner, "_loop", None)
    monkeypatch.setattr(runner, "_resources", None)
    yield
    runner._dispose_on_shutdown()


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


async def make_weak(ctx: dict[str, Any]) -> None:
    topic = ctx["topic"]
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


async def tag_course(client: AsyncClient, ctx: dict[str, Any]) -> dict[str, Any]:
    built = await build_course(client, ctx["staff"])
    for lecture_id in built["lectures"]:
        tagged = await client.put(
            f"/api/v1/admin/lectures/{lecture_id}/topics",
            headers=bearer(ctx["staff"]),
            json={"topics": [{"topic_id": str(ctx["topic"].id)}]},
        )
        assert tagged.status_code == 200, tagged.text
    return built


async def get(client: AsyncClient, user: dict[str, Any], suffix: str = "") -> dict[str, Any]:
    response = await client.get(URL + suffix, headers=bearer(user))
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def events(sessions: Sessions, event_type: str) -> list[OutboxEvent]:
    async with sessions() as session:
        return list(
            await session.scalars(select(OutboxEvent).where(OutboxEvent.event_type == event_type))
        )


async def _run(task: Any, *args: str) -> Any:
    return await asyncio.to_thread(lambda: task.apply(args=list(args)).get())


# ── caching ──────────────────────────────────────────────────────────────────────────────────


async def test_the_second_request_is_served_from_the_cache_without_touching_the_catalogue(
    client: AsyncClient, ctx: dict[str, Any], app: FastAPI
) -> None:
    await make_weak(ctx)
    first = await get(client, ctx["student"])
    assert first["cached"] is False

    with count_statements(app) as statements:
        second = await get(client, ctx["student"])
    assert second["cached"] is True
    assert second["batch_id"] == first["batch_id"]
    assert second["items"] == first["items"]
    touched = " ".join(statements).lower()
    for table in CATALOGUE_TABLES:
        assert table not in touched, f"a cached request still queried {table}"


async def test_a_cached_list_is_per_student_language_and_limit(
    client: AsyncClient, ctx: dict[str, Any], session_factory: Sessions
) -> None:
    await make_weak(ctx)
    mine = await get(client, ctx["student"])
    theirs = await get(client, ctx["staff"])
    assert theirs["batch_id"] != mine["batch_id"]
    assert theirs["cached"] is False  # not served the student's list

    shorter = await get(client, ctx["student"], "&limit=1")
    assert shorter["cached"] is False
    assert len(shorter["items"]) == 1

    async with session_factory() as session, session.begin():
        await session.execute(
            update(User).where(User.id == ctx["user_id"]).values(preferred_language="hi")
        )
    hindi = await get(client, ctx["student"])
    assert hindi["cached"] is False
    assert any("ऀ" <= ch <= "ॿ" for ch in hindi["items"][0]["title"])


async def test_the_cache_entry_expires(
    client: AsyncClient, ctx: dict[str, Any], app: FastAPI
) -> None:
    await make_weak(ctx)
    await get(client, ctx["student"])
    redis = app.state.recommendations._cache._redis
    keys = [k async for k in redis.scan_iter(f"rec:{ctx['user_id']}:*")]
    assert len(keys) == 1
    ttl = await redis.ttl(keys[0])
    assert 0 < ttl <= 300


async def test_a_redis_outage_costs_nothing_but_the_cache(
    client: AsyncClient, ctx: dict[str, Any], app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    await make_weak(ctx)

    class Down:
        def pipeline(self, *_: Any, **__: Any) -> Any:
            raise RedisConnectionError("down")

        async def set(self, *_: Any, **__: Any) -> None:
            raise RedisConnectionError("down")

    monkeypatch.setattr(app.state.recommendations._cache, "_redis", Down())
    body = await get(client, ctx["student"])
    assert body["cached"] is False
    assert body["items"]
    assert (await get(client, ctx["student"]))["cached"] is False  # no cache, still correct


async def test_concurrent_first_requests_share_one_logged_batch(
    client: AsyncClient, ctx: dict[str, Any], session_factory: Sessions
) -> None:
    await make_weak(ctx)
    bodies = await asyncio.gather(*(get(client, ctx["student"]) for _ in range(8)))
    assert len({b["batch_id"] for b in bodies}) == 1  # the advisory lock made them share one batch
    async with session_factory() as session:
        rows = await session.scalar(select(func.count()).select_from(RecommendationImpression))
    assert rows == len(bodies[0]["items"])


# ── invalidation ─────────────────────────────────────────────────────────────────────────────


async def test_a_bump_retires_the_cached_list_and_the_next_one_reflects_the_change(
    client: AsyncClient, ctx: dict[str, Any], app_settings: Settings
) -> None:
    first = await get(client, ctx["student"])
    assert first["items"] == [] or all(i["reason_code"] != "LOW_MASTERY" for i in first["items"])
    assert (await get(client, ctx["student"]))["cached"] is True

    await make_weak(ctx)  # the student becomes weak, but nothing has told the cache yet
    assert (await get(client, ctx["student"]))["cached"] is True  # still the old list (<= TTL)

    await bump_recommendations(app_settings, ctx["user_id"])  # what the analytics consumer does
    fresh = await get(client, ctx["student"])
    assert fresh["cached"] is False
    assert any(i["reason_code"] == "LOW_MASTERY" for i in fresh["items"])


async def test_buying_access_turns_a_locked_lecture_into_an_open_one_via_the_event(
    client: AsyncClient, ctx: dict[str, Any], session_factory: Sessions, worker_runtime: None
) -> None:
    await make_weak(ctx)
    built = await tag_course(client, ctx)
    await create_active_product(client, ctx["staff"], code="COURSE_BUY")

    before = await get(client, ctx["student"])
    lecture_item = next(i for i in before["items"] if i["reason_code"] == "LECTURE_FOR_WEAK_TOPIC")
    assert lecture_item["access"] == "locked"

    await give_course_access(client, ctx["staff"], ctx["student"])  # an admin grant
    changed = await events(session_factory, "commerce.entitlement_changed")
    assert changed
    assert str(ctx["user_id"]) in {e.payload["user_id"] for e in changed}
    assert (await get(client, ctx["student"]))["cached"] is True  # stale until the event runs

    assert await _run(handle_entitlement_changed, str(changed[-1].id)) == "bumped"
    after = await get(client, ctx["student"])
    assert after["cached"] is False
    now_open = next(i for i in after["items"] if i["reason_code"] == "LECTURE_FOR_WEAK_TOPIC")
    assert now_open["access"] == "open"
    assert now_open["action"]["path"] == f"/api/v1/lectures/{built['lectures'][0]}"


async def test_completing_a_lecture_publishes_one_event_and_refreshes_the_list(
    client: AsyncClient, ctx: dict[str, Any], session_factory: Sessions, worker_runtime: None
) -> None:
    built = await tag_course(client, ctx)
    await give_course_access(client, ctx["staff"], ctx["student"])
    student, first = ctx["student"], built["lectures"][0]
    await client.get(f"/api/v1/lectures/{first}/playback", headers=bearer(student))
    before = await get(client, student)
    assert not [i for i in before["items"] if i["reason_code"] == "LECTURE_COMPLETED_PRACTICE_NEXT"]

    beat = {"position_seconds": 560, "watched_seconds": 540, "client_seq": 1}
    done = await client.put(
        f"/api/v1/lectures/{first}/progress", headers=bearer(student), json=beat
    )
    assert done.json()["completed"] is True
    again = await client.put(
        f"/api/v1/lectures/{first}/progress", headers=bearer(student), json=beat | {"client_seq": 2}
    )
    assert again.json()["completed"] is True
    published = await events(session_factory, "courses.lecture_completed")
    assert len(published) == 1  # once per lecture, not once per heartbeat

    assert await _run(handle_lecture_completed, str(published[0].id)) == "bumped"
    after = await get(client, student)
    assert after["cached"] is False
    assert any(i["reason_code"] == "LECTURE_COMPLETED_PRACTICE_NEXT" for i in after["items"])


async def test_revoking_access_also_publishes_the_event(
    client: AsyncClient, ctx: dict[str, Any], session_factory: Sessions
) -> None:
    await give_course_access(client, ctx["staff"], ctx["student"])
    granted = len(await events(session_factory, "commerce.entitlement_changed"))
    listing = await client.get("/api/v1/entitlements", headers=bearer(ctx["student"]))
    entitlement_id = listing.json()[0]["id"]
    revoked = await client.post(
        f"/api/v1/admin/entitlements/{entitlement_id}/revoke",
        headers=bearer(ctx["staff"]),
        json={"reason": "test"},
    )
    assert revoked.status_code == 200, revoked.text
    assert len(await events(session_factory, "commerce.entitlement_changed")) == granted + 1


# ── feedback ─────────────────────────────────────────────────────────────────────────────────


async def test_feedback_is_validated_and_private(client: AsyncClient, ctx: dict[str, Any]) -> None:
    await make_weak(ctx)
    body = await get(client, ctx["student"])
    key = body["items"][0]["key"]
    ok = {"batch_id": body["batch_id"], "key": key, "outcome": "clicked"}

    assert (await client.post(FEEDBACK, json=ok)).status_code == 401
    bad = await client.post(
        FEEDBACK, headers=bearer(ctx["student"]), json=ok | {"outcome": "loved"}
    )
    assert bad.status_code == 422
    unknown = await client.post(
        FEEDBACK, headers=bearer(ctx["student"]), json=ok | {"batch_id": str(uuid.uuid4())}
    )
    assert (unknown.status_code, unknown.json()["error"]["code"]) == (
        404,
        "recommendation_not_found",
    )
    stranger = await client.post(FEEDBACK, headers=bearer(ctx["staff"]), json=ok)
    assert stranger.status_code == 404  # someone else's batch looks like no batch
    wrong_key = await client.post(
        FEEDBACK, headers=bearer(ctx["student"]), json=ok | {"key": "nope"}
    )
    assert wrong_key.status_code == 404


async def test_the_first_outcome_stands(
    client: AsyncClient, ctx: dict[str, Any], session_factory: Sessions
) -> None:
    await make_weak(ctx)
    body = await get(client, ctx["student"])
    payload = {"batch_id": body["batch_id"], "key": body["items"][0]["key"]}
    first = await client.post(
        FEEDBACK, headers=bearer(ctx["student"]), json=payload | {"outcome": "clicked"}
    )
    assert first.json() == {"recorded": True, "outcome": "clicked"}
    second = await client.post(
        FEEDBACK, headers=bearer(ctx["student"]), json=payload | {"outcome": "dismissed"}
    )
    assert second.json() == {"recorded": False, "outcome": "clicked"}
    async with session_factory() as session:
        row = await session.scalar(
            select(RecommendationImpression).where(
                RecommendationImpression.batch_id == uuid.UUID(body["batch_id"]),
                RecommendationImpression.rec_key == payload["key"],
            )
        )
    assert row is not None
    assert (row.outcome, row.outcome_at is not None) == ("clicked", True)


async def test_a_dismissed_item_disappears_at_once_and_returns_after_the_window(
    client: AsyncClient, ctx: dict[str, Any], session_factory: Sessions, app_settings: Settings
) -> None:
    await make_weak(ctx)
    body = await get(client, ctx["student"])
    weak = next(i for i in body["items"] if i["reason_code"] == "LOW_MASTERY")
    dismissed = await client.post(
        FEEDBACK,
        headers=bearer(ctx["student"]),
        json={"batch_id": body["batch_id"], "key": weak["key"], "outcome": "dismissed"},
    )
    assert dismissed.json()["recorded"] is True

    after = await get(client, ctx["student"])  # the dismissal retired the cache itself
    assert after["cached"] is False
    assert weak["key"] not in [i["key"] for i in after["items"]]

    async with session_factory() as session, session.begin():  # 8 days later
        await session.execute(
            update(RecommendationImpression)
            .where(RecommendationImpression.outcome == "dismissed")
            .values(outcome_at=utcnow() - timedelta(days=8))
        )
    await bump_recommendations(app_settings, ctx["user_id"])
    later = await get(client, ctx["student"])
    assert weak["key"] in [i["key"] for i in later["items"]]


# ── housekeeping ─────────────────────────────────────────────────────────────────────────────


async def test_the_purge_removes_only_old_impressions(
    client: AsyncClient, ctx: dict[str, Any], session_factory: Sessions, worker_runtime: None
) -> None:
    await make_weak(ctx)
    await get(client, ctx["student"])
    async with session_factory() as session, session.begin():
        for days in (200, 400):
            session.add(
                RecommendationImpression(
                    id=uuid.uuid4(),
                    user_id=ctx["user_id"],
                    exam_id=ctx["exam_id"],
                    batch_id=uuid.uuid4(),
                    list_hash="x",
                    position=0,
                    rec_key="old",
                    reason_code="LOW_MASTERY",
                    score=Decimal("0.5"),
                    algorithm_version=1,
                    served_at=utcnow() - timedelta(days=days),
                )
            )
    result = await asyncio.to_thread(lambda: purge_impressions.apply().get())
    assert result == {"deleted": 2}
    async with session_factory() as session:
        keys = set(await session.scalars(select(RecommendationImpression.rec_key)))
    assert "old" not in keys
    assert keys  # the recent impressions are kept
