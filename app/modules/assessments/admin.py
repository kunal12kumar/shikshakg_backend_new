"""Staff tools for the test engine: series, building tests from papers, publishing, versioning.
Every write is audited in its own transaction (plan §9).

A test's questions freeze at its first attempt (`locked_at`). Changing a locked test means a new
version: a draft copy that replaces the old one when published.
"""

import uuid
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import ConflictError, NotFoundError
from app.core.ids import uuid7
from app.core.pagination import PageParams, build_page, decode_cursor
from app.db.errors import UNIQUE_VIOLATION, violation
from app.modules.assessments.models import (
    Test,
    TestQuestion,
    TestSection,
    TestSeries,
    TestSeriesStatus,
    TestStatus,
    TestType,
)
from app.modules.assessments.schemas import (
    QuestionReplaceIn,
    SeriesAdminOut,
    SeriesCreateIn,
    SeriesUpdateIn,
    TestAdminOut,
    TestQuestionAdminOut,
    TestFromPaperIn,
    TestUpdateIn,
)
from app.modules.assessments.service import exam_by_slug, section_out, test_summary
from app.modules.catalog.models import Exam, ExamBlueprint, Subject
from app.modules.questions.models import (
    ExamPaper,
    PaperStatus,
    Question,
    QuestionStatus,
    QuestionTranslation,
    SourceType,
)
from app.platform.audit import record_admin_action

_DEFAULT_SECONDS_PER_QUESTION = 60


