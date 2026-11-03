"""Closing an attempt: one transaction that flips the status, scores, and records the outcome.

`finalize_attempt` is the only place an attempt leaves `in_progress`. The user's submit, the
auto-submit sweeper and an admin action all call it, so they cannot disagree:

    UPDATE test_attempts SET status=... WHERE id=:a AND status='in_progress' RETURNING ...

exactly one caller gets the row (the others wait on its row lock, then match zero rows) and scores
it in the same transaction (plan §8 #11). Saves take a FOR SHARE lock on the attempt row, which
conflicts with that UPDATE, so an answer is either scored or rejected, never accepted-but-lost.
"""

import uuid
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import Integer, cast, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.logging import get_logger
from app.modules.assessments.models import (
    AttemptStatus,
    AttemptTopicStat,
    SubmitSource,
    TestAttempt,
)
from app.modules.assessments.scoring import Outcome, ScoredItem, score_attempt
from app.platform.outbox import publish_event

log = get_logger(__name__)

ATTEMPT_SUBMITTED_EVENT = "assessments.attempt_submitted"
SNAPSHOT_VERSION = 1


def build_snapshot(
    rows: list[tuple[uuid.UUID, uuid.UUID, Decimal, Decimal]], *, duration_seconds: int
) -> dict[str, Any]:
    """The marking scheme frozen when an attempt starts: (question, section, marks, negative)."""
    return {
        "version": SNAPSHOT_VERSION,
        "duration_seconds": duration_seconds,
        "questions": {
            str(question_id): {
                "section": str(section_id),
                "marks": str(marks),
                "negative": str(negative),
            }
            for question_id, section_id, marks, negative in rows
        },
    }


@dataclass(frozen=True, slots=True)
class FinalizeResult:
    scored_now: bool


async def finalize_attempt(
    session_factory: async_sessionmaker[AsyncSession],
    attempt_id: uuid.UUID,
    *,
    user_id: uuid.UUID | None,
    source: SubmitSource,
) -> FinalizeResult:
    """Close and score `attempt_id` if it is still in progress. `user_id` scopes the attempt to
    its owner for user calls (None for the sweeper and admins). Idempotent."""
    status = (
        AttemptStatus.SUBMITTED if source is SubmitSource.USER else AttemptStatus.AUTO_SUBMITTED
    )
    async with session_factory() as session, session.begin():
        closing = (
            update(TestAttempt)
            .where(TestAttempt.id == attempt_id, TestAttempt.status == AttemptStatus.IN_PROGRESS)
            .values(
                status=status,
                submit_source=source,
                submitted_at=func.now(),
                time_taken_seconds=cast(
                    func.extract(
                        "epoch",
                        func.least(func.now(), TestAttempt.deadline_at) - TestAttempt.started_at,
                    ),
                    Integer,
                ),
            )
            .returning(
                TestAttempt.id,
                TestAttempt.user_id,
                TestAttempt.test_id,
                TestAttempt.exam_id,
                TestAttempt.scoring_snapshot,
            )
        )
        if user_id is not None:
            closing = closing.where(TestAttempt.user_id == user_id)
        row = (await session.execute(closing)).one_or_none()
        if row is None:
            return FinalizeResult(scored_now=False)
        await _score_and_store(session, row.id, row.test_id, row.scoring_snapshot)
        await publish_event(
            session,
            event_type=ATTEMPT_SUBMITTED_EVENT,
            aggregate_type="attempt",
            aggregate_id=row.id,
            payload={
                "attempt_id": str(row.id),
                "user_id": str(row.user_id),
                "test_id": str(row.test_id),
                "exam_id": str(row.exam_id),
            },
        )
    log.info("assessments.attempt_closed", attempt_id=str(attempt_id), source=source.value)
    return FinalizeResult(scored_now=True)


