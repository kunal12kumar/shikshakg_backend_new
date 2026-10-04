"""AI tutor conversations (phase 20a). A session belongs to one student and one exam; its messages
are the student's questions and the tutor's replies. Deleting a session deletes its messages. A
reply the safety checks refused is never stored; it is only counted on the session so staff can
find conversations worth reading."""

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy import text as sql_text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, CreatedAtMixin, TimestampMixin, UUIDPrimaryKeyMixin


class TutorSession(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "ai_tutor_sessions"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    exam_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("exams.id", ondelete="RESTRICT"))
    title: Mapped[str] = mapped_column(String(80))
    message_count: Mapped[int] = mapped_column(Integer, server_default=sql_text("0"))
    blocked_replies: Mapped[int] = mapped_column(Integer, server_default=sql_text("0"))
    reviewed_at: Mapped[datetime | None]
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))

    __table_args__ = (
        CheckConstraint("char_length(title) > 0", name="title_present"),
        CheckConstraint("message_count >= 0 AND blocked_replies >= 0", name="counts_valid"),
        # Query: a student's own conversations, newest first.
        Index("ix_ai_tutor_sessions_user_id_id", "user_id", sql_text("id DESC")),
        # Query: staff look for conversations where a reply was refused.
        Index(
            "ix_ai_tutor_sessions_flagged",
            sql_text("id DESC"),
            postgresql_where=sql_text("blocked_replies > 0"),
        ),
    )


class TutorMessage(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    __tablename__ = "ai_tutor_messages"

    session_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ai_tutor_sessions.id", ondelete="CASCADE")
    )
    role: Mapped[str] = mapped_column(String(7))  # student | tutor
    text: Mapped[str] = mapped_column(Text)
    was_helpful: Mapped[bool | None] = mapped_column(Boolean)  # the student's thumbs, tutor only
    # The student's Idempotency-Key for this turn; a retry returns the stored pair.
    idempotency_key: Mapped[str | None] = mapped_column(String(128))
    model: Mapped[str | None] = mapped_column(String(80))
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)

    __table_args__ = (
        CheckConstraint("role IN ('student', 'tutor')", name="role_valid"),
        CheckConstraint("char_length(text) BETWEEN 1 AND 4000", name="text_length"),
        CheckConstraint("was_helpful IS NULL OR role = 'tutor'", name="feedback_on_tutor_only"),
        Index("ix_ai_tutor_messages_session_id_id", "session_id", "id"),
        Index(
            "uq_ai_tutor_messages_session_key",
            "session_id",
            "idempotency_key",
            unique=True,
            postgresql_where=sql_text("idempotency_key IS NOT NULL"),
        ),
        # Query: staff filter conversations that got a thumbs down.
        Index(
            "ix_ai_tutor_messages_thumbs_down",
            "session_id",
            postgresql_where=sql_text("was_helpful = false"),
        ),
    )