class AssessmentAdminService:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    # ── test series ──────────────────────────────────────────────────────────────────────────

    async def create_series(self, actor: uuid.UUID, data: SeriesCreateIn) -> SeriesAdminOut:
        try:
            async with self._sessions() as session, session.begin():
                exam = await exam_by_slug(session, data.exam_slug)
                series = TestSeries(
                    id=uuid7(),
                    exam_id=exam.id,
                    slug=data.slug,
                    title=data.title,
                    description=data.description,
                    display_order=data.display_order,
                )
                session.add(series)
                await session.flush()
                await record_admin_action(
                    session,
                    actor_user_id=actor,
                    action="assessments.series_created",
                    entity_type="test_series",
                    entity_id=series.id,
                    after={"slug": series.slug, "exam_slug": exam.slug},
                )
        except IntegrityError as exc:
            if violation(exc).sqlstate == UNIQUE_VIOLATION:
                raise ConflictError(
                    "A test series with this slug already exists.", code="series_slug_taken"
                ) from exc
            raise
        return _series_out(series, exam.slug, 0)

    async def update_series(
        self, actor: uuid.UUID, series_id: uuid.UUID, data: SeriesUpdateIn
    ) -> SeriesAdminOut:
        async with self._sessions() as session, session.begin():
            series = await session.scalar(
                select(TestSeries).where(TestSeries.id == series_id).with_for_update()
            )
            if series is None:
                raise NotFoundError("Test series not found.", code="test_series_not_found")
            changes = data.model_dump(exclude_unset=True, exclude_none=True)
            before = {key: str(getattr(series, key)) for key in changes}
            for key, value in changes.items():
                setattr(series, key, value)
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="assessments.series_updated",
                entity_type="test_series",
                entity_id=series.id,
                before=before,
                after={k: str(v) for k, v in changes.items()},
            )
            exam = await session.get_one(Exam, series.exam_id)
            count = await _series_test_count(session, series.id)
        return _series_out(series, exam.slug, count)

    async def list_series(self, exam_slug: str | None) -> list[SeriesAdminOut]:
        async with self._sessions() as session:
            query = (
                select(TestSeries, Exam.slug)
                .join(Exam, Exam.id == TestSeries.exam_id)
                .order_by(TestSeries.display_order, TestSeries.id)
            )
            if exam_slug is not None:
                query = query.where(Exam.slug == exam_slug)
            rows = (await session.execute(query)).all()
            counts = dict(
                (
                    await session.execute(
                        select(Test.test_series_id, func.count())
                        .where(Test.test_series_id.is_not(None))
                        .group_by(Test.test_series_id)
                    )
                ).all()
            )
        return [_series_out(s, slug, counts.get(s.id, 0)) for s, slug in rows]

    # ── tests ────────────────────────────────────────────────────────────────────────────────

    async def create_from_paper(self, actor: uuid.UUID, data: TestFromPaperIn) -> TestAdminOut:
        """Build a `PYQ_FULL_PAPER` test from a published paper's published questions."""
        try:
            async with self._sessions() as session, session.begin():
                paper = await session.scalar(
                    select(ExamPaper).where(
                        ExamPaper.paper_code == data.paper_code,
                        ExamPaper.status == PaperStatus.PUBLISHED,
                    )
                )
                if paper is None:
                    raise NotFoundError("Paper not found.", code="paper_not_found")
                if paper.is_partial:
                    raise ConflictError(
                        "A partial paper can't be offered as a full test.",
                        code="paper_is_partial",
                    )
                if data.test_series_id is not None:
                    await _require_series_of_exam(session, data.test_series_id, paper.exam_id)
                questions = (
                    await session.execute(
                        select(Question.id, Question.subject_id)
                        .where(
                            Question.paper_id == paper.id,
                            Question.status == QuestionStatus.PUBLISHED,
                            Question.source_type == SourceType.PYQ,
                        )
                        .order_by(Question.question_number)
                    )
                ).all()
                if not questions:
                    raise ConflictError(
                        "This paper has no published questions yet.",
                        code="no_published_questions",
                    )
                correct, negative = await _paper_marks(session, paper)
                test = await _build_test(
                    session,
                    exam_id=paper.exam_id,
                    exam_stage_id=paper.exam_stage_id,
                    paper=paper,
                    title=data.title or paper.title,
                    questions=[(q.id, q.subject_id) for q in questions],
                    correct=correct,
                    negative=negative,
                    duration_seconds=paper.duration_seconds
                    or len(questions) * _DEFAULT_SECONDS_PER_QUESTION,
                    series_id=data.test_series_id,
                    is_free_preview=data.is_free_preview,
                    position=data.position,
                    max_attempts=data.max_attempts,
                    status=TestStatus.PUBLISHED if data.publish else TestStatus.DRAFT,
                    actor=actor,
                    config={
                        "kind": "paper",
                        "paper_code": paper.paper_code,
                        "paper_total_questions": paper.total_questions,
                        "included": len(questions),
                        "complete": paper.total_questions in (None, len(questions)),
                    },
                )
                await record_admin_action(
                    session,
                    actor_user_id=actor,
                    action="assessments.test_built_from_paper",
                    entity_type="test",
                    entity_id=test.id,
                    after={"paper_code": paper.paper_code, "questions": len(questions)},
                )
                out = await _admin_out(session, test)
        except IntegrityError as exc:
            if violation(exc).sqlstate == UNIQUE_VIOLATION:
                raise ConflictError(
                    "A test already exists for this paper.", code="test_exists_for_paper"
                ) from exc
            raise
        return out

    async def list_tests(
        self,
        page: PageParams,
        *,
        exam_slug: str | None,
        series_id: uuid.UUID | None,
        status: TestStatus | None,
    ) -> dict[str, Any]:
        after = cast(uuid.UUID, decode_cursor(page.cursor, [uuid.UUID])[0]) if page.cursor else None
        query = (
            select(Test)
            .where(Test.owner_user_id.is_(None))
            .order_by(Test.id.desc())
            .limit(page.limit + 1)
        )
        if series_id is not None:
            query = query.where(Test.test_series_id == series_id)
        if status is not None:
            query = query.where(Test.status == status)
        if after is not None:
            query = query.where(Test.id < after)
        async with self._sessions() as session:
            if exam_slug is not None:
                exam = await exam_by_slug(session, exam_slug)
                query = query.where(Test.exam_id == exam.id)
            rows = (await session.scalars(query)).all()
            items, next_cursor, has_more = build_page(
                rows, limit=page.limit, cursor_key=lambda t: (t.id,)
            )
            out = [
                (await _admin_out(session, t, with_questions=False)).model_dump(mode="json")
                for t in items
            ]
        return {"items": out, "next_cursor": next_cursor, "has_more": has_more}

    async def get_test(self, test_id: uuid.UUID) -> TestAdminOut:
        async with self._sessions() as session:
            return await _admin_out(session, await _staff_test(session, test_id))

    async def update_test(
        self, actor: uuid.UUID, test_id: uuid.UUID, data: TestUpdateIn
    ) -> TestAdminOut:
        """Metadata only (title, series, free preview, window, attempt limit); the question set
        has its own rules and is frozen once locked."""
        async with self._sessions() as session, session.begin():
            test = await _staff_test(session, test_id, lock=True)
            changes = data.model_dump(exclude_unset=True)
            if changes.get("test_series_id") is not None:
                await _require_series_of_exam(session, changes["test_series_id"], test.exam_id)
            before = {key: str(getattr(test, key)) for key in changes}
            for key, value in changes.items():
                setattr(test, key, value)
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="assessments.test_updated",
                entity_type="test",
                entity_id=test.id,
                before=before,
                after={k: str(v) for k, v in changes.items()},
            )
            return await _admin_out(session, test)

    async def publish_test(self, actor: uuid.UUID, test_id: uuid.UUID) -> TestAdminOut:
        """draft → published. Publishing a new version archives the version it replaces."""
        async with self._sessions() as session, session.begin():
            test = await _staff_test(session, test_id, lock=True)
            if test.status != TestStatus.DRAFT:
                raise ConflictError(
                    f"Only a draft can be published (this test is {test.status}).",
                    code="test_not_draft",
                )
            test.status = TestStatus.PUBLISHED
            if test.previous_version_id is not None:
                await session.execute(
                    update(Test)
                    .where(
                        Test.id == test.previous_version_id,
                        Test.status == TestStatus.PUBLISHED,
                    )
                    .values(status=TestStatus.ARCHIVED)
                )
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="assessments.test_published",
                entity_type="test",
                entity_id=test.id,
            )
            return await _admin_out(session, test)

    async def archive_test(self, actor: uuid.UUID, test_id: uuid.UUID) -> TestAdminOut:
        async with self._sessions() as session, session.begin():
            test = await _staff_test(session, test_id, lock=True)
            if test.status == TestStatus.ARCHIVED:
                return await _admin_out(session, test)
            test.status = TestStatus.ARCHIVED
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="assessments.test_archived",
                entity_type="test",
                entity_id=test.id,
            )
            return await _admin_out(session, test)

    async def new_version(self, actor: uuid.UUID, test_id: uuid.UUID) -> TestAdminOut:
        """A draft copy of a test (version + 1) to edit while the current one stays live."""
        try:
            async with self._sessions() as session, session.begin():
                source = await _staff_test(session, test_id, lock=True)
                clone = Test(
                    id=uuid7(),
                    exam_id=source.exam_id,
                    exam_stage_id=source.exam_stage_id,
                    test_series_id=source.test_series_id,
                    paper_id=source.paper_id,
                    blueprint_id=source.blueprint_id,
                    test_type=source.test_type,
                    title=source.title,
                    language_mode=source.language_mode,
                    duration_seconds=source.duration_seconds,
                    total_questions=source.total_questions,
                    total_marks=source.total_marks,
                    marking_scheme=source.marking_scheme,
                    selection_config=source.selection_config,
                    status=TestStatus.DRAFT,
                    is_free_preview=source.is_free_preview,
                    max_attempts=source.max_attempts,
                    position=source.position,
                    version=source.version + 1,
                    previous_version_id=source.id,
                    created_by=actor,
                )
                session.add(clone)
                await session.flush()
                section_ids: dict[uuid.UUID, uuid.UUID] = {}
                for section in await session.scalars(
                    select(TestSection).where(TestSection.test_id == source.id)
                ):
                    copy = TestSection(
                        id=uuid7(),
                        test_id=clone.id,
                        position=section.position,
                        name=section.name,
                        subject_id=section.subject_id,
                        question_count=section.question_count,
                        duration_seconds=section.duration_seconds,
                        correct_marks=section.correct_marks,
                        negative_marks=section.negative_marks,
                    )
                    section_ids[section.id] = copy.id
                    session.add(copy)
                await session.flush()
                for tq in await session.scalars(
                    select(TestQuestion).where(TestQuestion.test_id == source.id)
                ):
                    session.add(
                        TestQuestion(
                            test_id=clone.id,
                            position=tq.position,
                            question_id=tq.question_id,
                            section_id=section_ids[tq.section_id],
                            marks=tq.marks,
                            negative_marks=tq.negative_marks,
                        )
                    )
                await session.flush()
                await record_admin_action(
                    session,
                    actor_user_id=actor,
                    action="assessments.test_versioned",
                    entity_type="test",
                    entity_id=clone.id,
                    after={"from": str(source.id), "version": clone.version},
                )
                return await _admin_out(session, clone)
        except IntegrityError as exc:
            if violation(exc).sqlstate == UNIQUE_VIOLATION:
                raise ConflictError(
                    "A newer version of this test already exists.", code="version_exists"
                ) from exc
            raise

    async def replace_question(
        self, actor: uuid.UUID, test_id: uuid.UUID, position: int, data: QuestionReplaceIn
    ) -> TestAdminOut:
        """Swap the question at `position`. Refused once the test is locked (first attempt).
        The row lock on the test makes this atomic against an attempt starting at the same time."""
        async with self._sessions() as session, session.begin():
            test = await _staff_test(session, test_id, lock=True)
            if test.locked_at is not None:
                raise ConflictError(
                    "This test already has attempts; create a new version to change it.",
                    code="test_locked",
                )
            question = await session.scalar(
                select(Question).where(
                    Question.id == data.question_id,
                    Question.exam_id == test.exam_id,
                    Question.status == QuestionStatus.PUBLISHED,
                )
            )
            if question is None:
                raise NotFoundError(
                    "That question isn't a published question of this exam.",
                    code="question_not_found",
                )
            row = await session.get(TestQuestion, (test.id, position))
            if row is None:
                raise NotFoundError("No question at that position.", code="position_not_found")
            if await session.scalar(
                select(TestQuestion.position).where(
                    TestQuestion.test_id == test.id, TestQuestion.question_id == question.id
                )
            ):
                raise ConflictError(
                    "That question is already in this test.", code="question_already_in_test"
                )
            before = str(row.question_id)
            row.question_id = question.id
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="assessments.test_question_replaced",
                entity_type="test",
                entity_id=test.id,
                before={"position": position, "question_id": before},
                after={"position": position, "question_id": str(question.id)},
            )
            return await _admin_out(session, test)


