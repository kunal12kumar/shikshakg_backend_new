"""Analytics tables. Each is derived state: it can be dropped and rebuilt from the answer history,
which is how replay tests and algorithm upgrades work."""

import uuid
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Index,
    Numeric,
    SmallInteger,
    String,
    text,
)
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


class TimeSignal(StrEnum):
    """Fast or slow against the question's benchmark, crossed with right or wrong. Signals, not
    verdicts: fast+wrong may be carelessness or missing knowledge, and the data cannot say which."""

    FAST_CORRECT = "fast_correct"  # strength
    FAST_WRONG = "fast_wrong"  # careless, or never knew it
    SLOW_CORRECT = "slow_correct"  # knew it, inefficiently
    SLOW_WRONG = "slow_wrong"  # priority weakness


class ErrorClass(StrEnum):
    """Why a wrong answer was probably wrong, from rules over time, answer changes and difficulty.
    A hint with a version, never a diagnosis: the student may have simply guessed."""

    CHANGED_MIND = "changed_mind"  # switched answers more than once, then was wrong
    CARELESS = "careless"  # fast and wrong on an easy or medium question
    LIKELY_GUESS = "likely_guess"  # fast and wrong on a hard question
    HARD_QUESTION = "hard_question"  # slow and wrong on a hard question: not a red flag
    KNOWLEDGE_GAP = "knowledge_gap"  # slow and wrong on an easy or medium question


class BenchmarkSource(StrEnum):
    POPULATION = "population"  # median time of everyone who answered it
    BLUEPRINT = "blueprint"  # the test's seconds per question, until enough attempts exist


class AttemptAnswerSignal(Base):
    """One time-quadrant signal per graded answer. Written once: the benchmark in force at the
    time is stored with it, so replaying the event later cannot change an earlier verdict."""

    __tablename__ = "attempt_answer_signals"

    attempt_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("test_attempts.id", ondelete="CASCADE"), primary_key=True
    )
    question_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("questions.id", ondelete="CASCADE"), primary_key=True
    )
    signal: Mapped[str] = mapped_column(String(14))
    time_spent_ms: Mapped[int]
    benchmark_ms: Mapped[int]
    benchmark_source: Mapped[str] = mapped_column(String(12))
    algorithm_version: Mapped[int] = mapped_column(SmallInteger, server_default=text("1"))
    # Wrong answers only (NULL for right ones), with the rule-set version that produced it.
    error_class: Mapped[str | None] = mapped_column(String(14))
    classifier_version: Mapped[int | None] = mapped_column(SmallInteger)
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))

    __table_args__ = (
        CheckConstraint(
            "signal IN ('fast_correct', 'fast_wrong', 'slow_correct', 'slow_wrong')",
            name="signal_valid",
        ),
        CheckConstraint("benchmark_source IN ('population', 'blueprint')", name="source_valid"),
        CheckConstraint(
            "error_class IS NULL OR error_class IN ('changed_mind', 'careless', 'likely_guess', "
            "'hard_question', 'knowledge_gap')",
            name="error_class_valid",
        ),
        CheckConstraint(
            "(error_class IS NULL) = (classifier_version IS NULL)", name="classifier_consistent"
        ),
    )


class QuestionStat(TimestampMixin, Base):
    """Population statistics for one question, refreshed nightly from every graded answer in a
    closed attempt. Derived state: rebuilt from history, never edited."""

    __tablename__ = "question_stats"

    question_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("questions.id", ondelete="CASCADE"), primary_key=True
    )
    attempts: Mapped[int]
    correct: Mapped[int]
    correct_rate: Mapped[Decimal] = mapped_column(Numeric(5, 4))
    p50_time_ms: Mapped[int | None]
    p90_time_ms: Mapped[int | None]
    # 1 - correct_rate once enough attempts exist; NULL before that (no claim from thin data).
    empirical_difficulty: Mapped[Decimal | None] = mapped_column(Numeric(5, 4))
    suspicious: Mapped[bool] = mapped_column(server_default=text("false"))
    computed_at: Mapped[datetime] = mapped_column(server_default=text("now()"))

    __table_args__ = (
        CheckConstraint("correct <= attempts", name="correct_le_attempts"),
        CheckConstraint("correct_rate BETWEEN 0 AND 1", name="correct_rate_range"),
        # Query: the staff list of suspicious questions.
        Index("ix_question_stats_suspicious", "question_id", postgresql_where=text("suspicious")),
        # Query: which questions have been refreshed least recently.
        Index("ix_question_stats_computed_at", "computed_at"),
    )


class UserTopicMastery(TimestampMixin, Base):
    """The evidence behind a student's mastery of one topic in one exam (see `mastery`). The
    score itself is computed when read, so idle time lowers it without a job."""

    __tablename__ = "user_topic_mastery"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    exam_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("exams.id", ondelete="RESTRICT"), primary_key=True
    )
    topic_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("topics.id", ondelete="CASCADE"), primary_key=True
    )
    subject_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("subjects.id", ondelete="RESTRICT"))
    weighted_right: Mapped[Decimal] = mapped_column(Numeric(14, 6))
    weighted_total: Mapped[Decimal] = mapped_column(Numeric(14, 6))
    attempted: Mapped[int]
    correct: Mapped[int]
    last_answered_at: Mapped[datetime]
    half_life_days: Mapped[Decimal] = mapped_column(Numeric(6, 2))
    algorithm_version: Mapped[int] = mapped_column(SmallInteger, server_default=text("1"))

    __table_args__ = (
        CheckConstraint("correct <= attempted", name="correct_le_attempted"),
        CheckConstraint("weighted_right <= weighted_total", name="right_le_total"),
        CheckConstraint("weighted_right >= 0", name="right_non_negative"),
    )


class QuestionStatsDirty(Base):
    """Questions whose statistics need refreshing, filled when an attempt's analytics run and
    drained by the nightly pass (see `stats`)."""

    __tablename__ = "question_stats_dirty"

    question_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("questions.id", ondelete="CASCADE"), primary_key=True
    )
    marked_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
