import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, Index, String, Text, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, CreatedAtMixin, UUIDPrimaryKeyMixin


class OutboxEvent(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """An event committed together with the business change that caused it.

    Lifecycle: pending (dispatched_at and failed_at NULL) → dispatched, or → failed after
    OUTBOX_MAX_ATTEMPTS. A failed event needs an operator; it is never silently dropped.
    """

    __tablename__ = "outbox_events"

    event_type: Mapped[str] = mapped_column(String(100))
    aggregate_type: Mapped[str] = mapped_column(String(50))
    aggregate_id: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    available_at: Mapped[datetime] = mapped_column(server_default=func.now())
    attempts: Mapped[int] = mapped_column(server_default=text("0"))
    last_error: Mapped[str | None] = mapped_column(Text)
    dispatched_at: Mapped[datetime | None]
    failed_at: Mapped[datetime | None]

    __table_args__ = (
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        CheckConstraint("dispatched_at IS NULL OR failed_at IS NULL", name="single_terminal_state"),
        # The relay's only query: pending events in availability order.
        Index(
            "ix_outbox_events_pending",
            "available_at",
            "id",
            postgresql_where=text("dispatched_at IS NULL AND failed_at IS NULL"),
        ),
        # Retention purge of dispatched events.
        Index(
            "ix_outbox_events_dispatched_at",
            "dispatched_at",
            postgresql_where=text("dispatched_at IS NOT NULL"),
        ),
    )


class ProcessedMessage(Base):
    """One row per (consumer, event) a consumer has applied. Inserted in the consumer's own
    transaction, so a redelivered event is detected and skipped."""

    __tablename__ = "processed_messages"

    consumer: Mapped[str] = mapped_column(String(100), primary_key=True)
    event_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    processed_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (Index("ix_processed_messages_processed_at", "processed_at"),)
