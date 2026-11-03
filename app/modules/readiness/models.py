"""Readiness snapshots: one per student, exam and (IST) day, holding the inputs, the parameters and
the result, so any past result can be re-derived from what is stored."""

import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    ForeignKey,
    SmallInteger,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UUIDPrimaryKeyMixin


class ReadinessSnapshot(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "readiness_snapshots"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    exam_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("exams.id", ondelete="CASCADE"))
    snapshot_date: Mapped[date]
    algorithm_version: Mapped[int] = mapped_column(SmallInteger)
    params: Mapped[dict[str, Any]]
    inputs: Mapped[dict[str, Any]]
    result: Mapped[dict[str, Any]]
    computed_at: Mapped[datetime] = mapped_column(server_default=text("now()"))

    __table_args__ = (
        # The query that serves history and the daily upsert: one row per day.
        UniqueConstraint("user_id", "exam_id", "snapshot_date"),
    )
