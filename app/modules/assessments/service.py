"""The student-facing test engine: catalogue, start/resume, guarded answer saves, submit,
results, history and PYQ practice (plan §8 #9-#11, §10).

Every attempt query is scoped `WHERE id=:id AND user_id=:me`; another user's attempt is a 404.
Timing uses the database clock (`now()`), never the client's, and the server sends `deadline_at`
so the client's timer is only a display.
"""

import json
import random
import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import BadRequestError, ConflictError, NotFoundError, PermissionDeniedError
from app.core.ids import uuid7
from app.core.pagination import PageParams, build_page, decode_cursor
from app.modules.assessments.access import ensure_test_access
from app.modules.assessments.content_cache import AttemptContentCache
from app.modules.assessments.models import (
    AttemptAnswer,
    AttemptStatus,
    AttemptTopicStat,
    SubmitSource,
    Test,
    TestAttempt,
    TestQuestion,
    TestSection,
    TestSeries,
    TestSeriesStatus,
    TestStatus,
    TestType,
)
from app.modules.assessments.schemas import (
    AnswerIn,
    AttemptOut,
    AttemptQuestionOut,
    AttemptSummaryOut,
    PracticeCreateIn,
    ResultOut,
    ResultQuestionOut,
    ResultTranslationOut,
    SaveAnswersOut,
    SavedAnswerOut,
    SectionOut,
    SectionResultOut,
    TestDetailOut,
    TestSeriesOut,
    TestSummaryOut,
    TopicResultOut,
)
from app.modules.assessments.submission import build_snapshot, finalize_attempt
from app.modules.catalog.models import Exam, Subject, Topic
from app.modules.identity.models import User
from app.modules.questions.access import PyqAccess, pyq_access
from app.modules.questions.models import (
    MediaPlacement,
    Question,
    QuestionMedia,
    QuestionTranslation,
)
from app.modules.questions.queries import PyqFilter, pyq_questions_query
from app.modules.questions.schemas import MediaOut
from app.modules.questions.service import QuestionService
from app.modules.questions.years import year_is_free

_LANGUAGE_ORDER = {"hi": 0, "en": 1}
_PRACTICE_POOL_CAP = 2000


def test_summary(test: Test) -> TestSummaryOut:
    return TestSummaryOut(
        id=test.id,
        title=test.title,
        test_type=test.test_type,
        duration_seconds=test.duration_seconds,
        total_questions=test.total_questions,
        total_marks=test.total_marks,
        is_free_preview=test.is_free_preview,
        language_mode=test.language_mode,
        position=test.position,
        available_from=test.available_from,
        available_until=test.available_until,
        max_attempts=test.max_attempts,
    )


def section_out(section: TestSection) -> SectionOut:
    return SectionOut(
        id=section.id,
        position=section.position,
        name=section.name,
        question_count=section.question_count,
        correct_marks=section.correct_marks,
        negative_marks=section.negative_marks,
        duration_seconds=section.duration_seconds,
    )


def _summary_of_attempt(attempt: TestAttempt, test: Test) -> AttemptSummaryOut:
    return AttemptSummaryOut(
        attempt_id=attempt.id,
        test_id=attempt.test_id,
        test_title=test.title,
        test_type=test.test_type,
        attempt_no=attempt.attempt_no,
        status=attempt.status,
        started_at=attempt.started_at,
        submitted_at=attempt.submitted_at,
        score=attempt.score,
        max_score=attempt.max_score,
        score_pct=attempt.score_pct,
        accuracy_pct=attempt.accuracy_pct,
        attempted=attempt.attempted,
        correct=attempt.correct,
        incorrect=attempt.incorrect,
        skipped=attempt.skipped,
    )


@dataclass(frozen=True, slots=True)
class _OpenAttempt:
    """What a database transaction decided about an attempt, before the (cacheable) test content
    is attached. `opened_at` lets the response correct `remaining_seconds` for any wait since."""

    attempt: TestAttempt
    test: Test
    now: datetime
    resumed: bool
    saved: list[AttemptAnswer]
    opened_at: float


