"""Question bank tables (plan §7.2, "Questions").

A question row is language-neutral: exam context, classification and the answer key live here
once. Each language's wording (stem, options, explanation) is a `question_translations` row, so
the Hindi and English versions of one PYQ can never disagree about the answer.

Denormalised exam/stage/year columns on PYQs are pinned to their paper by a composite foreign
key with ON UPDATE CASCADE, so they can't drift from the paper they came from.
"""

import uuid
from datetime import date, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    LargeBinary,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, CreatedAtMixin, TimestampMixin, UUIDPrimaryKeyMixin


class SourceType(StrEnum):
    PYQ = "PYQ"
    AI_GENERATED = "AI_GENERATED"
    ADMIN_CREATED = "ADMIN_CREATED"
    # Written by the model from one student's own notes: private to their test, never reviewed,
    # never published, never in the bank.
    USER_NOTES = "USER_NOTES"


class QuestionStatus(StrEnum):
    DRAFT = "draft"
    IN_REVIEW = "in_review"
    PUBLISHED = "published"
    REJECTED = "rejected"
    RETIRED = "retired"


class Difficulty(StrEnum):
    EASY = "easy"
    MEDIUM = "medium"
    HARD = "hard"


class Pattern(StrEnum):
    SINGLE_CORRECT_MCQ = "single_correct_mcq"
    MULTI_CORRECT_MCQ = "multi_correct_mcq"


class QuestionType(StrEnum):
    DIRECT_FACT = "direct_fact"
    CONCEPTUAL = "conceptual"
    APPLICATION = "application"
    ANALYTICAL = "analytical"
    STATEMENT_BASED = "statement_based"
    ASSERTION_REASON = "assertion_reason"
    MATCH_THE_FOLLOWING = "match_the_following"
    CHRONOLOGY = "chronology"
    NUMERICAL = "numerical"
    PASSAGE_BASED = "passage_based"
    DIAGRAM_BASED = "diagram_based"
    OTHER = "other"


class Language(StrEnum):
    HINDI = "hi"
    ENGLISH = "en"


class PaperStatus(StrEnum):
    DRAFT = "draft"
    PUBLISHED = "published"


class MediaPlacement(StrEnum):
    STEM = "stem"
    OPTION_A = "option_A"
    OPTION_B = "option_B"
    OPTION_C = "option_C"
    OPTION_D = "option_D"
    OPTION_E = "option_E"
    OPTION_F = "option_F"
    OPTION_G = "option_G"
    OPTION_H = "option_H"
    EXPLANATION = "explanation"


class ReportReason(StrEnum):
    WRONG_ANSWER = "wrong_answer"
    WRONG_QUESTION = "wrong_question"
    TYPO = "typo"
    TRANSLATION_ISSUE = "translation_issue"
    MISSING_DIAGRAM = "missing_diagram"
    DUPLICATE = "duplicate"
    OTHER = "other"


class ReportStatus(StrEnum):
    OPEN = "open"
    RESOLVED = "resolved"
    DISMISSED = "dismissed"


class ImportSource(StrEnum):
    JSON = "json"
    PDF = "pdf"


