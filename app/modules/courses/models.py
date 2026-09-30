"""Course tables (plan §7.2 "Courses"): Course -> Section (subject) -> Chapter -> Lecture, with
lectures tagged to syllabus topics (M:N) so a lecture can lead to its PYQs and practice.

Ordering columns (`position`) carry DEFERRABLE INITIALLY DEFERRED uniqueness, so a reorder can
rewrite several positions inside one transaction without tripping over itself.
"""

import uuid
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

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

from app.db.base import Base, CreatedAtMixin, TimestampMixin, UUIDPrimaryKeyMixin


class ContentStatus(StrEnum):
    DRAFT = "draft"
    PUBLISHED = "published"
    ARCHIVED = "archived"


class VideoStatus(StrEnum):
    UPLOADED = "uploaded"
    PROCESSING = "processing"
    READY = "ready"
    FAILED = "failed"


class ResourceKind(StrEnum):
    PDF = "pdf"
    NOTES = "notes"
    SLIDES = "slides"
    LINK = "link"


def _in(column: str, enum: type[StrEnum]) -> str:
    return f"{column} IN ({', '.join(repr(m.value) for m in enum)})"


class Course(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "courses"

    exam_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("exams.id", ondelete="RESTRICT"))
    slug: Mapped[str] = mapped_column(String(80), unique=True)
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(Text)
    language: Mapped[str] = mapped_column(String(2), server_default=text("'hi'"))
    thumbnail_key: Mapped[str | None] = mapped_column(String(512))
    status: Mapped[str] = mapped_column(String(20), server_default=text(f"'{ContentStatus.DRAFT}'"))
    published_at: Mapped[datetime | None]
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )

    __table_args__ = (
        CheckConstraint(_in("status", ContentStatus), name="status_valid"),
        CheckConstraint("language IN ('en', 'hi')", name="language_valid"),
        CheckConstraint("slug ~ '^[a-z0-9]+(-[a-z0-9]+)*$'", name="slug_format"),
        CheckConstraint(
            f"status <> '{ContentStatus.PUBLISHED}' OR published_at IS NOT NULL",
            name="published_has_timestamp",
        ),
        # Query: published courses of an exam.
        Index(
            "ix_courses_exam_id_id",
            "exam_id",
            "id",
            postgresql_where=text(f"status = '{ContentStatus.PUBLISHED}'"),
        ),
    )


class CourseSection(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "course_sections"

    course_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("courses.id", ondelete="CASCADE"))
    subject_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("subjects.id", ondelete="RESTRICT")
    )
    title: Mapped[str] = mapped_column(String(200))
    position: Mapped[int] = mapped_column(SmallInteger)

    __table_args__ = (
        UniqueConstraint("course_id", "position", deferrable=True, initially="DEFERRED"),
        CheckConstraint("position > 0", name="position_positive"),
    )


class Chapter(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "chapters"

    section_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("course_sections.id", ondelete="CASCADE")
    )
    title: Mapped[str] = mapped_column(String(200))
    position: Mapped[int] = mapped_column(SmallInteger)

    __table_args__ = (
        UniqueConstraint("section_id", "position", deferrable=True, initially="DEFERRED"),
        CheckConstraint("position > 0", name="position_positive"),
    )


class VideoAsset(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """An uploaded video. `hls_prefix` is reserved for the HLS pipeline (needs S3/CloudFront);
    V1 on local storage plays the MP4 itself."""

    __tablename__ = "video_assets"

    storage_key: Mapped[str] = mapped_column(String(512), unique=True)
    hls_prefix: Mapped[str | None] = mapped_column(String(512))
    status: Mapped[str] = mapped_column(
        String(20), server_default=text(f"'{VideoStatus.UPLOADED}'")
    )
    duration_seconds: Mapped[int | None]
    size_bytes: Mapped[int]
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )

    __table_args__ = (
        CheckConstraint(_in("status", VideoStatus), name="status_valid"),
        CheckConstraint("size_bytes > 0", name="size_positive"),
        CheckConstraint(
            "duration_seconds IS NULL OR duration_seconds > 0", name="duration_positive"
        ),
    )


class Lecture(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "lectures"

    chapter_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("chapters.id", ondelete="RESTRICT"))
    # Denormalised from the chapter's course so access checks and lists need no joins.
    course_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("courses.id", ondelete="RESTRICT"))
    exam_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("exams.id", ondelete="RESTRICT"))
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(Text)
    position: Mapped[int] = mapped_column(SmallInteger)
    duration_seconds: Mapped[int | None]
    video_asset_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("video_assets.id", ondelete="RESTRICT")
    )
    is_free_preview: Mapped[bool] = mapped_column(server_default=text("false"))
    status: Mapped[str] = mapped_column(String(20), server_default=text(f"'{ContentStatus.DRAFT}'"))

    __table_args__ = (
        UniqueConstraint("chapter_id", "position", deferrable=True, initially="DEFERRED"),
        CheckConstraint(_in("status", ContentStatus), name="status_valid"),
        CheckConstraint("position > 0", name="position_positive"),
        CheckConstraint(
            "duration_seconds IS NULL OR duration_seconds > 0", name="duration_positive"
        ),
        # A published lecture always has a video to play.
        CheckConstraint(
            f"status <> '{ContentStatus.PUBLISHED}' OR video_asset_id IS NOT NULL",
            name="published_has_video",
        ),
        # Query: lectures of a course (outline, progress totals).
        Index("ix_lectures_course_id", "course_id"),
    )


