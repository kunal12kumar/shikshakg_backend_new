import uuid
from datetime import datetime
from decimal import Decimal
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
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

SLUG_PATTERN = "^[a-z0-9]+(-[a-z0-9]+)*$"
_SLUG_CHECK = f"slug ~ '{SLUG_PATTERN}'"
_EMPTY_JSON = text("'{}'::jsonb")

# Reserved exam that holds questions whose source exam is not known (never shown to students).
GENERAL_PRACTICE_EXAM_SLUG = "general-practice"


class ExamCategory(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "exam_categories"

    slug: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(120))
    description: Mapped[str | None] = mapped_column(String(500))
    localized_names: Mapped[dict[str, Any]] = mapped_column(server_default=_EMPTY_JSON)
    display_order: Mapped[int] = mapped_column(server_default=text("0"))
    is_active: Mapped[bool] = mapped_column(server_default=text("true"))

    __table_args__ = (CheckConstraint(_SLUG_CHECK, name="slug_format"),)


class Exam(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "exams"

    category_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("exam_categories.id", ondelete="RESTRICT"), index=True
    )
    slug: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(120))
    short_name: Mapped[str | None] = mapped_column(String(40))
    conducting_body: Mapped[str | None] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(Text)
    localized_names: Mapped[dict[str, Any]] = mapped_column(server_default=_EMPTY_JSON)
    display_order: Mapped[int] = mapped_column(server_default=text("0"))
    is_active: Mapped[bool] = mapped_column(server_default=text("true"))
    exam_metadata: Mapped[dict[str, Any]] = mapped_column("metadata", server_default=_EMPTY_JSON)

    __table_args__ = (CheckConstraint(_SLUG_CHECK, name="slug_format"),)


class ExamStage(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "exam_stages"

    exam_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("exams.id", ondelete="RESTRICT"))
    slug: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(120))
    sequence: Mapped[int] = mapped_column(SmallInteger)
    description: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        UniqueConstraint("exam_id", "slug"),
        UniqueConstraint("exam_id", "sequence"),
        # Target of composite FKs (exam papers, questions): a stage always matches its exam.
        UniqueConstraint("id", "exam_id"),
        CheckConstraint(_SLUG_CHECK, name="slug_format"),
        CheckConstraint("sequence > 0", name="sequence_positive"),
    )


class Subject(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "subjects"

    slug: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(120))
    localized_names: Mapped[dict[str, Any]] = mapped_column(server_default=_EMPTY_JSON)

    __table_args__ = (CheckConstraint(_SLUG_CHECK, name="slug_format"),)


class Topic(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "topics"

    subject_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("subjects.id", ondelete="RESTRICT"))
    slug: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(120))
    description: Mapped[str | None] = mapped_column(Text)
    localized_names: Mapped[dict[str, Any]] = mapped_column(server_default=_EMPTY_JSON)

    __table_args__ = (
        UniqueConstraint("subject_id", "slug"),
        # Target of the composite FK from exam_syllabus_topics, so a mapped topic's
        # denormalised subject_id can never disagree with the topic's real subject.
        UniqueConstraint("id", "subject_id"),
        CheckConstraint(_SLUG_CHECK, name="slug_format"),
    )


class Subtopic(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "subtopics"

    topic_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("topics.id", ondelete="RESTRICT"))
    slug: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(120))
    localized_names: Mapped[dict[str, Any]] = mapped_column(server_default=_EMPTY_JSON)

    __table_args__ = (
        UniqueConstraint("topic_id", "slug"),
        # Target of the composite FK from questions: a subtopic always matches its topic.
        UniqueConstraint("id", "topic_id"),
        CheckConstraint(_SLUG_CHECK, name="slug_format"),
    )