class AssessmentService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        save_grace_seconds: int,
        practice_seconds_per_question: int,
        practice_correct_marks: Decimal,
        practice_negative_marks: Decimal,
        media_url: Callable[[str], str] | None = None,
        content_cache: AttemptContentCache | None = None,
    ) -> None:
        self._content_cache = content_cache
        self._sessions = session_factory
        self._grace = save_grace_seconds
        self._practice_seconds = practice_seconds_per_question
        self._practice_correct = practice_correct_marks
        self._practice_negative = practice_negative_marks
        self._media_url = media_url or (lambda key: key)

    # ── catalogue ────────────────────────────────────────────────────────────────────────────

    async def list_series(self, exam_slug: str) -> list[TestSeriesOut]:
        async with self._sessions() as session:
            exam = await exam_by_slug(session, exam_slug)
            series = (
                await session.scalars(
                    select(TestSeries)
                    .where(
                        TestSeries.exam_id == exam.id,
                        TestSeries.status == TestSeriesStatus.PUBLISHED,
                    )
                    .order_by(TestSeries.display_order, TestSeries.id)
                )
            ).all()
            tests = await _series_tests(session, [s.id for s in series])
        return [_series_out(s, exam.slug, tests.get(s.id, [])) for s in series]

    async def get_series(self, series_id: uuid.UUID) -> TestSeriesOut:
        async with self._sessions() as session:
            row = (
                await session.execute(
                    select(TestSeries, Exam.slug)
                    .join(Exam, Exam.id == TestSeries.exam_id)
                    .where(
                        TestSeries.id == series_id,
                        TestSeries.status == TestSeriesStatus.PUBLISHED,
                    )
                )
            ).one_or_none()
            if row is None:
                raise NotFoundError("Test series not found.", code="test_series_not_found")
            tests = await _series_tests(session, [series_id])
        return _series_out(row[0], row[1], tests.get(series_id, []))

    async def get_test(self, user: User, test_id: uuid.UUID) -> TestDetailOut:
        async with self._sessions() as session:
            test, exam_slug = await self._visible_test(session, user, test_id)
            return await _test_detail(session, user, test, exam_slug)

    # ── attempts ─────────────────────────────────────────────────────────────────────────────

    async def start_attempt(
        self, user: User, test_id: uuid.UUID, language: str | None
    ) -> AttemptOut:
        """Start, or resume the live attempt (a double click or a second device gets the same
        one). The first attempt of a test locks its questions."""
        await self._expire_live(user.id, test_id)
        opened = await self._open_attempt(user, test_id, language)
        return await self._attempt_payload(opened)

    async def _open_attempt(
        self, user: User, test_id: uuid.UUID, language: str | None
    ) -> _OpenAttempt:
        """The transaction half of a start. It ends before the test content is fetched, so a
        wait for the shared copy never holds a database connection or the advisory lock."""
        async with self._sessions() as session, session.begin():
            test, _ = await self._visible_test(session, user, test_id)
            now = cast(datetime, await session.scalar(select(func.now())))
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"attempt:{user.id}:{test.id}"},
            )
            live = await session.scalar(
                select(TestAttempt).where(
                    TestAttempt.user_id == user.id,
                    TestAttempt.test_id == test.id,
                    TestAttempt.status == AttemptStatus.IN_PROGRESS,
                )
            )
            if live is not None:
                saved = await _saved_answers(session, live)
                return _OpenAttempt(live, test, now, True, saved, time.monotonic())
            if (test.available_from and now < test.available_from) or (
                test.available_until and now > test.available_until
            ):
                raise ConflictError("This test isn't open right now.", code="test_not_available")
            used, last_no = (
                await session.execute(
                    select(
                        func.count().filter(TestAttempt.status != AttemptStatus.ABANDONED),
                        func.coalesce(func.max(TestAttempt.attempt_no), 0),
                    ).where(TestAttempt.user_id == user.id, TestAttempt.test_id == test.id)
                )
            ).one()
            if test.max_attempts is not None and used >= test.max_attempts:
                raise ConflictError(
                    "You have used all attempts of this test.", code="max_attempts_reached"
                )
            # Conditional UPDATE, idempotent: the first attempt of a test locks its questions.
            await session.execute(
                update(Test)
                .where(Test.id == test.id, Test.locked_at.is_(None))
                .values(locked_at=now)
            )
            marking = (
                await session.execute(
                    select(
                        TestQuestion.question_id,
                        TestQuestion.section_id,
                        TestQuestion.marks,
                        TestQuestion.negative_marks,
                    ).where(TestQuestion.test_id == test.id)
                )
            ).all()
            attempt = TestAttempt(
                id=uuid7(),
                user_id=user.id,
                test_id=test.id,
                exam_id=test.exam_id,
                attempt_no=last_no + 1,
                status=AttemptStatus.IN_PROGRESS,
                language=language or ("hi" if test.language_mode == "hi" else "en"),
                started_at=now,
                deadline_at=now + timedelta(seconds=test.duration_seconds),
                scoring_snapshot=build_snapshot(
                    [(r[0], r[1], r[2], r[3]) for r in marking],
                    duration_seconds=test.duration_seconds,
                ),
            )
            session.add(attempt)
            await session.flush()
            return _OpenAttempt(attempt, test, now, False, [], time.monotonic())

    async def get_attempt(self, user: User, attempt_id: uuid.UUID) -> AttemptOut:
        await self._expire_if_due(user.id, attempt_id)
        async with self._sessions() as session:
            attempt = await _own_attempt(session, user, attempt_id)
            if attempt.status != AttemptStatus.IN_PROGRESS:
                raise _closed(attempt)
            test = await session.get_one(Test, attempt.test_id)
            now = cast(datetime, await session.scalar(select(func.now())))
            saved = await _saved_answers(session, attempt)
        return await self._attempt_payload(
            _OpenAttempt(attempt, test, now, True, saved, time.monotonic())
        )

    async def save_answers(
        self, user: User, attempt_id: uuid.UUID, answers: Sequence[AnswerIn]
    ) -> SaveAnswersOut:
        await self._expire_if_due(user.id, attempt_id)
        # Two saves of one question in a batch: the higher client_seq wins.
        latest: dict[uuid.UUID, AnswerIn] = {}
        for answer in answers:
            current = latest.get(answer.question_id)
            if current is None or answer.client_seq > current.client_seq:
                latest[answer.question_id] = answer
        async with self._sessions() as session, session.begin():
            attempt = await _own_attempt(session, user, attempt_id)
            if attempt.status != AttemptStatus.IN_PROGRESS:
                raise _closed(attempt)
            known = set(
                await session.scalars(
                    select(TestQuestion.question_id).where(
                        TestQuestion.test_id == attempt.test_id,
                        TestQuestion.question_id.in_(latest),
                    )
                )
            )
            if unknown := set(latest) - known:
                raise BadRequestError(
                    "Some questions are not part of this test.",
                    code="question_not_in_test",
                    details={"question_ids": sorted(str(q) for q in unknown)},
                )
            items = [
                {
                    "question_id": str(a.question_id),
                    "selected_options": a.selected_options,
                    "time_spent_ms": a.time_spent_ms,
                    "marked_for_review": a.marked_for_review,
                    "client_seq": a.client_seq,
                }
                for a in latest.values()
            ]
            # One guarded statement (plan §8 #10): the attempt must be the caller's, open, and
            # within deadline + grace, and the question must belong to its test. FOR SHARE makes
            # a concurrent submit (which UPDATEs the attempt row) wait for us, or us for it.
            result = await session.execute(
                text(
                    """
                    WITH a AS (
                        SELECT id, test_id FROM test_attempts
                        WHERE id = :attempt_id AND user_id = :user_id AND status = 'in_progress'
                          AND now() < deadline_at + make_interval(secs => :grace)
                        FOR SHARE
                    )
                    INSERT INTO attempt_answers AS aa (
                        attempt_id, question_id, selected_options, client_seq, time_spent_ms,
                        marked_for_review
                    )
                    SELECT a.id, i.question_id, COALESCE(i.selected_options, '{}'),
                           i.client_seq, i.time_spent_ms, i.marked_for_review
                    FROM a
                    JOIN jsonb_to_recordset(CAST(:items AS jsonb)) AS i(
                        question_id uuid, selected_options text[], time_spent_ms int,
                        marked_for_review boolean, client_seq int
                    ) ON true
                    JOIN test_questions tq ON tq.test_id = a.test_id AND tq.question_id = i.question_id
                    ON CONFLICT (attempt_id, question_id) DO UPDATE SET
                        selected_options = excluded.selected_options,
                        client_seq = excluded.client_seq,
                        time_spent_ms = excluded.time_spent_ms,
                        marked_for_review = excluded.marked_for_review,
                        change_count = aa.change_count + CASE
                            WHEN aa.selected_options IS DISTINCT FROM excluded.selected_options
                            THEN 1 ELSE 0 END,
                        last_answered_at = now()
                    WHERE excluded.client_seq > aa.client_seq
                    RETURNING aa.question_id
                    """
                ),
                {
                    "attempt_id": attempt_id,
                    "user_id": user.id,
                    "grace": self._grace,
                    "items": json.dumps(items),
                },
            )
            accepted = len(result.all())
            now = cast(datetime, await session.scalar(select(func.clock_timestamp())))
            if accepted == 0 and now >= attempt.deadline_at + timedelta(seconds=self._grace):
                raise ConflictError("This attempt has ended.", code="attempt_expired")
            remaining = max(0, int((attempt.deadline_at - now).total_seconds()))
        return SaveAnswersOut(
            accepted=accepted, ignored_stale=len(latest) - accepted, remaining_seconds=remaining
        )

    async def submit_attempt(self, user: User, attempt_id: uuid.UUID) -> AttemptSummaryOut:
        """Idempotent: a second submit, or one racing the sweeper, returns the stored result."""
        async with self._sessions() as session:
            attempt = await _own_attempt(session, user, attempt_id)
            now = cast(datetime, await session.scalar(select(func.clock_timestamp())))
        if attempt.status == AttemptStatus.IN_PROGRESS:
            late = now > attempt.deadline_at + timedelta(seconds=self._grace)
            await finalize_attempt(
                self._sessions,
                attempt_id,
                user_id=user.id,
                source=SubmitSource.TIMEOUT if late else SubmitSource.USER,
            )
        async with self._sessions() as session:
            attempt = await _own_attempt(session, user, attempt_id)
            if attempt.status not in (AttemptStatus.SUBMITTED, AttemptStatus.AUTO_SUBMITTED):
                raise _closed(attempt)
            test = await session.get_one(Test, attempt.test_id)
            return _summary_of_attempt(attempt, test)

    async def get_result(self, user: User, attempt_id: uuid.UUID) -> ResultOut:
        await self._expire_if_due(user.id, attempt_id)
        async with self._sessions() as session:
            attempt = await _own_attempt(session, user, attempt_id)
            if attempt.status == AttemptStatus.IN_PROGRESS:
                raise ConflictError(
                    "Submit the attempt to see its result.",
                    code="attempt_in_progress",
                    details={"attempt_id": str(attempt.id)},
                )
            if attempt.status == AttemptStatus.ABANDONED:
                raise _closed(attempt)
            test = await session.get_one(Test, attempt.test_id)
            return await self._result(session, attempt, test)

    async def list_attempts(
        self, user: User, exam_slug: str | None, page: PageParams
    ) -> dict[str, Any]:
        after = cast(uuid.UUID, decode_cursor(page.cursor, [uuid.UUID])[0]) if page.cursor else None
        query = (
            select(TestAttempt, Test)
            .join(Test, Test.id == TestAttempt.test_id)
            .where(TestAttempt.user_id == user.id)
            .order_by(TestAttempt.id.desc())
            .limit(page.limit + 1)
        )
        async with self._sessions() as session:
            if exam_slug is not None:
                exam = await exam_by_slug(session, exam_slug)
                query = query.where(TestAttempt.exam_id == exam.id)
            if after is not None:
                query = query.where(TestAttempt.id < after)
            rows = (await session.execute(query)).all()
        items, next_cursor, has_more = build_page(
            rows, limit=page.limit, cursor_key=lambda r: (r[0].id,)
        )
        return {
            "items": [_summary_of_attempt(a, t).model_dump(mode="json") for a, t in items],
            "next_cursor": next_cursor,
            "has_more": has_more,
        }

    # ── PYQ practice (plan §10: a user-owned test built by deterministic SQL selection) ──────

    async def create_practice(
        self, user: User, exam_slug: str, data: PracticeCreateIn
    ) -> TestDetailOut:
        async with self._sessions() as session, session.begin():
            exam = await exam_by_slug(session, exam_slug)
            access = await pyq_access(session, user, exam.id)
            subject_id, topic_name = data.subject_id, None
            if data.topic_id is not None:
                topic = await session.get(Topic, data.topic_id)
                if topic is None or (subject_id and topic.subject_id != subject_id):
                    raise BadRequestError("Unknown topic for this subject.", code="unknown_topic")
                subject_id, topic_name = topic.subject_id, topic.name
            subject_name = None
            if subject_id is not None:
                subject = await session.get(Subject, subject_id)
                if subject is None:
                    raise BadRequestError("Unknown subject.", code="unknown_subject")
                subject_name = subject.name
            if data.own_exam_only and data.years and access is not PyqAccess.FULL:
                locked = [y for y in data.years if not await year_is_free(session, exam.id, y)]
                if locked:
                    raise PermissionDeniedError(
                        "Unlock this exam's test series to practise these years.",
                        code="entitlement_required",
                        details={"exam_slug": exam.slug, "years": sorted(locked)},
                    )
            base = PyqFilter(
                exam_id=exam.id,
                shared=()
                if data.own_exam_only
                else await QuestionService.shared_scopes(session, exam.id),
                subject_id=subject_id,
                topic_id=data.topic_id,
                free_preview_only=access is not PyqAccess.FULL,
            )
            pool = await _practice_pool(session, base, data.years)
            if not pool:
                raise ConflictError(
                    "There are no questions to practise with those filters.",
                    code="no_questions_available",
                )
            seed = data.seed if data.seed is not None else random.SystemRandom().randrange(2**31)
            if data.order == "random":
                picked = random.Random(seed).sample(  # noqa: S311 - a reproducible shuffle, not a secret
                    pool, k=min(data.count, len(pool))
                )
            else:
                picked = pool[: data.count]
            test = await self._create_owned_test(
                session,
                user,
                exam,
                question_ids=picked,
                subject_id=subject_id,
                test_type=(
                    TestType.PYQ_TOPIC
                    if data.topic_id
                    else TestType.PYQ_SUBJECT
                    if subject_id
                    else TestType.MIXED
                ),
                title=(
                    f"{exam.name} {', '.join(map(str, sorted(set(data.years))))} PYQs"
                    if data.own_exam_only and data.years and not (subject_id or data.topic_id)
                    else f"PYQ practice: {topic_name or subject_name or exam.name}"
                ),
                config={
                    "kind": "pyq_practice",
                    "requested": data.count,
                    "selected": len(picked),
                    "order": data.order,
                    "seed": seed,
                    "subject_id": str(subject_id) if subject_id else None,
                    "topic_id": str(data.topic_id) if data.topic_id else None,
                    "years": data.years,
                    "own_exam_only": data.own_exam_only,
                    "free_preview_only": base.free_preview_only,
                },
            )
            return await _test_detail(session, user, test, exam.slug)

    async def _create_owned_test(
        self,
        session: AsyncSession,
        user: User,
        exam: Exam,
        *,
        question_ids: list[uuid.UUID],
        subject_id: uuid.UUID | None,
        test_type: TestType,
        title: str,
        config: dict[str, Any],
    ) -> Test:
        count = len(question_ids)
        test = Test(
            id=uuid7(),
            exam_id=exam.id,
            owner_user_id=user.id,
            test_type=test_type,
            title=title,
            duration_seconds=count * self._practice_seconds,
            total_questions=count,
            total_marks=self._practice_correct * count,
            marking_scheme={
                "correct": str(self._practice_correct),
                "negative": str(self._practice_negative),
            },
            selection_config=config,
            status=TestStatus.READY,
            created_by=user.id,
        )
        section = TestSection(
            id=uuid7(),
            test_id=test.id,
            position=1,
            name="Practice",
            subject_id=subject_id,
            question_count=count,
            correct_marks=self._practice_correct,
            negative_marks=self._practice_negative,
        )
        session.add_all([test, section])
        await session.flush()
        session.add_all(
            TestQuestion(
                test_id=test.id,
                position=index,
                question_id=question_id,
                section_id=section.id,
                marks=self._practice_correct,
                negative_marks=self._practice_negative,
            )
            for index, question_id in enumerate(question_ids, start=1)
        )
        await session.flush()
        return test

    # ── internals ────────────────────────────────────────────────────────────────────────────

    async def _visible_test(
        self, session: AsyncSession, user: User, test_id: uuid.UUID
    ) -> tuple[Test, str]:
        row = (
            await session.execute(
                select(Test, Exam.slug)
                .join(Exam, Exam.id == Test.exam_id)
                .where(Test.id == test_id)
            )
        ).one_or_none()
        if row is None:
            raise NotFoundError("Test not found.", code="test_not_found")
        test, exam_slug = row
        await ensure_test_access(session, user, test, exam_slug=exam_slug)
        return test, exam_slug

    async def _expire_live(self, user_id: uuid.UUID, test_id: uuid.UUID) -> None:
        async with self._sessions() as session:
            live = await session.scalar(
                select(TestAttempt.id).where(
                    TestAttempt.user_id == user_id,
                    TestAttempt.test_id == test_id,
                    TestAttempt.status == AttemptStatus.IN_PROGRESS,
                    TestAttempt.deadline_at
                    < func.now() - func.make_interval(0, 0, 0, 0, 0, 0, self._grace),
                )
            )
        if live is not None:
            await finalize_attempt(
                self._sessions, live, user_id=user_id, source=SubmitSource.TIMEOUT
            )

    async def _expire_if_due(self, user_id: uuid.UUID, attempt_id: uuid.UUID) -> None:
        async with self._sessions() as session:
            due = await session.scalar(
                select(TestAttempt.id).where(
                    TestAttempt.id == attempt_id,
                    TestAttempt.user_id == user_id,
                    TestAttempt.status == AttemptStatus.IN_PROGRESS,
                    TestAttempt.deadline_at
                    < func.now() - func.make_interval(0, 0, 0, 0, 0, 0, self._grace),
                )
            )
        if due is not None:
            await finalize_attempt(
                self._sessions, attempt_id, user_id=user_id, source=SubmitSource.TIMEOUT
            )

    async def _translations(
        self, session: AsyncSession, question_ids: Sequence[uuid.UUID], language: str, *, both: bool
    ) -> dict[uuid.UUID, list[QuestionTranslation]]:
        rows = (
            await session.scalars(
                select(QuestionTranslation).where(QuestionTranslation.question_id.in_(question_ids))
            )
        ).all()
        grouped: dict[uuid.UUID, list[QuestionTranslation]] = defaultdict(list)
        for row in sorted(rows, key=lambda r: _LANGUAGE_ORDER.get(r.language, 9)):
            grouped[row.question_id].append(row)
        if not both:
            for question_id, items in grouped.items():
                preferred = [t for t in items if t.language == language]
                grouped[question_id] = preferred or items[:1]
        return grouped

    async def _media(
        self, session: AsyncSession, question_ids: Sequence[uuid.UUID], *, with_explanation: bool
    ) -> dict[uuid.UUID, list[MediaOut]]:
        query = select(QuestionMedia).where(QuestionMedia.question_id.in_(question_ids))
        if not with_explanation:
            query = query.where(QuestionMedia.placement != MediaPlacement.EXPLANATION)
        grouped: dict[uuid.UUID, list[MediaOut]] = defaultdict(list)
        for m in await session.scalars(
            query.order_by(QuestionMedia.question_id, QuestionMedia.position, QuestionMedia.id)
        ):
            grouped[m.question_id].append(
                MediaOut(
                    placement=m.placement,
                    url=self._media_url(m.storage_key),
                    alt_text=m.alt_text,
                    width=m.width,
                    height=m.height,
                )
            )
        return grouped

    async def _attempt_content(self, test: Test, language: str) -> dict[str, Any]:
        """Sections and questions of a test as JSON-compatible data, shared between students.
        Called after the test is locked, so its question list can no longer change; edits to the
        questions themselves retire the shared copy (`AttemptContentCache.invalidate_all`)."""
        both = test.language_mode == "bilingual"
        name = f"{test.id}:{'both' if both else language}"

        async def load() -> dict[str, Any]:
            async with self._sessions() as session:
                return await self._load_attempt_content(session, test, language)

        if self._content_cache is None:
            return await load()
        return await self._content_cache.get_or_load(name, load)

    async def _load_attempt_content(
        self, session: AsyncSession, test: Test, language: str
    ) -> dict[str, Any]:
        sections = (
            await session.scalars(
                select(TestSection)
                .where(TestSection.test_id == test.id)
                .order_by(TestSection.position)
            )
        ).all()
        rows = (
            await session.execute(
                select(TestQuestion, Question.pattern)
                .join(Question, Question.id == TestQuestion.question_id)
                .where(TestQuestion.test_id == test.id)
                .order_by(TestQuestion.position)
            )
        ).all()
        ids = [tq.question_id for tq, _ in rows]
        translations = await self._translations(
            session, ids, language, both=test.language_mode == "bilingual"
        )
        media = await _media_keys(session, ids)
        return {
            "sections": [section_out(sec).model_dump(mode="json") for sec in sections],
            "questions": [
                {
                    "position": tq.position,
                    "question_id": str(tq.question_id),
                    "section_id": str(tq.section_id),
                    "marks": str(tq.marks),
                    "negative_marks": str(tq.negative_marks),
                    "pattern": pattern,
                    "translations": [
                        {"language": t.language, "stem": t.stem, "options": t.options}
                        for t in translations.get(tq.question_id, [])
                    ],
                    "media": media.get(tq.question_id, []),
                }
                for tq, pattern in rows
            ],
        }

    async def _attempt_payload(self, opened: _OpenAttempt) -> AttemptOut:
        attempt, test = opened.attempt, opened.test
        content = await self._attempt_content(test, attempt.language)
        # Time spent waiting for the shared copy comes off the remaining time shown.
        now = opened.now + timedelta(seconds=time.monotonic() - opened.opened_at)
        questions = [
            AttemptQuestionOut.model_validate(
                {
                    **q,
                    "media": [
                        {
                            "placement": m["placement"],
                            "url": self._media_url(m["storage_key"]),
                            "alt_text": m["alt_text"],
                            "width": m["width"],
                            "height": m["height"],
                        }
                        for m in q["media"]
                    ],
                }
            )
            for q in content["questions"]
        ]
        return AttemptOut(
            attempt_id=attempt.id,
            test_id=test.id,
            test_title=test.title,
            status=attempt.status,
            language=attempt.language,
            started_at=attempt.started_at,
            deadline_at=attempt.deadline_at,
            server_time=now,
            remaining_seconds=max(0, int((attempt.deadline_at - now).total_seconds())),
            resumed=opened.resumed,
            sections=[SectionOut.model_validate(sec) for sec in content["sections"]],
            questions=questions,
            answers=[
                SavedAnswerOut(
                    question_id=a.question_id,
                    selected_options=list(a.selected_options or []),
                    time_spent_ms=a.time_spent_ms,
                    marked_for_review=a.marked_for_review,
                    client_seq=a.client_seq,
                )
                for a in opened.saved
            ],
        )

    async def _result(self, session: AsyncSession, attempt: TestAttempt, test: Test) -> ResultOut:
        sections = (
            await session.scalars(
                select(TestSection)
                .where(TestSection.test_id == test.id)
                .order_by(TestSection.position)
            )
        ).all()
        rows = (
            await session.execute(
                select(TestQuestion, Question.correct_options, AttemptAnswer)
                .join(Question, Question.id == TestQuestion.question_id)
                .outerjoin(
                    AttemptAnswer,
                    (AttemptAnswer.attempt_id == attempt.id)
                    & (AttemptAnswer.question_id == TestQuestion.question_id),
                )
                .where(TestQuestion.test_id == test.id)
                .order_by(TestQuestion.position)
            )
        ).all()
        ids = [tq.question_id for tq, _, _ in rows]
        translations = await self._translations(
            session, ids, attempt.language, both=test.language_mode == "bilingual"
        )
        media = await self._media(session, ids, with_explanation=True)
        questions: list[ResultQuestionOut] = []
        per_section: dict[uuid.UUID, dict[str, Any]] = {
            s.id: {"total": 0, "attempted": 0, "correct": 0, "incorrect": 0, "marks": Decimal(0)}
            for s in sections
        }
        for tq, correct_options, answer in rows:
            selected = list(answer.selected_options or []) if answer else []
            outcome = (
                "skipped"
                if not selected
                else "correct"
                if answer is not None and answer.is_correct
                else "incorrect"
            )
            awarded = (
                answer.marks_awarded if answer and answer.marks_awarded is not None else Decimal(0)
            )
            bucket = per_section[tq.section_id]
            bucket["total"] += 1
            bucket["marks"] += awarded
            if outcome != "skipped":
                bucket["attempted"] += 1
                bucket[outcome] += 1
            questions.append(
                ResultQuestionOut(
                    position=tq.position,
                    question_id=tq.question_id,
                    section_id=tq.section_id,
                    marks=tq.marks,
                    negative_marks=tq.negative_marks,
                    selected_options=selected,
                    correct_options=list(correct_options),
                    outcome=outcome,  # type: ignore[arg-type]
                    marks_awarded=awarded,
                    time_spent_ms=answer.time_spent_ms if answer else 0,
                    marked_for_review=answer.marked_for_review if answer else False,
                    translations=[
                        ResultTranslationOut(
                            language=t.language,
                            stem=t.stem,
                            options=t.options,
                            explanation=t.explanation,
                        )
                        for t in translations.get(tq.question_id, [])
                    ],
                    media=media.get(tq.question_id, []),
                )
            )
        topic_rows = (
            await session.execute(
                select(AttemptTopicStat, Topic.name, Subject.name)
                .join(Topic, Topic.id == AttemptTopicStat.topic_id)
                .join(Subject, Subject.id == AttemptTopicStat.subject_id)
                .where(AttemptTopicStat.attempt_id == attempt.id)
                .order_by(Subject.name, Topic.name)
            )
        ).all()
        base = _summary_of_attempt(attempt, test)
        return ResultOut(
            **base.model_dump(),
            negative_marks_total=attempt.negative_marks_total,
            time_taken_seconds=attempt.time_taken_seconds,
            submit_source=attempt.submit_source,
            sections=[
                SectionResultOut(
                    section_id=s.id,
                    name=s.name,
                    total=per_section[s.id]["total"],
                    attempted=per_section[s.id]["attempted"],
                    correct=per_section[s.id]["correct"],
                    incorrect=per_section[s.id]["incorrect"],
                    marks=per_section[s.id]["marks"],
                )
                for s in sections
            ],
            topics=[
                TopicResultOut(
                    topic_id=stat.topic_id,
                    topic_name=topic_name,
                    subject_id=stat.subject_id,
                    subject_name=subject_name,
                    total=stat.total,
                    attempted=stat.attempted,
                    correct=stat.correct,
                    incorrect=stat.incorrect,
                    time_ms=stat.time_ms,
                    marks=stat.marks,
                )
                for stat, topic_name, subject_name in topic_rows
            ],
            questions=questions,
        )