class LectureTopic(Base):
    __tablename__ = "lecture_topics"

    lecture_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("lectures.id", ondelete="CASCADE"), primary_key=True
    )
    topic_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("topics.id", ondelete="RESTRICT"), primary_key=True
    )
    subtopic_id: Mapped[uuid.UUID | None]

    __table_args__ = (
        ForeignKeyConstraint(
            ["subtopic_id", "topic_id"],
            ["subtopics.id", "subtopics.topic_id"],
            name="fk_lecture_topics_subtopic_topic_subtopics",
            ondelete="RESTRICT",
        ),
        # Query: lectures that teach a topic (recommendations, "learn this topic").
        Index("ix_lecture_topics_topic_id", "topic_id"),
    )


class LectureResource(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    __tablename__ = "lecture_resources"

    lecture_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("lectures.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(10))
    title: Mapped[str] = mapped_column(String(200))
    storage_key: Mapped[str | None] = mapped_column(String(512))
    url: Mapped[str | None] = mapped_column(String(1024))
    file_name: Mapped[str | None] = mapped_column(String(200))
    content_type: Mapped[str | None] = mapped_column(String(100))
    size_bytes: Mapped[int | None]

    __table_args__ = (
        CheckConstraint(_in("kind", ResourceKind), name="kind_valid"),
        CheckConstraint(
            f"(kind = '{ResourceKind.LINK}' AND url IS NOT NULL AND storage_key IS NULL) "
            f"OR (kind <> '{ResourceKind.LINK}' AND storage_key IS NOT NULL AND url IS NULL)",
            name="link_or_file",
        ),
    )


class CourseEnrollment(Base):
    """Created on a learner's first lecture open; carries the course-level progress summary."""

    __tablename__ = "course_enrollments"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), primary_key=True
    )
    course_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("courses.id", ondelete="RESTRICT"), primary_key=True
    )
    first_opened_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    last_lecture_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("lectures.id", ondelete="SET NULL")
    )
    completed_lectures: Mapped[int] = mapped_column(server_default=text("0"))
    progress_pct: Mapped[Decimal] = mapped_column(Numeric(5, 2), server_default=text("0"))
    updated_at: Mapped[datetime] = mapped_column(server_default=text("now()"))

    __table_args__ = (
        CheckConstraint("completed_lectures >= 0", name="completed_non_negative"),
        CheckConstraint("progress_pct BETWEEN 0 AND 100", name="progress_range"),
    )


class LectureProgress(Base):
    """Hot table: one row per learner and lecture, rewritten by heartbeats. Only the primary key
    is indexed and fillfactor is 90, so updates stay HOT (plan risk R11)."""

    __tablename__ = "lecture_progress"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), primary_key=True
    )
    lecture_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("lectures.id", ondelete="RESTRICT"), primary_key=True
    )
    position_seconds: Mapped[int] = mapped_column(server_default=text("0"))
    watched_seconds: Mapped[int] = mapped_column(server_default=text("0"))
    client_seq: Mapped[int] = mapped_column(server_default=text("0"))
    completed_at: Mapped[datetime | None]
    updated_at: Mapped[datetime] = mapped_column(server_default=text("now()"))

    __table_args__ = (
        CheckConstraint(
            "position_seconds >= 0 AND watched_seconds >= 0 AND client_seq >= 0",
            name="non_negative",
        ),
        {"postgresql_with": {"fillfactor": 90}},
    )


class Bookmark(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    __tablename__ = "bookmarks"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    lecture_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("lectures.id", ondelete="CASCADE")
    )
    question_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("questions.id", ondelete="CASCADE")
    )
    note: Mapped[str | None] = mapped_column(String(500))

    __table_args__ = (
        UniqueConstraint("user_id", "lecture_id"),
        UniqueConstraint("user_id", "question_id"),
        CheckConstraint("num_nonnulls(lecture_id, question_id) = 1", name="one_target"),
        # Query: a user's bookmarks, newest first.
        Index("ix_bookmarks_user_id_id", "user_id", text("id DESC")),
    )


class LectureNote(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "lecture_notes"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    lecture_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("lectures.id", ondelete="CASCADE"))
    at_seconds: Mapped[int] = mapped_column(server_default=text("0"))
    body: Mapped[str] = mapped_column(Text)

    __table_args__ = (
        CheckConstraint("at_seconds >= 0", name="at_non_negative"),
        CheckConstraint("length(btrim(body)) > 0", name="body_not_blank"),
        Index("ix_lecture_notes_user_id_lecture_id", "user_id", "lecture_id"),
    )
