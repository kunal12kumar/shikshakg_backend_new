"""Nightly question statistics (plan §13): attempts, correctness, time percentiles, empirical
difficulty and a "suspicious" flag for questions almost nobody gets right.

Each pass picks questions with graded answers submitted since their stats were computed and
recomputes them from the full history, so running twice, or after a crash, converges on the same
rows. The clock written to `computed_at` is deliberately a few minutes in the past: an attempt
that was submitted but not yet committed when the pass read the data is picked up by the next pass
instead of being missed for good.
"""

import uuid
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time import utcnow
from app.modules.analytics.models import QuestionStat
from app.modules.assessments.models import AttemptAnswer, AttemptStatus, TestAttempt

OVERLAP = timedelta(minutes=5)
_RATE = Decimal("0.0001")


def rate_of(correct: int, attempts: int) -> Decimal:
    return (Decimal(correct) / Decimal(attempts)).quantize(_RATE, rounding=ROUND_HALF_UP)


def is_suspicious(
    attempts: int, rate: Decimal, *, min_attempts: int, max_correct_rate: Decimal
) -> bool:
    return attempts >= min_attempts and rate < max_correct_rate


async def stale_question_ids(
    session: AsyncSession, *, limit: int, after: uuid.UUID | None = None
) -> list[uuid.UUID]:
    """Questions answered in a closed attempt after their stats were last computed (or never),
    in id order, starting after `after` so one pass moves forward even though the overlap window
    keeps very recent questions stale."""
    query = (
        select(AttemptAnswer.question_id)
        .join(TestAttempt, TestAttempt.id == AttemptAnswer.attempt_id)
        .join(QuestionStat, QuestionStat.question_id == AttemptAnswer.question_id, isouter=True)
        .where(
            TestAttempt.status != AttemptStatus.IN_PROGRESS,
            AttemptAnswer.is_correct.is_not(None),
            (QuestionStat.computed_at.is_(None))
            | (TestAttempt.submitted_at > QuestionStat.computed_at),
        )
        .group_by(AttemptAnswer.question_id)
        .order_by(AttemptAnswer.question_id)
        .limit(limit)
    )
    if after is not None:
        query = query.where(AttemptAnswer.question_id > after)
    return list(await session.scalars(query))


async def refresh_question_stats(
    session: AsyncSession,
    question_ids: list[uuid.UUID],
    *,
    min_attempts: int,
    suspicious_min_attempts: int,
    suspicious_max_correct_rate: Decimal,
    now: datetime | None = None,
) -> int:
    """Recompute and upsert the stats of these questions. Returns the number of rows written."""
    if not question_ids:
        return 0
    stamp = (now or utcnow()) - OVERLAP
    timed = AttemptAnswer.time_spent_ms > 0  # 0 means "not measured", not "instant"
    rows = (
        await session.execute(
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
    ).all()
    for row in rows:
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
