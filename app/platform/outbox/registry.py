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
}


def route_for(event_type: str) -> EventRoute:
    try:
        return EVENT_ROUTES[event_type]
    except KeyError:
        raise UnknownEventTypeError(f"no route registered for event type {event_type!r}") from None
