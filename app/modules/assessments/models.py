"""Test engine tables (plan §7.2, "Assessments").

A test is an ordered list of questions with marks. The first attempt locks it: `locked_at` is set
by a conditional UPDATE and a trigger rejects any later change to its `test_questions`, so a
scored attempt can never be re-interpreted. Changing a locked test means a new version.
"""

import uuid
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class TestSeriesStatus(StrEnum):
    __test__ = False  # not a pytest class

    DRAFT = "draft"
    PUBLISHED = "published"
    ARCHIVED = "archived"


class TestType(StrEnum):
    __test__ = False

    PYQ_FULL_PAPER = "PYQ_FULL_PAPER"
    PYQ_SUBJECT = "PYQ_SUBJECT"
    PYQ_TOPIC = "PYQ_TOPIC"
    AI_TOPIC = "AI_TOPIC"
    AI_FULL_EXAM = "AI_FULL_EXAM"
    AI_ADAPTIVE = "AI_ADAPTIVE"
    AI_FROM_SOURCE = "AI_FROM_SOURCE"
    MISTAKE_PRACTICE = "MISTAKE_PRACTICE"
    MIXED = "MIXED"


class TestStatus(StrEnum):
    __test__ = False

    DRAFT = "draft"
    GENERATING = "generating"
    READY = "ready"  # complete and owned by one user (practice, AI); never listed in a series
    PUBLISHED = "published"
    ARCHIVED = "archived"
    FAILED = "failed"


class LanguageMode(StrEnum):
    ENGLISH = "en"
    HINDI = "hi"
    BILINGUAL = "bilingual"


class AttemptStatus(StrEnum):
    IN_PROGRESS = "in_progress"
    SUBMITTED = "submitted"
    AUTO_SUBMITTED = "auto_submitted"
    ABANDONED = "abandoned"


class SubmitSource(StrEnum):
    USER = "user"
    TIMEOUT = "timeout"
    ADMIN = "admin"


class AnalyticsStatus(StrEnum):
    PENDING = "pending"
    DONE = "done"


def _in(column: str, enum: type[StrEnum]) -> str:
    return f"{column} IN ({', '.join(repr(member.value) for member in enum)})"


_EMPTY_JSON = text("'{}'::jsonb")
_OPTION_KEYS = ", ".join(f"'{key}'" for key in "ABCDEFGH")


class TestSeries(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __test__ = False
    __tablename__ = "test_series"

    exam_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("exams.id", ondelete="RESTRICT"))
    slug: Mapped[str] = mapped_column(String(80), unique=True)
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(
        String(20), server_default=text(f"'{TestSeriesStatus.DRAFT}'")
    )
    display_order: Mapped[int] = mapped_column(server_default=text("0"))

    __table_args__ = (
        CheckConstraint(_in("status", TestSeriesStatus), name="status_valid"),
        CheckConstraint("slug ~ '^[a-z0-9]+(-[a-z0-9]+)*$'", name="slug_format"),
        # Query: published series of an exam, in display order.
        Index(
            "ix_test_series_exam_id_display_order",
            "exam_id",
            "display_order",
            postgresql_where=text(f"status = '{TestSeriesStatus.PUBLISHED}'"),
        ),
    )


