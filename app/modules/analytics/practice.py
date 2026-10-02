"""Practice my mistakes (plan §13, §35): a test made of the questions a student got wrong.

Built synchronously, with no AI and no quota: every question comes from the student's own mistake
book, which only contains questions they already answered in a test they were allowed to take. The
result is an ordinary owner-only test (`MISTAKE_PRACTICE`, `ready`), attempted through the normal
test endpoints; its answers flow back through the same analytics consumer, so a right answer moves
the question up the revision ladder and a wrong one restarts it.

Selection: open mistakes only, published questions only, due revisions first, then the ones missed
most often, then the oldest. A retry with the same Idempotency-Key returns the test already made.
"""

import hashlib
import uuid
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.core.ids import uuid7
from app.core.time import utcnow
from app.modules.analytics.models import MistakeBookEntry, MistakeStatus
from app.modules.assessments.models import (
    Test,
    TestQuestion,
    TestSection,
    TestStatus,
    TestType,
)
from app.modules.assessments.service import exam_by_slug
from app.modules.catalog.models import Topic
from app.modules.identity.models import User
from app.modules.questions.models import Question, QuestionStatus, QuestionTranslation

MAX_QUESTIONS = 50
Language = Literal["hi", "en", "bilingual"]


class MistakePracticeOut(BaseModel):
    """Start an attempt with `POST /tests/{test_id}/attempts`."""

    test_id: uuid.UUID
    title: str
    language: str
    requested: int
    selected: int
    due_included: int
    duration_seconds: int
    reused: bool  # true when this Idempotency-Key had already made the test


class MistakePracticeService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        seconds_per_question: int,
        correct_marks: Decimal,
        negative_marks: Decimal,
    ) -> None:
        self._sessions = session_factory
        self._seconds = seconds_per_question
        self._correct = correct_marks
        self._negative = negative_marks

    async def create(
        self,
        user: User,
        *,
        exam_slug: str,
        count: int,
        language: Language,
        topic_slug: str | None,
        idempotency_key: str,
    ) -> MistakePracticeOut:
        if not 1 <= count <= MAX_QUESTIONS:
            raise BadRequestError(
                f"Ask for between 1 and {MAX_QUESTIONS} questions.", code="count_out_of_range"
            )
        async with self._sessions() as session, session.begin():
            # Serialise retries of one (user, key): the second waits, then finds the first's test.
            digest = hashlib.sha256(f"{user.id}:{idempotency_key}".encode()).digest()
            await session.execute(
                text("SELECT pg_advisory_xact_lock(:k)"),
                {"k": int.from_bytes(digest[:8], "big", signed=True)},
            )
            exam = await exam_by_slug(session, exam_slug)
            existing = await session.scalar(
                select(Test).where(
                    Test.owner_user_id == user.id,
                    Test.test_type == TestType.MISTAKE_PRACTICE,
                    Test.selection_config["idempotency_key"].astext == idempotency_key,
                )
            )
            if existing is not None:
                if existing.exam_id != exam.id:
                    raise ConflictError(
                        "That Idempotency-Key was already used for a different exam.",
                        code="idempotency_key_reused",
                    )
                return self._out(existing, reused=True)
            topic_id: uuid.UUID | None = None
            if topic_slug is not None:
                topic_id = await session.scalar(select(Topic.id).where(Topic.slug == topic_slug))
                if topic_id is None:
                    raise BadRequestError("Unknown topic.", code="unknown_topic")

            now = utcnow()
            due_first = (MistakeBookEntry.next_review_at <= now).desc().nulls_last()
            query = (
                select(MistakeBookEntry.question_id, MistakeBookEntry.next_review_at)
                .join(Question, Question.id == MistakeBookEntry.question_id)
                .where(
                    MistakeBookEntry.user_id == user.id,
                    MistakeBookEntry.exam_id == exam.id,
                    MistakeBookEntry.status == MistakeStatus.OPEN,
                    Question.status == QuestionStatus.PUBLISHED,
                )
                .order_by(
                    due_first,
                    MistakeBookEntry.wrong_count.desc(),
                    MistakeBookEntry.last_wrong_at,
                    MistakeBookEntry.question_id,
                )
                .limit(count)
            )
            if topic_id is not None:
                query = query.where(MistakeBookEntry.topic_id == topic_id)
            if language != "bilingual":
                query = query.where(
                    select(QuestionTranslation.question_id)
                    .where(
                        QuestionTranslation.question_id == Question.id,
                        QuestionTranslation.language == language,
                    )
                    .exists()
                )
            picked = (await session.execute(query)).all()
            if not picked:
                raise NotFoundError(
                    "You have no open mistakes to practise for this selection.",
                    code="no_mistakes_to_practise",
                )
            question_ids = [row.question_id for row in picked]
            due = sum(1 for row in picked if row.next_review_at and row.next_review_at <= now)
            n = len(question_ids)

            test = Test(
                id=uuid7(),
                exam_id=exam.id,
                owner_user_id=user.id,
                test_type=TestType.MISTAKE_PRACTICE,
                title="Practice my mistakes",
                language_mode=language,
                duration_seconds=n * self._seconds,
                total_questions=n,
                total_marks=self._correct * n,
                marking_scheme={"correct": str(self._correct), "negative": str(self._negative)},
                selection_config={
                    "kind": "mistake_practice",
                    "idempotency_key": idempotency_key,
                    "requested": count,
                    "selected": n,
                    "due_included": due,
                    "topic_id": str(topic_id) if topic_id else None,
                },
                status=TestStatus.READY,
                created_by=user.id,
            )
            session.add(test)
            await session.flush()
            section = TestSection(
                id=uuid7(),
                test_id=test.id,
                position=1,
                name="Mistakes",
                subject_id=None,
                question_count=n,
                correct_marks=self._correct,
                negative_marks=self._negative,
            )
            session.add(section)
            await session.flush()
            session.add_all(
                TestQuestion(
                    test_id=test.id,
                    position=index,
                    question_id=question_id,
                    section_id=section.id,
                    marks=self._correct,
                    negative_marks=self._negative,
                )
                for index, question_id in enumerate(question_ids, start=1)
            )
            await session.flush()
            return self._out(test, reused=False)

    @staticmethod
    def _out(test: Test, *, reused: bool) -> MistakePracticeOut:
        cfg = test.selection_config
        return MistakePracticeOut(
            test_id=test.id,
            title=test.title,
            language=test.language_mode,
            requested=int(cfg.get("requested", test.total_questions)),
            selected=test.total_questions,
            due_included=int(cfg.get("due_included", 0)),
            duration_seconds=test.duration_seconds,
            reused=reused,
        )


__all__ = ["MAX_QUESTIONS", "MistakePracticeOut", "MistakePracticeService"]
