"""Study plans. A plan row is immutable once written (inputs, parameters and the schedule are
stored together so it can be re-derived); the student's ticks live in a separate table."""

import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Index,
    SmallInteger,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UUIDPrimaryKeyMixin

ACTIVE = "active"
SUPERSEDED = "superseded"


class StudyPlan(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "study_plans"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    exam_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("exams.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String(12), server_default=text(f"'{ACTIVE}'"))
    exam_date: Mapped[date]
    start_date: Mapped[date]
    daily_minutes: Mapped[int] = mapped_column(SmallInteger)
    algorithm_version: Mapped[int] = mapped_column(SmallInteger)
    params: Mapped[dict[str, Any]]
    inputs: Mapped[dict[str, Any]]
    plan: Mapped[dict[str, Any]]
    idempotency_key: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))

    __table_args__ = (
        UniqueConstraint("user_id", "idempotency_key"),
        CheckConstraint(f"status IN ('{ACTIVE}', '{SUPERSEDED}')", name="status_valid"),
        CheckConstraint("daily_minutes BETWEEN 15 AND 720", name="daily_minutes_range"),
        CheckConstraint("exam_date > start_date", name="exam_after_start"),
        # One live plan per student and exam; also serves "my current plan".
        Index(
            "uq_study_plans_one_active",
            "user_id",
            "exam_id",
            unique=True,
            postgresql_where=text(f"status = '{ACTIVE}'"),
        ),
    )


class StudyPlanTaskDone(Base):
    __tablename__ = "study_plan_tasks_done"

    plan_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("study_plans.id", ondelete="CASCADE"), primary_key=True
    )
    task_key: Mapped[str] = mapped_column(String(40), primary_key=True)
    done_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