class Test(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __test__ = False
    __tablename__ = "tests"

    exam_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("exams.id", ondelete="RESTRICT"))
    exam_stage_id: Mapped[uuid.UUID | None]
    test_series_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("test_series.id", ondelete="RESTRICT")
    )
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )
    paper_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("exam_papers.id", ondelete="RESTRICT")
    )
    blueprint_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("exam_blueprints.id", ondelete="RESTRICT")
    )
    test_type: Mapped[str] = mapped_column(String(20))
    title: Mapped[str] = mapped_column(String(200))
    language_mode: Mapped[str] = mapped_column(
        String(10), server_default=text(f"'{LanguageMode.BILINGUAL}'")
    )
    duration_seconds: Mapped[int]
    total_questions: Mapped[int]
    total_marks: Mapped[Decimal] = mapped_column(Numeric(9, 3))
    marking_scheme: Mapped[dict[str, Any]] = mapped_column(server_default=_EMPTY_JSON)
    selection_config: Mapped[dict[str, Any]] = mapped_column(server_default=_EMPTY_JSON)
    status: Mapped[str] = mapped_column(String(20), server_default=text(f"'{TestStatus.DRAFT}'"))
    is_free_preview: Mapped[bool] = mapped_column(server_default=text("false"))
    available_from: Mapped[datetime | None]
    available_until: Mapped[datetime | None]
    max_attempts: Mapped[int | None] = mapped_column(SmallInteger)
    position: Mapped[int] = mapped_column(server_default=text("0"))
    version: Mapped[int] = mapped_column(server_default=text("1"))
    previous_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("tests.id", ondelete="RESTRICT")
    )
    locked_at: Mapped[datetime | None]
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["exam_stage_id", "exam_id"],
            ["exam_stages.id", "exam_stages.exam_id"],
            name="fk_tests_stage_exam_exam_stages",
            ondelete="RESTRICT",
        ),
        CheckConstraint(_in("test_type", TestType), name="test_type_valid"),
        CheckConstraint(_in("status", TestStatus), name="status_valid"),
        CheckConstraint(_in("language_mode", LanguageMode), name="language_mode_valid"),
        CheckConstraint("duration_seconds > 0", name="duration_positive"),
        CheckConstraint("total_questions > 0", name="total_questions_positive"),
        CheckConstraint("total_marks >= 0", name="total_marks_non_negative"),
        CheckConstraint("max_attempts IS NULL OR max_attempts > 0", name="max_attempts_positive"),
        CheckConstraint("version > 0", name="version_positive"),
        CheckConstraint(
            "available_until IS NULL OR available_from IS NULL OR available_until > available_from",
            name="availability_window_ordered",
        ),
        CheckConstraint(
            "owner_user_id IS NULL OR test_series_id IS NULL", name="user_owned_not_in_series"
        ),
        CheckConstraint(
            "test_type NOT LIKE 'AI\\_%' OR owner_user_id IS NOT NULL", name="ai_tests_owned"
        ),
        CheckConstraint(
            f"test_type <> '{TestType.PYQ_FULL_PAPER}' OR paper_id IS NOT NULL",
            name="full_paper_has_paper",
        ),
        CheckConstraint(
            f"status <> '{TestStatus.PUBLISHED}' OR owner_user_id IS NULL",
            name="published_is_not_user_owned",
        ),
        # One live full-paper test per paper and version: building the same paper twice is a
        # conflict, while a new version (version + 1) can be drafted beside the published one.
        Index(
            "uq_tests_one_live_full_paper",
            "paper_id",
            "version",
            unique=True,
            postgresql_where=text(
                f"test_type = '{TestType.PYQ_FULL_PAPER}' AND status <> '{TestStatus.ARCHIVED}'"
            ),
        ),
        # Query: tests of a series in order (students, published only).
        Index(
            "ix_tests_test_series_id_position",
            "test_series_id",
            "position",
            postgresql_where=text(f"status = '{TestStatus.PUBLISHED}'"),
        ),
        # Query: a user's own generated tests, newest first.
        Index(
            "ix_tests_owner_user_id_id",
            "owner_user_id",
            "id",
            postgresql_where=text("owner_user_id IS NOT NULL"),
        ),
        # Query: admin test list per exam.
        Index("ix_tests_exam_id_id", "exam_id", "id"),
    )


