"""Time quadrants (plan §13, §33): was the answer fast or slow for that question, and right or wrong.

"Fast" is judged against the question's own population median once enough students have answered
it, and against the test's average seconds per question before that. The benchmark used is stored
with each signal and a signal is written once, so replaying an event can never rewrite history
with newer statistics.
"""

import uuid
from dataclasses import dataclass
from typing import Final

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.analytics.models import (
    AttemptAnswerSignal,
    BenchmarkSource,
    QuestionStat,
    TimeSignal,
)
from app.modules.assessments.models import AttemptAnswer, AttemptStatus, Test, TestAttempt

ALGORITHM_VERSION: Final = 1


@dataclass(frozen=True, slots=True)
class Benchmark:
    ms: int
    source: BenchmarkSource


def classify(time_spent_ms: int, benchmark_ms: int, *, correct: bool) -> TimeSignal:
    """At or under the benchmark counts as fast."""
    fast = time_spent_ms <= benchmark_ms
    if correct:
        return TimeSignal.FAST_CORRECT if fast else TimeSignal.SLOW_CORRECT
    return TimeSignal.FAST_WRONG if fast else TimeSignal.SLOW_WRONG


def choose_benchmark(
    *,
    stat_attempts: int | None,
    stat_p50_ms: int | None,
    blueprint_ms: int,
    min_attempts: int,
) -> Benchmark:
    """Population median when there is enough data behind it, else the blueprint time."""
    if stat_p50_ms and stat_attempts is not None and stat_attempts >= min_attempts:
        return Benchmark(stat_p50_ms, BenchmarkSource.POPULATION)
    return Benchmark(max(blueprint_ms, 1), BenchmarkSource.BLUEPRINT)


async def apply_attempt(session: AsyncSession, attempt_id: uuid.UUID, *, min_attempts: int) -> int:
    """Write the signals for a closed attempt's graded answers; existing rows are kept. Returns
    the number of rows written by this call (0 on a replay)."""
    attempt = await session.get(TestAttempt, attempt_id)
    if attempt is None or attempt.status == AttemptStatus.IN_PROGRESS:
        return 0
    test = await session.get(Test, attempt.test_id)
    if test is None or test.total_questions <= 0:
        return 0
    blueprint_ms = test.duration_seconds * 1000 // test.total_questions
    answers = (
        await session.execute(
            select(AttemptAnswer.question_id, AttemptAnswer.time_spent_ms, AttemptAnswer.is_correct)
            .where(AttemptAnswer.attempt_id == attempt_id, AttemptAnswer.is_correct.is_not(None))
            .order_by(AttemptAnswer.question_id)
        )
    ).all()
    if not answers:
        return 0
    stat_rows = await session.execute(
        select(QuestionStat.question_id, QuestionStat.attempts, QuestionStat.p50_time_ms).where(
            QuestionStat.question_id.in_([a.question_id for a in answers])
        )
    )
    stats = {row.question_id: row for row in stat_rows.all()}
    values = []
    for question_id, time_spent_ms, is_correct in answers:
        stat = stats.get(question_id)
        benchmark = choose_benchmark(
            stat_attempts=stat.attempts if stat else None,
            stat_p50_ms=stat.p50_time_ms if stat else None,
            blueprint_ms=blueprint_ms,
            min_attempts=min_attempts,
        )
        values.append(
            {
                "attempt_id": attempt_id,
                "question_id": question_id,
                "signal": classify(time_spent_ms, benchmark.ms, correct=bool(is_correct)).value,
                "time_spent_ms": time_spent_ms,
                "benchmark_ms": benchmark.ms,
                "benchmark_source": benchmark.source.value,
                "algorithm_version": ALGORITHM_VERSION,
            }
        )
    result = await session.execute(
        pg_insert(AttemptAnswerSignal)
        .values(values)
        .on_conflict_do_nothing(index_elements=["attempt_id", "question_id"])
        .returning(AttemptAnswerSignal.question_id)
    )
    return len(result.all())
