"""Pure scoring engine (plan §13, Phase 4): no database, no clock, no I/O.

Rules, applied per question from the marking snapshot taken when the attempt started:
* nothing selected ................ skipped, 0 marks;
* selected set == answer key set .. correct, +marks (multi-correct needs the exact set);
* anything else ................... incorrect, -negative marks.

All money-like math is `Decimal`. Marks are quantised to 3 places (the column scale), percentages
to 2. `score_pct` may be negative (negative marking) and is clamped only to what the column holds.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum

_MARKS_STEP = Decimal("0.001")
_PCT_STEP = Decimal("0.01")
_PCT_LIMIT = Decimal("9999.99")
_ZERO = Decimal(0)


class Outcome(StrEnum):
    CORRECT = "correct"
    INCORRECT = "incorrect"
    SKIPPED = "skipped"


@dataclass(frozen=True, slots=True)
class ScoredItem:
    key: str  # opaque id of the question (the service passes the question id)
    marks: Decimal
    negative_marks: Decimal
    correct_options: frozenset[str]
    selected_options: frozenset[str]


@dataclass(frozen=True, slots=True)
class ItemResult:
    key: str
    outcome: Outcome
    marks_awarded: Decimal


@dataclass(frozen=True, slots=True)
class ScoreResult:
    items: tuple[ItemResult, ...]
    score: Decimal
    max_score: Decimal
    negative_marks_total: Decimal
    attempted: int
    correct: int
    incorrect: int
    skipped: int
    accuracy_pct: Decimal
    score_pct: Decimal


def _marks(value: Decimal) -> Decimal:
    return value.quantize(_MARKS_STEP, rounding=ROUND_HALF_UP)


def _pct(value: Decimal) -> Decimal:
    return max(-_PCT_LIMIT, min(_PCT_LIMIT, value.quantize(_PCT_STEP, rounding=ROUND_HALF_UP)))


def score_item(item: ScoredItem) -> ItemResult:
    if not item.selected_options:
        return ItemResult(item.key, Outcome.SKIPPED, _ZERO)
    if item.selected_options == item.correct_options:
        return ItemResult(item.key, Outcome.CORRECT, _marks(item.marks))
    return ItemResult(item.key, Outcome.INCORRECT, -_marks(item.negative_marks))


def score_attempt(items: Sequence[ScoredItem]) -> ScoreResult:
    results = tuple(score_item(item) for item in items)
    correct = sum(1 for r in results if r.outcome is Outcome.CORRECT)
    incorrect = sum(1 for r in results if r.outcome is Outcome.INCORRECT)
    skipped = len(results) - correct - incorrect
    attempted = correct + incorrect
    score = _marks(sum((r.marks_awarded for r in results), _ZERO))
    max_score = _marks(sum((item.marks for item in items), _ZERO))
    negative_total = _marks(
        sum((-r.marks_awarded for r in results if r.outcome is Outcome.INCORRECT), _ZERO)
    )
    accuracy = _pct(Decimal(correct) * 100 / attempted) if attempted else _ZERO
    score_pct = _pct(score * 100 / max_score) if max_score else _ZERO
    return ScoreResult(
        items=results,
        score=score,
        max_score=max_score,
        negative_marks_total=negative_total,
        attempted=attempted,
        correct=correct,
        incorrect=incorrect,
        skipped=skipped,
        accuracy_pct=min(accuracy, Decimal(100)),
        score_pct=score_pct,
    )
