"""PDF question extraction (plan Phase 2b): upload → layout + OCR (+ guarded AI help) → human
review → import through the JSON importer (questions then wait in the review queue; nothing is
published automatically)."""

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
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class DocumentMode(StrEnum):
    COMPILATION = "compilation"  # a topic-wise book: each question cites its own source exam
    PAPER = "paper"  # one real exam paper: original numbering, one source for all


class DocumentStatus(StrEnum):
    UPLOADED = "uploaded"
    PROCESSING = "processing"
    EXTRACTED = "extracted"
    FAILED = "failed"


class PageKind(StrEnum):
    QUESTIONS = "questions"
    ANSWER_KEY = "answer_key"
    OTHER = "other"


class ExtractionStage(StrEnum):
    LAYOUT = "layout"  # found in the text layer / page OCR; not yet read
    OCR = "ocr"  # stem and options read
    READY = "ready"  # AI help applied (or skipped): ready for review


class ReviewStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


def _in(column: str, enum: type[StrEnum]) -> str:
    return f"{column} IN ({', '.join(repr(member.value) for member in enum)})"


class PdfDocument(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "pdf_documents"

    filename: Mapped[str] = mapped_column(String(255))
    file_sha256: Mapped[bytes] = mapped_column(LargeBinary(32), index=True)
    file_size: Mapped[int]
    storage_key: Mapped[str] = mapped_column(String(512))
    page_count: Mapped[int | None]
    mode: Mapped[str] = mapped_column(String(20))
    # subject_slug, language, assist, page_from/page_to; for PAPER mode also exam_slug,
    # stage_slug, paper_code, year, exam_date, paper_title.
    settings: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    status: Mapped[str] = mapped_column(
        String(20), server_default=text(f"'{DocumentStatus.UPLOADED}'")
    )
    error: Mapped[dict[str, Any] | None]
    stats: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    runs: Mapped[int] = mapped_column(server_default=text("0"))
    lease_token: Mapped[uuid.UUID | None]
    locked_until: Mapped[datetime | None]
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )

    __table_args__ = (
        CheckConstraint(_in("mode", DocumentMode), name="mode_valid"),
        CheckConstraint(_in("status", DocumentStatus), name="status_valid"),
        CheckConstraint("octet_length(file_sha256) = 32", name="file_sha256_length"),
        CheckConstraint("jsonb_typeof(settings) = 'object'", name="settings_is_object"),
        # Query: the stale-document sweeper.
        Index(
            "ix_pdf_documents_unfinished",
            "id",
            postgresql_where=text(
                f"status IN ('{DocumentStatus.UPLOADED}', '{DocumentStatus.PROCESSING}')"
            ),
        ),
    )


class PdfPage(TimestampMixin, Base):
    __tablename__ = "pdf_pages"

    document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("pdf_documents.id", ondelete="CASCADE"), primary_key=True
    )
    page_no: Mapped[int] = mapped_column(primary_key=True)
    image_key: Mapped[str | None] = mapped_column(String(512))
    width_pt: Mapped[float | None]
    height_pt: Mapped[float | None]
    kind: Mapped[str] = mapped_column(String(20), server_default=text(f"'{PageKind.OTHER}'"))
    # "text_layer" when the PDF's own text gave the layout, "ocr" for scanned pages.
    layout_source: Mapped[str | None] = mapped_column(String(20))
    question_count: Mapped[int] = mapped_column(server_default=text("0"))

    __table_args__ = (
        CheckConstraint(_in("kind", PageKind), name="kind_valid"),
        CheckConstraint("page_no > 0", name="page_no_positive"),
    )