class ExamSyllabusTopic(TimestampMixin, Base):
    """Which topics an exam stage covers, and how much each weighs."""

    __tablename__ = "exam_syllabus_topics"

    exam_stage_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("exam_stages.id", ondelete="CASCADE"), primary_key=True
    )
    topic_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    subject_id: Mapped[uuid.UUID]
    weightage: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    display_name: Mapped[str | None] = mapped_column(String(120))
    position: Mapped[int] = mapped_column(server_default=text("0"))

    __table_args__ = (
        ForeignKeyConstraint(
            ["topic_id", "subject_id"],
            ["topics.id", "topics.subject_id"],
            name="fk_exam_syllabus_topics_topic_subject_topics",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "weightage IS NULL OR (weightage >= 0 AND weightage <= 100)", name="weightage_range"
        ),
        Index("ix_exam_syllabus_topics_topic_id", "topic_id"),
    )


class ExamBlueprint(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """The real exam pattern for one stage. Versioned and immutable once created: changing
    the pattern means a new version, so tests built from an old version stay reproducible."""

    __tablename__ = "exam_blueprints"

    exam_stage_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("exam_stages.id", ondelete="RESTRICT")
    )
    version: Mapped[int]
    name: Mapped[str] = mapped_column(String(120))
    duration_seconds: Mapped[int]
    total_questions: Mapped[int]
    total_marks: Mapped[Decimal] = mapped_column(Numeric(9, 3))
    default_correct_marks: Mapped[Decimal] = mapped_column(Numeric(6, 3))
    default_negative_marks: Mapped[Decimal] = mapped_column(Numeric(6, 3))
    is_active: Mapped[bool] = mapped_column(server_default=text("false"))
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )

    __table_args__ = (
        UniqueConstraint("exam_stage_id", "version"),
        Index(
            "uq_exam_blueprints_one_active_per_stage",
            "exam_stage_id",
            unique=True,
            postgresql_where=text("is_active"),
        ),
        CheckConstraint("version > 0", name="version_positive"),
        CheckConstraint("duration_seconds > 0", name="duration_positive"),
        CheckConstraint("total_questions > 0", name="total_questions_positive"),
        CheckConstraint("total_marks > 0", name="total_marks_positive"),
        CheckConstraint("default_correct_marks > 0", name="correct_marks_positive"),
        CheckConstraint("default_negative_marks >= 0", name="negative_marks_non_negative"),
    )


class BlueprintSection(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "blueprint_sections"

    blueprint_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("exam_blueprints.id", ondelete="CASCADE")
    )
    position: Mapped[int] = mapped_column(SmallInteger)
    name: Mapped[str] = mapped_column(String(120))
    # NULL for sections that span several subjects (e.g. SSC "General Awareness").
    subject_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("subjects.id", ondelete="RESTRICT")
    )
    question_count: Mapped[int]
    marks_per_question: Mapped[Decimal] = mapped_column(Numeric(6, 3))
    negative_marks: Mapped[Decimal] = mapped_column(Numeric(6, 3))
    duration_seconds: Mapped[int | None]
    difficulty_mix: Mapped[dict[str, Any]] = mapped_column(server_default=_EMPTY_JSON)
    topic_weights: Mapped[dict[str, Any]] = mapped_column(server_default=_EMPTY_JSON)

    __table_args__ = (
        UniqueConstraint("blueprint_id", "position"),
        CheckConstraint("question_count > 0", name="question_count_positive"),
        CheckConstraint("marks_per_question > 0", name="marks_positive"),
        CheckConstraint("negative_marks >= 0", name="negative_marks_non_negative"),
        CheckConstraint(
            "duration_seconds IS NULL OR duration_seconds > 0", name="duration_positive"
        ),
    )


class TopicPrerequisite(Base):
    """`prerequisite_topic_id` should be learned before `topic_id`. The graph is kept acyclic by
    the service (under an advisory lock), because no single-row constraint can express it."""

    __tablename__ = "topic_prerequisites"

    topic_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("topics.id", ondelete="CASCADE"), primary_key=True
    )
    prerequisite_topic_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("topics.id", ondelete="CASCADE"), primary_key=True
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))

    __table_args__ = (
        CheckConstraint("topic_id <> prerequisite_topic_id", name="not_self"),
        # Query: what does learning this topic unlock (the reverse lookup).
        Index("ix_topic_prerequisites_prerequisite_topic_id", "prerequisite_topic_id"),
    )
