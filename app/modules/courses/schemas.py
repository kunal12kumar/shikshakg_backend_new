"""Course DTOs. Outline responses carry titles, durations and free-preview flags but never a
playback or download URL: those come only from the entitled endpoints."""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from app.modules.assessments.schemas import TestSummaryOut

# ── outline ──────────────────────────────────────────────────────────────────────────────────


class OutlineLectureOut(BaseModel):
    id: uuid.UUID
    title: str
    position: int
    duration_seconds: int | None
    is_free_preview: bool
    status: str | None = None  # admin views only


class OutlineChapterOut(BaseModel):
    id: uuid.UUID
    title: str
    position: int
    lectures: list[OutlineLectureOut]


class OutlineSectionOut(BaseModel):
    id: uuid.UUID
    title: str
    position: int
    subject_name: str | None
    chapters: list[OutlineChapterOut]


class CourseSummaryOut(BaseModel):
    id: uuid.UUID
    slug: str
    title: str
    description: str | None
    language: str
    exam_slug: str
    lecture_count: int
    total_duration_seconds: int


class CourseOut(CourseSummaryOut):
    sections: list[OutlineSectionOut]


class CourseAdminOut(CourseOut):
    status: str
    published_at: datetime | None


# ── learning ─────────────────────────────────────────────────────────────────────────────────


class TopicRefOut(BaseModel):
    topic_id: uuid.UUID
    topic_name: str
    subtopic_id: uuid.UUID | None


class ResourceOut(BaseModel):
    id: uuid.UUID
    kind: str
    title: str
    file_name: str | None
    content_type: str | None
    size_bytes: int | None
    url: str | None = Field(default=None, description="Only for kind=link")


class LectureOut(BaseModel):
    id: uuid.UUID
    course_id: uuid.UUID
    title: str
    description: str | None
    duration_seconds: int | None
    is_free_preview: bool
    topics: list[TopicRefOut]
    resources: list[ResourceOut]


class PlaybackOut(BaseModel):
    lecture_id: uuid.UUID
    url: str
    expires_in: int
    duration_seconds: int | None
    resume_position_seconds: int
    completed: bool


class DownloadOut(BaseModel):
    url: str
    expires_in: int


class ProgressIn(BaseModel):
    position_seconds: int = Field(ge=0, le=24 * 3600)
    watched_seconds: int = Field(ge=0, le=24 * 3600)
    client_seq: int = Field(ge=0, le=2_000_000_000)
    completed: bool = False


class ProgressOut(BaseModel):
    lecture_id: uuid.UUID
    position_seconds: int
    watched_seconds: int
    completed: bool
    accepted: bool
    course_progress_pct: Decimal
    completed_lectures: int


class LectureProgressOut(BaseModel):
    lecture_id: uuid.UUID
    position_seconds: int
    watched_seconds: int
    completed: bool


class CourseProgressOut(BaseModel):
    course_id: uuid.UUID
    total_lectures: int
    completed_lectures: int
    progress_pct: Decimal
    last_lecture_id: uuid.UUID | None
    lectures: list[LectureProgressOut]


class BookmarkIn(BaseModel):
    lecture_id: uuid.UUID | None = None
    question_id: uuid.UUID | None = None
    note: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _exactly_one_target(self) -> "BookmarkIn":
        if (self.lecture_id is None) == (self.question_id is None):
            raise ValueError("send exactly one of lecture_id or question_id")
        return self


class BookmarkOut(BaseModel):
    id: uuid.UUID
    kind: Literal["lecture", "question"]
    lecture_id: uuid.UUID | None
    lecture_title: str | None
    question_id: uuid.UUID | None
    note: str | None
    created_at: datetime


class NoteIn(BaseModel):
    at_seconds: int = Field(default=0, ge=0, le=24 * 3600)
    body: str = Field(min_length=1, max_length=4000)


class NoteUpdateIn(BaseModel):
    at_seconds: int | None = Field(default=None, ge=0, le=24 * 3600)
    body: str | None = Field(default=None, min_length=1, max_length=4000)


class NoteOut(BaseModel):
    id: uuid.UUID
    lecture_id: uuid.UUID
    at_seconds: int
    body: str
    created_at: datetime
    updated_at: datetime


class RelatedTopicOut(TopicRefOut):
    pyq_count: int


class RelatedOut(BaseModel):
    lecture_id: uuid.UUID
    exam_slug: str
    topics: list[RelatedTopicOut]
    practice_path: str
    tests: list[TestSummaryOut]


# ── admin ────────────────────────────────────────────────────────────────────────────────────

_SLUG = r"^[a-z0-9]+(-[a-z0-9]+)*$"


class CourseCreateIn(BaseModel):
    exam_slug: str
    slug: str = Field(pattern=_SLUG, max_length=80)
    title: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=4000)
    language: Literal["en", "hi"] = "hi"


class CourseUpdateIn(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=4000)
    language: Literal["en", "hi"] | None = None
    status: Literal["draft", "published", "archived"] | None = None


class SectionCreateIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    subject_id: uuid.UUID | None = None


class ChapterCreateIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)


class TitleUpdateIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)


class LectureCreateIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=4000)
    is_free_preview: bool = False


class LectureUpdateIn(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=4000)
    is_free_preview: bool | None = None
    status: Literal["draft", "published", "archived"] | None = None


class ReorderIn(BaseModel):
    ordered_ids: list[uuid.UUID] = Field(min_length=1, max_length=500)


class TopicTagIn(BaseModel):
    topic_id: uuid.UUID
    subtopic_id: uuid.UUID | None = None


class LectureTopicsIn(BaseModel):
    topics: list[TopicTagIn] = Field(max_length=20)


class ResourceLinkIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    url: str = Field(pattern=r"^https://", max_length=1024)


class LectureAdminOut(LectureOut):
    chapter_id: uuid.UUID
    status: str
    position: int
    video_status: str | None
