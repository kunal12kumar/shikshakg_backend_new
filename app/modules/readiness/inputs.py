"""Collects a student's `ReadinessInputs` from the database in a fixed number of queries (six),
however large the syllabus or the history."""

import uuid
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.analytics.mastery import MasteryParams, score_stored
from app.modules.analytics.models import (
    AttemptAnswerSignal,
    MistakeBookEntry,
    MistakeStatus,
    UserTopicMastery,
)
from app.modules.assessments.models import AttemptAnswer, AttemptStatus, Test, TestAttempt
from app.modules.catalog.models import ExamStage, ExamSyllabusTopic
from app.modules.questions.models import Question, SourceType
from app.modules.readiness.components import MockInput, ReadinessInputs, TopicInput

PYQ_WINDOW = timedelta(days=90)
RECENT_WINDOW = timedelta(days=30)
MOCKS_FETCHED = 10  # a few more than the model uses, so changing the parameter needs no re-query


async def syllabus_weights(session: AsyncSession, exam_id: uuid.UUID) -> dict[uuid.UUID, Decimal]:
    """Every syllabus topic of the exam with its weight (two decimals). Topics staff gave no
    weight take the mean of the known weights, or 1 when none are set, so an unweighted exam
    treats all its topics alike. One query."""
    rows = (
        await session.execute(
            select(ExamSyllabusTopic.topic_id, func.sum(ExamSyllabusTopic.weightage))
            .join(ExamStage, ExamStage.id == ExamSyllabusTopic.exam_stage_id)
            .where(ExamStage.exam_id == exam_id)
            .group_by(ExamSyllabusTopic.topic_id)
        )
    ).all()
    known = [w for _t, w in rows if w is not None and w > 0]
    default = (sum(known, Decimal(0)) / len(known)) if known else Decimal(1)
    return {
        topic_id: (weight if weight is not None and weight > 0 else default).quantize(
            Decimal("0.01")
        )
        for topic_id, weight in rows
    }


async def collect(
    session: AsyncSession,
    user_id: uuid.UUID,
    exam_id: uuid.UUID,
    now: datetime,
    mastery_params: MasteryParams,
) -> ReadinessInputs:
    closed = TestAttempt.status != AttemptStatus.IN_PROGRESS
    mine = (TestAttempt.user_id == user_id, TestAttempt.exam_id == exam_id, closed)

    # 1. the syllabus and its weights
    weights = await syllabus_weights(session, exam_id)

    # 2. the student's mastery per topic
    mastery = {
        row.topic_id: row
        for row in await session.scalars(
            select(UserTopicMastery).where(
                UserTopicMastery.user_id == user_id, UserTopicMastery.exam_id == exam_id
            )
        )
    }
    topics = []
    for topic_id, weight in sorted(weights.items(), key=lambda r: str(r[0])):
        row = mastery.get(topic_id)
        scored = score_stored(row, now, mastery_params) if row is not None else None
        topics.append(
            TopicInput(
                topic_id=str(topic_id),
                weight=weight,
                attempted=row.attempted if row is not None else 0,
                mastery_pct=scored.mastery_pct if scored is not None else None,
                confidence_pct=scored.confidence_pct if scored is not None else None,
                last_answered_at=row.last_answered_at.isoformat() if row is not None else None,
            )
        )

    # 3. previous-year-question accuracy (90 days) and 4. recent accuracy (30 days)
    pyq = (
        await session.execute(
            select(func.count(), func.count().filter(AttemptAnswer.is_correct.is_(True)))
            .select_from(AttemptAnswer)
            .join(TestAttempt, TestAttempt.id == AttemptAnswer.attempt_id)
            .join(Question, Question.id == AttemptAnswer.question_id)
            .where(
                *mine,
                TestAttempt.submitted_at > now - PYQ_WINDOW,
                AttemptAnswer.is_correct.is_not(None),
                Question.source_type == SourceType.PYQ,
            )
        )
    ).one()
    recent = (
        await session.execute(
            select(
                func.coalesce(func.sum(TestAttempt.attempted), 0),
                func.coalesce(func.sum(TestAttempt.correct), 0),
            ).where(*mine, TestAttempt.submitted_at > now - RECENT_WINDOW)
        )
    ).one()

    # 5. mock tests: closed attempts of staff-published tests (series and papers), newest first
    mock_rows = (
        await session.execute(
            select(TestAttempt.id, TestAttempt.submitted_at, TestAttempt.score_pct)
            .join(Test, Test.id == TestAttempt.test_id)
            .where(*mine, Test.owner_user_id.is_(None), TestAttempt.score_pct.is_not(None))
            .order_by(TestAttempt.submitted_at.desc(), TestAttempt.id)
            .limit(MOCKS_FETCHED)
        )
    ).all()

    # 6. speed (30 days) and the mistake book, in one round each
    speed = (
        await session.execute(
            select(AttemptAnswerSignal.signal, func.count())
            .join(TestAttempt, TestAttempt.id == AttemptAnswerSignal.attempt_id)
            .where(
                *mine,
                TestAttempt.submitted_at > now - RECENT_WINDOW,
                AttemptAnswerSignal.signal.in_(["fast_correct", "slow_correct"]),
            )
            .group_by(AttemptAnswerSignal.signal)
        )
    ).all()
    speed_counts = dict(speed)
    book = (
        await session.execute(
            select(
                func.count(),
                func.count().filter(MistakeBookEntry.next_review_at <= now),
            ).where(
                MistakeBookEntry.user_id == user_id,
                MistakeBookEntry.exam_id == exam_id,
                MistakeBookEntry.status == MistakeStatus.OPEN,
            )
        )
    ).one()

    return ReadinessInputs(
        as_of=now.isoformat(),
        topics=tuple(topics),
        pyq_answered=pyq[0],
        pyq_correct=pyq[1],
        mocks=tuple(
            MockInput(str(a), s.isoformat(), Decimal(p))
            for a, s, p in mock_rows
            if s is not None and p is not None
        ),
        accuracy_answered=int(recent[0]),
        accuracy_correct=int(recent[1]),
        fast_correct=int(speed_counts.get("fast_correct", 0)),
        slow_correct=int(speed_counts.get("slow_correct", 0)),
        open_mistakes=book[0],
        overdue_mistakes=book[1],
    )