class ImportStatus(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"


class ImportItemStatus(StrEnum):
    PENDING = "pending"
    CREATED = "created"
    UPDATED = "updated"
    UNCHANGED = "unchanged"
    FAILED = "failed"


OPTION_KEYS = ("A", "B", "C", "D", "E", "F", "G", "H")
PAPER_CODE_PATTERN = "^[A-Z0-9][A-Z0-9_-]{0,63}$"
_EMPTY_JSON = text("'{}'::jsonb")
_OPTION_KEY_ARRAY = "ARRAY[" + ", ".join(f"'{key}'" for key in OPTION_KEYS) + "]::varchar[]"


def _in(column: str, enum: type[StrEnum]) -> str:
    return f"{column} IN ({', '.join(repr(member.value) for member in enum)})"


_PUBLISHED_PYQ = text(f"status = '{QuestionStatus.PUBLISHED}' AND source_type = '{SourceType.PYQ}'")


class ExamPaper(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One real previous-year paper (one shift of one stage of one exam)."""

    __tablename__ = "exam_papers"

    exam_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("exams.id", ondelete="RESTRICT"))
    exam_stage_id: Mapped[uuid.UUID]
    paper_code: Mapped[str] = mapped_column(String(64), unique=True)
    year: Mapped[int] = mapped_column(SmallInteger)
    exam_date: Mapped[date | None]
    shift: Mapped[str | None] = mapped_column(String(40))
    title: Mapped[str] = mapped_column(String(200))
    total_questions: Mapped[int | None]
    duration_seconds: Mapped[int | None]
    marking: Mapped[dict[str, Any]] = mapped_column(server_default=_EMPTY_JSON)
    source_url: Mapped[str | None] = mapped_column(String(1024))
    source_file_key: Mapped[str | None] = mapped_column(String(512))
    is_free_preview: Mapped[bool] = mapped_column(server_default=text("false"))
    # A paper known only through a compilation book (a few of its questions, no original
    # numbering). The app must never present it as a complete paper (owner decision, 2b).
    is_partial: Mapped[bool] = mapped_column(server_default=text("false"))
    status: Mapped[str] = mapped_column(String(20), server_default=text(f"'{PaperStatus.DRAFT}'"))
    published_at: Mapped[datetime | None]
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )

    __table_args__ = (
        # The stage must belong to the paper's exam.
        ForeignKeyConstraint(
            ["exam_stage_id", "exam_id"],
            ["exam_stages.id", "exam_stages.exam_id"],
            name="fk_exam_papers_stage_exam_exam_stages",
            ondelete="RESTRICT",
        ),
        # Target of the composite FK from questions (keeps their denormalised columns in sync).
        UniqueConstraint("id", "exam_id", "exam_stage_id", "year", "is_partial"),
        CheckConstraint(f"paper_code ~ '{PAPER_CODE_PATTERN}'", name="paper_code_format"),
        CheckConstraint("year BETWEEN 1950 AND 2100", name="year_range"),
        CheckConstraint(
            "total_questions IS NULL OR total_questions > 0", name="total_questions_positive"
        ),
        CheckConstraint(
            "duration_seconds IS NULL OR duration_seconds > 0", name="duration_positive"
        ),
        CheckConstraint("jsonb_typeof(marking) = 'object'", name="marking_is_object"),
        CheckConstraint(_in("status", PaperStatus), name="status_valid"),
        CheckConstraint(
            f"status <> '{PaperStatus.PUBLISHED}' OR published_at IS NOT NULL",
            name="published_has_timestamp",
        ),
        # Query: paper list per exam (public: published only; admin: all), newest year first.
        Index("ix_exam_papers_exam_id_year_id", "exam_id", "year", "id"),
    )


class Question(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "questions"

    external_id: Mapped[str | None] = mapped_column(String(128), unique=True)
    exam_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("exams.id", ondelete="RESTRICT"))
    exam_stage_id: Mapped[uuid.UUID | None]
    subject_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("subjects.id", ondelete="RESTRICT"))
    topic_id: Mapped[uuid.UUID | None]
    subtopic_id: Mapped[uuid.UUID | None]
    source_type: Mapped[str] = mapped_column(String(20))
    paper_id: Mapped[uuid.UUID | None]
    question_number: Mapped[int | None]
    year: Mapped[int | None] = mapped_column(SmallInteger)
    # Mirrors the paper's is_partial (kept in sync by the composite FK); lets the database
    # allow a missing question number exactly when the paper is partial.
    paper_is_partial: Mapped[bool | None]
    # Where the question was taken from, e.g. "ALL BIHAR EXAMS BPSC 2026, History (A), Q14".
    source_reference: Mapped[str | None] = mapped_column(String(300))
    difficulty: Mapped[str] = mapped_column(String(10))
    question_type: Mapped[str] = mapped_column(String(40))
    pattern: Mapped[str] = mapped_column(String(40))
    correct_options: Mapped[list[str]] = mapped_column(ARRAY(String(1)))
    status: Mapped[str] = mapped_column(
        String(20), server_default=text(f"'{QuestionStatus.DRAFT}'")
    )
    review_note: Mapped[str | None] = mapped_column(String(500))
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )
    reviewed_at: Mapped[datetime | None]
    published_at: Mapped[datetime | None]
    report_count: Mapped[int] = mapped_column(server_default=text("0"))
    version: Mapped[int] = mapped_column(server_default=text("1"))
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )

    __table_args__ = (
        UniqueConstraint("paper_id", "question_number"),
        # A question's stage, topic and subtopic must belong to its exam, subject and topic.
        ForeignKeyConstraint(
            ["exam_stage_id", "exam_id"],
            ["exam_stages.id", "exam_stages.exam_id"],
            name="fk_questions_stage_exam_exam_stages",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["topic_id", "subject_id"],
            ["topics.id", "topics.subject_id"],
            name="fk_questions_topic_subject_topics",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["subtopic_id", "topic_id"],
            ["subtopics.id", "subtopics.topic_id"],
            name="fk_questions_subtopic_topic_subtopics",
            ondelete="RESTRICT",
        ),
        # A PYQ's exam, stage, year and partial flag always equal its paper's (cascaded if the
        # paper changes; marking a paper complete fails while any question lacks a number).
        ForeignKeyConstraint(
            ["paper_id", "exam_id", "exam_stage_id", "year", "paper_is_partial"],
            [
                "exam_papers.id",
                "exam_papers.exam_id",
                "exam_papers.exam_stage_id",
                "exam_papers.year",
                "exam_papers.is_partial",
            ],
            name="fk_questions_paper_exam_papers",
            ondelete="RESTRICT",
            onupdate="CASCADE",
        ),
        CheckConstraint(_in("source_type", SourceType), name="source_type_valid"),
        CheckConstraint(_in("status", QuestionStatus), name="status_valid"),
        CheckConstraint(_in("difficulty", Difficulty), name="difficulty_valid"),
        CheckConstraint(_in("pattern", Pattern), name="pattern_valid"),
        CheckConstraint(_in("question_type", QuestionType), name="question_type_valid"),
        CheckConstraint(
            f"source_type <> '{SourceType.PYQ}' OR (paper_id IS NOT NULL AND year IS NOT NULL "
            "AND exam_stage_id IS NOT NULL)",
            name="pyq_fields",
        ),
        CheckConstraint(
            "(paper_id IS NULL) = (paper_is_partial IS NULL)", name="paper_flag_with_paper"
        ),
        # Only questions of a partial paper may lack their original number.
        CheckConstraint(
            "paper_id IS NULL OR question_number IS NOT NULL OR paper_is_partial",
            name="number_unless_partial",
        ),
        CheckConstraint(
            f"paper_id IS NULL OR source_type = '{SourceType.PYQ}'", name="paper_only_for_pyq"
        ),
        CheckConstraint(
            f"status <> '{QuestionStatus.PUBLISHED}' OR (topic_id IS NOT NULL AND published_at "
            "IS NOT NULL)",
            name="published_classified",
        ),
        CheckConstraint(
            "subtopic_id IS NULL OR topic_id IS NOT NULL", name="subtopic_requires_topic"
        ),
        CheckConstraint(
            "question_number IS NULL OR question_number > 0", name="question_number_positive"
        ),
        CheckConstraint("year IS NULL OR year BETWEEN 1950 AND 2100", name="year_range"),
        CheckConstraint(
            f"cardinality(correct_options) >= 1 AND correct_options <@ {_OPTION_KEY_ARRAY}",
            name="correct_options_valid",
        ),
        CheckConstraint(
            f"pattern <> '{Pattern.SINGLE_CORRECT_MCQ}' OR cardinality(correct_options) = 1",
            name="single_correct_has_one_answer",
        ),
        CheckConstraint("report_count >= 0", name="report_count_non_negative"),
        CheckConstraint("version > 0", name="version_positive"),
        # Queries: topic-wise, subject-wise and year/exam-wide PYQ lists, newest first. Keyset
        # pages walk these backwards on (year, id). Validated with EXPLAIN on a 200k seed.
        Index(
            "ix_questions_pyq_exam_topic",
            "exam_id",
            "topic_id",
            "year",
            "id",
            postgresql_where=_PUBLISHED_PYQ,
        ),
        Index(
            "ix_questions_pyq_exam_subject",
            "exam_id",
            "subject_id",
            "year",
            "id",
            postgresql_where=_PUBLISHED_PYQ,
        ),
        Index(
            "ix_questions_pyq_exam_year", "exam_id", "year", "id", postgresql_where=_PUBLISHED_PYQ
        ),
        # Query: admin question list per exam (any status), newest first.
        Index("ix_questions_exam_id_id", "exam_id", "id"),
        # Query: the review queue.
        Index(
            "ix_questions_review_queue",
            "exam_id",
            "id",
            postgresql_where=text(f"status = '{QuestionStatus.IN_REVIEW}'"),
        ),
    )


class QuestionTranslation(TimestampMixin, Base):
    __tablename__ = "question_translations"

    question_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("questions.id", ondelete="CASCADE"), primary_key=True
    )
    language: Mapped[str] = mapped_column(String(2), primary_key=True)
    stem: Mapped[str] = mapped_column(Text)
    options: Mapped[dict[str, Any]]
    explanation: Mapped[str | None] = mapped_column(Text)
    # sha256 of the normalised stem + options. Not unique: the same PYQ legitimately recurs
    # across papers and years, which is itself a useful "asked in 2019 and 2022" signal.
    content_hash: Mapped[bytes] = mapped_column(LargeBinary(32))

    __table_args__ = (
        CheckConstraint(_in("language", Language), name="language_valid"),
        CheckConstraint("jsonb_typeof(options) = 'object'", name="options_is_object"),
        CheckConstraint("length(btrim(stem)) > 0", name="stem_not_blank"),
        CheckConstraint("octet_length(content_hash) = 32", name="content_hash_length"),
        # Query: duplicate detection during import and review.
        Index("ix_question_translations_content_hash", "content_hash"),
    )


class QuestionMedia(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """Images attached to a question (diagrams, figures in options). Uploads arrive with the
    PDF pipeline in Phase 2b."""

    __tablename__ = "question_media"

    question_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("questions.id", ondelete="CASCADE"), index=True
    )
    storage_key: Mapped[str] = mapped_column(String(512))
    media_type: Mapped[str] = mapped_column(String(40))
    placement: Mapped[str] = mapped_column(String(20))
    position: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    alt_text: Mapped[str | None] = mapped_column(String(500))
    width: Mapped[int | None]
    height: Mapped[int | None]

    __table_args__ = (
        CheckConstraint(_in("placement", MediaPlacement), name="placement_valid"),
        CheckConstraint(
            "media_type IN ('image/png', 'image/jpeg', 'image/webp', 'image/gif')",
            name="media_type_image",
        ),
        CheckConstraint(
            "(width IS NULL OR width > 0) AND (height IS NULL OR height > 0)",
            name="dimensions_positive",
        ),
    )


class QuestionReport(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A student flagging a question as wrong. One open report per user per question."""

    __tablename__ = "question_reports"

    question_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("questions.id", ondelete="RESTRICT"))
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    reason: Mapped[str] = mapped_column(String(30))
    details: Mapped[str | None] = mapped_column(String(1000))
    status: Mapped[str] = mapped_column(String(20), server_default=text(f"'{ReportStatus.OPEN}'"))
    resolved_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )
    resolved_at: Mapped[datetime | None]
    resolution_note: Mapped[str | None] = mapped_column(String(500))

    __table_args__ = (
        UniqueConstraint("question_id", "user_id"),
        CheckConstraint(_in("reason", ReportReason), name="reason_valid"),
        CheckConstraint(_in("status", ReportStatus), name="status_valid"),
        CheckConstraint(
            f"(status = '{ReportStatus.OPEN}') = (resolved_at IS NULL)",
            name="resolved_iff_closed",
        ),
        # Query: the open-reports queue, oldest first.
        Index(
            "ix_question_reports_open",
            "id",
            postgresql_where=text(f"status = '{ReportStatus.OPEN}'"),
        ),
    )


