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
    # Question bank (Phase 2a). Imports run on the ingest queue, away from emails and payments.
    "questions.import_requested": EventRoute(
        task="questions.handle_import_requested", queue="ingest"
    ),
    # PDF extraction (Phase 2b): OCR-heavy, on the ingest queue.
    "pdf.document_uploaded": EventRoute(task="pdf.handle_document_uploaded", queue="ingest"),
    # Commerce (Phase 3): order receipts ride the critical queue with everything else money.
    "commerce.order_paid": EventRoute(task="commerce.send_receipt_email", queue="critical"),
    # AI (Phase 6.1): questions whose embedding must be (re)built. AI queue: Bedrock-bound.
    "ai.questions_changed": EventRoute(task="ai.handle_questions_changed", queue="ai"),
    "ai.practice_requested": EventRoute(task="ai.handle_practice_requested", queue="ai"),
    "ai.bank_fill_requested": EventRoute(task="ai.handle_bank_fill_requested", queue="ai"),
    "ai.source_requested": EventRoute(task="ai.handle_source_requested", queue="ai"),
    # Test engine (Phase 4): a submitted attempt. Analytics (Phase 7) consumes it; until then the
    # consumer only records receipt.
    # Recommendations (Phase 8.2): events that change what a student should be told next.
    "courses.lecture_completed": EventRoute(
        task="recommendations.handle_lecture_completed", queue="default"
    ),
    "commerce.entitlement_changed": EventRoute(
        task="recommendations.handle_entitlement_changed", queue="default"
    ),
    # Exam events (Phase 11) -> push notifications (Phase 12).
    "examevents.published": EventRoute(task="examevents.handle_published", queue="default"),
    # Announcements (Phase 17): "send now" hands the delivery to a worker.
    "announcements.send_requested": EventRoute(
        task="announcements.handle_send_requested", queue="default"
    ),
    "assessments.attempt_submitted": EventRoute(
        task="assessments.handle_attempt_submitted", queue="default"
    ),
}


def route_for(event_type: str) -> EventRoute:
    try:
        return EVENT_ROUTES[event_type]
    except KeyError:
        raise UnknownEventTypeError(f"no route registered for event type {event_type!r}") from None
