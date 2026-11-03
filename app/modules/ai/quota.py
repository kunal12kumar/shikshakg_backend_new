"""AI quota: atomic, idempotent debit and refund over `ai_quota_counters` + `ai_quota_ledger`
(plan §11.6).

* A debit is one conditional upsert: the counter only moves if `used + amount <= limit`, so two
  concurrent requests can never overspend the last unit (no read-then-write race).
* The ledger row is inserted first under a unique key `(idempotency_key, quota_key, kind)`. A
  replay of the same request hits the conflict and charges nothing.
* A refund reverses exactly what that key debited, once. A failed job refunds with the job's
  key; already-validated questions stay in the bank (plan §12.5).
* All charges of one request succeed or fail together (savepoint). The caller's transaction
  also creates the job, so "charged but no job" cannot be committed.

Periods follow India time (UTC+5:30, no DST): a student's "day" and "month" roll over at IST
midnight, not UTC midnight.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from enum import StrEnum

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import RateLimitedError
from app.core.ids import uuid7
from app.modules.ai.models import AiQuotaCounter, QuotaKind
from app.modules.ai.policy import PolicyValues

IST = timezone(timedelta(hours=5, minutes=30))

FREE_MONTHLY_KEY = "free_monthly"
EXPLAIN_DAILY_KEY = "explain_daily"
TUTOR_FREE_KEY = "tutor_free_daily"


def exam_daily_key(exam_id: uuid.UUID) -> str:
    return f"exam:{exam_id}:daily"


class Period(StrEnum):
    DAILY = "daily"
    MONTHLY = "monthly"


def period_start(period: Period, now: datetime | None = None) -> date:
    local = (now or datetime.now(UTC)).astimezone(IST).date()
    return local.replace(day=1) if period is Period.MONTHLY else local


def next_reset(period: Period, now: datetime | None = None) -> datetime:
    start = period_start(period, now)
    if period is Period.DAILY:
        following = start + timedelta(days=1)
    else:
        following = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    return datetime(following.year, following.month, following.day, tzinfo=IST)


@dataclass(frozen=True, slots=True)
class QuotaCharge:
    quota_key: str
    limit: int
    period: Period


@dataclass(frozen=True, slots=True)
class QuotaStatus:
    quota_key: str
    used: int
    limit: int
    resets_at: datetime

    @property
    def remaining(self) -> int:
        return max(self.limit - self.used, 0)


class AiQuotaExceededError(RateLimitedError):
    code = "ai_quota_exceeded"
    default_message = "You've used your AI practice quota for now."


def charges_for(
    policy: PolicyValues, exam_id: uuid.UUID, *, has_exam_access: bool
) -> list[QuotaCharge]:
    """Paying students draw on the exam's daily allowance; everyone else on the small free
    monthly quota (owner decision D3: free tier = free previews + a small AI quota)."""
    if has_exam_access:
        return [QuotaCharge(exam_daily_key(exam_id), policy.exam_daily_units, Period.DAILY)]
    return [QuotaCharge(FREE_MONTHLY_KEY, policy.free_monthly_units, Period.MONTHLY)]


def explain_charge(policy: PolicyValues, *, has_exam_access: bool) -> QuotaCharge | None:
    """Free students get a daily cap on explanations; students with the product are uncapped."""
    if has_exam_access:
        return None
    return QuotaCharge(EXPLAIN_DAILY_KEY, policy.free_explanations_daily, Period.DAILY)


def tutor_charge(policy: PolicyValues, exam_id: uuid.UUID, *, has_exam_access: bool) -> QuotaCharge:
    """One unit per tutor reply, daily. Students with the exam's product have a larger allowance
    (counted per exam); everyone else a small free one."""
    if has_exam_access:
        return QuotaCharge(f"exam:{exam_id}:tutor_daily", policy.tutor_exam_daily_units, Period.DAILY)
    return QuotaCharge(TUTOR_FREE_KEY, policy.tutor_free_daily_units, Period.DAILY)


_DEBIT_COUNTER = text(
    """
    INSERT INTO ai_quota_counters (user_id, quota_key, period_start, used, limit_value)
    VALUES (:user_id, :quota_key, :period_start, :amount, :limit)
    ON CONFLICT (user_id, quota_key, period_start) DO UPDATE
       SET used = ai_quota_counters.used + :amount, limit_value = :limit
     WHERE ai_quota_counters.used + :amount <= :limit
    RETURNING used
    """
)

_LEDGER_INSERT = text(
    """
    INSERT INTO ai_quota_ledger
        (id, user_id, quota_key, period_start, kind, amount, idempotency_key, reference)
    VALUES (:id, :user_id, :quota_key, :period_start, :kind, :amount, :key, :reference)
    ON CONFLICT (idempotency_key, quota_key, kind) DO NOTHING
    RETURNING id
    """
)


class QuotaService:
    """Stateless: every method works inside the caller's transaction and never commits."""

    async def debit(
        self,
        session: AsyncSession,
        user_id: uuid.UUID,
        charges: Sequence[QuotaCharge],
        *,
        idempotency_key: str,
        amount: int = 1,
        reference: str | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Charge every quota or none. Returns False when the whole request was a replay that
        had already been charged; raises `AiQuotaExceededError` (charging nothing) otherwise."""
        if amount < 1:
            raise ValueError("amount must be >= 1")
        if not charges:
            raise ValueError("at least one charge is required")
        charged_any = False
        # Sorted: concurrent requests lock counters in the same order, so they cannot deadlock.
        async with session.begin_nested():
            for charge in sorted(charges, key=lambda c: c.quota_key):
                start = period_start(charge.period, now)
                if amount > charge.limit:
                    raise _exceeded(charge, used=0, now=now)
                inserted = await session.scalar(
                    _LEDGER_INSERT,
                    {
                        "id": uuid7(),
                        "user_id": user_id,
                        "quota_key": charge.quota_key,
                        "period_start": start,
                        "kind": QuotaKind.DEBIT,
                        "amount": amount,
                        "key": idempotency_key,
                        "reference": reference,
                    },
                )
                if inserted is None:
                    continue  # replay: this key already paid for this quota
                used = await session.scalar(
                    _DEBIT_COUNTER,
                    {
                        "user_id": user_id,
                        "quota_key": charge.quota_key,
                        "period_start": start,
                        "amount": amount,
                        "limit": charge.limit,
                    },
                )
                if used is None:
                    current = await session.scalar(
                        select(AiQuotaCounter.used).where(
                            AiQuotaCounter.user_id == user_id,
                            AiQuotaCounter.quota_key == charge.quota_key,
                            AiQuotaCounter.period_start == start,
                        )
                    )
                    raise _exceeded(charge, used=current or 0, now=now)
                charged_any = True
        return charged_any

    async def refund(
        self,
        session: AsyncSession,
        user_id: uuid.UUID,
        *,
        idempotency_key: str,
        reference: str | None = None,
    ) -> bool:
        """Give back what `idempotency_key` debited, exactly once. False if there was nothing
        to refund (never charged, or already refunded)."""
        debits = (
            await session.execute(
                text(
                    """
                    SELECT quota_key, period_start, amount FROM ai_quota_ledger
                     WHERE user_id = :user_id AND idempotency_key = :key AND kind = 'debit'
                     ORDER BY quota_key
                    """
                ),
                {"user_id": user_id, "key": idempotency_key},
            )
        ).all()
        refunded = False
        for quota_key, start, amount in debits:
            inserted = await session.scalar(
                _LEDGER_INSERT,
                {
                    "id": uuid7(),
                    "user_id": user_id,
                    "quota_key": quota_key,
                    "period_start": start,
                    "kind": QuotaKind.REFUND,
                    "amount": amount,
                    "key": idempotency_key,
                    "reference": reference,
                },
            )
            if inserted is None:
                continue  # already refunded
            await session.execute(
                text(
                    """
                    UPDATE ai_quota_counters SET used = GREATEST(used - :amount, 0)
                     WHERE user_id = :user_id AND quota_key = :quota_key
                       AND period_start = :period_start
                    """
                ),
                {
                    "amount": amount,
                    "user_id": user_id,
                    "quota_key": quota_key,
                    "period_start": start,
                },
            )
            refunded = True
        return refunded

    async def status(
        self,
        session: AsyncSession,
        user_id: uuid.UUID,
        charges: Sequence[QuotaCharge],
        *,
        now: datetime | None = None,
    ) -> list[QuotaStatus]:
        out: list[QuotaStatus] = []
        for charge in charges:
            used = await session.scalar(
                select(AiQuotaCounter.used).where(
                    AiQuotaCounter.user_id == user_id,
                    AiQuotaCounter.quota_key == charge.quota_key,
                    AiQuotaCounter.period_start == period_start(charge.period, now),
                )
            )
            out.append(
                QuotaStatus(
                    charge.quota_key, used or 0, charge.limit, next_reset(charge.period, now)
                )
            )
        return out


def _exceeded(charge: QuotaCharge, *, used: int, now: datetime | None) -> AiQuotaExceededError:
    return AiQuotaExceededError(
        details={
            "quota_key": charge.quota_key,
            "limit": charge.limit,
            "used": used,
            "resets_at": next_reset(charge.period, now).isoformat(),
        }
    )
