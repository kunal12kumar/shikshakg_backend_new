"""Who may study which PYQs (plan §9, `can_browse_pyq(exam)`).

Phase 3 replaces the Phase 2a interim rule (D10) for regular users with the real check: an
active TEST_SERIES_ACCESS entitlement for the exam grants full access; everyone else sees
questions from `is_free_preview` papers only. Staff (admin, content editor) keep full access
regardless of entitlement, as they did in Phase 2a — they need to see the whole bank to review
and QA it, and the separate `/admin/questions` routes already show them everything anyway.
"""

import uuid
from enum import StrEnum

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.commerce.access import has_active_entitlement
from app.modules.commerce.models import EntitlementType
from app.modules.identity.models import Role, User

_STAFF = {Role.ADMIN.value, Role.CONTENT_EDITOR.value}


class PyqAccess(StrEnum):
    FULL = "full"
    FREE_PREVIEW = "free_preview"


async def pyq_access(session: AsyncSession, user: User, exam_id: uuid.UUID) -> PyqAccess:
    if user.role in _STAFF:
        return PyqAccess.FULL
    active = await has_active_entitlement(
        session, user.id, exam_id, EntitlementType.TEST_SERIES_ACCESS
    )
    return PyqAccess.FULL if active else PyqAccess.FREE_PREVIEW
