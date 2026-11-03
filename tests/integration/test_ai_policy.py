"""Versioned AI policies and the Redis Bedrock semaphore, against real PostgreSQL and Redis."""

import asyncio
import uuid
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import ConflictError
from app.modules.ai.models import AiPolicy
from app.modules.ai.policy import PolicyService, PolicyValues
from app.modules.catalog.models import Exam
from app.modules.identity.models import User
from app.platform.llm.semaphore import DistributedSemaphore, SemaphoreTimeoutError
from tests.helpers import bearer

Sessions = async_sessionmaker[AsyncSession]


@pytest.fixture
async def actor(staff: dict[str, Any], session_factory: Sessions) -> uuid.UUID:
    async with session_factory() as session:
        user = await session.scalar(select(User).where(User.email == staff["user"]["email"]))
    assert user is not None
    return user.id


@pytest.fixture
async def exam_id(seeded: None, session_factory: Sessions) -> uuid.UUID:
    async with session_factory() as session:
        exam = await session.scalar(select(Exam).limit(1))
    assert exam is not None
    return exam.id


async def test_defaults_apply_when_nothing_is_published(session_factory: Sessions) -> None:
    effective = await PolicyService(session_factory).get_effective(None)
    assert (effective.source, effective.version, effective.policy_id) == ("default", 0, None)
    assert effective.values == PolicyValues()


async def test_exam_policy_beats_global_beats_default(
    session_factory: Sessions, actor: uuid.UUID, exam_id: uuid.UUID
) -> None:
    service = PolicyService(session_factory)
    await service.publish_version(actor, exam_id=None, values=PolicyValues(exam_daily_units=20))
    other = uuid.uuid4()
    assert (await service.get_effective(other)).source == "global"
    assert (await service.get_effective(other)).values.exam_daily_units == 20

    await service.publish_version(actor, exam_id=exam_id, values=PolicyValues(exam_daily_units=5))
    effective = await service.get_effective(exam_id)
    assert (effective.source, effective.values.exam_daily_units) == ("exam", 5)


async def test_publishing_bumps_the_version_and_keeps_history(
    session_factory: Sessions, actor: uuid.UUID
) -> None:
    service = PolicyService(session_factory)
    first = await service.publish_version(actor, exam_id=None, values=PolicyValues())
    second = await service.publish_version(
        actor, exam_id=None, values=PolicyValues(free_monthly_units=9), note="raise free tier"
    )
    assert (first.version, second.version) == (1, 2)
    async with session_factory() as session:
        rows = (await session.scalars(select(AiPolicy).order_by(AiPolicy.version))).all()
    assert [(r.version, r.is_active) for r in rows] == [(1, False), (2, True)]
    assert (await service.get_effective(None)).values.free_monthly_units == 9


async def test_concurrent_publishes_leave_exactly_one_active_version(
    session_factory: Sessions, actor: uuid.UUID
) -> None:
    service = PolicyService(session_factory)
    await service.publish_version(actor, exam_id=None, values=PolicyValues())

    async def publish(n: int) -> bool:
        try:
            await service.publish_version(
                actor, exam_id=None, values=PolicyValues(free_monthly_units=n)
            )
        except ConflictError:
            return False
        return True

    outcomes = await asyncio.gather(*(publish(n) for n in range(6)))
    assert any(outcomes)
    async with session_factory() as session:
        rows = (await session.scalars(select(AiPolicy))).all()
    assert sum(r.is_active for r in rows) == 1
    assert len({r.version for r in rows}) == len(rows)  # no duplicate versions


async def test_unknown_exam_is_rejected(session_factory: Sessions, actor: uuid.UUID) -> None:
    from app.core.errors import NotFoundError

    with pytest.raises(NotFoundError):
        await PolicyService(session_factory).publish_version(
            actor, exam_id=uuid.uuid4(), values=PolicyValues()
        )


async def test_policy_api_is_admin_only(
    client: AsyncClient, student: dict[str, Any], staff: dict[str, Any]
) -> None:
    assert (await client.get("/api/v1/admin/ai/policy")).status_code == 401
    assert (await client.get("/api/v1/admin/ai/policy", headers=bearer(student))).status_code == 403
    assert (
        await client.put("/api/v1/admin/ai/policy", headers=bearer(student), json={"values": {}})
    ).status_code == 403

    current = await client.get("/api/v1/admin/ai/policy", headers=bearer(staff))
    assert current.status_code == 200
    assert current.json()["source"] == "default"
    assert current.json()["thresholds_calibrated"] is True

    published = await client.put(
        "/api/v1/admin/ai/policy",
        headers=bearer(staff),
        json={"values": {"free_monthly_units": 4}, "note": "test"},
    )
    assert published.status_code == 200
    assert published.json()["version"] == 1
    assert published.json()["values"]["free_monthly_units"] == 4


