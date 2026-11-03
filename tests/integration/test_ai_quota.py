"""AI quota against the real database: atomic debit, idempotent replay, refunds, all-or-nothing
multi-quota charges, and the race on the last unit (plan §11.6, §8)."""

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.ai.models import AiQuotaCounter, AiQuotaLedger
from app.modules.ai.quota import (
    AiQuotaExceededError,
    Period,
    QuotaCharge,
    QuotaService,
)
from app.modules.identity.models import User

Sessions = async_sessionmaker[AsyncSession]
SERVICE = QuotaService()
MONTHLY = QuotaCharge("free_monthly", 3, Period.MONTHLY)
NOW = datetime(2026, 9, 30, 6, 0, tzinfo=UTC)


@pytest.fixture
async def user_id(student: dict[str, Any], session_factory: Sessions) -> uuid.UUID:
    async with session_factory() as session:
        user = await session.scalar(select(User).where(User.email == student["user"]["email"]))
    assert user is not None
    return user.id


async def _debit(
    sessions: Sessions, user: uuid.UUID, charges: list[QuotaCharge], key: str, amount: int = 1
) -> bool:
    async with sessions() as session, session.begin():
        return await SERVICE.debit(
            session, user, charges, idempotency_key=key, amount=amount, now=NOW
        )


async def _used(sessions: Sessions, user: uuid.UUID, quota_key: str = "free_monthly") -> int:
    async with sessions() as session:
        return (
            await session.scalar(
                select(AiQuotaCounter.used).where(
                    AiQuotaCounter.user_id == user, AiQuotaCounter.quota_key == quota_key
                )
            )
            or 0
        )


async def test_debit_counts_up_to_the_limit_then_refuses(
    session_factory: Sessions, user_id: uuid.UUID
) -> None:
    for i in range(3):
        assert await _debit(session_factory, user_id, [MONTHLY], f"req-{i}") is True
    with pytest.raises(AiQuotaExceededError) as caught:
        await _debit(session_factory, user_id, [MONTHLY], "req-3")
    assert caught.value.status_code == 429
    assert caught.value.error_code == "ai_quota_exceeded"
    assert caught.value.details["limit"] == 3
    assert caught.value.details["used"] == 3
    assert await _used(session_factory, user_id) == 3


async def test_a_refused_debit_leaves_no_ledger_row(
    session_factory: Sessions, user_id: uuid.UUID
) -> None:
    await _debit(session_factory, user_id, [MONTHLY], "a", amount=3)
    with pytest.raises(AiQuotaExceededError):
        await _debit(session_factory, user_id, [MONTHLY], "b")
    async with session_factory() as session:
        keys = set(await session.scalars(select(AiQuotaLedger.idempotency_key)))
    assert keys == {"a"}


async def test_replaying_the_same_key_charges_once(
    session_factory: Sessions, user_id: uuid.UUID
) -> None:
    assert await _debit(session_factory, user_id, [MONTHLY], "same") is True
    assert await _debit(session_factory, user_id, [MONTHLY], "same") is False
    assert await _used(session_factory, user_id) == 1


async def test_a_request_larger_than_the_limit_is_refused(
    session_factory: Sessions, user_id: uuid.UUID
) -> None:
    with pytest.raises(AiQuotaExceededError):
        await _debit(session_factory, user_id, [MONTHLY], "big", amount=4)
    assert await _used(session_factory, user_id) == 0


async def test_refund_restores_the_unit_exactly_once(
    session_factory: Sessions, user_id: uuid.UUID
) -> None:
    await _debit(session_factory, user_id, [MONTHLY], "job-1", amount=2)
    for expected in (True, False):  # the second refund is a replay
        async with session_factory() as session, session.begin():
            assert await SERVICE.refund(session, user_id, idempotency_key="job-1") is expected
    assert await _used(session_factory, user_id) == 0


async def test_refund_without_a_debit_does_nothing(
    session_factory: Sessions, user_id: uuid.UUID
) -> None:
    async with session_factory() as session, session.begin():
        assert await SERVICE.refund(session, user_id, idempotency_key="never-charged") is False


