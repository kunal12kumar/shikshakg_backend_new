"""Analytics tables. Each is derived state: it can be dropped and rebuilt from the answer history,
which is how replay tests and algorithm upgrades work."""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, ForeignKey, Index, SmallInteger, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin


class MistakeStatus(StrEnum):
    OPEN = "open"
    RESOLVED = "resolved"


class MistakeBookEntry(TimestampMixin, Base):
    """One row per (user, question) the user has ever answered wrongly.

    `wrong_count`, `correct_streak`, `step` and `next_review_at` are a pure fold over the user's
    answers to this question in submission order (see `mistakes.fold_history`)."""

    __tablename__ = "mistake_book"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    question_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("questions.id", ondelete="CASCADE"), primary_key=True
    )
    exam_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("exams.id", ondelete="RESTRICT"))
    topic_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("topics.id", ondelete="SET NULL"))
    status: Mapped[str] = mapped_column(String(10), server_default=text(f"'{MistakeStatus.OPEN}'"))
    wrong_count: Mapped[int] = mapped_column(SmallInteger)
    correct_streak: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    step: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    first_wrong_at: Mapped[datetime]
    last_wrong_at: Mapped[datetime]
    next_review_at: Mapped[datetime | None]
    resolved_at: Mapped[datetime | None]
    last_attempt_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("test_attempts.id", ondelete="CASCADE")
    )
    algorithm_version: Mapped[int] = mapped_column(SmallInteger, server_default=text("1"))

    __table_args__ = (
        CheckConstraint(
            f"status IN ('{MistakeStatus.OPEN}', '{MistakeStatus.RESOLVED}')", name="status_valid"
        ),
        CheckConstraint("wrong_count > 0", name="wrong_count_positive"),
        CheckConstraint(
            f"(status = '{MistakeStatus.RESOLVED}') = (resolved_at IS NOT NULL)",
            name="resolved_consistent",
        ),
        # Query: a user's open mistakes in an exam, due first ("practice my mistakes", revision).
        Index(
            "ix_mistake_book_user_id_exam_id_status_next_review_at",
            "user_id",
            "exam_id",
            "status",
            "next_review_at",
        ),
        Index("ix_mistake_book_topic_id", "topic_id"),
    )
