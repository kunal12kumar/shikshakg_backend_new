"""The daily quiz: staff pick a published, free test for each India day of an exam, and students
open today's. The quiz is an ordinary test, so attempting it, scoring it and crediting the streak
all go through the normal test routes; nothing here duplicates them."""

import uuid
from datetime import date

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.db.errors import UNIQUE_VIOLATION, violation
from app.modules.assessments.models import AttemptStatus, Test, TestAttempt, TestStatus
from app.modules.catalog.models import Exam
from app.modules.dailyquiz.models import DailyQuiz
from app.modules.examevents.service import today_ist
from app.platform.audit import record_admin_action

MAX_RANGE_DAYS = 120
_FINISHED = (AttemptStatus.SUBMITTED.value, AttemptStatus.AUTO_SUBMITTED.value)


class QuizDayOut(BaseModel):
    date: date
    test_id: uuid.UUID
    test_title: str
    # Staff see this so a quiz whose test was later archived is not a surprise on the day.
    test_status: str


class TodaysQuizOut(BaseModel):
    date: date
    test_id: uuid.UUID
    title: str
    question_count: int
    duration_minutes: int
    attempted: bool
    in_progress_attempt_id: uuid.UUID | None


class DailyQuizService:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    # ── staff ────────────────────────────────────────────────────────────────────────────────

    async def list_days(self, exam_slug: str, start: date, end: date) -> list[QuizDayOut]:
        if end < start:
            raise BadRequestError("The end of the range is before its start.", code="invalid_range")
        if (end - start).days > MAX_RANGE_DAYS:
            raise BadRequestError(
                f"Ask for at most {MAX_RANGE_DAYS} days at a time.", code="range_too_long"
            )
        async with self._sessions() as session:
            exam = await _exam(session, exam_slug)
            rows = (
                await session.execute(
                    select(DailyQuiz, Test)
                    .join(Test, Test.id == DailyQuiz.test_id)
                    .where(DailyQuiz.exam_id == exam.id, DailyQuiz.day.between(start, end))
                    .order_by(DailyQuiz.day)
                )
            ).all()
        return [_day_out(quiz, test) for quiz, test in rows]

    async def schedule(
        self, actor: uuid.UUID, exam_slug: str, day: date, test_id: uuid.UUID
    ) -> QuizDayOut:
        """Set, or replace, the quiz of a day. Rules, in the order they are checked: not a day that
        has passed; the test is a catalogue test of this exam that is published and free; it is not
        already another day's quiz; and a day whose quiz students have already attempted cannot be
        swapped."""
        if day < today_ist():
            raise ConflictError("A quiz cannot be set for a day that has passed.", code="date_in_past")
        try:
            async with self._sessions() as session, session.begin():
                exam = await _exam(session, exam_slug)
                test = await session.get(Test, test_id)
                if test is None or test.owner_user_id is not None:
                    raise NotFoundError("Test not found.", code="test_not_found")
                if test.exam_id != exam.id:
                    raise ConflictError("That test belongs to another exam.", code="test_exam_mismatch")
                if test.status != TestStatus.PUBLISHED.value:
                    raise ConflictError(
                        "Only a published test can be the daily quiz.", code="test_not_published"
                    )
                if not test.is_free_preview:
                    raise ConflictError(
                        "The daily quiz is for every student, so its test must be a free preview.",
                        code="test_not_free",
                    )
                elsewhere = await session.scalar(
                    select(DailyQuiz).where(DailyQuiz.test_id == test_id, DailyQuiz.day != day)
                )
                if elsewhere is not None:
                    raise ConflictError(
                        f"This test is already the quiz for {elsewhere.day.isoformat()}. "
                        "Students would see the same questions twice.",
                        code="test_already_scheduled",
                        details={"date": elsewhere.day.isoformat()},
                    )
                current = await session.scalar(
                    select(DailyQuiz)
                    .where(DailyQuiz.exam_id == exam.id, DailyQuiz.day == day)
                    .with_for_update()
                )
                if current is not None and current.test_id == test_id:
                    return _day_out(current, test)  # already set: nothing to do
                before: dict[str, str] | None = None
                if current is not None:
                    old = await session.get(Test, current.test_id)
                    if old is not None and old.locked_at is not None:
                        raise ConflictError(
                            "Students have already attempted this day's quiz, so it cannot be swapped.",
                            code="quiz_has_attempts",
                        )
                    before = {"test_id": str(current.test_id)}
                    current.test_id = test_id
                    current.created_by = actor
                    quiz = current
                else:
                    quiz = DailyQuiz(exam_id=exam.id, day=day, test_id=test_id, created_by=actor)
                    session.add(quiz)
                await session.flush()
                await record_admin_action(
                    session,
                    actor_user_id=actor,
                    action="daily_quiz.scheduled",
                    entity_type="daily_quiz",
                    entity_id=f"{exam.slug}:{day.isoformat()}",
                    before=before,
                    after={"test_id": str(test_id), "title": test.title},
                )
                return _day_out(quiz, test)
        except IntegrityError as exc:  # another request scheduled the same test a moment earlier
            if violation(exc).sqlstate == UNIQUE_VIOLATION:
                raise ConflictError(
                    "This test is already the quiz for another day.", code="test_already_scheduled"
                ) from exc
            raise

    async def clear(self, actor: uuid.UUID, exam_slug: str, day: date) -> None:
        """Remove a future day's quiz. Today's and earlier days are locked: students may already
        have seen them."""
        async with self._sessions() as session, session.begin():
            exam = await _exam(session, exam_slug)
            quiz = await session.scalar(
                select(DailyQuiz)
                .where(DailyQuiz.exam_id == exam.id, DailyQuiz.day == day)
                .with_for_update()
            )
            if quiz is None:
                raise NotFoundError("No quiz is set for that day.", code="not_scheduled")
            if day <= today_ist():
                raise ConflictError(
                    "Today's quiz and earlier days cannot be removed.", code="date_locked"
                )
            test_id = quiz.test_id
            await session.delete(quiz)
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="daily_quiz.cleared",
                entity_type="daily_quiz",
                entity_id=f"{exam.slug}:{day.isoformat()}",
                before={"test_id": str(test_id)},
            )

    # ── students ─────────────────────────────────────────────────────────────────────────────

    async def today(self, user_id: uuid.UUID, exam_slug: str) -> TodaysQuizOut:
        today = today_ist()
        async with self._sessions() as session:
            exam = await _exam(session, exam_slug)
            row = (
                await session.execute(
                    select(DailyQuiz, Test)
                    .join(Test, Test.id == DailyQuiz.test_id)
                    .where(DailyQuiz.exam_id == exam.id, DailyQuiz.day == today)
                )
            ).first()
            # A quiz whose test was archived since is no quiz at all, not a broken one.
            if row is None or row.Test.status != TestStatus.PUBLISHED.value:
                raise NotFoundError("There is no daily quiz today.", code="no_daily_quiz")
            test = row.Test
            attempts = (
                await session.execute(
                    select(TestAttempt.id, TestAttempt.status).where(
                        TestAttempt.user_id == user_id, TestAttempt.test_id == test.id
                    )
                )
            ).all()
        return TodaysQuizOut(
            date=today,
            test_id=test.id,
            title=test.title,
            question_count=test.total_questions,
            duration_minutes=-(-test.duration_seconds // 60),
            attempted=any(status in _FINISHED for _, status in attempts),
            in_progress_attempt_id=next(
                (a for a, status in attempts if status == AttemptStatus.IN_PROGRESS.value), None
            ),
        )


async def _exam(session: AsyncSession, slug: str) -> Exam:
    exam = await session.scalar(select(Exam).where(Exam.slug == slug))
    if exam is None:
        raise NotFoundError("Exam not found.", code="exam_not_found")
    return exam


def _day_out(quiz: DailyQuiz, test: Test) -> QuizDayOut:
    return QuizDayOut(
        date=quiz.day, test_id=quiz.test_id, test_title=test.title, test_status=test.status
    )


__all__ = ["DailyQuizService", "QuizDayOut", "TodaysQuizOut"]
