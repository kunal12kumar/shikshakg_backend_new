"""Who may study which PYQs (plan §9, `can_browse_pyq(exam)`).

Phase 2a ships before commerce, so there are no entitlements yet. Until Phase 3:
* staff (admin, content editor) see every published PYQ;
* everyone else sees questions from papers flagged `is_free_preview` only.

Phase 3 replaces the body of `pyq_access` with the entitlement check (an active
TEST_SERIES_ACCESS entitlement for `exam_id` → FULL). The signature already takes the exam, so
no caller changes.
"""

import uuid
from enum import StrEnum

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.identity.models import Role, User

_STAFF = {Role.ADMIN.value, Role.CONTENT_EDITOR.value}


class PyqAccess(StrEnum):
    FULL = "full"
    FREE_PREVIEW = "free_preview"


async def pyq_access(session: AsyncSession, user: User, exam_id: uuid.UUID) -> PyqAccess:
    del session, exam_id  # used by the Phase 3 entitlement check
    return PyqAccess.FULL if user.role in _STAFF else PyqAccess.FREE_PREVIEW
