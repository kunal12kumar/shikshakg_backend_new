"""The shape of a generated question, and how model output becomes one.

English output arrives as a Converse tool call (schema-constrained). Hindi output arrives as
tag-delimited text, because Nova escapes Devanagari inside JSON as `\\uXXXX` and fails to produce
valid JSON (Phase 0 spike). Both paths end in the same `GeneratedDraft`, validated by the same
Pydantic model, so nothing downstream knows which path produced it.
"""

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

OPTION_KEYS = ("A", "B", "C", "D")


class DraftOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    A: str = Field(min_length=1)
    B: str = Field(min_length=1)
    C: str = Field(min_length=1)
    D: str = Field(min_length=1)


class GeneratedDraft(BaseModel):
    """Exactly what the generator may return. There is deliberately no subject/topic/difficulty
    here: a draft inherits its source question's classification, so it cannot drift out of it."""

    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=3, max_length=1500)
    options: DraftOptions
    answer: Literal["A", "B", "C", "D"]
    # A sentence copied word for word from the grounding text that supports the answer.
    evidence: str = Field(min_length=10, max_length=600)
    explanation: str = Field(min_length=3, max_length=1500)

    def options_dict(self) -> dict[str, str]:
        return self.options.model_dump()


class DraftParseError(ValueError):
    """Model output could not be turned into a draft. Retryable with feedback."""


_TAG = re.compile(
    r"<(?P<tag>question|A|B|C|D|answer|evidence|explanation)>(?P<body>.*?)</(?P=tag)>", re.S
)


def parse_tagged_draft(text: str) -> GeneratedDraft:
    """Parse the tag-delimited format. Strict: every tag exactly once, nothing else trusted."""
    found: dict[str, list[str]] = {}
    for match in _TAG.finditer(text):
        found.setdefault(match["tag"], []).append(match["body"].strip())
    required = ("question", "A", "B", "C", "D", "answer", "evidence", "explanation")
    missing = [tag for tag in required if tag not in found]
    if missing:
        raise DraftParseError(f"missing tags: {', '.join(missing)}")
    repeated = [tag for tag, bodies in found.items() if len(bodies) > 1]
    if repeated:
        raise DraftParseError(f"repeated tags: {', '.join(repeated)}")
    try:
        return GeneratedDraft.model_validate(
            {
                "question": found["question"][0],
                "options": {key: found[key][0] for key in OPTION_KEYS},
                "answer": found["answer"][0].strip().upper()[:1],
                "evidence": found["evidence"][0],
                "explanation": found["explanation"][0],
            }
        )
    except ValidationError as exc:
        raise DraftParseError(_first_problem(exc)) from exc


def _first_problem(exc: ValidationError) -> str:
    error = exc.errors()[0]
    where = ".".join(str(part) for part in error["loc"])
    return f"{where}: {error['msg']}"
