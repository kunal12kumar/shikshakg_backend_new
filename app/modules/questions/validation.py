"""Pure validation and normalisation for question content (no I/O).

Used by the JSON importer (one record of the spec §16 format at a time) and by the admin
editor, so both paths enforce exactly the same rules:

* option keys are contiguous capital letters from A (2 to 8 options);
* the answer key is a non-empty subset of the option keys, and has exactly one key when the
  pattern is single-correct;
* text is NFC-normalised and trimmed (Hindi text arrives in mixed Unicode forms);
* slugs from import files are normalised (`mauryan_empire` → `mauryan-empire`).
"""

import hashlib
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError

from app.modules.catalog.models import GENERAL_PRACTICE_EXAM_SLUG
from app.modules.questions.models import (
    OPTION_KEYS,
    PAPER_CODE_PATTERN,
    Difficulty,
    Language,
    Pattern,
    QuestionType,
    SourceType,
)

MAX_STEM_CHARS = 10_000
MAX_OPTION_CHARS = 2_000
MAX_EXPLANATION_CHARS = 20_000
MIN_OPTIONS = 2

_SLUG_JUNK = re.compile(r"[^a-z0-9]+")
_WHITESPACE = re.compile(r"\s+")
_PAPER_CODE = re.compile(PAPER_CODE_PATTERN)
_DEVANAGARI = re.compile(r"[ऀ-ॿ]")
_LATIN = re.compile(r"[A-Za-z]")


