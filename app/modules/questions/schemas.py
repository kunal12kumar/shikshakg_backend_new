"""Question bank DTOs.

Student-facing questions come in two shapes and never share a class:
* `QuestionPracticeOut`: safe before an answer is submitted. No answer key, no explanation.
  The answer-leak test serialises every practice response and fails on either.
* `QuestionStudyOut`: PYQ-book style, with the answer key and explanations.
"""

import uuid
from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
)

from app.modules.catalog.models import SLUG_PATTERN
from app.modules.questions.models import (
    OPTION_KEYS,
    Difficulty,
    ImportItemStatus,
    ImportStatus,
    Language,
    Pattern,
    QuestionStatus,
    QuestionType,
    ReportReason,
    ReportStatus,
    SourceType,
)
from app.modules.questions.validation import (
    MAX_EXPLANATION_CHARS,
    MAX_STEM_CHARS,
    ContentError,
    clean_options,
    clean_text,
    normalize_paper_code,
)

Slug = Annotated[str, StringConstraints(pattern=SLUG_PATTERN, min_length=1, max_length=64)]
PyqView = Literal["study", "practice"]


def _paper_code(value: str) -> str:
    try:
        return normalize_paper_code(value)
    except ContentError as exc:
        raise ValueError(exc.message) from exc


def _answer_keys(value: list[str]) -> list[str]:
    keys = sorted({key.strip().upper() for key in value})
    if not keys or any(key not in OPTION_KEYS for key in keys):
        raise ValueError("The answer must be option keys such as ['D'].")
    return keys


PaperCode = Annotated[
    str, StringConstraints(min_length=1, max_length=64), AfterValidator(_paper_code)
]
AnswerKeys = Annotated[
    list[str], Field(min_length=1, max_length=len(OPTION_KEYS)), AfterValidator(_answer_keys)
]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ── student-facing ───────────────────────────────────────────────────────────────────────────


class RefOut(BaseModel):
    slug: str
    name: str


class PaperOut(BaseModel):
    paper_code: str
    title: str
    year: int
    exam_date: date | None
    shift: str | None
    stage: RefOut
    total_questions: int | None
    duration_seconds: int | None
    is_free_preview: bool
    # Known only through a compilation book: a few of its questions, not the complete paper.
    is_partial: bool


class PaperDetailOut(PaperOut):
    marking: dict[str, Any]
    published_questions: int


class PracticeTranslationOut(BaseModel):
    language: str
    stem: str
    options: dict[str, str]


class StudyTranslationOut(BaseModel):
    language: str
    stem: str
    options: dict[str, str]
    explanation: str | None


class SourceOut(BaseModel):
    """Where a PYQ was asked, e.g. "BSSC अंकेक्षण (Auditor) परीक्षा, 07.10.2012". With a shared
    PYQ pool this may be another exam than the one being browsed."""

    exam_slug: str
    exam_name: str
    paper_code: str | None
    paper_title: str | None
    exam_date: date | None
    is_partial: bool


class MediaOut(BaseModel):
    """An image in the question; `url` is short-lived (signed)."""

    placement: str
    url: str
    alt_text: str | None
    width: int | None
    height: int | None


class _QuestionHeader(BaseModel):
    id: uuid.UUID
    paper_code: str | None
    question_number: int | None  # None for questions of a partial paper
    year: int | None
    source: SourceOut
    subject: RefOut
    topic: RefOut | None
    subtopic: RefOut | None
    difficulty: str
    question_type: str
    pattern: str


class QuestionPracticeOut(_QuestionHeader):
    translations: list[PracticeTranslationOut]
    media: list[MediaOut]  # never the explanation's images


class QuestionStudyOut(_QuestionHeader):
    translations: list[StudyTranslationOut]
    correct_options: list[str]
    media: list[MediaOut]


class PyqPageOut(BaseModel):
    items: list[QuestionStudyOut] | list[QuestionPracticeOut]
    next_cursor: str | None
    has_more: bool
    view: PyqView
    # "free_preview" until the student buys the exam's test series (Phase 3): only questions
    # from free-preview papers are included, and the frontend shows an unlock prompt.
    access: Literal["full", "free_preview"]


class ReportCreateIn(_In):
    reason: ReportReason
    details: Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)] | None = None


