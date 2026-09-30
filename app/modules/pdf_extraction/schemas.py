import uuid
from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.modules.catalog.models import SLUG_PATTERN
from app.modules.pdf_extraction.models import DocumentMode, DocumentStatus, ReviewStatus
from app.modules.questions.models import Difficulty, QuestionType
from app.modules.questions.schemas import PaperCode

Slug = Annotated[str, StringConstraints(pattern=SLUG_PATTERN, min_length=1, max_length=64)]
OptionKey = Literal["A", "B", "C", "D"]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=10_000)]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class UploadSettings(_In):
    """How to read the PDF. COMPILATION: a topic-wise book citing a source exam under each
    question. PAPER: one real exam paper (then the paper's exam, stage, code and date are given)."""

    mode: DocumentMode = DocumentMode.COMPILATION
    subject_slug: Slug
    language: Literal["hi", "en"] = "hi"
    assist: bool = True
    page_from: int | None = Field(default=None, ge=1)
    page_to: int | None = Field(default=None, ge=1)
    exam_slug: Slug | None = None
    stage_slug: Slug | None = None
    paper_code: PaperCode | None = None
    exam_date: date | None = None
    paper_title: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] | None = (
        None
    )

    @model_validator(mode="after")
    def _paper_mode_needs_the_paper(self) -> "UploadSettings":
        if self.mode == DocumentMode.PAPER and not (
            self.exam_slug and self.stage_slug and self.paper_code and self.exam_date
        ):
            raise ValueError(
                "A PAPER upload needs exam_slug, stage_slug, paper_code and exam_date."
            )
        if self.page_from and self.page_to and self.page_to < self.page_from:
            raise ValueError("page_to must not be before page_from.")
        return self


class PageOut(BaseModel):
    page_no: int
    kind: str
    layout_source: str | None
    question_count: int
    width_pt: float | None
    height_pt: float | None


class DocumentOut(BaseModel):
    id: uuid.UUID
    filename: str
    mode: str
    status: DocumentStatus
    settings: dict[str, Any]
    page_count: int | None
    stats: dict[str, Any]
    error: dict[str, Any] | None
    review_counts: dict[str, int]
    created_at: datetime
    updated_at: datetime
    deduplicated: bool = False


class DocumentDetailOut(DocumentOut):
    pages: list[PageOut]


class PdfQuestionOut(BaseModel):
    id: uuid.UUID
    section: int
    number: int
    first_page: int
    # Where the question sits: page, box in PDF points (origin bottom-left); scale by the page
    # image's size / the page size to highlight it next to the page image.
    boxes: list[dict[str, Any]]
    stem: str | None
    options: dict[str, str]
    answer: str | None
    key_answer: str | None
    solver_answer: str | None
    corrected_fields: list[str]
    ocr_text: dict[str, str]
    layer_text: dict[str, str]
    source_text: str | None
    source_date: date | None
    exam_slug: str | None
    stage_slug: str | None
    paper_code: str | None
    paper_title: str | None
    subject_slug: str | None
    topic_slug: str | None
    subtopic_slug: str | None
    difficulty: str | None
    question_type: str | None
    language: str
    issues: list[str]
    stage: str
    review_status: ReviewStatus
    review_note: str | None
    version: int
    import_job_id: uuid.UUID | None
    imported_question_id: uuid.UUID | None


class PdfQuestionUpdateIn(_In):
    """Optimistic concurrency: send the version you loaded."""

    expected_version: int = Field(gt=0)
    stem: Text | None = None
    options: (
        dict[
            OptionKey,
            Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)],
        ]
        | None
    ) = None
    answer: OptionKey | None = None
    exam_slug: Slug | None = None
    stage_slug: Slug | None = None
    paper_code: PaperCode | None = None
    paper_title: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
        | None
    ) = None
    source_date: date | None = None
    topic_slug: Slug | None = None
    subtopic_slug: Slug | None = None
    clear_topic: bool = False
    difficulty: Difficulty | None = None
    question_type: QuestionType | None = None


class ReviewIn(_In):
    status: ReviewStatus
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None = None


class ApproveAllOut(BaseModel):
    approved: int
    still_pending: int


class ImportStartedOut(BaseModel):
    import_job_id: uuid.UUID | None
    questions: int