class TestSection(UUIDPrimaryKeyMixin, Base):
    __test__ = False
    __tablename__ = "test_sections"

    test_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tests.id", ondelete="CASCADE"))
    position: Mapped[int] = mapped_column(SmallInteger)
    name: Mapped[str] = mapped_column(String(120))
    subject_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("subjects.id", ondelete="RESTRICT")
    )
    question_count: Mapped[int]
    duration_seconds: Mapped[int | None]
    correct_marks: Mapped[Decimal] = mapped_column(Numeric(6, 3))
    negative_marks: Mapped[Decimal] = mapped_column(Numeric(6, 3))

    __table_args__ = (
        UniqueConstraint("test_id", "position"),
        # Target of the composite FK from test_questions (a question's section is in its test).
        UniqueConstraint("id", "test_id"),
        CheckConstraint("question_count > 0", name="question_count_positive"),
        CheckConstraint(
            "duration_seconds IS NULL OR duration_seconds > 0", name="duration_positive"
        ),
        CheckConstraint("correct_marks >= 0 AND negative_marks >= 0", name="marks_non_negative"),
    )


class TestQuestion(Base):
    __test__ = False
    __tablename__ = "test_questions"

    test_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tests.id", ondelete="CASCADE"), primary_key=True
    )
    position: Mapped[int] = mapped_column(primary_key=True)
    question_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("questions.id", ondelete="RESTRICT"))
    section_id: Mapped[uuid.UUID]
    marks: Mapped[Decimal] = mapped_column(Numeric(6, 3))
    negative_marks: Mapped[Decimal] = mapped_column(Numeric(6, 3))

    __table_args__ = (
        UniqueConstraint("test_id", "question_id"),
        ForeignKeyConstraint(
            ["section_id", "test_id"],
            ["test_sections.id", "test_sections.test_id"],
            name="fk_test_questions_section_test_sections",
            ondelete="CASCADE",
        ),
        CheckConstraint("position > 0", name="position_positive"),
        CheckConstraint("marks >= 0 AND negative_marks >= 0", name="marks_non_negative"),
        # Query: which tests use this question (retiring a question warns about them).
        Index("ix_test_questions_question_id", "question_id"),
    )


class TestAttempt(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __test__ = False
    __tablename__ = "test_attempts"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    test_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tests.id", ondelete="RESTRICT"))
    exam_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("exams.id", ondelete="RESTRICT"))
    attempt_no: Mapped[int] = mapped_column(SmallInteger)
    status: Mapped[str] = mapped_column(
        String(20), server_default=text(f"'{AttemptStatus.IN_PROGRESS}'")
    )
    language: Mapped[str] = mapped_column(String(2))
    started_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    deadline_at: Mapped[datetime]
    submitted_at: Mapped[datetime | None]
    submit_source: Mapped[str | None] = mapped_column(String(10))
    scoring_snapshot: Mapped[dict[str, Any]]
    score: Mapped[Decimal | None] = mapped_column(Numeric(9, 3))
    max_score: Mapped[Decimal | None] = mapped_column(Numeric(9, 3))
    negative_marks_total: Mapped[Decimal | None] = mapped_column(Numeric(9, 3))
    attempted: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    correct: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    incorrect: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    skipped: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    accuracy_pct: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    score_pct: Mapped[Decimal | None] = mapped_column(Numeric(6, 2))
    time_taken_seconds: Mapped[int | None]
    analytics_status: Mapped[str] = mapped_column(
        String(10), server_default=text(f"'{AnalyticsStatus.PENDING}'")
    )

    __table_args__ = (
        UniqueConstraint("user_id", "test_id", "attempt_no"),
        CheckConstraint(_in("status", AttemptStatus), name="status_valid"),
        CheckConstraint(
            f"submit_source IS NULL OR {_in('submit_source', SubmitSource)}",
            name="submit_source_valid",
        ),
        CheckConstraint(_in("analytics_status", AnalyticsStatus), name="analytics_status_valid"),
        CheckConstraint("attempt_no > 0", name="attempt_no_positive"),
        CheckConstraint("deadline_at > started_at", name="deadline_after_start"),
        CheckConstraint(
            f"status = '{AttemptStatus.IN_PROGRESS}' OR submitted_at IS NOT NULL",
            name="closed_has_submit_time",
        ),
        CheckConstraint("accuracy_pct IS NULL OR accuracy_pct BETWEEN 0 AND 100", name="accuracy"),
        CheckConstraint(
            f"status = '{AttemptStatus.IN_PROGRESS}' OR attempted = correct + incorrect",
            name="counts_consistent",
        ),
        # At most one live attempt per user and test: a double click or a second device resumes it.
        Index(
            "uq_test_attempts_one_in_progress",
            "user_id",
            "test_id",
            unique=True,
            postgresql_where=text(f"status = '{AttemptStatus.IN_PROGRESS}'"),
        ),
        # Query: a user's history per exam, newest first.
        Index("ix_test_attempts_user_id_exam_id_id", "user_id", "exam_id", text("id DESC")),
        # Query: the analytics sweep (closed attempts still waiting for analytics).
        Index(
            "ix_test_attempts_submitted_at_analytics_pending",
            "submitted_at",
            postgresql_where=text(
                f"analytics_status = '{AnalyticsStatus.PENDING}' "
                f"AND status <> '{AttemptStatus.IN_PROGRESS}'"
            ),
        ),
        # Query: the auto-submit sweeper.
        Index(
            "ix_test_attempts_deadline_in_progress",
            "deadline_at",
            postgresql_where=text(f"status = '{AttemptStatus.IN_PROGRESS}'"),
        ),
    )


