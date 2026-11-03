"""Topic mastery v1 (plan §13, §34).

For each (user, exam, topic) the stored row is the *evidence*: recency-decayed, difficulty- and
source-weighted counts of right and wrong answers, taken as of the time of the user's latest
answer in that topic. Evidence is a pure function of the answer history, so recomputing it for the
topics an attempt touched is idempotent and order-independent (concurrency-test #12).

The score is read-time: decay the stored evidence by the time since the latest answer, then take
the Bayesian-smoothed accuracy `(a0 + right) / (a0 + b0 + total)`. Idleness therefore pulls a
topic back toward the prior and lowers confidence, without any background job. Confidence is the
effective sample size `n / (n + k)`, so one lucky answer never reads as mastery.

Everything here is behind `ALGORITHM_VERSION`; a v2 (IRT, Elo) replaces `fold_topic` and
`score` without a schema change.
"""

import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Final

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.analytics.models import UserTopicMastery
from app.modules.assessments.models import AttemptAnswer, AttemptStatus, TestAttempt
from app.modules.questions.models import Question, SourceType

ALGORITHM_VERSION: Final = 1
HISTORY_WINDOW: Final = timedelta(
    days=400
)  # older answers weigh under 0.0002 at a 30-day half-life

# A right answer to a hard question is stronger evidence than to an easy one; a wrong answer to an
# easy question is stronger evidence against than to a hard one.
DIFFICULTY_WEIGHT: Final = {"easy": 0.8, "medium": 1.0, "hard": 1.25}
_Q = Decimal("0.000001")


@dataclass(frozen=True, slots=True)
class MasteryParams:
    half_life_days: float = 30.0
    prior_right: float = 2.0
    prior_wrong: float = 2.0
    confidence_k: float = 5.0
    ai_weight: float = 0.7  # AI-generated questions count for less than reviewed PYQs


@dataclass(frozen=True, slots=True)
class Answer:
    at: datetime
    correct: bool
    difficulty: str
    source_type: str


@dataclass(frozen=True, slots=True)
class Evidence:
    weighted_right: Decimal
    weighted_total: Decimal
    attempted: int
    correct: int
    last_answered_at: datetime


@dataclass(frozen=True, slots=True)
class Score:
    mastery_pct: Decimal  # 0-100, one decimal
    confidence_pct: Decimal  # 0-100, one decimal
    effective_answers: Decimal


def _decay(days: float, half_life_days: float) -> float:
    return float(0.5 ** (max(days, 0.0) / half_life_days))


def fold_topic(answers: Sequence[Answer], params: MasteryParams) -> Evidence | None:
    """Evidence as of the latest answer. None when there is nothing to fold."""
    if not answers:
        return None
    t_ref = max(a.at for a in answers)
    right = total = 0.0
    n_correct = 0
    for a in answers:
        weight = _decay((t_ref - a.at).total_seconds() / 86400, params.half_life_days)
        if a.source_type == SourceType.AI_GENERATED:
            weight *= params.ai_weight
        dw = DIFFICULTY_WEIGHT.get(a.difficulty, 1.0)
        if a.correct:
            right += weight * dw
            total += weight * dw
            n_correct += 1
        else:
            total += weight / dw
    return Evidence(
        weighted_right=Decimal(right).quantize(_Q, rounding=ROUND_HALF_UP),
        weighted_total=Decimal(total).quantize(_Q, rounding=ROUND_HALF_UP),
        attempted=len(answers),
        correct=n_correct,
        last_answered_at=t_ref,
    )


def score(evidence: Evidence, now: datetime, params: MasteryParams) -> Score:
    """Smoothed accuracy and confidence after decaying the evidence to `now`."""
    factor = _decay(
        (now - evidence.last_answered_at).total_seconds() / 86400, params.half_life_days
    )
    right = float(evidence.weighted_right) * factor
    total = float(evidence.weighted_total) * factor
    mean = (params.prior_right + right) / (params.prior_right + params.prior_wrong + total)
    confidence = total / (total + params.confidence_k)
    one = Decimal("0.1")
    return Score(
        mastery_pct=(Decimal(mean * 100)).quantize(one, rounding=ROUND_HALF_UP),
        confidence_pct=(Decimal(confidence * 100)).quantize(one, rounding=ROUND_HALF_UP),
        effective_answers=Decimal(total).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
    )