async def test_policy_api_rejects_typos_and_bad_values(
    client: AsyncClient, staff: dict[str, Any]
) -> None:
    for values in ({"dup_treshold": 0.9}, {"dup_threshold": 2}, {"free_monthly_units": -1}):
        response = await client.put(
            "/api/v1/admin/ai/policy", headers=bearer(staff), json={"values": values}
        )
        assert response.status_code == 422, values


async def test_publishing_is_audited(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    from app.platform.audit.models import AdminAuditLog

    await client.put("/api/v1/admin/ai/policy", headers=bearer(staff), json={"values": {}})
    async with session_factory() as session:
        actions = set(await session.scalars(select(AdminAuditLog.action)))
    assert "ai_policy.publish" in actions


# ── semaphore ────────────────────────────────────────────────────────────────────────────────


async def test_semaphore_never_exceeds_its_limit(redis_client: Redis) -> None:
    semaphore = DistributedSemaphore(redis_client, name="t1", limit=3)
    running = peak = 0

    async def work() -> None:
        nonlocal running, peak
        async with semaphore.slot(wait_seconds=10):
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.05)
            running -= 1

    await asyncio.gather(*(work() for _ in range(12)))
    assert peak == 3


async def test_semaphore_times_out_when_full_and_frees_on_release(redis_client: Redis) -> None:
    semaphore = DistributedSemaphore(redis_client, name="t2", limit=1)
    token = await semaphore.try_acquire()
    assert token is not None
    assert await semaphore.try_acquire() is None
    with pytest.raises(SemaphoreTimeoutError):
        async with semaphore.slot(wait_seconds=0.2):
            pass
    await semaphore.release(token)
    assert await semaphore.try_acquire() is not None


async def test_semaphore_slot_is_released_when_the_body_raises(redis_client: Redis) -> None:
    semaphore = DistributedSemaphore(redis_client, name="t3", limit=1)
    with pytest.raises(RuntimeError):
        async with semaphore.slot():
            raise RuntimeError("boom")
    assert await semaphore.try_acquire() is not None


async def test_crashed_holder_frees_its_slot_when_the_lease_expires(redis_client: Redis) -> None:
    semaphore = DistributedSemaphore(redis_client, name="t4", limit=1, lease_seconds=0.2)
    assert await semaphore.try_acquire() is not None  # never released: a "crashed" worker
    assert await semaphore.try_acquire() is None
    await asyncio.sleep(0.35)
    assert await semaphore.try_acquire() is not None


async def test_app_exposes_ai_services(app: FastAPI) -> None:
    assert isinstance(app.state.ai_policies, PolicyService)


async def test_staff_can_name_the_exam_by_slug(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions, exam_id: uuid.UUID
) -> None:
    """The console only knows an exam's slug, so the policy routes accept it as well as the id."""
    async with session_factory() as session:
        slug = await session.scalar(select(Exam.slug).where(Exam.id == exam_id))
    published = await client.put(
        "/api/v1/admin/ai/policy",
        headers=bearer(staff),
        json={"exam_slug": slug, "values": {"exam_daily_units": 7}, "note": "by slug"},
    )
    assert published.status_code == 200
    body = published.json()
    assert (body["source"], body["exam_slug"], body["exam_id"]) == ("exam", slug, str(exam_id))
    assert body["values"]["exam_daily_units"] == 7

    by_slug = await client.get(f"/api/v1/admin/ai/policy?exam_slug={slug}", headers=bearer(staff))
    by_id = await client.get(f"/api/v1/admin/ai/policy?exam_id={exam_id}", headers=bearer(staff))
    assert by_slug.json() == by_id.json()
    global_policy = await client.get("/api/v1/admin/ai/policy", headers=bearer(staff))
    assert (global_policy.json()["source"], global_policy.json()["exam_slug"]) == ("default", None)


async def test_a_wrong_or_conflicting_exam_is_refused_in_plain_terms(
    client: AsyncClient, staff: dict[str, Any], exam_id: uuid.UUID
) -> None:
    unknown = await client.get("/api/v1/admin/ai/policy?exam_slug=no-such-exam", headers=bearer(staff))
    assert (unknown.status_code, unknown.json()["error"]["code"]) == (404, "exam_not_found")
    clash = await client.put(
        "/api/v1/admin/ai/policy",
        headers=bearer(staff),
        json={"exam_id": str(uuid.uuid4()), "exam_slug": "ssc-cgl", "values": {}},
    )
    assert (clash.status_code, clash.json()["error"]["code"]) == (400, "exam_mismatch")