class AttemptAnswer(Base):
    """Hot table: rewritten on every save during a test. Fillfactor 90 keeps the updates HOT (no
    index covers the columns that change), so it doesn't bloat under load (plan risk R11)."""

    __tablename__ = "attempt_answers"

    attempt_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("test_attempts.id", ondelete="CASCADE"), primary_key=True
    )
    question_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    selected_options: Mapped[list[str] | None] = mapped_column(ARRAY(String(1)))
    client_seq: Mapped[int]
    time_spent_ms: Mapped[int] = mapped_column(server_default=text("0"))
    visits: Mapped[int] = mapped_column(SmallInteger, server_default=text("1"))
    change_count: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    marked_for_review: Mapped[bool] = mapped_column(server_default=text("false"))
    is_correct: Mapped[bool | None]
    marks_awarded: Mapped[Decimal | None] = mapped_column(Numeric(6, 3))
    first_answered_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    last_answered_at: Mapped[datetime] = mapped_column(server_default=text("now()"))

    __table_args__ = (
        CheckConstraint("time_spent_ms >= 0", name="time_spent_non_negative"),
        CheckConstraint("client_seq >= 0", name="client_seq_non_negative"),
        CheckConstraint(
            f"selected_options IS NULL OR selected_options <@ ARRAY[{_OPTION_KEYS}]::varchar[]",
            name="selected_options_valid",
        ),
        # Query: per-question statistics (nightly). question_id never changes after insert, so this
        # index does not break the HOT updates the fillfactor is there for.
        Index("ix_attempt_answers_question_id", "question_id"),
        {"postgresql_with": {"fillfactor": 90}},
    )


class AttemptTopicStat(Base):
    __tablename__ = "attempt_topic_stats"

    attempt_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("test_attempts.id", ondelete="CASCADE"), primary_key=True
    )
    topic_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("topics.id", ondelete="RESTRICT"), primary_key=True
    )
    subject_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("subjects.id", ondelete="RESTRICT"))
    total: Mapped[int] = mapped_column(SmallInteger)
    attempted: Mapped[int] = mapped_column(SmallInteger)
    correct: Mapped[int] = mapped_column(SmallInteger)
    incorrect: Mapped[int] = mapped_column(SmallInteger)
    time_ms: Mapped[int]
    marks: Mapped[Decimal] = mapped_column(Numeric(9, 3))

    __table_args__ = (
        CheckConstraint("attempted = correct + incorrect", name="counts_consistent"),
        CheckConstraint("attempted <= total", name="attempted_within_total"),
    )
