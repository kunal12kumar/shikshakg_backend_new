"""Reads the catalogue, the student's progress and the products on sale, for recommendation
candidates that point at content (lectures, tests) and for the purchase prompts that replace them
when the content is locked.

Every function here runs a fixed number of queries however many topics, courses or tests exist
(set-based joins and window functions, never a query per item), and a test asserts the total
statement count stays flat as the data grows.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Final

from sqlalchemy import and_, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.assessments.models import (
    AttemptStatus,
    Test,
    TestAttempt,
    TestSeries,
    TestSeriesStatus,
    TestStatus,
)
from app.modules.catalog.models import Topic
from app.modules.commerce.models import (
    Entitlement,
    EntitlementStatus,
    Product,
    ProductComponent,
    ProductPrice,
    ProductStatus,
)
from app.modules.courses.models import (
    Chapter,
    ContentStatus,
    Course,
    CourseEnrollment,
    CourseSection,
    Lecture,
    LectureProgress,
    LectureTopic,
)
from app.modules.recommendations.rules import Cta, Offer

RECENT_COMPLETION: Final = timedelta(days=3)
_ORDER = (CourseSection.position, Chapter.position, Lecture.position)


@dataclass(frozen=True, slots=True)
class RecentLecture:
    lecture_id: str
    lecture_title: str
    topic_id: str
    topic_name: str
    topic_slug: str


@dataclass(frozen=True, slots=True)
class ContinueCourse:
    course_id: str
    course_title: str
    progress_pct: Decimal
    offer: Offer


async def entitlement_types(
    session: AsyncSession, user_id: uuid.UUID, exam_id: uuid.UUID
) -> set[str]:
    """Which kinds of access the student holds for this exam (one query)."""
    rows = await session.scalars(
        select(Entitlement.entitlement_type)
        .where(
            Entitlement.user_id == user_id,
            Entitlement.exam_id == exam_id,
            Entitlement.status == EntitlementStatus.ACTIVE,
        )
        .distinct()
    )
    return set(rows)


async def cheapest_products(
    session: AsyncSession, exam_id: uuid.UUID, now: datetime
) -> dict[str, Cta]:
    """For each kind of access, the cheapest active product that grants it at a current price
    (one query). Ties break on the product code so the choice is stable."""
    rows = (
        await session.execute(
            select(
                ProductComponent.entitlement_type,
                Product.code,
                Product.title,
                ProductPrice.amount,
                ProductPrice.currency,
            )
            .join(Product, Product.id == ProductComponent.product_id)
            .join(ProductPrice, ProductPrice.product_id == Product.id)
            .where(
                Product.exam_id == exam_id,
                Product.status == ProductStatus.ACTIVE,
                (Product.valid_until.is_(None)) | (Product.valid_until > now),
                ProductPrice.valid_from <= now,
                (ProductPrice.valid_to.is_(None)) | (ProductPrice.valid_to > now),
            )
            .order_by(ProductPrice.amount, Product.code)
        )
    ).all()
    best: dict[str, Cta] = {}
    for entitlement, code, title, amount, currency in rows:
        best.setdefault(entitlement, Cta(code, title, amount, currency))
    return best


async def lectures_for_topics(
    session: AsyncSession, user_id: uuid.UUID, exam_id: uuid.UUID, topic_ids: list[uuid.UUID]
) -> dict[str, Offer]:
    """The best lecture for each topic, in one query: published lectures of published courses
    tagged with the topic, those the student has not completed first, then course order."""
    if not topic_ids:
        return {}
    ranked = (
        select(
            LectureTopic.topic_id.label("topic_id"),
            Lecture.id.label("lecture_id"),
            Lecture.title.label("title"),
            Lecture.is_free_preview.label("free"),
            func.row_number()
            .over(
                partition_by=LectureTopic.topic_id,
                order_by=(
                    LectureProgress.completed_at.is_not(None),
                    Course.id,
                    *_ORDER,
                    Lecture.id,
                ),
            )
            .label("rn"),
        )
        .join(Lecture, Lecture.id == LectureTopic.lecture_id)
        .join(Course, Course.id == Lecture.course_id)
        .join(Chapter, Chapter.id == Lecture.chapter_id)
        .join(CourseSection, CourseSection.id == Chapter.section_id)
        .join(
            LectureProgress,
            and_(LectureProgress.lecture_id == Lecture.id, LectureProgress.user_id == user_id),
            isouter=True,
        )
        .where(
            LectureTopic.topic_id.in_(topic_ids),
            Lecture.exam_id == exam_id,
            Lecture.status == ContentStatus.PUBLISHED,
            Course.status == ContentStatus.PUBLISHED,
        )
        .subquery()
    )
    rows = (await session.execute(select(ranked).where(ranked.c.rn == 1))).all()
    return {
        str(r.topic_id): Offer("lecture", str(r.lecture_id), r.title, r.free, "COURSE_ACCESS")
        for r in rows
    }


async def continue_course(
    session: AsyncSession, user_id: uuid.UUID, exam_id: uuid.UUID
) -> ContinueCourse | None:
    """The student's most recently touched unfinished course and its next lecture to watch
    (two queries)."""
    enrollment = (
        await session.execute(
            select(CourseEnrollment.course_id, Course.title, CourseEnrollment.progress_pct)
            .join(Course, Course.id == CourseEnrollment.course_id)
            .where(
                CourseEnrollment.user_id == user_id,
                Course.exam_id == exam_id,
                Course.status == ContentStatus.PUBLISHED,
                CourseEnrollment.progress_pct < 100,
            )
            .order_by(CourseEnrollment.updated_at.desc())
            .limit(1)
        )
    ).first()
    if enrollment is None:
        return None
    course_id, course_title, progress = enrollment
    nxt = (
        await session.execute(
            select(Lecture.id, Lecture.title, Lecture.is_free_preview)
            .join(Chapter, Chapter.id == Lecture.chapter_id)
            .join(CourseSection, CourseSection.id == Chapter.section_id)
            .join(
                LectureProgress,
                and_(LectureProgress.lecture_id == Lecture.id, LectureProgress.user_id == user_id),
                isouter=True,
            )
            .where(
                Lecture.course_id == course_id,
                Lecture.status == ContentStatus.PUBLISHED,
                LectureProgress.completed_at.is_(None),
            )
            .order_by(*_ORDER, Lecture.id)
            .limit(1)
        )
    ).first()
    if nxt is None:
        return None
    return ContinueCourse(
        str(course_id),
        course_title,
        progress,
        Offer("lecture", str(nxt.id), nxt.title, nxt.is_free_preview, "COURSE_ACCESS"),
    )


async def recent_completions(
    session: AsyncSession, user_id: uuid.UUID, exam_id: uuid.UUID, now: datetime, limit: int = 3
) -> list[RecentLecture]:
    """Lectures finished in the last three days that are tagged with a topic, newest first
    (one query; a lecture with several topics yields its first)."""
    ranked = (
        select(
            Lecture.id.label("lecture_id"),
            Lecture.title.label("lecture_title"),
            Topic.id.label("topic_id"),
            Topic.name.label("topic_name"),
            Topic.slug.label("topic_slug"),
            LectureProgress.completed_at.label("completed_at"),
            func.row_number()
            .over(partition_by=Lecture.id, order_by=(Topic.slug, Topic.id))
            .label("rn"),
        )
        .join(LectureProgress, LectureProgress.lecture_id == Lecture.id)
        .join(LectureTopic, LectureTopic.lecture_id == Lecture.id)
        .join(Topic, Topic.id == LectureTopic.topic_id)
        .where(
            LectureProgress.user_id == user_id,
            LectureProgress.completed_at > now - RECENT_COMPLETION,
            Lecture.exam_id == exam_id,
        )
        .subquery()
    )
    rows = (
        await session.execute(
            select(ranked)
            .where(ranked.c.rn == 1)
            .order_by(ranked.c.completed_at.desc(), ranked.c.lecture_id)
            .limit(limit)
        )
    ).all()
    return [
        RecentLecture(
            str(r.lecture_id), r.lecture_title, str(r.topic_id), r.topic_name, r.topic_slug
        )
        for r in rows
    ]


async def next_test(
    session: AsyncSession, user_id: uuid.UUID, exam_id: uuid.UUID
) -> tuple[Offer, str] | None:
    """The first published series test the student has not yet submitted, with its series title
    (one query)."""
    done = exists().where(
        TestAttempt.test_id == Test.id,
        TestAttempt.user_id == user_id,
        TestAttempt.status != AttemptStatus.IN_PROGRESS,
    )
    row = (
        await session.execute(
            select(Test.id, Test.title, Test.is_free_preview, TestSeries.title)
            .join(TestSeries, TestSeries.id == Test.test_series_id)
            .where(
                Test.exam_id == exam_id,
                Test.owner_user_id.is_(None),
                Test.status == TestStatus.PUBLISHED,
                TestSeries.status == TestSeriesStatus.PUBLISHED,
                ~done,
            )
            .order_by(TestSeries.display_order, TestSeries.id, Test.position, Test.id)
            .limit(1)
        )
    ).first()
    if row is None:
        return None
    return Offer("test", str(row[0]), row[1], row[2], "TEST_SERIES_ACCESS"), row[3]


async def has_attempts(session: AsyncSession, user_id: uuid.UUID, exam_id: uuid.UUID) -> bool:
    return bool(
        await session.scalar(
            select(exists().where(TestAttempt.user_id == user_id, TestAttempt.exam_id == exam_id))
        )
    )


async def first_steps(session: AsyncSession, exam_id: uuid.UUID) -> list[Offer]:
    """Where a brand-new student could begin: the first free-preview test and the first
    free-preview lecture, then (if the exam has no free content) the first test at all (two
    queries)."""
    offers: list[Offer] = []
    test = (
        await session.execute(
            select(Test.id, Test.title, Test.is_free_preview)
            .join(TestSeries, TestSeries.id == Test.test_series_id)
            .where(
                Test.exam_id == exam_id,
                Test.owner_user_id.is_(None),
                Test.status == TestStatus.PUBLISHED,
                TestSeries.status == TestSeriesStatus.PUBLISHED,
            )
            .order_by(Test.is_free_preview.desc(), TestSeries.display_order, Test.position, Test.id)
            .limit(1)
        )
    ).first()
    if test is not None:
        offers.append(Offer("test", str(test[0]), test[1], test[2], "TEST_SERIES_ACCESS"))
    lecture = (
        await session.execute(
            select(Lecture.id, Lecture.title, Lecture.is_free_preview)
            .join(Course, Course.id == Lecture.course_id)
            .join(Chapter, Chapter.id == Lecture.chapter_id)
            .join(CourseSection, CourseSection.id == Chapter.section_id)
            .where(
                Lecture.exam_id == exam_id,
                Lecture.status == ContentStatus.PUBLISHED,
                Course.status == ContentStatus.PUBLISHED,
                Lecture.is_free_preview,
            )
            .order_by(Course.id, *_ORDER, Lecture.id)
            .limit(1)
        )
    ).first()
    if lecture is not None:
        offers.append(Offer("lecture", str(lecture[0]), lecture[1], lecture[2], "COURSE_ACCESS"))
    return offers
