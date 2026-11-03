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
    ErrorClass,
    QuestionStat,
    TimeSignal,
)
from app.modules.assessments.models import AttemptAnswer, AttemptStatus, Test, TestAttempt
from app.modules.questions.models import Question

ALGORITHM_VERSION: Final = 1
CLASSIFIER_VERSION: Final = 1
CHANGED_MIND_AT: Final = 2  # answer changes at or above this, then wrong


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


def classify_error(signal: TimeSignal, difficulty: str, change_count: int) -> ErrorClass | None:
    """Rule set v1 for a wrong answer; None for a right one. Order matters: a changed answer is
    reported as such whatever the speed, because it is the most specific thing we know."""
    if signal in (TimeSignal.FAST_CORRECT, TimeSignal.SLOW_CORRECT):
        return None
    if change_count >= CHANGED_MIND_AT:
        return ErrorClass.CHANGED_MIND
    hard = difficulty == "hard"
    if signal == TimeSignal.FAST_WRONG:
        return ErrorClass.LIKELY_GUESS if hard else ErrorClass.CARELESS
    return ErrorClass.HARD_QUESTION if hard else ErrorClass.KNOWLEDGE_GAP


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
            select(
                AttemptAnswer.question_id,
                AttemptAnswer.time_spent_ms,
                AttemptAnswer.is_correct,
                AttemptAnswer.change_count,
                Question.difficulty,
            )
            .join(Question, Question.id == AttemptAnswer.question_id)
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
    for question_id, time_spent_ms, is_correct, change_count, difficulty in answers:
        stat = stats.get(question_id)
        benchmark = choose_benchmark(
            stat_attempts=stat.attempts if stat else None,
            stat_p50_ms=stat.p50_time_ms if stat else None,
            blueprint_ms=blueprint_ms,
            min_attempts=min_attempts,
        )
        signal = classify(time_spent_ms, benchmark.ms, correct=bool(is_correct))
        error = classify_error(signal, difficulty, change_count)
        values.append(
            {
                "attempt_id": attempt_id,
                "question_id": question_id,
                "signal": signal.value,
                "error_class": error.value if error else None,
                "classifier_version": CLASSIFIER_VERSION if error else None,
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
