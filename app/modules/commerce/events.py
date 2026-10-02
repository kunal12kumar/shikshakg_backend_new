"""Outbox event for a change in what a student may open (a purchase, an admin grant or a revoke).

Anything that caches an access-dependent view for a student (today: recommendations) listens to
this one event instead of every code path that touches entitlements.
"""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.platform.outbox import publish_event

ENTITLEMENT_CHANGED_EVENT = "commerce.entitlement_changed"


async def publish_entitlement_changed(session: AsyncSession, user_id: uuid.UUID) -> None:
    """Publish inside the same transaction that changed the entitlement, so the event exists
    exactly when the change does."""
    await publish_event(
        session,
        event_type=ENTITLEMENT_CHANGED_EVENT,
        aggregate_type="user",
        aggregate_id=user_id,
        payload={"user_id": str(user_id)},
    )