class ContentError(ValueError):
    """A rule violation with a stable machine-readable code."""

    def __init__(self, code: str, message: str, details: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


def clean_text(value: str) -> str:
    return unicodedata.normalize("NFC", value).strip()


def normalize_slug(value: str) -> str:
    """Normalise an identifier from an import file into catalog slug form."""
    return _SLUG_JUNK.sub("-", clean_text(value).lower()).strip("-")


def normalize_paper_code(value: str) -> str:
    code = _WHITESPACE.sub("_", clean_text(value)).upper()
    if not _PAPER_CODE.fullmatch(code):
        raise ContentError(
            "invalid_paper_code",
            "A paper code uses letters, digits, '_' and '-' only (at most 64 characters).",
        )
    return code


def clean_options(options: dict[str, Any]) -> dict[str, str]:
    cleaned: dict[str, str] = {}
    for raw_key, raw_value in options.items():
        key = str(raw_key).strip().upper()
        if not isinstance(raw_value, str | int | float) or isinstance(raw_value, bool):
            raise ContentError("invalid_options", f"Option {key} must be text.")
        value = clean_text(str(raw_value))
        if not value:
            raise ContentError("invalid_options", f"Option {key} is empty.")
        if len(value) > MAX_OPTION_CHARS:
            raise ContentError("invalid_options", f"Option {key} is too long.")
        if key in cleaned:
            raise ContentError("invalid_options", f"Option {key} appears twice.")
        cleaned[key] = value
    expected = OPTION_KEYS[: len(cleaned)]
    if len(cleaned) < MIN_OPTIONS or sorted(cleaned) != list(expected):
        raise ContentError(
            "invalid_options",
            f"Options must be {MIN_OPTIONS} to {len(OPTION_KEYS)} entries keyed A, B, C, … "
            "with no gaps.",
            details={"keys": sorted(cleaned)},
        )
    return {key: cleaned[key] for key in expected}


def parse_answer(value: Any) -> list[str]:
    """Accept "D", "a", "A,C", "A, C" or ["A", "C"]; return sorted unique keys."""
    if isinstance(value, str):
        parts = [part for part in re.split(r"[\s,;/|]+", value.strip()) if part]
    elif isinstance(value, list) and all(isinstance(part, str) for part in value):
        parts = [part.strip() for part in value]
    else:
        raise ContentError("invalid_answer", 'The answer must be an option key such as "D".')
    keys = sorted({part.upper() for part in parts})
    if not keys or any(key not in OPTION_KEYS for key in keys):
        raise ContentError("invalid_answer", 'The answer must be an option key such as "D".')
    return keys


def check_answer_key(correct_options: list[str], option_keys: list[str], pattern: Pattern) -> None:
    missing = [key for key in correct_options if key not in option_keys]
    if missing:
        raise ContentError(
            "answer_not_in_options",
            "The answer refers to an option that doesn't exist.",
            details={"answer": correct_options, "options": option_keys},
        )
    if pattern == Pattern.SINGLE_CORRECT_MCQ and len(correct_options) != 1:
        raise ContentError(
            "answer_pattern_mismatch",
            "A single-correct question needs exactly one answer.",
            details={"answer": correct_options},
        )


def content_hash(stem: str, options: dict[str, str]) -> bytes:
    """Fingerprint of what a student sees, insensitive to case, spacing and Unicode form."""

    def norm(text: str) -> str:
        return _WHITESPACE.sub(" ", unicodedata.normalize("NFKC", text)).strip().casefold()

    parts = [norm(stem), *(f"{key}\x1e{norm(options[key])}" for key in sorted(options))]
    return hashlib.sha256("\x1f".join(parts).encode()).digest()


def script_mismatch(text: str, language: Language) -> bool:
    """True when text labelled Hindi has no Devanagari at all, or text labelled English is
    mostly Devanagari: the usual sign of a mislabelled record."""
    devanagari = len(_DEVANAGARI.findall(text))
    if language == Language.HINDI:
        return devanagari == 0
    return devanagari > len(_LATIN.findall(text))


_LANGUAGE_NAMES = {"hindi": "hi", "english": "en"}


def _enum_value(enum: type[Any]) -> BeforeValidator:
    def convert(value: Any) -> Any:
        if not isinstance(value, str):
            return value
        text = value.strip()
        if enum is SourceType:
            return text.upper()
        text = text.lower().replace(" ", "_").replace("-", "_")
        return _LANGUAGE_NAMES.get(text, text) if enum is Language else text

    return BeforeValidator(convert)


def _blank_to_none(value: Any) -> Any:
    if isinstance(value, str) and not value.strip():
        return None
    return value


OptionalText = Annotated[str | None, BeforeValidator(_blank_to_none)]


class _Record(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)


class ImportContent(_Record):
    question: str = Field(min_length=1, max_length=MAX_STEM_CHARS)
    options: dict[str, Any]
    answer: Any
    explanation: OptionalText = Field(default=None, max_length=MAX_EXPLANATION_CHARS)


class ImportMetadata(_Record):
    source_type: Annotated[SourceType, _enum_value(SourceType)]
    exam_id: OptionalText = Field(default=None, max_length=64)
    exam_stage: OptionalText = Field(default=None, max_length=64)
    paper_id: OptionalText = Field(default=None, max_length=64)
    year: int | None = Field(default=None, ge=1950, le=2100)
    paper_date: Annotated[date | None, BeforeValidator(_blank_to_none)] = Field(
        default=None, alias="date"
    )
    shift: OptionalText = Field(default=None, max_length=40)
    question_number: int | None = Field(default=None, gt=0)
    # A paper known only partly (from a compilation book): its PYQs may lack their number.
    paper_is_partial: bool = False
    paper_title: OptionalText = Field(default=None, max_length=200)
    source_reference: OptionalText = Field(default=None, max_length=300)
    subject_id: str = Field(min_length=1, max_length=64)
    subject_name: OptionalText = Field(default=None, max_length=120)
    topic_id: OptionalText = Field(default=None, max_length=64)
    topic_name: OptionalText = Field(default=None, max_length=120)
    subtopic_id: OptionalText = Field(default=None, max_length=64)
    subtopic_name: OptionalText = Field(default=None, max_length=120)
    language: Annotated[Language, _enum_value(Language)]
    difficulty: Annotated[Difficulty, _enum_value(Difficulty)]
    question_type: OptionalText = Field(default=None, max_length=40)
    pattern: Annotated[Pattern, _enum_value(Pattern)] = Pattern.SINGLE_CORRECT_MCQ


class ImportRecord(_Record):
    """One record of the canonical question JSON (spec §16). `embedding_text` is accepted and
    ignored: embeddings are built from the stored fields in Phase 6, so they can be rebuilt."""

    question_id: OptionalText = Field(default=None, max_length=128)
    content: ImportContent
    metadata: ImportMetadata


@dataclass(slots=True)
class ParsedRecord:
    external_id: str | None
    source_type: SourceType
    exam_slug: str
    stage_slug: str | None
    paper_code: str | None
    year: int | None
    exam_date: date | None
    shift: str | None
    question_number: int | None
    subject_slug: str
    subject_name: str | None
    topic_slug: str | None
    topic_name: str | None
    subtopic_slug: str | None
    subtopic_name: str | None
    language: Language
    difficulty: Difficulty
    question_type: QuestionType
    pattern: Pattern
    stem: str
    options: dict[str, str]
    correct_options: list[str]
    explanation: str | None
    paper_is_partial: bool = False
    paper_title: str | None = None
    source_reference: str | None = None
    warnings: list[dict[str, Any]] = field(default_factory=list)


# Values a file uses to say "I don't know the exam". Only these fall back to the general-practice
# exam; any other unrecognised slug is still an error, so a typo can't hide real PYQs.
_EXAM_PLACEHOLDERS = frozenset(
    {"na", "n-a", "none", "null", "nil", "unspecified", "not-specified", "not-known"}
)


def exam_is_unspecified(exam_id: str | None) -> bool:
    if exam_id is None:
        return True
    slug = normalize_slug(exam_id)
    return (
        not slug
        or slug in _EXAM_PLACEHOLDERS
        or slug == GENERAL_PRACTICE_EXAM_SLUG
        or "unknown" in slug.split("-")
    )


def _validation_details(exc: ValidationError) -> list[dict[str, Any]]:
    return [
        {"loc": [str(part) for part in err["loc"]], "message": err["msg"]} for err in exc.errors()
    ]


def parse_import_record(raw: Any) -> ParsedRecord:
    """Validate and normalise one import record, or raise ContentError."""
    if not isinstance(raw, dict):
        raise ContentError("invalid_record", "Each record must be a JSON object.")
    try:
        record = ImportRecord.model_validate(raw)
    except ValidationError as exc:
        raise ContentError(
            "invalid_record",
            "The record is missing fields or has invalid values.",
            details=_validation_details(exc),
        ) from exc
    meta, content = record.metadata, record.content
    warnings: list[dict[str, Any]] = []

    if meta.source_type == SourceType.AI_GENERATED:
        raise ContentError(
            "unsupported_source_type",
            "AI-generated questions are created by the generation pipeline, not imported.",
        )

    raw_type = (meta.question_type or QuestionType.OTHER.value).lower().replace(" ", "_")
    try:
        question_type = QuestionType(raw_type)
    except ValueError:
        question_type = QuestionType.OTHER
        warnings.append({"code": "question_type_unknown", "value": meta.question_type})

    year = meta.year
    if meta.paper_date is not None:
        if year is None:
            year = meta.paper_date.year
        elif year != meta.paper_date.year:
            raise ContentError(
                "year_date_mismatch",
                "The year doesn't match the paper date.",
                details={"year": year, "date": meta.paper_date.isoformat()},
            )

    source_type = meta.source_type
    unattributed = exam_is_unspecified(meta.exam_id)
    if unattributed:
        # No exam, so there is no paper, year or number to anchor a PYQ to: keep the question
        # as an exam-agnostic practice question, identified by its question_id.
        warnings.append({"code": "exam_unattributed", "value": meta.exam_id})
        source_type = SourceType.ADMIN_CREATED
        meta.paper_id = meta.year = meta.paper_date = meta.shift = None
        meta.question_number = meta.paper_title = meta.exam_stage = None
        meta.paper_is_partial = False
        year = None

    paper_code = normalize_paper_code(meta.paper_id) if meta.paper_id else None
    if source_type == SourceType.PYQ:
        missing = [
            name
            for name, value in (
                ("metadata.paper_id", paper_code),
                ("metadata.year", year),
                (
                    "metadata.question_number",
                    meta.question_number or (0 if meta.paper_is_partial else None),
                ),
            )
            if value is None
        ]
        if missing:
            raise ContentError(
                "pyq_fields_missing",
                "A PYQ needs its paper, year and question number (the number may be left out "
                "only when the paper is partial).",
                details={"missing": missing},
            )
    elif paper_code is not None:
        raise ContentError("paper_only_for_pyq", "Only PYQ records can belong to a paper.")
    external_id = clean_text(record.question_id) if record.question_id else None
    if external_id is None and (source_type != SourceType.PYQ or meta.question_number is None):
        raise ContentError(
            "question_id_required",
            "Records without a paper and question number need a question_id, so that "
            "re-importing the file is safe.",
        )

    if meta.subtopic_id and not meta.topic_id:
        raise ContentError("subtopic_requires_topic", "A subtopic needs its topic too.")

    options = clean_options(content.options)
    correct = parse_answer(content.answer)
    check_answer_key(correct, list(options), meta.pattern)
    stem = clean_text(content.question)
    explanation = clean_text(content.explanation) if content.explanation else None
    if script_mismatch(stem, meta.language):
        warnings.append({"code": "language_script_mismatch", "language": meta.language.value})

    return ParsedRecord(
        external_id=external_id,
        source_type=source_type,
        exam_slug=GENERAL_PRACTICE_EXAM_SLUG
        if unattributed
        else normalize_slug(meta.exam_id or ""),
        stage_slug=normalize_slug(meta.exam_stage) if meta.exam_stage else None,
        paper_code=paper_code,
        year=year,
        exam_date=meta.paper_date,
        shift=meta.shift,
        question_number=meta.question_number,
        subject_slug=normalize_slug(meta.subject_id),
        subject_name=meta.subject_name,
        topic_slug=normalize_slug(meta.topic_id) if meta.topic_id else None,
        topic_name=meta.topic_name,
        subtopic_slug=normalize_slug(meta.subtopic_id) if meta.subtopic_id else None,
        subtopic_name=meta.subtopic_name,
        language=meta.language,
        difficulty=meta.difficulty,
        question_type=question_type,
        pattern=meta.pattern,
        stem=stem,
        options=options,
        correct_options=correct,
        explanation=explanation,
        paper_is_partial=meta.paper_is_partial if paper_code else False,
        paper_title=meta.paper_title,
        source_reference=meta.source_reference,
        warnings=warnings,
    )
