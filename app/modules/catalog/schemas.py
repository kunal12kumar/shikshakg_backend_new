import uuid
from decimal import Decimal
from typing import Annotated, Any

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.modules.catalog.models import SLUG_PATTERN

Slug = Annotated[str, StringConstraints(pattern=SLUG_PATTERN, min_length=1, max_length=64)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
LocalizedNames = dict[Annotated[str, StringConstraints(pattern="^(en|hi)$")], str]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ── Public responses ─────────────────────────────────────────────────────────────────────────


class ExamSummaryOut(BaseModel):
    slug: str
    name: str
    short_name: str | None
    localized_names: dict[str, Any]
    category_slug: str


class CategoryOut(BaseModel):
    slug: str
    name: str
    description: str | None
    localized_names: dict[str, Any]
    exams: list[ExamSummaryOut]


class ExamSummaryAdminOut(ExamSummaryOut):
    """What staff see: the same, plus the fields students never need."""

    display_order: int
    is_active: bool


class CategoryAdminOut(BaseModel):
    slug: str
    name: str
    description: str | None
    localized_names: dict[str, Any]
    display_order: int
    is_active: bool
    exams: list[ExamSummaryAdminOut]


class StageOut(BaseModel):
    slug: str
    name: str
    sequence: int
    description: str | None


class CategoryRef(BaseModel):
    slug: str
    name: str


class ExamOut(BaseModel):
    slug: str
    name: str
    short_name: str | None
    conducting_body: str | None
    description: str | None
    localized_names: dict[str, Any]
    category: CategoryRef
    stages: list[StageOut]


class ExamAdminOut(ExamOut):
    display_order: int
    is_active: bool


class SubtopicOut(BaseModel):
    id: uuid.UUID
    slug: str
    name: str


class SyllabusTopicOut(BaseModel):
    id: uuid.UUID
    slug: str
    name: str  # the name shown for this stage: `display_name` when staff set one
    weightage: Decimal | None
    # Staff order within the stage. Topics are grouped by subject, so this is what restores the
    # order across subjects. `display_name` is null when the topic's own name is used.
    position: int | None = None
    display_name: str | None = None
    subtopics: list[SubtopicOut]


class SyllabusSubjectOut(BaseModel):
    id: uuid.UUID
    slug: str
    name: str
    topics: list[SyllabusTopicOut]


class SyllabusOut(BaseModel):
    exam_slug: str
    stage: StageOut
    subjects: list[SyllabusSubjectOut]


class PatternSectionOut(BaseModel):
    position: int
    name: str
    subject_slug: str | None
    question_count: int
    marks_per_question: Decimal
    negative_marks: Decimal
    duration_seconds: int | None


class PatternOut(BaseModel):
    exam_slug: str
    stage: StageOut
    version: int
    name: str
    duration_seconds: int
    total_questions: int
    total_marks: Decimal
    sections: list[PatternSectionOut]


# ── Admin inputs ─────────────────────────────────────────────────────────────────────────────


class CategoryCreateIn(_In):
    slug: Slug
    name: Name
    description: str | None = Field(default=None, max_length=500)
    localized_names: LocalizedNames = Field(default_factory=dict)
    display_order: int = 0


class CategoryUpdateIn(_In):
    name: Name | None = None
    description: str | None = Field(default=None, max_length=500)
    localized_names: LocalizedNames | None = None
    display_order: int | None = None
    is_active: bool | None = None


class ExamCreateIn(_In):
    category_slug: Slug
    slug: Slug
    name: Name
    short_name: str | None = Field(default=None, max_length=40)
    conducting_body: str | None = Field(default=None, max_length=200)
    description: str | None = Field(default=None, max_length=5000)
    localized_names: LocalizedNames = Field(default_factory=dict)
    display_order: int = 0


class ExamUpdateIn(_In):
    category_slug: Slug | None = None
    name: Name | None = None
    short_name: str | None = Field(default=None, max_length=40)
    conducting_body: str | None = Field(default=None, max_length=200)
    description: str | None = Field(default=None, max_length=5000)
    localized_names: LocalizedNames | None = None
    display_order: int | None = None
    is_active: bool | None = None


class StageCreateIn(_In):
    slug: Slug
    name: Name
    sequence: int = Field(ge=1, le=20)
    description: str | None = Field(default=None, max_length=2000)


class StageUpdateIn(_In):
    name: Name | None = None
    sequence: int | None = Field(default=None, ge=1, le=20)
    description: str | None = Field(default=None, max_length=2000)


class TaxonomyNodeCreateIn(_In):
    slug: Slug
    name: Name
    description: str | None = Field(default=None, max_length=5000)
    localized_names: LocalizedNames = Field(default_factory=dict)


class TaxonomyNodeUpdateIn(_In):
    name: Name | None = None
    description: str | None = Field(default=None, max_length=5000)
    localized_names: LocalizedNames | None = None


class TaxonomySubtopicOut(BaseModel):
    id: uuid.UUID
    slug: str
    name: str
    localized_names: dict[str, Any] = {}


class TaxonomyTopicOut(BaseModel):
    id: uuid.UUID
    slug: str
    name: str
    # Only topics store a description; subjects and subtopics have none.
    description: str | None = None
    localized_names: dict[str, Any] = {}
    subtopics: list[TaxonomySubtopicOut]


class TaxonomySubjectOut(BaseModel):
    id: uuid.UUID
    slug: str
    name: str
    localized_names: dict[str, Any] = {}
    topics: list[TaxonomyTopicOut]


class CreatedOut(BaseModel):
    id: uuid.UUID
    slug: str


class SyllabusItemIn(_In):
    topic_id: uuid.UUID
    weightage: Decimal | None = Field(default=None, ge=0, le=100, decimal_places=2)
    display_name: str | None = Field(default=None, max_length=120)


class SyllabusReplaceIn(_In):
    topics: list[SyllabusItemIn] = Field(max_length=2000)

    @model_validator(mode="after")
    def _consistent_weightage(self) -> "SyllabusReplaceIn":
        ids = [item.topic_id for item in self.topics]
        if len(ids) != len(set(ids)):
            raise ValueError("Each topic can appear only once.")
        weights = [item.weightage for item in self.topics]
        given = [w for w in weights if w is not None]
        if given and len(given) != len(weights):
            raise ValueError("Give a weightage for every topic, or for none.")
        if given and abs(sum(given) - Decimal(100)) > Decimal("0.05"):
            raise ValueError("Weightages must add up to 100.")
        return self


DIFFICULTIES = ("easy", "medium", "hard")


class BlueprintSectionIn(_In):
    name: Name
    subject_slug: Slug | None = None
    question_count: int = Field(ge=1, le=1000)
    marks_per_question: Decimal = Field(gt=0, le=100, decimal_places=3)
    negative_marks: Decimal = Field(ge=0, le=100, decimal_places=3)
    duration_seconds: int | None = Field(default=None, ge=1)
    difficulty_mix: dict[str, int] = Field(default_factory=dict)
    topic_weights: dict[uuid.UUID, Decimal] = Field(default_factory=dict)

    @field_validator("difficulty_mix")
    @classmethod
    def _difficulty_mix(cls, value: dict[str, int]) -> dict[str, int]:
        if value:
            if set(value) - set(DIFFICULTIES):
                raise ValueError(f"difficulty_mix keys must be among {DIFFICULTIES}")
            if any(v < 0 for v in value.values()) or sum(value.values()) != 100:
                raise ValueError(
                    "difficulty_mix percentages must be non-negative and add up to 100"
                )
        return value

    @field_validator("topic_weights")
    @classmethod
    def _topic_weights(cls, value: dict[uuid.UUID, Decimal]) -> dict[uuid.UUID, Decimal]:
        if value and (
            any(v <= 0 for v in value.values())
            or abs(sum(value.values(), Decimal(0)) - 100) > Decimal("0.05")
        ):
            raise ValueError("topic_weights must be positive and add up to 100")
        return value


class BlueprintCreateIn(_In):
    name: Name
    duration_seconds: int = Field(ge=60, le=6 * 3600)
    default_correct_marks: Decimal = Field(gt=0, le=100, decimal_places=3)
    default_negative_marks: Decimal = Field(ge=0, le=100, decimal_places=3)
    sections: list[BlueprintSectionIn] = Field(min_length=1, max_length=20)

    @property
    def total_questions(self) -> int:
        return sum(section.question_count for section in self.sections)

    @property
    def total_marks(self) -> Decimal:
        return sum(
            (section.question_count * section.marks_per_question for section in self.sections),
            Decimal(0),
        )


class BlueprintOut(BaseModel):
    version: int
    name: str
    is_active: bool
    duration_seconds: int
    total_questions: int
    total_marks: Decimal


class BlueprintSectionOut(BaseModel):
    position: int
    name: str
    subject_slug: str | None
    question_count: int
    marks_per_question: Decimal
    negative_marks: Decimal
    duration_seconds: int | None
    difficulty_mix: dict[str, int]
    topic_weights: dict[str, Decimal]


class BlueprintDetailOut(BlueprintOut):
    """One version with everything it was created from, so a new version can start from it."""

    default_correct_marks: Decimal
    default_negative_marks: Decimal
    sections: list[BlueprintSectionOut]
