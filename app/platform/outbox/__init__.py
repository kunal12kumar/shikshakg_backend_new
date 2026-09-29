"""Transactional outbox (plan A14).

Write the business change and its event in ONE transaction with `publish_event`. The relay
dispatches committed events to Celery at least once; consumers make themselves idempotent
with `claim_message` inside their own transaction.
"""

from app.platform.outbox.consumer import claim_message, is_processed, load_event
from app.platform.outbox.registry import EVENT_ROUTES, EventRoute, UnknownEventTypeError
from app.platform.outbox.service import publish_event

__all__ = [
    "EVENT_ROUTES",
    "EventRoute",
    "UnknownEventTypeError",
    "claim_message",
    "is_processed",
    "load_event",
    "publish_event",
]