# ── module helpers ───────────────────────────────────────────────────────────────────────────


def _closed(attempt: TestAttempt) -> ConflictError:
    return ConflictError(
        "This attempt is already closed.",
        code="attempt_closed",
        details={"attempt_id": str(attempt.id), "status": attempt.status},
    )


async def exam_by_slug(session: AsyncSession, slug: str) -> Exam:
    exam = await session.scalar(select(Exam).where(Exam.slug == slug))
    if exam is None:
        raise NotFoundError("Exam not found.", code="exam_not_found")
    return exam


async def _saved_answers(session: AsyncSession, attempt: TestAttempt) -> list[AttemptAnswer]:
    return list(
        await session.scalars(select(AttemptAnswer).where(AttemptAnswer.attempt_id == attempt.id))
    )


async def _media_keys(
    session: AsyncSession, question_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[dict[str, Any]]]:
    """Question images by storage key (never URLs: those expire and are signed per request).
    Explanation images are left out, as they are while a test is running."""
    grouped: dict[uuid.UUID, list[dict[str, Any]]] = defaultdict(list)
    for m in await session.scalars(
        select(QuestionMedia)
        .where(
            QuestionMedia.question_id.in_(question_ids),
            QuestionMedia.placement != MediaPlacement.EXPLANATION,
        )
        .order_by(QuestionMedia.question_id, QuestionMedia.position, QuestionMedia.id)
    ):
        grouped[m.question_id].append(
            {
                "placement": str(getattr(m.placement, "value", m.placement)),
                "storage_key": m.storage_key,
                "alt_text": m.alt_text,
                "width": m.width,
                "height": m.height,
            }
        )
    return grouped


