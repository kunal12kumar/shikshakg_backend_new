"""What a product contains, in words a student or an admin can read.

A component row only holds ids; this turns a product's rows into labelled items ("Mock series
1 · 20 tests", "All video courses") with one query per kind, never one per component.
"""

import uuid
from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.assessments.models import Test, TestSeries, TestStatus
from app.modules.commerce.models import Entitlement, EntitlementType, ProductComponent
from app.modules.commerce.schemas import ProductComponentOut
from app.modules.courses.models import ContentStatus, Course, Lecture


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


async def describe_components(
    session: AsyncSession, components: Sequence[ProductComponent]
) -> list[ProductComponentOut]:
    course_ids = [c.course_id for c in components if c.course_id]
    series_ids = [c.test_series_id for c in components if c.test_series_id]

    courses: dict[uuid.UUID, tuple[str, int]] = {}
    if course_ids:
        lecture_counts = dict(
            (
                await session.execute(
                    select(Lecture.course_id, func.count())
                    .where(
                        Lecture.course_id.in_(course_ids),
                        Lecture.status == ContentStatus.PUBLISHED,
                    )
                    .group_by(Lecture.course_id)
                )
            ).all()
        )
        for cid, title in (
            await session.execute(select(Course.id, Course.title).where(Course.id.in_(course_ids)))
        ).all():
            courses[cid] = (title, lecture_counts.get(cid, 0))

    series: dict[uuid.UUID, tuple[str, int]] = {}
    if series_ids:
        test_counts = dict(
            (
                await session.execute(
                    select(Test.test_series_id, func.count())
                    .where(
                        Test.test_series_id.in_(series_ids),
                        Test.status == TestStatus.PUBLISHED,
                    )
                    .group_by(Test.test_series_id)
                )
            ).all()
        )
        for sid, title in (
            await session.execute(
                select(TestSeries.id, TestSeries.title).where(TestSeries.id.in_(series_ids))
            )
        ).all():
            series[sid] = (title, test_counts.get(sid, 0))

    out: list[ProductComponentOut] = []
    for c in components:
        title, detail = _label(c, courses, series)
        out.append(
            ProductComponentOut(
                entitlement_type=c.entitlement_type,
                course_id=c.course_id,
                test_series_id=c.test_series_id,
                title=title,
                detail=detail,
            )
        )
    return out


def _label(
    c: ProductComponent,
    courses: dict[uuid.UUID, tuple[str, int]],
    series: dict[uuid.UUID, tuple[str, int]],
) -> tuple[str, str | None]:
    if c.entitlement_type == EntitlementType.PYQ_ACCESS:
        return "All previous-year papers", "Every year, with answers and timed practice"
    if c.entitlement_type == EntitlementType.COURSE_ACCESS:
        if c.course_id is None:
            return "All video courses", "Every course for this exam"
        title, lectures = courses.get(c.course_id, ("Course", 0))
        return title, _plural(lectures, "lecture")
    if c.test_series_id is None:
        return "All test series and practice", "Every test series, PYQs and practice tools"
    title, tests = series.get(c.test_series_id, ("Test series", 0))
    return title, _plural(tests, "test")


async def scope_titles(
    session: AsyncSession, grants: Sequence[Entitlement]
) -> dict[uuid.UUID, str]:
    """Entitlement id → name of its course or series, for grants tied to one item."""
    course_ids = {g.course_id for g in grants if g.course_id}
    series_ids = {g.test_series_id for g in grants if g.test_series_id}
    names: dict[uuid.UUID, str] = {}
    if course_ids:
        names.update(
            {
                cid: title
                for cid, title in (
                    await session.execute(
                        select(Course.id, Course.title).where(Course.id.in_(course_ids))
                    )
                ).all()
            }
        )
    if series_ids:
        names.update(
            {
                sid: title
                for sid, title in (
                    await session.execute(
                        select(TestSeries.id, TestSeries.title).where(TestSeries.id.in_(series_ids))
                    )
                ).all()
            }
        )
    return {
        g.id: names[item]
        for g in grants
        if (item := g.course_id or g.test_series_id) is not None and item in names
    }