# ── helpers ──────────────────────────────────────────────────────────────────────────────────


def _series_out(series: TestSeries, exam_slug: str, test_count: int) -> SeriesAdminOut:
    return SeriesAdminOut(
        id=series.id,
        exam_slug=exam_slug,
        slug=series.slug,
        title=series.title,
        description=series.description,
        status=series.status,
        display_order=series.display_order,
        test_count=test_count,
    )


async def _series_test_count(session: AsyncSession, series_id: uuid.UUID) -> int:
    return int(
        await session.scalar(select(func.count()).where(Test.test_series_id == series_id)) or 0
    )


async def _require_series_of_exam(
    session: AsyncSession, series_id: uuid.UUID, exam_id: uuid.UUID
) -> None:
    series = await session.get(TestSeries, series_id)
    if series is None or series.exam_id != exam_id:
        raise NotFoundError(
            "That test series doesn't exist for this exam.", code="test_series_not_found"
        )
    if series.status == TestSeriesStatus.ARCHIVED:
        raise ConflictError("That test series is archived.", code="test_series_archived")


async def _staff_test(session: AsyncSession, test_id: uuid.UUID, *, lock: bool = False) -> Test:
    query = select(Test).where(Test.id == test_id, Test.owner_user_id.is_(None))
    if lock:
        query = query.with_for_update()
    test = await session.scalar(query)
    if test is None:
        raise NotFoundError("Test not found.", code="test_not_found")
    return test