class PdfQuestion(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One question found in a document: machine readings, review decisions and provenance."""

    __tablename__ = "pdf_questions"

    document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("pdf_documents.id", ondelete="CASCADE")
    )
    # Chapters restart their numbering; `section` counts them (1-based) within the document.
    section: Mapped[int] = mapped_column(server_default=text("1"))
    number: Mapped[int]
    first_page: Mapped[int]
    # Where the question is on the pages: [{page, x0, y0, x1, y1, anchors: […]}] in PDF points.
    pieces: Mapped[list[Any]] = mapped_column(JSONB)
    # Per-field text-layer and OCR readings, kept for the reviewer and for audit.
    layer_text: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    ocr_text: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    stem: Mapped[str | None] = mapped_column(Text)
    options: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    # Fields whose OCR text an AI correction changed (the reviewer should look at these).
    corrected_fields: Mapped[list[Any]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    key_answer: Mapped[str | None] = mapped_column(String(1))  # as printed in the book's key
    answer: Mapped[str | None] = mapped_column(String(1))  # the answer to import
    solver_answer: Mapped[str | None] = mapped_column(String(1))  # an AI's independent answer
    source_text: Mapped[str | None] = mapped_column(String(400))
    source_body: Mapped[str | None] = mapped_column(String(20))
    source_date: Mapped[date | None]
    exam_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("exams.id", ondelete="RESTRICT"))
    exam_stage_id: Mapped[uuid.UUID | None]
    paper_code: Mapped[str | None] = mapped_column(String(64))
    paper_title: Mapped[str | None] = mapped_column(String(200))
    subject_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("subjects.id", ondelete="RESTRICT")
    )
    topic_id: Mapped[uuid.UUID | None]
    subtopic_id: Mapped[uuid.UUID | None]
    difficulty: Mapped[str | None] = mapped_column(String(10))
    question_type: Mapped[str | None] = mapped_column(String(40))
    language: Mapped[str] = mapped_column(String(2), server_default=text("'hi'"))
    issues: Mapped[list[Any]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    stage: Mapped[str] = mapped_column(
        String(20), server_default=text(f"'{ExtractionStage.LAYOUT}'")
    )
    review_status: Mapped[str] = mapped_column(
        String(20), server_default=text(f"'{ReviewStatus.PENDING}'")
    )
    review_note: Mapped[str | None] = mapped_column(String(500))
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )
    reviewed_at: Mapped[datetime | None]
    version: Mapped[int] = mapped_column(server_default=text("1"))
    # Stable id used when importing ("pdf-<file hash>-s1-q014"), so re-imports never duplicate.
    external_id: Mapped[str | None] = mapped_column(String(128))
    import_job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("question_import_jobs.id", ondelete="SET NULL")
    )
    imported_question_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("questions.id", ondelete="SET NULL")
    )

    __table_args__ = (
        UniqueConstraint("document_id", "section", "number"),
        ForeignKeyConstraint(
            ["exam_stage_id", "exam_id"],
            ["exam_stages.id", "exam_stages.exam_id"],
            name="fk_pdf_questions_stage_exam_exam_stages",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["topic_id", "subject_id"],
            ["topics.id", "topics.subject_id"],
            name="fk_pdf_questions_topic_subject_topics",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["subtopic_id", "topic_id"],
            ["subtopics.id", "subtopics.topic_id"],
            name="fk_pdf_questions_subtopic_topic_subtopics",
            ondelete="RESTRICT",
        ),
        CheckConstraint("number > 0 AND section > 0", name="number_positive"),
        CheckConstraint(_in("stage", ExtractionStage), name="stage_valid"),
        CheckConstraint(_in("review_status", ReviewStatus), name="review_status_valid"),
        CheckConstraint(
            "(key_answer IS NULL OR key_answer IN ('A','B','C','D','E','F','G','H')) AND "
            "(answer IS NULL OR answer IN ('A','B','C','D','E','F','G','H')) AND "
            "(solver_answer IS NULL OR solver_answer IN ('A','B','C','D','E','F','G','H'))",
            name="answers_valid",
        ),
        CheckConstraint("language IN ('hi', 'en')", name="language_valid"),
        CheckConstraint("jsonb_typeof(options) = 'object'", name="options_is_object"),
        CheckConstraint(
            f"review_status <> '{ReviewStatus.APPROVED}' OR (answer IS NOT NULL AND stem IS NOT "
            "NULL AND subject_id IS NOT NULL AND exam_id IS NOT NULL)",
            name="approved_is_complete",
        ),
        CheckConstraint("version > 0", name="version_positive"),
        # Query: a document's review list in book order, optionally by review status.
        Index(
            "ix_pdf_questions_document_status_order",
            "document_id",
            "review_status",
            "section",
            "number",
        ),
    )
