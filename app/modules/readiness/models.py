"""Readiness snapshots: one per student, exam and (IST) day, holding the inputs, the parameters and
the result, so any past result can be re-derived from what is stored."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Numeric,
    SmallInteger,
    String,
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
    overall: Mapped[Decimal | None] = mapped_column(Numeric(5, 1))
    band: Mapped[str | None] = mapped_column(String(12))
    data_completeness_pct: Mapped[Decimal] = mapped_column(Numeric(5, 1))
    computed_at: Mapped[datetime] = mapped_column(server_default=text("now()"))

    __table_args__ = (
        # The query that serves history and the daily upsert: one row per day.
        UniqueConstraint("user_id", "exam_id", "snapshot_date"),
        CheckConstraint("overall IS NULL OR overall BETWEEN 0 AND 100", name="overall_range"),
        CheckConstraint("data_completeness_pct BETWEEN 0 AND 100", name="data_completeness_range"),
    )