class ReportCreatedOut(BaseModel):
    report_id: uuid.UUID | None
    created: bool


# ── admin: imports ───────────────────────────────────────────────────────────────────────────


class ImportJobOut(BaseModel):
    id: uuid.UUID
    source: str
    filename: str
    status: ImportStatus
    options: dict[str, Any]
    total_records: int
    processed_records: int
    created_count: int
    updated_count: int
    unchanged_count: int
    failed_count: int
    error: dict[str, Any] | None
    runs: int
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    deduplicated: bool = False


class ImportItemOut(BaseModel):
    record_index: int
    status: ImportItemStatus
    external_id: str | None
    question_id: uuid.UUID | None
    error: dict[str, Any] | None
    warnings: list[Any]


class ImportFailureGroupOut(BaseModel):
    """Failed records that share one cause (same error code and same offending value)."""

    code: str
    message: str
    details: Any
    count: int
    sample_record_indexes: list[int]


class ImportFailureSummaryOut(BaseModel):
    failed_count: int
    groups: list[ImportFailureGroupOut]


# ── admin: papers ────────────────────────────────────────────────────────────────────────────


class PaperCreateIn(_In):
    exam_slug: Slug
    stage_slug: Slug
    paper_code: PaperCode
    year: int = Field(ge=1950, le=2100)
    exam_date: date | None = None
    shift: Annotated[str, StringConstraints(strip_whitespace=True, max_length=40)] | None = None
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    total_questions: int | None = Field(default=None, gt=0, le=1000)
    duration_seconds: int | None = Field(default=None, gt=0, le=6 * 3600)
    marking: dict[str, Any] = Field(default_factory=dict)
    source_url: Annotated[str, StringConstraints(max_length=1024)] | None = None
    is_free_preview: bool = False
    # Known only partly (e.g. from a compilation book): its PYQs may lack their number.
    is_partial: bool = False


class PaperUpdateIn(_In):
    exam_date: date | None = None
    shift: Annotated[str, StringConstraints(strip_whitespace=True, max_length=40)] | None = None
    title: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
        | None
    ) = None
    total_questions: int | None = Field(default=None, gt=0, le=1000)
    duration_seconds: int | None = Field(default=None, gt=0, le=6 * 3600)
    marking: dict[str, Any] | None = None
    source_url: Annotated[str, StringConstraints(max_length=1024)] | None = None
    is_free_preview: bool | None = None
    # Marking a partial paper complete fails while any of its questions lacks a number.
    is_partial: bool | None = None


class PaperAdminOut(BaseModel):
    id: uuid.UUID
    paper_code: str
    exam_slug: str
    stage: RefOut
    year: int
    exam_date: date | None
    shift: str | None
    title: str
    status: str
    is_free_preview: bool
    is_partial: bool
    total_questions: int | None
    duration_seconds: int | None
    marking: dict[str, Any]
    source_url: str | None
    published_at: datetime | None
    question_counts: dict[str, int]


# ── admin: questions ─────────────────────────────────────────────────────────────────────────


class TranslationIn(_In):
    language: Language
    stem: str = Field(min_length=1, max_length=MAX_STEM_CHARS)
    options: dict[str, str]
    explanation: str | None = Field(default=None, max_length=MAX_EXPLANATION_CHARS)

    @field_validator("stem")
    @classmethod
    def _stem(cls, value: str) -> str:
        cleaned = clean_text(value)
        if not cleaned:
            raise ValueError("The question text is empty.")
        return cleaned

    @field_validator("explanation")
    @classmethod
    def _explanation(cls, value: str | None) -> str | None:
        return (clean_text(value) or None) if value is not None else None

    @field_validator("options")
    @classmethod
    def _options(cls, value: dict[str, str]) -> dict[str, str]:
        try:
            return clean_options(value)
        except ContentError as exc:
            raise ValueError(exc.message) from exc