async def _own_attempt(session: AsyncSession, user: User, attempt_id: uuid.UUID) -> TestAttempt:
    attempt = await session.scalar(
        select(TestAttempt).where(TestAttempt.id == attempt_id, TestAttempt.user_id == user.id)
    )
    if attempt is None:
        raise NotFoundError("Attempt not found.", code="attempt_not_found")
    return attempt


async def _series_tests(
    session: AsyncSession, series_ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[Test]]:
    grouped: dict[uuid.UUID, list[Test]] = defaultdict(list)
    if not series_ids:
        return grouped
    rows = await session.scalars(
        select(Test)
        .where(Test.test_series_id.in_(series_ids), Test.status == TestStatus.PUBLISHED)
        .order_by(Test.position, Test.id)
    )
    for test in rows:
        if test.test_series_id is not None:
            grouped[test.test_series_id].append(test)
    return grouped


def _series_out(series: TestSeries, exam_slug: str, tests: list[Test]) -> TestSeriesOut:
    return TestSeriesOut(
        id=series.id,
        slug=series.slug,
        title=series.title,
        description=series.description,
        exam_slug=exam_slug,
        tests=[test_summary(t) for t in tests],
    )


async def _test_detail(
    session: AsyncSession, user: User, test: Test, exam_slug: str
) -> TestDetailOut:
    sections = (
        await session.scalars(
            select(TestSection).where(TestSection.test_id == test.id).order_by(TestSection.position)
        )
    ).all()
    used, live = (
        await session.execute(
            select(
                func.count().filter(TestAttempt.status != AttemptStatus.ABANDONED),
                func.count().filter(TestAttempt.status == AttemptStatus.IN_PROGRESS),
            ).where(TestAttempt.user_id == user.id, TestAttempt.test_id == test.id)
        )
    ).one()
    return TestDetailOut(
        **test_summary(test).model_dump(),
        exam_slug=exam_slug,
        test_series_id=test.test_series_id,
        sections=[section_out(s) for s in sections],
        attempts_used=used,
        has_live_attempt=live > 0,
    )


async def _practice_pool(
    session: AsyncSession, base: PyqFilter, years: list[int] | None
) -> list[uuid.UUID]:
    """Candidate PYQ ids, newest first (the same indexed query the study view uses)."""
    variants = (
        [replace(base, year=y) for y in sorted(set(years), reverse=True)] if years else [base]
    )
    ids: list[tuple[int, uuid.UUID]] = []
    for filters in variants:
        rows = (
            await session.execute(
                pyq_questions_query(filters, after=None, limit=_PRACTICE_POOL_CAP)
            )
        ).all()
        ids.extend((row.year, row.id) for row in rows[:_PRACTICE_POOL_CAP])
    ids.sort(key=lambda pair: (pair[0], pair[1]), reverse=True)
    unique = list(dict.fromkeys(question_id for _, question_id in ids))
    return unique[:_PRACTICE_POOL_CAP]
