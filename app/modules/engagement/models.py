"""A student's daily goal. The streak itself is not stored: it is worked out from submitted test
attempts (see `streak.py`), so it can never drift from what the student actually did."""

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, ForeignKey, SmallInteger, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class UserDailyGoal(Base):
    __tablename__ = "user_daily_goals"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    target: Mapped[int] = mapped_column(SmallInteger)
    unit: Mapped[str] = mapped_column(String(10), server_default=text("'questions'"))
    updated_at: Mapped[datetime] = mapped_column(server_default=text("now()"))

    __table_args__ = (
        CheckConstraint("target BETWEEN 1 AND 500", name="target_range"),
        CheckConstraint("unit IN ('questions')", name="unit_valid"),
    )
