"""Request and response shapes for the student-facing AI endpoints."""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class PracticeRequestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exam_slug: str = Field(min_length=1, max_length=64)
    topic_slug: str = Field(min_length=1, max_length=64)
    count: int = Field(ge=1, le=100)
    language: Literal["hi", "en", "bilingual"] = "hi"


class PracticeJobOut(BaseModel):
    """`status`: pending, running, succeeded (full test), partial (fewer questions than asked),
    failed. Attempt the test through the normal test endpoints once `test_status` is `ready`."""

    job_id: uuid.UUID
    status: str
    test_id: uuid.UUID | None
    test_status: str | None
    requested: int
    selected: int | None
    error_code: str | None
    created_at: datetime


class QuotaOut(BaseModel):
    """`limit`, `remaining` and `resets_at` are null when the quota is unlimited for this student
    (explanations for students who bought the exam)."""

    quota: Literal["free_monthly", "exam_daily", "explain_daily", "tutor_daily"]
    used: int
    limit: int | None
    remaining: int | None
    resets_at: datetime | None