class QuestionImportJob(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One uploaded file. Its records are staged as `question_import_items` at upload time, so
    processing can stop and resume anywhere without losing or repeating work."""

    __tablename__ = "question_import_jobs"

    source: Mapped[str] = mapped_column(String(10))
    filename: Mapped[str] = mapped_column(String(255))
    file_sha256: Mapped[bytes] = mapped_column(LargeBinary(32))
    file_size: Mapped[int]
    options: Mapped[dict[str, Any]] = mapped_column(server_default=_EMPTY_JSON)
    status: Mapped[str] = mapped_column(
        String(20), server_default=text(f"'{ImportStatus.PENDING}'")
    )
    total_records: Mapped[int]
    created_count: Mapped[int] = mapped_column(server_default=text("0"))
    updated_count: Mapped[int] = mapped_column(server_default=text("0"))
    unchanged_count: Mapped[int] = mapped_column(server_default=text("0"))
    failed_count: Mapped[int] = mapped_column(server_default=text("0"))
    error: Mapped[dict[str, Any] | None]
    runs: Mapped[int] = mapped_column(server_default=text("0"))
    lease_token: Mapped[uuid.UUID | None]
    locked_until: Mapped[datetime | None]
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )

    __table_args__ = (
        CheckConstraint(_in("source", ImportSource), name="source_valid"),
        CheckConstraint(_in("status", ImportStatus), name="status_valid"),
        CheckConstraint("octet_length(file_sha256) = 32", name="file_sha256_length"),
        CheckConstraint("total_records >= 0 AND file_size >= 0", name="sizes_non_negative"),
        CheckConstraint(
            "created_count >= 0 AND updated_count >= 0 AND unchanged_count >= 0 AND "
            "failed_count >= 0",
            name="counts_non_negative",
        ),
        # The same file can't be queued twice while an earlier upload of it is still running
        # (a double-clicked upload returns the running job instead).
        Index(
            "uq_question_import_jobs_active_file",
            "file_sha256",
            unique=True,
            postgresql_where=text(
                f"status IN ('{ImportStatus.PENDING}', '{ImportStatus.PROCESSING}')"
            ),
        ),
        # Query: the stale-job sweeper.
        Index(
            "ix_question_import_jobs_unfinished",
            "id",
            postgresql_where=text(
                f"status IN ('{ImportStatus.PENDING}', '{ImportStatus.PROCESSING}')"
            ),
        ),
    )


class QuestionImportItem(Base):
    __tablename__ = "question_import_items"

    import_job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("question_import_jobs.id", ondelete="CASCADE"), primary_key=True
    )
    record_index: Mapped[int] = mapped_column(primary_key=True)
    status: Mapped[str] = mapped_column(
        String(20), server_default=text(f"'{ImportItemStatus.PENDING}'")
    )
    external_id: Mapped[str | None] = mapped_column(String(128))
    question_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("questions.id", ondelete="SET NULL")
    )
    payload: Mapped[Any] = mapped_column(JSONB)  # the record exactly as uploaded
    error: Mapped[dict[str, Any] | None]
    warnings: Mapped[list[Any]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    processed_at: Mapped[datetime | None]

    __table_args__ = (
        CheckConstraint(_in("status", ImportItemStatus), name="status_valid"),
        CheckConstraint("record_index >= 0", name="record_index_non_negative"),
        CheckConstraint(
            f"(status = '{ImportItemStatus.FAILED}') = (error IS NOT NULL)",
            name="error_iff_failed",
        ),
        # Queries: "which imports touched this question" and the same-file consistency check.
        Index("ix_question_import_items_question_id", "question_id"),
    )


class PyqPool(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A group of exams that share previous-year questions (owner decision, Phase 2b): a student
    browsing one member exam also sees PYQs asked in the others, each with its true source."""

    __tablename__ = "pyq_pools"

    slug: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(120))
    description: Mapped[str | None] = mapped_column(String(500))
    is_active: Mapped[bool] = mapped_column(server_default=text("true"))

    __table_args__ = (CheckConstraint("slug ~ '^[a-z0-9]+(-[a-z0-9]+)*$'", name="slug_format"),)


