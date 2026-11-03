"""Current affairs (ADR 001): short, dated facts that matter for an exam, written by staff in their
own words, reviewed, then published. An item is not a question and not a PYQ: it is perishable, so
it has its own lifecycle. One event can matter to several exams, hence a link table; the words are
kept per language, with English required."""

import uuid
from datetime import date, datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, ForeignKey, Index, SmallInteger, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class ItemStatus(StrEnum):
    DRAFT = "draft"
    IN_REVIEW = "in_review"
    PUBLISHED = "published"
    RETIRED = "retired"


def _in(column: str, enum: type[StrEnum]) -> str:
    return f"{column} IN ({', '.join(repr(e.value) for e in enum)})"


class CurrentAffairsItem(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "current_affairs_items"

    importance: Mapped[int] = mapped_column(SmallInteger)  # 3 must know, 2 important, 1 good to know
    topic_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("topics.id", ondelete="RESTRICT"))
    source_name: Mapped[str] = mapped_column(String(80))
    source_url: Mapped[str] = mapped_column(String(2000))
    published_on: Mapped[date]  # the day of the news (India), not the day staff published it
    status: Mapped[str] = mapped_column(String(12), server_default=text(f"'{ItemStatus.DRAFT}'"))
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    published_at: Mapped[datetime | None]

    __table_args__ = (
        CheckConstraint("importance BETWEEN 1 AND 3", name="importance_range"),
        CheckConstraint(_in("status", ItemStatus), name="status_valid"),
        CheckConstraint("source_url LIKE 'https://%'", name="source_url_https"),
        CheckConstraint("char_length(source_name) > 0", name="source_name_present"),
        # Query: the student feed, newest news first.
        Index(
            "ix_current_affairs_items_feed",
            text("published_on DESC"),
            text("id DESC"),
            postgresql_where=text("status = 'published'"),
        ),
        # Query: the staff list, newest first, by state.
        Index("ix_current_affairs_items_status_id", "status", text("id DESC")),
    )


class CurrentAffairsItemExam(Base):
    """Which exams an item is for. Every student read goes through here, so exams stay separate."""

    __tablename__ = "current_affairs_item_exams"

    item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("current_affairs_items.id", ondelete="CASCADE"), primary_key=True
    )
    exam_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("exams.id", ondelete="RESTRICT"), primary_key=True
    )

    __table_args__ = (Index("ix_current_affairs_item_exams_exam_id_item_id", "exam_id", "item_id"),)


class CurrentAffairsTranslation(Base):
    __tablename__ = "current_affairs_translations"

    item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("current_affairs_items.id", ondelete="CASCADE"), primary_key=True
    )
    language: Mapped[str] = mapped_column(String(2), primary_key=True)
    headline: Mapped[str] = mapped_column(String(200))
    summary: Mapped[str] = mapped_column(String(600))

    __table_args__ = (
        CheckConstraint("language IN ('en', 'hi')", name="language_valid"),
        CheckConstraint(
            "char_length(headline) > 0 AND char_length(summary) > 0", name="text_present"
        ),
    )
