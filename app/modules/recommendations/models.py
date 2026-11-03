"""Recommendation impressions: what was served to whom, in what order, with what score. Kept for
audit and for a later learning-to-rank; the feedback columns record what the student did with it."""

import uuid
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKey, Index, Numeric, SmallInteger, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UUIDPrimaryKeyMixin


class Outcome(StrEnum):
    CLICKED = "clicked"
    DISMISSED = "dismissed"


class RecommendationImpression(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "recommendation_impressions"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    exam_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("exams.id", ondelete="CASCADE"))
    # One served list = one batch; the id is what the client sends back with feedback.
    batch_id: Mapped[uuid.UUID]
    list_hash: Mapped[str] = mapped_column(String(64))
    position: Mapped[int] = mapped_column(SmallInteger)
    rec_key: Mapped[str] = mapped_column(String(120))
    reason_code: Mapped[str] = mapped_column(String(40))
    score: Mapped[Decimal] = mapped_column(Numeric(6, 4))
    payload: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    algorithm_version: Mapped[int] = mapped_column(SmallInteger)
    served_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    outcome: Mapped[str | None] = mapped_column(String(10))
    outcome_at: Mapped[datetime | None]

    __table_args__ = (
        CheckConstraint("position >= 0", name="position_non_negative"),
        CheckConstraint(
            f"outcome IS NULL OR outcome IN ('{Outcome.CLICKED}', '{Outcome.DISMISSED}')",
            name="outcome_valid",
        ),
        CheckConstraint("(outcome IS NULL) = (outcome_at IS NULL)", name="outcome_consistent"),
        # Query: the latest batch for a user and exam (de-duplication), newest first.
        Index(
            "ix_recommendation_impressions_user_id_exam_id_served_at",
            "user_id",
            "exam_id",
            text("served_at DESC"),
        ),
        Index("ix_recommendation_impressions_batch_id", "batch_id"),
        # Query: the retention purge (oldest first).
        Index("ix_recommendation_impressions_served_at", "served_at"),
    )