async def _slots(session: AsyncSession, test_id: uuid.UUID) -> list[TestQuestionAdminOut]:
    rows = (
        await session.execute(
            select(TestQuestion, Question.status)
            .join(Question, Question.id == TestQuestion.question_id)
            .where(TestQuestion.test_id == test_id)
            .order_by(TestQuestion.position)
        )
    ).all()
    ids = [r.TestQuestion.question_id for r in rows]
    stems: dict[uuid.UUID, str] = {}
    if ids:
        # English where there is one, otherwise the first language, as the question list does.
        for t in await session.scalars(
            select(QuestionTranslation)
            .where(QuestionTranslation.question_id.in_(ids))
            .order_by(QuestionTranslation.language.desc())
        ):
            stems[t.question_id] = t.stem
    return [
        TestQuestionAdminOut(
            position=r.TestQuestion.position,
            question_id=r.TestQuestion.question_id,
            section_id=r.TestQuestion.section_id,
            status=r.status,
            preview=" ".join(stems.get(r.TestQuestion.question_id, "").split())[:160],
            marks=r.TestQuestion.marks,
            negative_marks=r.TestQuestion.negative_marks,
        )
        for r in rows
    ]


async def _admin_out(session: AsyncSession, test: Test, *, with_questions: bool = True) -> TestAdminOut:
    exam = await session.get_one(Exam, test.exam_id)
    sections = (
        await session.scalars(
            select(TestSection).where(TestSection.test_id == test.id).order_by(TestSection.position)
        )
    ).all()
    return TestAdminOut(
        **test_summary(test).model_dump(),
        exam_slug=exam.slug,
        test_series_id=test.test_series_id,
        paper_id=test.paper_id,
        status=test.status,
        version=test.version,
        previous_version_id=test.previous_version_id,
        locked_at=test.locked_at,
        owner_user_id=test.owner_user_id,
        sections=[section_out(s) for s in sections],
        questions=await _slots(session, test.id) if with_questions else None,
    )


