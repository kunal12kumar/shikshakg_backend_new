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

REBUILD_DATE_CHANGED = "official_date_changed"
ACTIVE = "active"
SUPERSEDED = "superseded"
SOURCE_REQUEST = "request"  # the student gave the exam date
SOURCE_OFFICIAL = "official"  # taken from the exam's published exam-date event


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
    exam_date_source: Mapped[str] = mapped_column(
        String(10), server_default=text(f"'{SOURCE_REQUEST}'")
    )
    # When the date came from an official event: which one, and how certain it was then.
    exam_event_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("exam_events.id", ondelete="SET NULL")
    )
    exam_date_certainty: Mapped[str | None] = mapped_column(String(10))
    # Set when the system rebuilt an earlier plan because the official exam date changed.
    replaces_plan_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("study_plans.id", ondelete="SET NULL")
    )
    rebuild_reason: Mapped[str | None] = mapped_column(String(30))
    previous_exam_date: Mapped[date | None]
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))

    __table_args__ = (
        UniqueConstraint("user_id", "idempotency_key"),
        CheckConstraint(f"status IN ('{ACTIVE}', '{SUPERSEDED}')", name="status_valid"),
        CheckConstraint("daily_minutes BETWEEN 15 AND 720", name="daily_minutes_range"),
        CheckConstraint("exam_date > start_date", name="exam_after_start"),
        CheckConstraint(
            f"exam_date_source IN ('{SOURCE_REQUEST}', '{SOURCE_OFFICIAL}')",
            name="exam_date_source_valid",
        ),
        CheckConstraint(
            "(rebuild_reason IS NULL) = (previous_exam_date IS NULL)",
            name="rebuild_paired",
        ),
        CheckConstraint(
            f"(exam_date_source = '{SOURCE_OFFICIAL}') = (exam_date_certainty IS NOT NULL)",
            name="official_has_certainty",
        ),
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