async def _score_and_store(
    session: AsyncSession, attempt_id: uuid.UUID, test_id: uuid.UUID, snapshot: dict[str, Any]
) -> None:
    rows = (
        await session.execute(
            text(
                """
                SELECT tq.question_id, tq.position, q.correct_options, q.topic_id, q.subject_id,
                       aa.selected_options, COALESCE(aa.time_spent_ms, 0) AS time_spent_ms
                FROM test_questions tq
                JOIN questions q ON q.id = tq.question_id
                LEFT JOIN attempt_answers aa
                       ON aa.attempt_id = :attempt_id AND aa.question_id = tq.question_id
                WHERE tq.test_id = :test_id
                ORDER BY tq.position
                """
            ),
            {"attempt_id": attempt_id, "test_id": test_id},
        )
    ).all()
    marking: dict[str, dict[str, str]] = snapshot["questions"]
    items = [
        ScoredItem(
            key=str(r.question_id),
            marks=Decimal(marking[str(r.question_id)]["marks"]),
            negative_marks=Decimal(marking[str(r.question_id)]["negative"]),
            correct_options=frozenset(r.correct_options),
            selected_options=frozenset(r.selected_options or ()),
        )
        for r in rows
    ]
    result = score_attempt(items)

    await session.execute(
        update(TestAttempt)
        .where(TestAttempt.id == attempt_id)
        .values(
            score=result.score,
            max_score=result.max_score,
            negative_marks_total=result.negative_marks_total,
            attempted=result.attempted,
            correct=result.correct,
            incorrect=result.incorrect,
            skipped=result.skipped,
            accuracy_pct=result.accuracy_pct,
            score_pct=result.score_pct,
        )
    )

    answered = [
        (uuid.UUID(item.key), item.outcome is Outcome.CORRECT, item.marks_awarded)
        for item in result.items
        if item.outcome is not Outcome.SKIPPED
    ]
    if answered:
        await session.execute(
            text(
                """
                UPDATE attempt_answers aa SET is_correct = v.c, marks_awarded = v.m
                FROM unnest(CAST(:q AS uuid[]), CAST(:c AS boolean[]), CAST(:m AS numeric[]))
                     AS v(q, c, m)
                WHERE aa.attempt_id = :attempt_id AND aa.question_id = v.q
                """
            ),
            {
                "attempt_id": attempt_id,
                "q": [a[0] for a in answered],
                "c": [a[1] for a in answered],
                "m": [a[2] for a in answered],
            },
        )

    stats: dict[uuid.UUID, dict[str, Any]] = defaultdict(
        lambda: {"subject": None, "total": 0, "correct": 0, "incorrect": 0, "time": 0, "marks": 0}
    )
    for row, item in zip(rows, result.items, strict=True):
        if row.topic_id is None:
            continue
        stat = stats[row.topic_id]
        stat["subject"] = row.subject_id
        stat["total"] += 1
        stat["time"] += row.time_spent_ms
        stat["marks"] += item.marks_awarded
        if item.outcome is Outcome.CORRECT:
            stat["correct"] += 1
        elif item.outcome is Outcome.INCORRECT:
            stat["incorrect"] += 1
    if stats:
        await session.execute(
            insert(AttemptTopicStat).values(
                [
                    {
                        "attempt_id": attempt_id,
                        "topic_id": topic_id,
                        "subject_id": s["subject"],
                        "total": s["total"],
                        "attempted": s["correct"] + s["incorrect"],
                        "correct": s["correct"],
                        "incorrect": s["incorrect"],
                        "time_ms": s["time"],
                        "marks": s["marks"],
                    }
                    for topic_id, s in stats.items()
                ]
            )
        )


async def expired_attempt_ids(
    session: AsyncSession, *, grace_seconds: int, limit: int
) -> list[uuid.UUID]:
    """Attempts still open past deadline + grace, oldest deadline first (the sweeper's queue;
    ix_test_attempts_deadline_in_progress serves it)."""
    return list(
        await session.scalars(
            select(TestAttempt.id)
            .where(
                TestAttempt.status == AttemptStatus.IN_PROGRESS,
                TestAttempt.deadline_at
                < func.now() - func.make_interval(0, 0, 0, 0, 0, 0, grace_seconds),
            )
            .order_by(TestAttempt.deadline_at)
            .limit(limit)
        )
    )
