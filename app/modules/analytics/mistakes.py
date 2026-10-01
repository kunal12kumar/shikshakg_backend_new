"""Mistake book and spaced revision (plan §13, §35-§36).

The state of a (user, question) pair is a fold over the user's graded answers to that question
in submission order. Nothing is incremented in place: the handler for an attempt re-reads the
history of the questions the attempt touched and writes the folded result. A duplicated,
reordered or replayed event therefore lands on the same state.
"""

import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Final

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.ai.quota import IST
from app.modules.analytics.models import MistakeBookEntry, MistakeStatus
from app.modules.assessments.models import AttemptAnswer, AttemptStatus, TestAttempt
from app.modules.questions.models import Question

ALGORITHM_VERSION: Final = 1
DEFAULT_LADDER_DAYS: Final = (1, 3, 7, 21)
DEFAULT_RESOLVE_STREAK: Final = 3


@dataclass(frozen=True, slots=True)
class Answered:
    """One graded (not skipped) answer, in the order the attempts were submitted."""

    attempt_id: uuid.UUID
    at: datetime
    correct: bool


@dataclass(frozen=True, slots=True)
class MistakeState:
    status: MistakeStatus
    wrong_count: int
    correct_streak: int
    step: int
    first_wrong_at: datetime
    last_wrong_at: datetime
    next_review_at: datetime | None
    resolved_at: datetime | None
    last_attempt_id: uuid.UUID


def due_at(moment: datetime, days: int) -> datetime:
    """Start of the IST calendar day `days` after `moment`: a revision is "due today" from
    midnight, however late in the day the answer was given."""
    local = moment.astimezone(IST).date() + timedelta(days=days)
    return datetime.combine(local, time.min, tzinfo=IST).astimezone(UTC)


def fold_history(
    history: Sequence[Answered],
    *,
    ladder_days: Sequence[int] = DEFAULT_LADDER_DAYS,
    resolve_streak: int = DEFAULT_RESOLVE_STREAK,
) -> MistakeState | None:
    """None while the user has never answered the question wrongly.

    A wrong answer (re)opens the entry and restarts the ladder. A correct answer to an open
    entry moves one rung up and extends the streak; reaching `resolve_streak` resolves it. A
    correct answer to a resolved or unknown question changes nothing."""
    state: MistakeState | None = None
    for item in history:
        if not item.correct:
            state = MistakeState(
                status=MistakeStatus.OPEN,
                wrong_count=(state.wrong_count if state else 0) + 1,
                correct_streak=0,
                step=0,
                first_wrong_at=state.first_wrong_at if state else item.at,
                last_wrong_at=item.at,
                next_review_at=due_at(item.at, ladder_days[0]),
                resolved_at=None,
                last_attempt_id=item.attempt_id,
            )
        elif state is not None and state.status == MistakeStatus.OPEN:
            streak = state.correct_streak + 1
            step = min(state.step + 1, len(ladder_days) - 1)
            resolved = streak >= resolve_streak
            state = MistakeState(
                status=MistakeStatus.RESOLVED if resolved else MistakeStatus.OPEN,
                wrong_count=state.wrong_count,
                correct_streak=streak,
                step=step,
                first_wrong_at=state.first_wrong_at,
                last_wrong_at=state.last_wrong_at,
                next_review_at=None if resolved else due_at(item.at, ladder_days[step]),
                resolved_at=item.at if resolved else None,
                last_attempt_id=item.attempt_id,
            )
    return state


async def apply_attempt(
    session: AsyncSession,
    attempt_id: uuid.UUID,
    *,
    ladder_days: Sequence[int] = DEFAULT_LADDER_DAYS,
    resolve_streak: int = DEFAULT_RESOLVE_STREAK,
) -> int:
    """Refold the mistake-book rows for every question graded in this attempt. Returns the
    number of rows written. Safe to call any number of times, in any order."""
    attempt = await session.get(TestAttempt, attempt_id)
    if attempt is None or attempt.status == AttemptStatus.IN_PROGRESS:
        return 0
    touched = list(
        await session.scalars(
            select(AttemptAnswer.question_id).where(
                AttemptAnswer.attempt_id == attempt_id, AttemptAnswer.is_correct.is_not(None)
            )
        )
    )
    if not touched:
        return 0
    rows = (
        await session.execute(
            select(
                AttemptAnswer.question_id,
                AttemptAnswer.attempt_id,
                TestAttempt.submitted_at,
                AttemptAnswer.is_correct,
            )
            .join(TestAttempt, TestAttempt.id == AttemptAnswer.attempt_id)
            .where(
                TestAttempt.user_id == attempt.user_id,
                TestAttempt.status != AttemptStatus.IN_PROGRESS,
                TestAttempt.submitted_at.is_not(None),
                AttemptAnswer.question_id.in_(touched),
                AttemptAnswer.is_correct.is_not(None),
            )
            .order_by(TestAttempt.submitted_at, TestAttempt.id)
        )
    ).all()
    history: dict[uuid.UUID, list[Answered]] = defaultdict(list)
    for question_id, a_id, submitted_at, is_correct in rows:
        if submitted_at is None:  # excluded by the query; narrows the type
            continue
        history[question_id].append(Answered(a_id, submitted_at, bool(is_correct)))
    topic_rows = await session.execute(
        select(Question.id, Question.topic_id).where(Question.id.in_(touched))
    )
    topics = {question_id: topic_id for question_id, topic_id in topic_rows.all()}
    written = 0
    for question_id, items in history.items():
        state = fold_history(items, ladder_days=ladder_days, resolve_streak=resolve_streak)
        if state is None:
            continue
        values = {
            "user_id": attempt.user_id,
            "question_id": question_id,
            "exam_id": attempt.exam_id,
            "topic_id": topics.get(question_id),
            "status": state.status.value,
            "wrong_count": state.wrong_count,
            "correct_streak": state.correct_streak,
            "step": state.step,
            "first_wrong_at": state.first_wrong_at,
            "last_wrong_at": state.last_wrong_at,
            "next_review_at": state.next_review_at,
            "resolved_at": state.resolved_at,
            "last_attempt_id": state.last_attempt_id,
            "algorithm_version": ALGORITHM_VERSION,
        }
        update = {k: v for k, v in values.items() if k not in ("user_id", "question_id")}
        await session.execute(
            pg_insert(MistakeBookEntry)
            .values(**values)
            .on_conflict_do_update(index_elements=["user_id", "question_id"], set_=update)
        )
        written += 1
    return written
