"""The readiness component model: a pure function from an inputs document to component scores.

Nothing here touches the database or the clock. `ReadinessInputs` is everything the computation
reads, including the moment it was taken (`as_of`); `ReadinessParams` is every threshold. A
snapshot stores both next to the result, so the result can always be re-derived from what is stored
and a test (and an endpoint) does exactly that.

This is a set of *indicators*, not a prediction: it never estimates a probability of selection, a
rank or marks. A component without enough evidence is `None` with the reason. **There is no
overall score and no band**: the owner decided (2026-10-02) to show only the eight components,
because a single number reads as a promise however it is caveated. Nothing here combines them.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Final

ALGORITHM_VERSION: Final = 2  # 1 also produced an overall score and band, since removed
DISCLAIMER: Final = (
    "This is a progress indicator built from your own practice. It is not a prediction of your "
    "result, rank or selection."
)
_ONE = Decimal("0.1")
_HUNDRED = Decimal(100)

# Display order and labels.
COMPONENTS: Final = (
    ("syllabus_coverage", "Syllabus coverage"),
    ("topic_mastery", "Topic mastery"),
    ("pyq_accuracy", "Previous-year question accuracy"),
    ("mock_performance", "Mock test performance"),
    ("accuracy", "Recent accuracy"),
    ("speed", "Speed"),
    ("revision_consistency", "Revision consistency"),
    ("weak_topic_coverage", "Weak-topic coverage"),
)


@dataclass(frozen=True, slots=True)
class ReadinessParams:
    coverage_min_attempted: int = 5  # answers in a topic before it counts as covered
    pyq_min_answers: int = 30
    mock_count: int = 5
    mock_decay: Decimal = Decimal("0.8")  # weight of each older mock relative to the next newer
    accuracy_min_answers: int = 30
    speed_min_correct: int = 20
    revision_min_open: int = 5
    weak_below_pct: Decimal = Decimal(60)
    weak_min_confidence_pct: Decimal = Decimal(40)
    recent_days: int = 14

    def to_json(self) -> dict[str, Any]:
        return {
            "coverage_min_attempted": self.coverage_min_attempted,
            "pyq_min_answers": self.pyq_min_answers,
            "mock_count": self.mock_count,
            "mock_decay": str(self.mock_decay),
            "accuracy_min_answers": self.accuracy_min_answers,
            "speed_min_correct": self.speed_min_correct,
            "revision_min_open": self.revision_min_open,
            "weak_below_pct": str(self.weak_below_pct),
            "weak_min_confidence_pct": str(self.weak_min_confidence_pct),
            "recent_days": self.recent_days,
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "ReadinessParams":
        return cls(
            coverage_min_attempted=int(data["coverage_min_attempted"]),
            pyq_min_answers=int(data["pyq_min_answers"]),
            mock_count=int(data["mock_count"]),
            mock_decay=Decimal(data["mock_decay"]),
            accuracy_min_answers=int(data["accuracy_min_answers"]),
            speed_min_correct=int(data["speed_min_correct"]),
            revision_min_open=int(data["revision_min_open"]),
            weak_below_pct=Decimal(data["weak_below_pct"]),
            weak_min_confidence_pct=Decimal(data["weak_min_confidence_pct"]),
            recent_days=int(data["recent_days"]),
        )


@dataclass(frozen=True, slots=True)
class TopicInput:
    topic_id: str
    weight: Decimal  # the exam's weight for the topic (1 when staff set none)
    attempted: int  # answers in the topic
    mastery_pct: Decimal | None  # None: never practised
    confidence_pct: Decimal | None
    last_answered_at: str | None  # ISO timestamp


@dataclass(frozen=True, slots=True)
class MockInput:
    attempt_id: str
    submitted_at: str
    score_pct: Decimal


@dataclass(frozen=True, slots=True)
class ReadinessInputs:
    as_of: str  # ISO timestamp the inputs were taken
    topics: tuple[TopicInput, ...]
    pyq_answered: int
    pyq_correct: int
    mocks: tuple[MockInput, ...]  # newest first
    accuracy_answered: int
    accuracy_correct: int
    fast_correct: int
    slow_correct: int
    open_mistakes: int
    overdue_mistakes: int

    def to_json(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of,
            "topics": [
                {
                    "topic_id": t.topic_id,
                    "weight": str(t.weight),
                    "attempted": t.attempted,
                    "mastery_pct": None if t.mastery_pct is None else str(t.mastery_pct),
                    "confidence_pct": None if t.confidence_pct is None else str(t.confidence_pct),
                    "last_answered_at": t.last_answered_at,
                }
                for t in self.topics
            ],
            "pyq_answered": self.pyq_answered,
            "pyq_correct": self.pyq_correct,
            "mocks": [
                {
                    "attempt_id": m.attempt_id,
                    "submitted_at": m.submitted_at,
                    "score_pct": str(m.score_pct),
                }
                for m in self.mocks
            ],
            "accuracy_answered": self.accuracy_answered,
            "accuracy_correct": self.accuracy_correct,
            "fast_correct": self.fast_correct,
            "slow_correct": self.slow_correct,
            "open_mistakes": self.open_mistakes,
            "overdue_mistakes": self.overdue_mistakes,
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "ReadinessInputs":
        return cls(
            as_of=data["as_of"],
            topics=tuple(
                TopicInput(
                    topic_id=t["topic_id"],
                    weight=Decimal(t["weight"]),
                    attempted=int(t["attempted"]),
                    mastery_pct=None if t["mastery_pct"] is None else Decimal(t["mastery_pct"]),
                    confidence_pct=None
                    if t["confidence_pct"] is None
                    else Decimal(t["confidence_pct"]),
                    last_answered_at=t["last_answered_at"],
                )
                for t in data["topics"]
            ),
            pyq_answered=int(data["pyq_answered"]),
            pyq_correct=int(data["pyq_correct"]),
            mocks=tuple(
                MockInput(m["attempt_id"], m["submitted_at"], Decimal(m["score_pct"]))
                for m in data["mocks"]
            ),
            accuracy_answered=int(data["accuracy_answered"]),
            accuracy_correct=int(data["accuracy_correct"]),
            fast_correct=int(data["fast_correct"]),
            slow_correct=int(data["slow_correct"]),
            open_mistakes=int(data["open_mistakes"]),
            overdue_mistakes=int(data["overdue_mistakes"]),
        )


@dataclass(frozen=True, slots=True)
class ComponentResult:
    code: str
    label: str
    score: Decimal | None  # 0-100, one decimal; None when there is not enough evidence
    evidence: dict[str, Any]  # the numbers the score came from, or what was missing

    def to_json(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "label": self.label,
            "score": None if self.score is None else str(self.score),
            "evidence": self.evidence,
        }


@dataclass(frozen=True, slots=True)
class ReadinessResult:
    components: tuple[ComponentResult, ...]

    @property
    def with_evidence(self) -> int:
        return sum(1 for c in self.components if c.score is not None)

    def to_json(self) -> dict[str, Any]:
        return {
            "components": [c.to_json() for c in self.components],
            "components_with_evidence": self.with_evidence,
            "components_total": len(self.components),
        }


def _pct(numerator: Decimal | int, denominator: Decimal | int) -> Decimal:
    return (Decimal(numerator) * _HUNDRED / Decimal(denominator)).quantize(
        _ONE, rounding=ROUND_HALF_UP
    )


def _is_weak(t: TopicInput, params: ReadinessParams) -> bool:
    return (
        t.mastery_pct is not None
        and t.mastery_pct < params.weak_below_pct
        and (t.confidence_pct or Decimal(0)) >= params.weak_min_confidence_pct
    )


def compute(inputs: ReadinessInputs, params: ReadinessParams) -> ReadinessResult:
    """The whole model. Deterministic: the same inputs and parameters give the same result."""
    total_weight = sum((t.weight for t in inputs.topics), Decimal(0))
    practised = [t for t in inputs.topics if t.attempted > 0]
    as_of = datetime.fromisoformat(inputs.as_of)
    recent_cutoff = as_of - timedelta(days=params.recent_days)
    scores: dict[str, tuple[Decimal | None, dict[str, Any]]] = {}

    # syllabus_coverage
    if total_weight > 0:
        covered = sum(
            (t.weight for t in inputs.topics if t.attempted >= params.coverage_min_attempted),
            Decimal(0),
        )
        scores["syllabus_coverage"] = (
            _pct(covered, total_weight),
            {
                "topics": len(inputs.topics),
                "covered_topics": sum(
                    1 for t in inputs.topics if t.attempted >= params.coverage_min_attempted
                ),
                "min_answers_per_topic": params.coverage_min_attempted,
            },
        )
    else:
        scores["syllabus_coverage"] = (None, {"missing": "the exam has no syllabus topics"})

    # topic_mastery: never-practised topics count as zero
    if total_weight > 0 and practised:
        weighted = sum(
            (t.weight * (t.mastery_pct or Decimal(0)) for t in inputs.topics), Decimal(0)
        )
        scores["topic_mastery"] = (
            (weighted / total_weight).quantize(_ONE, rounding=ROUND_HALF_UP),
            {"topics": len(inputs.topics), "practised_topics": len(practised)},
        )
    else:
        scores["topic_mastery"] = (None, {"missing": "no topic has been practised yet"})

    # pyq_accuracy
    if inputs.pyq_answered >= params.pyq_min_answers:
        scores["pyq_accuracy"] = (
            _pct(inputs.pyq_correct, inputs.pyq_answered),
            {"answered": inputs.pyq_answered, "correct": inputs.pyq_correct},
        )
    else:
        scores["pyq_accuracy"] = (
            None,
            {"answered": inputs.pyq_answered, "needed": params.pyq_min_answers},
        )

    # mock_performance: newest first, each older one weighs `mock_decay` times the one before
    mocks = inputs.mocks[: params.mock_count]
    if mocks:
        weights = [params.mock_decay**i for i in range(len(mocks))]
        mean = sum(
            (
                w * min(max(m.score_pct, Decimal(0)), _HUNDRED)
                for w, m in zip(weights, mocks, strict=True)
            ),
            Decimal(0),
        ) / sum(weights, Decimal(0))
        scores["mock_performance"] = (
            mean.quantize(_ONE, rounding=ROUND_HALF_UP),
            {"mocks_used": len(mocks), "attempt_ids": [m.attempt_id for m in mocks]},
        )
    else:
        scores["mock_performance"] = (None, {"missing": "no mock test taken yet"})

    # accuracy
    if inputs.accuracy_answered >= params.accuracy_min_answers:
        scores["accuracy"] = (
            _pct(inputs.accuracy_correct, inputs.accuracy_answered),
            {"answered": inputs.accuracy_answered, "correct": inputs.accuracy_correct},
        )
    else:
        scores["accuracy"] = (
            None,
            {"answered": inputs.accuracy_answered, "needed": params.accuracy_min_answers},
        )

    # speed
    correct_total = inputs.fast_correct + inputs.slow_correct
    if correct_total >= params.speed_min_correct:
        scores["speed"] = (
            _pct(inputs.fast_correct, correct_total),
            {"fast_correct": inputs.fast_correct, "slow_correct": inputs.slow_correct},
        )
    else:
        scores["speed"] = (
            None,
            {"correct_answers": correct_total, "needed": params.speed_min_correct},
        )

    # revision_consistency
    if inputs.open_mistakes >= params.revision_min_open:
        scores["revision_consistency"] = (
            _HUNDRED - _pct(inputs.overdue_mistakes, inputs.open_mistakes),
            {"open": inputs.open_mistakes, "overdue": inputs.overdue_mistakes},
        )
    else:
        scores["revision_consistency"] = (
            None,
            {"open": inputs.open_mistakes, "needed": params.revision_min_open},
        )

    # weak_topic_coverage
    if practised:
        weak = [t for t in inputs.topics if _is_weak(t, params)]
        weak_weight = sum((t.weight for t in weak), Decimal(0))
        if weak_weight > 0:
            recent = sum(
                (
                    t.weight
                    for t in weak
                    if t.last_answered_at is not None
                    and datetime.fromisoformat(t.last_answered_at) >= recent_cutoff
                ),
                Decimal(0),
            )
            scores["weak_topic_coverage"] = (
                _pct(recent, weak_weight),
                {
                    "weak_topics": len(weak),
                    "practised_recently": sum(
                        1
                        for t in weak
                        if t.last_answered_at is not None
                        and datetime.fromisoformat(t.last_answered_at) >= recent_cutoff
                    ),
                    "within_days": params.recent_days,
                },
            )
        else:
            scores["weak_topic_coverage"] = (_HUNDRED, {"weak_topics": 0})
    else:
        scores["weak_topic_coverage"] = (None, {"missing": "no topic has been practised yet"})

    return ReadinessResult(
        tuple(
            ComponentResult(code, label, scores[code][0], scores[code][1])
            for code, label in COMPONENTS
        )
    )
