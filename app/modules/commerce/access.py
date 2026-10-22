"""Entitlement checks other modules use to decide access (plan §9). One indexed query per
protected request — never cached in Redis, because stale authorization is worse than a
0.2 ms query.

A grant is either *exam-wide* (no course and no series: "all courses", or "all-access" for tests)
or scoped to one course or one test series. Asking about one course or series is satisfied by
either; asking an exam-wide question (PYQs, practice tools) is satisfied only by an exam-wide
grant, so owning a single series never opens everything else.
"""

import uuid

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.commerce.models import Entitlement, EntitlementStatus, EntitlementType


async def has_active_entitlement(
    session: AsyncSession,
    user_id: uuid.UUID,
    exam_id: uuid.UUID,
    entitlement_type: EntitlementType,
    *,
    course_id: uuid.UUID | None = None,
    test_series_id: uuid.UUID | None = None,
) -> bool:
    exam_wide = and_(Entitlement.course_id.is_(None), Entitlement.test_series_id.is_(None))
    scope = exam_wide
    if course_id is not None:
        scope = or_(exam_wide, Entitlement.course_id == course_id)
    elif test_series_id is not None:
        scope = or_(exam_wide, Entitlement.test_series_id == test_series_id)
    return bool(
        await session.scalar(
            select(Entitlement.id)
            .where(
                Entitlement.user_id == user_id,
                Entitlement.exam_id == exam_id,
                Entitlement.entitlement_type == entitlement_type,
                Entitlement.status == EntitlementStatus.ACTIVE,
                scope,
            )
            .limit(1)
        )
    )


async def has_pyq_entitlement(
    session: AsyncSession, user_id: uuid.UUID, exam_id: uuid.UUID
) -> bool:
    """PYQs open with `PYQ_ACCESS`, or with all-access to the exam's test series."""
    return await has_active_entitlement(
        session, user_id, exam_id, EntitlementType.PYQ_ACCESS
    ) or await has_active_entitlement(session, user_id, exam_id, EntitlementType.TEST_SERIES_ACCESS)