class PyqPoolExam(CreatedAtMixin, Base):
    __tablename__ = "pyq_pool_exams"

    pool_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("pyq_pools.id", ondelete="CASCADE"), primary_key=True
    )
    exam_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("exams.id", ondelete="RESTRICT"), primary_key=True, index=True
    )


class PyqPoolSubject(CreatedAtMixin, Base):
    """Optional subject scope of a pool (e.g. general studies only). No rows = all subjects."""

    __tablename__ = "pyq_pool_subjects"

    pool_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("pyq_pools.id", ondelete="CASCADE"), primary_key=True
    )
    subject_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("subjects.id", ondelete="RESTRICT"), primary_key=True
    )


class ExamSourceAlias(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """Maps the start of a printed source line ("BSSC", "BPSC", "बिहार पुलिस") to the catalog
    exam its papers belong to. Used when extracting questions from compilation books."""

    __tablename__ = "exam_source_aliases"

    alias: Mapped[str] = mapped_column(String(80), unique=True)
    exam_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("exams.id", ondelete="RESTRICT"))
    exam_stage_id: Mapped[uuid.UUID | None]

    __table_args__ = (
        ForeignKeyConstraint(
            ["exam_stage_id", "exam_id"],
            ["exam_stages.id", "exam_stages.exam_id"],
            name="fk_exam_source_aliases_stage_exam_exam_stages",
            ondelete="RESTRICT",
        ),
        CheckConstraint("length(btrim(alias)) > 0", name="alias_not_blank"),
    )