class QuestionCreateIn(_In):
    source_type: Literal[SourceType.PYQ, SourceType.ADMIN_CREATED]
    exam_slug: Slug
    stage_slug: Slug | None = None
    paper_code: PaperCode | None = None
    question_number: int | None = Field(default=None, gt=0)
    external_id: Annotated[str, StringConstraints(strip_whitespace=True, max_length=128)] | None = (
        None
    )
    subject_slug: Slug
    topic_slug: Slug | None = None
    subtopic_slug: Slug | None = None
    difficulty: Difficulty
    question_type: QuestionType
    pattern: Pattern = Pattern.SINGLE_CORRECT_MCQ
    correct_options: AnswerKeys
    translations: list[TranslationIn] = Field(min_length=1, max_length=len(Language))


class QuestionUpdateIn(_In):
    """Optimistic concurrency: send the `version` you loaded. A stale version returns 409, so
    two editors can't silently overwrite each other."""

    expected_version: int = Field(gt=0)
    subject_slug: Slug | None = None
    topic_slug: Slug | None = None
    subtopic_slug: Slug | None = None
    clear_subtopic: bool = False
    difficulty: Difficulty | None = None
    question_type: QuestionType | None = None
    pattern: Pattern | None = None
    correct_options: AnswerKeys | None = None
    translations: list[TranslationIn] | None = Field(default=None, max_length=len(Language))
    remove_languages: list[Language] = Field(default_factory=list, max_length=len(Language))


class StatusChangeIn(_In):
    status: QuestionStatus
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None = None


class BulkStatusIn(_In):
    ids: list[uuid.UUID] = Field(min_length=1, max_length=500)
    status: QuestionStatus
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None = None


class BulkStatusOut(BaseModel):
    changed: list[uuid.UUID]
    unchanged: list[uuid.UUID]


class AdminTranslationOut(BaseModel):
    language: str
    stem: str
    options: dict[str, str]
    explanation: str | None
    updated_at: datetime


class QuestionAdminOut(BaseModel):
    id: uuid.UUID
    external_id: str | None
    source_type: str
    status: str
    version: int
    exam_slug: str
    stage_slug: str | None
    paper_code: str | None
    question_number: int | None
    year: int | None
    subject: RefOut
    topic: RefOut | None
    subtopic: RefOut | None
    difficulty: str
    question_type: str
    pattern: str
    correct_options: list[str]
    translations: list[AdminTranslationOut]
    report_count: int
    open_reports: int
    review_note: str | None
    reviewed_at: datetime | None
    published_at: datetime | None
    created_at: datetime
    updated_at: datetime


class QuestionListItemOut(BaseModel):
    id: uuid.UUID
    status: str
    source_type: str
    exam_slug: str
    paper_code: str | None
    question_number: int | None
    year: int | None
    subject_slug: str
    topic_slug: str | None
    difficulty: str
    languages: list[str]
    preview: str
    report_count: int
    version: int
    updated_at: datetime


# ── admin: reports ───────────────────────────────────────────────────────────────────────────


class ReportAdminOut(BaseModel):
    id: uuid.UUID
    question_id: uuid.UUID
    user_id: uuid.UUID
    reason: str
    details: str | None
    status: str
    created_at: datetime
    resolved_at: datetime | None
    resolution_note: str | None


class ReportResolveIn(_In):
    status: Literal[ReportStatus.RESOLVED, ReportStatus.DISMISSED]
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None = None


# ── admin: shared PYQ pools, source aliases, media (Phase 2b) ────────────────────────────────


class PoolCreateIn(_In):
    slug: Slug
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    description: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None = (
        None
    )
    is_active: bool = True


class PoolUpdateIn(_In):
    name: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
        | None
    ) = None
    description: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None = (
        None
    )
    is_active: bool | None = None


class PoolExamsIn(_In):
    exam_slugs: list[Slug] = Field(max_length=100)


class PoolSubjectsIn(_In):
    """Empty list = every subject is shared."""

    subject_slugs: list[Slug] = Field(max_length=100)


class PoolOut(BaseModel):
    slug: str
    name: str
    description: str | None
    is_active: bool
    exams: list[RefOut]
    subjects: list[RefOut]


class AliasCreateIn(_In):
    alias: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    exam_slug: Slug
    stage_slug: Slug | None = None


class AliasOut(BaseModel):
    id: uuid.UUID
    alias: str
    exam_slug: str
    stage_slug: str | None


class MediaAdminOut(BaseModel):
    id: uuid.UUID
    placement: str
    media_type: str
    width: int | None
    height: int | None
    alt_text: str | None
    position: int
    url: str
