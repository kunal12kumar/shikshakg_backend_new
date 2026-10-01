"""Nightly question statistics (plan §13): attempts, correctness, time percentiles, empirical
difficulty and a "suspicious" flag for questions almost nobody gets right.

Work is driven by a *dirty set*: when an attempt's analytics run, every question it graded is
recorded in `question_stats_dirty`. The nightly pass claims a batch of those ids (`DELETE …
RETURNING` with `SKIP LOCKED`, in the same transaction as the recompute, so a crash puts them back)
and recomputes each question from its full answer history. The cost is proportional to the new
answers, not to every answer ever given; running twice, or after a crash, converges on the same
rows. A question marked dirty while a pass is recomputing it is simply claimed again next time.
"""

import uuid
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import Select, delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time import utcnow
from app.modules.analytics.models import QuestionStat, QuestionStatsDirty
from app.modules.assessments.models import AttemptAnswer, AttemptStatus, TestAttempt

_RATE = Decimal("0.0001")


def rate_of(correct: int, attempts: int) -> Decimal:
    return (Decimal(correct) / Decimal(attempts)).quantize(_RATE, rounding=ROUND_HALF_UP)


def is_suspicious(
    attempts: int, rate: Decimal, *, min_attempts: int, max_correct_rate: Decimal
) -> bool:
    return attempts >= min_attempts and rate < max_correct_rate


async def mark_dirty(session: AsyncSession, attempt_id: uuid.UUID) -> int:
    """Record every question this attempt graded as needing a stats refresh. Idempotent."""
    result = await session.execute(
        pg_insert(QuestionStatsDirty)
        .from_select(
            ["question_id"],
            select(AttemptAnswer.question_id).where(
                AttemptAnswer.attempt_id == attempt_id, AttemptAnswer.is_correct.is_not(None)
            ),
        )
        .on_conflict_do_nothing(index_elements=["question_id"])
        .returning(QuestionStatsDirty.question_id)
    )
    return len(result.all())


async def claim_dirty(session: AsyncSession, *, limit: int) -> list[uuid.UUID]:
    """Take up to `limit` dirty question ids (smallest first). The rows are deleted in the caller's
    transaction, so if the recompute that follows fails they reappear; other workers skip them."""
    victims = (
        select(QuestionStatsDirty.question_id)
        .order_by(QuestionStatsDirty.question_id)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    result = await session.execute(
        delete(QuestionStatsDirty)
        .where(QuestionStatsDirty.question_id.in_(victims))
        .returning(QuestionStatsDirty.question_id)
    )
    return sorted(result.scalars().all())


def aggregate_stmt(question_ids: list[uuid.UUID]) -> Select[Any]:
    """Per-question totals over every graded answer in a closed attempt. A time of 0 means "not
    measured", so it is left out of the percentiles."""
    timed = AttemptAnswer.time_spent_ms > 0
    return (
        select(
            AttemptAnswer.question_id,
            func.count().label("attempts"),
            func.count().filter(AttemptAnswer.is_correct.is_(True)).label("correct"),
            func.percentile_cont(0.5)
            .within_group(AttemptAnswer.time_spent_ms)
            .filter(timed)
            .label("p50"),
            func.percentile_cont(0.9)
            .within_group(AttemptAnswer.time_spent_ms)
            .filter(timed)
            .label("p90"),
        )
        .join(TestAttempt, TestAttempt.id == AttemptAnswer.attempt_id)
        .where(
            TestAttempt.status != AttemptStatus.IN_PROGRESS,
            AttemptAnswer.is_correct.is_not(None),
            AttemptAnswer.question_id.in_(question_ids),
        )
        .group_by(AttemptAnswer.question_id)
    )


async def refresh_question_stats(
    session: AsyncSession,
    question_ids: list[uuid.UUID],
    *,
    min_attempts: int,
    suspicious_min_attempts: int,
    suspicious_max_correct_rate: Decimal,
) -> int:
    """Recompute and upsert the stats of these questions. Returns the number of rows written."""
    if not question_ids:
        return 0
    rows = (await session.execute(aggregate_stmt(question_ids))).all()
    stamp = utcnow()
    for row in sorted(rows, key=lambda r: str(r.question_id)):  # one lock order for all workers
        rate = rate_of(row.correct, row.attempts)
        values = {
            "question_id": row.question_id,
            "attempts": row.attempts,
            "correct": row.correct,
            "correct_rate": rate,
            "p50_time_ms": None if row.p50 is None else round(row.p50),
            "p90_time_ms": None if row.p90 is None else round(row.p90),
            "empirical_difficulty": (1 - rate) if row.attempts >= min_attempts else None,
            "suspicious": is_suspicious(
                row.attempts,
                rate,
                min_attempts=suspicious_min_attempts,
                max_correct_rate=suspicious_max_correct_rate,
            ),
            "computed_at": stamp,
        }
        await session.execute(
            pg_insert(QuestionStat)
            .values(**values)
            .on_conflict_do_update(
                index_elements=["question_id"],
                set_={k: v for k, v in values.items() if k != "question_id"},
            )
        )
    return len(rows)
