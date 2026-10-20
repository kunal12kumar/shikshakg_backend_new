"""Request and response DTOs for the test engine. Responses are explicit models, never ORM rows.

Anything a student can fetch *before* submitting (`AttemptQuestionOut`) has no answer-key or
explanation field at all, so it can't leak by accident. `ResultQuestionOut` exists only for
submitted attempts.
"""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from app.modules.questions.models import OPTION_KEYS
from app.modules.questions.schemas import MediaOut, PracticeTranslationOut

LanguageCode = Literal["en", "hi"]


# ── catalogue ────────────────────────────────────────────────────────────────────────────────


class SectionOut(BaseModel):
    id: uuid.UUID
    position: int
    name: str
    question_count: int
    correct_marks: Decimal
    negative_marks: Decimal
    duration_seconds: int | None


class TestSummaryOut(BaseModel):
    id: uuid.UUID
    title: str
    test_type: str
    duration_seconds: int
    total_questions: int
    total_marks: Decimal
    is_free_preview: bool
    language_mode: str
    position: int
    available_from: datetime | None
    available_until: datetime | None
    max_attempts: int | None


class TestSeriesOut(BaseModel):
    id: uuid.UUID
    slug: str
    title: str
    description: str | None
    exam_slug: str
    tests: list[TestSummaryOut]


class TestDetailOut(TestSummaryOut):
    exam_slug: str
    test_series_id: uuid.UUID | None
    sections: list[SectionOut]
    attempts_used: int
    has_live_attempt: bool


# ── attempts ─────────────────────────────────────────────────────────────────────────────────


class StartAttemptIn(BaseModel):
    language: LanguageCode | None = None


class AnswerIn(BaseModel):
    question_id: uuid.UUID
    selected_options: list[str] = Field(default_factory=list, max_length=len(OPTION_KEYS))
    time_spent_ms: int = Field(default=0, ge=0, le=24 * 3600 * 1000)
    marked_for_review: bool = False
    client_seq: int = Field(ge=0, le=2_000_000_000)

    @field_validator("selected_options")
    @classmethod
    def _valid_options(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value) or any(v not in OPTION_KEYS for v in value):
            raise ValueError(f"selected_options must be distinct letters from {OPTION_KEYS}")
        return sorted(value)


class SavedAnswerOut(BaseModel):
    question_id: uuid.UUID
    selected_options: list[str]
    time_spent_ms: int
    marked_for_review: bool
    client_seq: int


class AttemptQuestionOut(BaseModel):
    position: int
    question_id: uuid.UUID
    section_id: uuid.UUID
    marks: Decimal
    negative_marks: Decimal
    pattern: str
    translations: list[PracticeTranslationOut]
    media: list[MediaOut]


class AttemptOut(BaseModel):
    attempt_id: uuid.UUID
    test_id: uuid.UUID
    test_title: str
    status: str
    language: str
    started_at: datetime
    deadline_at: datetime
    server_time: datetime
    remaining_seconds: int
    resumed: bool
    sections: list[SectionOut]
    questions: list[AttemptQuestionOut]
    answers: list[SavedAnswerOut]


class SaveAnswersOut(BaseModel):
    accepted: int
    ignored_stale: int
    remaining_seconds: int


class AttemptSummaryOut(BaseModel):
    attempt_id: uuid.UUID
    test_id: uuid.UUID
    test_title: str
    test_type: str
    attempt_no: int
    status: str
    started_at: datetime
    submitted_at: datetime | None
    score: Decimal | None
    max_score: Decimal | None
    score_pct: Decimal | None
    accuracy_pct: Decimal | None
    attempted: int
    correct: int
    incorrect: int
    skipped: int


class SectionResultOut(BaseModel):
    section_id: uuid.UUID
    name: str
    total: int
    attempted: int
    correct: int
    incorrect: int
    marks: Decimal


class TopicResultOut(BaseModel):
    topic_id: uuid.UUID
    topic_name: str
    subject_id: uuid.UUID
    subject_name: str
    total: int
    attempted: int
    correct: int
    incorrect: int
    time_ms: int
    marks: Decimal


class ResultTranslationOut(BaseModel):
    language: str
    stem: str
    options: dict[str, str]
    explanation: str | None


class ResultQuestionOut(BaseModel):
    position: int
    question_id: uuid.UUID
    section_id: uuid.UUID
    marks: Decimal
    negative_marks: Decimal
    selected_options: list[str]
    correct_options: list[str]
    outcome: Literal["correct", "incorrect", "skipped"]
    marks_awarded: Decimal
    time_spent_ms: int
    marked_for_review: bool
    translations: list[ResultTranslationOut]
    media: list[MediaOut]


class ResultOut(AttemptSummaryOut):
    negative_marks_total: Decimal | None
    time_taken_seconds: int | None
    submit_source: str | None
    sections: list[SectionResultOut]
    topics: list[TopicResultOut]
    questions: list[ResultQuestionOut]


# ── PYQ practice ─────────────────────────────────────────────────────────────────────────────


class PracticeCreateIn(BaseModel):
    subject_id: uuid.UUID | None = None
    topic_id: uuid.UUID | None = None
    years: list[int] | None = Field(default=None, max_length=30)
    count: int = Field(ge=1, le=100)
    order: Literal["newest", "random"] = "newest"
    seed: int | None = Field(default=None, ge=0, le=2_000_000_000)
    # Only this exam's own PYQs, no pooled exams: how a year is practised ("BSSC 2013").
    own_exam_only: bool = False


# ── admin ────────────────────────────────────────────────────────────────────────────────────


class SeriesCreateIn(BaseModel):
    exam_slug: str
    slug: str = Field(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$", max_length=80)
    title: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    display_order: int = Field(default=0, ge=0, le=10_000)


class SeriesUpdateIn(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    display_order: int | None = Field(default=None, ge=0, le=10_000)
    status: Literal["draft", "published", "archived"] | None = None


class SeriesAdminOut(BaseModel):
    id: uuid.UUID
    exam_slug: str
    slug: str
    title: str
    description: str | None
    status: str
    display_order: int
    test_count: int


class TestFromPaperIn(BaseModel):
    paper_code: str = Field(max_length=64)
    test_series_id: uuid.UUID | None = None
    title: str | None = Field(default=None, min_length=1, max_length=200)
    is_free_preview: bool = False
    position: int = Field(default=0, ge=0, le=10_000)
    max_attempts: int | None = Field(default=None, ge=1, le=100)
    publish: bool = False


class TestUpdateIn(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    test_series_id: uuid.UUID | None = None
    is_free_preview: bool | None = None
    position: int | None = Field(default=None, ge=0, le=10_000)
    max_attempts: int | None = Field(default=None, ge=1, le=100)
    available_from: datetime | None = None
    available_until: datetime | None = None


class QuestionReplaceIn(BaseModel):
    question_id: uuid.UUID


class TestQuestionAdminOut(BaseModel):
    """One slot of a test, for staff: where it sits and which question fills it."""

    position: int
    question_id: uuid.UUID
    section_id: uuid.UUID
    status: str
    preview: str
    marks: Decimal
    negative_marks: Decimal


class TestAdminOut(TestSummaryOut):
    exam_slug: str
    test_series_id: uuid.UUID | None
    paper_id: uuid.UUID | None
    status: str
    version: int
    previous_version_id: uuid.UUID | None
    locked_at: datetime | None
    owner_user_id: uuid.UUID | None
    sections: list[SectionOut]
    # Filled when one test is read; left out of the list, where it would cost a query per test.
    questions: list[TestQuestionAdminOut] | None = None
