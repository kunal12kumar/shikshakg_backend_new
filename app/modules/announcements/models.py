"""Staff announcements: a message for every student, or for the students of one exam, that lands in
their inbox (and, when chosen, as a push). The row is the single source of truth for what was said,
to whom and when; delivery is done by a worker and is safe to repeat."""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, ForeignKey, Index, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class AnnouncementStatus(StrEnum):
    DRAFT = "draft"
    SCHEDULED = "scheduled"
    SENDING = "sending"  # claimed for delivery; becomes `sent` when every inbox row is written
    SENT = "sent"
    CANCELLED = "cancelled"


def _in(column: str, enum: type[StrEnum]) -> str:
    return f"{column} IN ({', '.join(repr(e.value) for e in enum)})"


class Announcement(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "announcements"

    title: Mapped[str] = mapped_column(String(120))
    body: Mapped[str] = mapped_column(Text)
    # An app path ("/exams/bpsc/tests"). The client only follows paths that stay inside the app.
    deep_link: Mapped[str | None] = mapped_column(String(500))
    # NULL means every student.
    exam_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("exams.id", ondelete="RESTRICT"))
    send_push: Mapped[bool] = mapped_column(server_default=text("false"))
    status: Mapped[str] = mapped_column(
        String(12), server_default=text(f"'{AnnouncementStatus.DRAFT}'")
    )
    send_at: Mapped[datetime | None]
    locked_until: Mapped[datetime | None]  # a worker's lease while it delivers
    sent_at: Mapped[datetime | None]
    recipients: Mapped[int | None]
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )

    __table_args__ = (
        CheckConstraint(_in("status", AnnouncementStatus), name="status_valid"),
        CheckConstraint("char_length(title) > 0 AND char_length(body) > 0", name="text_present"),
        CheckConstraint(
            "deep_link IS NULL OR (deep_link LIKE '/%' AND deep_link NOT LIKE '//%')",
            name="deep_link_in_app",
        ),
        # A scheduled announcement has a time; nothing else keeps one.
        CheckConstraint(
            "(status = 'scheduled') = (send_at IS NOT NULL)", name="scheduled_has_time"
        ),
        CheckConstraint("(status = 'sent') = (sent_at IS NOT NULL)", name="sent_has_time"),
        # Query: scheduled announcements that are due (the beat sweep).
        Index("ix_announcements_due", "send_at", postgresql_where=text("status = 'scheduled'")),
        # Query: announcements claimed for delivery whose worker may have died.
        Index("ix_announcements_sending", "updated_at", postgresql_where=text("status = 'sending'")),
        # Query: the staff list, newest first, optionally by status.
        Index("ix_announcements_status_id", "status", text("id DESC")),
    )
