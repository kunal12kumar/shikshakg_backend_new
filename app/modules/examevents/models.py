"""Exam events: dated, sourced facts about an exam (notification, application window, admit card,
exam date, answer key, result). Entered by staff, each with the official page it came from."""

import uuid
from datetime import date, datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, ForeignKey, ForeignKeyConstraint, Index, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class EventKind(StrEnum):
    NOTIFICATION = "notification"
    APPLICATION_OPEN = "application_open"
    APPLICATION_CLOSE = "application_close"
    ADMIT_CARD = "admit_card"
    EXAM_DATE = "exam_date"
    ANSWER_KEY = "answer_key"
    RESULT = "result"


class Certainty(StrEnum):
    TENTATIVE = "tentative"
    CONFIRMED = "confirmed"
    CANCELLED = "cancelled"


class EventStatus(StrEnum):
    DRAFT = "draft"
    PUBLISHED = "published"
    RETIRED = "retired"


def _in(column: str, enum: type[StrEnum]) -> str:
    return f"{column} IN ({', '.join(repr(e.value) for e in enum)})"


class ExamEvent(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "exam_events"

    exam_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("exams.id", ondelete="CASCADE"))
    # The stage this date is for (Tier 1, Tier 2...). None means the whole exam.
    exam_stage_id: Mapped[uuid.UUID | None]
    kind: Mapped[str] = mapped_column(String(20))
    title: Mapped[str] = mapped_column(String(200))
    starts_on: Mapped[date]  # an IST calendar date: official notices give dates, not instants
    ends_on: Mapped[date | None]
    certainty: Mapped[str] = mapped_column(String(10), server_default=Certainty.TENTATIVE.value)
    source_url: Mapped[str] = mapped_column(String(500))  # the official page; required
    source_checked_at: Mapped[datetime]  # when a person last confirmed it against the source
    checked_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    supersedes_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("exam_events.id", ondelete="SET NULL")
    )
    status: Mapped[str] = mapped_column(String(10), server_default=EventStatus.DRAFT.value)
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    published_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    published_at: Mapped[datetime | None]
    note: Mapped[str | None] = mapped_column(Text)  # staff-only context, never shown to students

    __table_args__ = (
        # A stage always belongs to the event's own exam (the stage table's (id, exam_id) key).
        ForeignKeyConstraint(
            ["exam_stage_id", "exam_id"],
            ["exam_stages.id", "exam_stages.exam_id"],
            ondelete="RESTRICT",
        ),
        CheckConstraint(_in("kind", EventKind), name="kind_valid"),
        CheckConstraint(_in("certainty", Certainty), name="certainty_valid"),
        CheckConstraint(_in("status", EventStatus), name="status_valid"),
        CheckConstraint("ends_on IS NULL OR ends_on >= starts_on", name="dates_ordered"),
        CheckConstraint("source_url ~ '^https://[^[:space:]]+$'", name="source_url_https"),
        CheckConstraint(
            "(status <> 'draft' OR published_at IS NULL)"
            " AND (status <> 'published' OR published_at IS NOT NULL)",
            name="published_consistent",
        ),
        CheckConstraint("(published_at IS NULL) = (published_by IS NULL)", name="publisher_paired"),
        # Query: upcoming published events for an exam, soonest first.
        Index(
            "ix_exam_events_exam_id_starts_on",
            "exam_id",
            "starts_on",
            postgresql_where=text("status = 'published'"),
        ),
        # Query: the staleness list, and listing an exam's events by status.
        Index("ix_exam_events_status_source_checked_at", "status", "source_checked_at"),
        Index("ix_exam_events_supersedes_id", "supersedes_id"),
    )