async def _paper_marks(session: AsyncSession, paper: ExamPaper) -> tuple[Decimal, Decimal]:
    """Marks per question: the paper's own scheme, else its stage's active blueprint, else 1/0."""
    marking = paper.marking or {}
    if "correct" in marking:
        return Decimal(str(marking["correct"])), Decimal(str(marking.get("negative", 0)))
    blueprint = await session.scalar(
        select(ExamBlueprint).where(
            ExamBlueprint.exam_stage_id == paper.exam_stage_id, ExamBlueprint.is_active
        )
    )
    if blueprint is not None:
        return blueprint.default_correct_marks, blueprint.default_negative_marks
    return Decimal(1), Decimal(0)


async def _build_test(
    session: AsyncSession,
    *,
    exam_id: uuid.UUID,
    exam_stage_id: uuid.UUID | None,
    paper: ExamPaper | None,
    title: str,
    questions: list[tuple[uuid.UUID, uuid.UUID]],
    correct: Decimal,
    negative: Decimal,
    duration_seconds: int,
    series_id: uuid.UUID | None,
    is_free_preview: bool,
    position: int,
    max_attempts: int | None,
    status: TestStatus,
    actor: uuid.UUID,
    config: dict[str, Any],
) -> Test:
    """One section per subject (in order of first appearance); questions keep their order."""
    subject_order = list(dict.fromkeys(subject_id for _, subject_id in questions))
    names = dict(
        (
            await session.execute(
                select(Subject.id, Subject.name).where(Subject.id.in_(subject_order))
            )
        ).all()
    )
    count = len(questions)
    test = Test(
        id=uuid7(),
        exam_id=exam_id,
        exam_stage_id=exam_stage_id,
        test_series_id=series_id,
        paper_id=paper.id if paper else None,
        test_type=TestType.PYQ_FULL_PAPER,
        title=title,
        duration_seconds=duration_seconds,
        total_questions=count,
        total_marks=correct * count,
        marking_scheme={"correct": str(correct), "negative": str(negative)},
        selection_config=config,
        status=status,
        is_free_preview=is_free_preview,
        max_attempts=max_attempts,
        position=position,
        created_by=actor,
    )
    session.add(test)
    await session.flush()
    section_by_subject: dict[uuid.UUID, uuid.UUID] = {}
    for index, subject_id in enumerate(subject_order, start=1):
        section = TestSection(
            id=uuid7(),
            test_id=test.id,
            position=index,
            name=names.get(subject_id, f"Section {index}"),
            subject_id=subject_id,
            question_count=sum(1 for _, s in questions if s == subject_id),
            correct_marks=correct,
            negative_marks=negative,
        )
        section_by_subject[subject_id] = section.id
        session.add(section)
    await session.flush()
    session.add_all(
        TestQuestion(
            test_id=test.id,
            position=index,
            question_id=question_id,
            section_id=section_by_subject[subject_id],
            marks=correct,
            negative_marks=negative,
        )
        for index, (question_id, subject_id) in enumerate(questions, start=1)
    )
    await session.flush()
    return test