def score_stored(row: UserTopicMastery, now: datetime, params: MasteryParams) -> Score:
    """Score a stored evidence row as of `now`. The decay uses the half-life the row was folded
    with (not today's setting); the prior and confidence constants come from `params`."""
    return score(
        Evidence(
            row.weighted_right,
            row.weighted_total,
            row.attempted,
            row.correct,
            row.last_answered_at,
        ),
        now,
        MasteryParams(
            half_life_days=float(row.half_life_days),
            prior_right=params.prior_right,
            prior_wrong=params.prior_wrong,
            confidence_k=params.confidence_k,
            ai_weight=params.ai_weight,
        ),
    )


async def apply_attempt(session: AsyncSession, attempt_id: uuid.UUID, params: MasteryParams) -> int:
    """Refold the evidence of every topic this attempt touched from the user's full (windowed)
    history in that topic. Returns the number of rows written."""
    attempt = await session.get(TestAttempt, attempt_id)
    if attempt is None or attempt.status == AttemptStatus.IN_PROGRESS:
        return 0
    topics = list(
        await session.scalars(
            select(Question.topic_id)
            .join(AttemptAnswer, AttemptAnswer.question_id == Question.id)
            .where(
                AttemptAnswer.attempt_id == attempt_id,
                AttemptAnswer.is_correct.is_not(None),
                Question.topic_id.is_not(None),
            )
            .distinct()
        )
    )
    if not topics:
        return 0
    mine = (
        TestAttempt.user_id == attempt.user_id,
        TestAttempt.exam_id == attempt.exam_id,
        TestAttempt.status != AttemptStatus.IN_PROGRESS,
        TestAttempt.submitted_at.is_not(None),
        AttemptAnswer.is_correct.is_not(None),
        Question.topic_id.in_(topics),
    )
    # The window hangs off the user's latest answer in these topics, not off the attempt being
    # processed, so replaying an old attempt reads exactly what replaying the newest one reads.
    latest = await session.scalar(
        select(func.max(TestAttempt.submitted_at))
        .join(AttemptAnswer, AttemptAnswer.attempt_id == TestAttempt.id)
        .join(Question, Question.id == AttemptAnswer.question_id)
        .where(*mine)
    )
    if latest is None:
        return 0
    rows = (
        await session.execute(
            select(
                Question.topic_id,
                Question.subject_id,
                TestAttempt.submitted_at,
                AttemptAnswer.is_correct,
                Question.difficulty,
                Question.source_type,
            )
            .join(AttemptAnswer, AttemptAnswer.attempt_id == TestAttempt.id)
            .join(Question, Question.id == AttemptAnswer.question_id)
            .where(*mine, TestAttempt.submitted_at >= latest - HISTORY_WINDOW)
        )
    ).all()
    by_topic: dict[uuid.UUID, list[Answer]] = defaultdict(list)
    subject_of: dict[uuid.UUID, uuid.UUID] = {}
    for topic_id, subject_id, at, is_correct, difficulty, source_type in rows:
        if topic_id is None or at is None:
            continue
        subject_of[topic_id] = subject_id
        by_topic[topic_id].append(Answer(at, bool(is_correct), difficulty, source_type))
    written = 0
    for topic_id, answers in sorted(by_topic.items(), key=lambda kv: str(kv[0])):
        evidence = fold_topic(answers, params)
        if evidence is None:
            continue
        values = {
            "user_id": attempt.user_id,
            "exam_id": attempt.exam_id,
            "topic_id": topic_id,
            "subject_id": subject_of[topic_id],
            "weighted_right": evidence.weighted_right,
            "weighted_total": evidence.weighted_total,
            "attempted": evidence.attempted,
            "correct": evidence.correct,
            "last_answered_at": evidence.last_answered_at,
            "half_life_days": Decimal(str(params.half_life_days)),
            "algorithm_version": ALGORITHM_VERSION,
        }
        await session.execute(
            pg_insert(UserTopicMastery)
            .values(**values)
            .on_conflict_do_update(
                index_elements=["user_id", "exam_id", "topic_id"],
                set_={
                    k: v for k, v in values.items() if k not in ("user_id", "exam_id", "topic_id")
                },
            )
        )
        written += 1
    return written