async def test_multi_quota_charge_is_all_or_nothing(
    session_factory: Sessions, user_id: uuid.UUID
) -> None:
    daily = QuotaCharge("exam:x:daily", 1, Period.DAILY)
    await _debit(session_factory, user_id, [daily], "use-daily")  # daily now full
    with pytest.raises(AiQuotaExceededError):
        await _debit(session_factory, user_id, [MONTHLY, daily], "both")
    assert await _used(session_factory, user_id, "free_monthly") == 0  # monthly not charged
    async with session_factory() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(AiQuotaLedger)
                .where(AiQuotaLedger.idempotency_key == "both")
            )
            == 0
        )


async def test_refund_reverses_every_quota_the_key_charged(
    session_factory: Sessions, user_id: uuid.UUID
) -> None:
    daily = QuotaCharge("exam:x:daily", 5, Period.DAILY)
    await _debit(session_factory, user_id, [MONTHLY, daily], "job-2")
    async with session_factory() as session, session.begin():
        await SERVICE.refund(session, user_id, idempotency_key="job-2")
    assert await _used(session_factory, user_id, "free_monthly") == 0
    assert await _used(session_factory, user_id, "exam:x:daily") == 0


async def test_usage_resets_in_a_new_period(session_factory: Sessions, user_id: uuid.UUID) -> None:
    await _debit(session_factory, user_id, [MONTHLY], "sept", amount=3)
    next_month = datetime(2026, 10, 1, 6, 0, tzinfo=UTC)
    async with session_factory() as session, session.begin():
        assert await SERVICE.debit(
            session, user_id, [MONTHLY], idempotency_key="oct", now=next_month
        )


async def test_status_reports_remaining_and_reset(
    session_factory: Sessions, user_id: uuid.UUID
) -> None:
    await _debit(session_factory, user_id, [MONTHLY], "one", amount=2)
    async with session_factory() as session:
        [status] = await SERVICE.status(session, user_id, [MONTHLY], now=NOW)
    assert (status.used, status.limit, status.remaining) == (2, 3, 1)
    assert status.resets_at.date().isoformat() == "2026-10-01"


async def test_concurrent_requests_cannot_overspend_the_last_units(
    session_factory: Sessions, user_id: uuid.UUID
) -> None:
    limit = QuotaCharge("free_monthly", 5, Period.MONTHLY)

    async def attempt(i: int) -> bool:
        try:
            return await _debit(session_factory, user_id, [limit], f"race-{i}")
        except AiQuotaExceededError:
            return False

    results = await asyncio.gather(*(attempt(i) for i in range(16)))
    assert sum(results) == 5
    assert await _used(session_factory, user_id) == 5
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(AiQuotaLedger)) == 5


async def test_concurrent_replays_of_one_key_charge_once(
    session_factory: Sessions, user_id: uuid.UUID
) -> None:
    results = await asyncio.gather(
        *(_debit(session_factory, user_id, [MONTHLY], "dup") for _ in range(8))
    )
    assert sum(results) == 1
    assert await _used(session_factory, user_id) == 1


async def test_concurrent_refunds_of_one_key_refund_once(
    session_factory: Sessions, user_id: uuid.UUID
) -> None:
    await _debit(session_factory, user_id, [MONTHLY], "job-3", amount=2)
    await _debit(session_factory, user_id, [MONTHLY], "other", amount=1)

    async def refund() -> bool:
        async with session_factory() as session, session.begin():
            return await SERVICE.refund(session, user_id, idempotency_key="job-3")

    results = await asyncio.gather(*(refund() for _ in range(8)))
    assert sum(results) == 1
    assert await _used(session_factory, user_id) == 1  # only "other" remains


async def test_counter_constraints_hold_at_the_database_level(
    session_factory: Sessions, user_id: uuid.UUID
) -> None:
    """The CHECK is the backstop if application code ever gets this wrong."""
    from sqlalchemy.exc import IntegrityError

    async with session_factory() as session:
        session.add(
            AiQuotaCounter(
                user_id=user_id, quota_key="k", period_start=NOW.date(), used=5, limit_value=3
            )
        )
        with pytest.raises(IntegrityError):
            await session.commit()
