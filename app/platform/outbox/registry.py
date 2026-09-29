"""The routing table from event types to Celery consumer tasks.

It is deliberately one explicit dict: a reviewer can see every event the system emits and
where it goes. Task names are strings, so this module imports no consumer code. Each phase
adds its own entries.
"""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class EventRoute:
    task: str
    queue: str


class UnknownEventTypeError(ValueError):
    pass


EVENT_ROUTES: dict[str, EventRoute] = {
    # Platform self-test: proves publish → relay → worker → idempotent consume end to end.
    "system.ping": EventRoute(task="system.handle_ping", queue="default"),
    # Identity (Phase 1). Emails ride the critical queue so sign-up never waits behind AI jobs.
    "identity.verification_email_requested": EventRoute(
        task="identity.send_verification_email", queue="critical"
    ),
    "identity.password_reset_requested": EventRoute(
        task="identity.send_password_reset_email", queue="critical"
    ),
}


def route_for(event_type: str) -> EventRoute:
    try:
        return EVENT_ROUTES[event_type]
    except KeyError:
        raise UnknownEventTypeError(f"no route registered for event type {event_type!r}") from None
