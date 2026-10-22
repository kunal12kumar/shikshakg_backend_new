"""Who may see and attempt a test (plan §9). Pure decisions over already-loaded rows plus one
indexed entitlement query; routers reach these through the service, never with inline checks.

* A user-owned test (PYQ practice, later AI tests) belongs to its owner: anyone else gets a 404,
  so its existence isn't revealed.
* A series test needs it to be published, then: free preview, or an active TEST_SERIES_ACCESS
  entitlement for its series (or all-access to the exam) (403 with a purchase hint), or staff.
"""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFoundError, PermissionDeniedError
from app.modules.assessments.models import Test, TestStatus
from app.modules.commerce.access import has_active_entitlement
from app.modules.commerce.models import EntitlementType
from app.modules.identity.models import Role, User

_STAFF = {Role.ADMIN.value, Role.CONTENT_EDITOR.value}
ATTEMPTABLE_STATUSES = {TestStatus.PUBLISHED.value, TestStatus.READY.value}


def is_staff(user: User) -> bool:
    return user.role in _STAFF


async def ensure_test_access(
    session: AsyncSession, user: User, test: Test, *, exam_slug: str
) -> None:
    if test.owner_user_id is not None:
        if test.owner_user_id != user.id:
            raise NotFoundError("Test not found.", code="test_not_found")
        _ensure_attemptable(test)
        return
    if test.status != TestStatus.PUBLISHED.value and not is_staff(user):
        raise NotFoundError("Test not found.", code="test_not_found")
    if is_staff(user) or test.is_free_preview:
        return
    if not await has_active_entitlement(
        session,
        user.id,
        test.exam_id,
        EntitlementType.TEST_SERIES_ACCESS,
        test_series_id=test.test_series_id,
    ):
        raise PermissionDeniedError(
            "This test is part of a paid test series.",
            code="entitlement_required",
            details={"exam_slug": exam_slug, "entitlement": EntitlementType.TEST_SERIES_ACCESS},
        )


def _ensure_attemptable(test: Test) -> None:
    if test.status not in ATTEMPTABLE_STATUSES:
        raise NotFoundError("Test not found.", code="test_not_found")


def owned_by(test_owner: uuid.UUID | None, user: User) -> bool:
    return test_owner == user.id
