"""Entitlement checks other modules use to decide access (plan §9). One indexed query per
protected request — never cached in Redis, because stale authorization is worse than a
0.2 ms query."""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.commerce.models import Entitlement, EntitlementStatus, EntitlementType


async def has_active_entitlement(
    session: AsyncSession,
    user_id: uuid.UUID,
    exam_id: uuid.UUID,
    entitlement_type: EntitlementType,
) -> bool:
    """Does `user_id` currently have `entitlement_type` access to `exam_id`, at any scope
    (broad exam-wide or narrower once courses/test series carry their own ids)?"""
    return bool(
        await session.scalar(
            select(Entitlement.id)
            .where(
                Entitlement.user_id == user_id,
                Entitlement.exam_id == exam_id,
                Entitlement.entitlement_type == entitlement_type,
                Entitlement.status == EntitlementStatus.ACTIVE,
            )
            .limit(1)
        )
    )
