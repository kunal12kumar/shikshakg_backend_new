"""The rules of recommendation v1: candidates, scores, diversification and wording. Pure functions,
no database, so every rule is unit-tested.

A candidate is a *reason* to do something plus the facts behind it. Its score is only an ordering
hint: a documented base per reason code plus a small term from the strength of the signal, so a
revision that is due always outranks a weak topic, and a weaker topic outranks a stronger one.
Nothing here decides whether the student may open anything: that is the engine's job, and a
candidate for gated content is resolved to either an open target or a purchase call-to-action
before it is served.
"""

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import Any, Final

ALGORITHM_VERSION: Final = 1
DEFAULT_LIMIT: Final = 8
MAX_PER_REASON: Final = 3
WEAK_BELOW: Final = Decimal(60)  # mastery under this reads as a weak topic
MIN_CONFIDENCE: Final = Decimal(40)  # and only with at least medium evidence behind it
MAX_WEAK_TOPICS: Final = 3
_FOUR = Decimal("0.0001")


class ReasonCode(StrEnum):
    REVISION_DUE = "REVISION_DUE"
    LOW_MASTERY = "LOW_MASTERY"


@dataclass(frozen=True, slots=True)
class TopicFact:
    topic_id: str
    topic_name: str
    mastery_pct: Decimal
    confidence_pct: Decimal
    attempted: int


@dataclass(frozen=True, slots=True)
class Candidate:
    key: str  # stable identity of the suggestion, e.g. "revision_due" or "low_mastery:<topic id>"
    reason_code: ReasonCode
    score: Decimal
    facts: dict[str, Any] = field(default_factory=dict)
    action_kind: str = ""
    action_params: dict[str, Any] = field(default_factory=dict)


def _q(value: Decimal) -> Decimal:
    return value.quantize(_FOUR, rounding=ROUND_HALF_UP)


def revision_candidate(due_count: int, open_count: int) -> Candidate | None:
    """Overdue mistakes: 0.90 plus up to 0.10 for a bigger backlog (30 or more caps it)."""
    if due_count <= 0:
        return None
    score = Decimal("0.90") + Decimal(min(due_count, 30)) / Decimal(300)
    return Candidate(
        key="revision_due",
        reason_code=ReasonCode.REVISION_DUE,
        score=_q(score),
        facts={"due_count": due_count, "open_count": open_count},
        action_kind="practice_mistakes",
        action_params={"count": min(due_count, 20)},
    )


def weak_topic_candidates(topics: Sequence[TopicFact]) -> list[Candidate]:
    """Up to three weak topics: 0.50 + 0.30 x (1 - mastery) + 0.10 x evidence, so 0.50-0.90."""
    found = []
    for t in topics:
        if t.mastery_pct >= WEAK_BELOW or t.confidence_pct < MIN_CONFIDENCE:
            continue
        gap = (Decimal(100) - t.mastery_pct) / Decimal(100)
        evidence = min(t.confidence_pct / Decimal(100), Decimal(1))
        found.append(
            Candidate(
                key=f"low_mastery:{t.topic_id}",
                reason_code=ReasonCode.LOW_MASTERY,
                score=_q(Decimal("0.50") + Decimal("0.30") * gap + Decimal("0.10") * evidence),
                facts={
                    "topic_id": t.topic_id,
                    "topic_name": t.topic_name,
                    "mastery_pct": str(t.mastery_pct),
                    "confidence_pct": str(t.confidence_pct),
                    "attempted": t.attempted,
                },
                action_kind="practice_adaptive",
                action_params={"count": 20},
            )
        )
    found.sort(key=lambda c: (-c.score, c.key))
    return found[:MAX_WEAK_TOPICS]


def rank(
    candidates: Sequence[Candidate],
    *,
    limit: int = DEFAULT_LIMIT,
    max_per_reason: int = MAX_PER_REASON,
) -> list[Candidate]:
    """Best first (score, then key, so ties are deterministic), at most `max_per_reason` of any
    one reason code so a single kind of advice cannot flood the list, and at most `limit` items.
    Duplicate keys keep the highest score."""
    best: dict[str, Candidate] = {}
    for c in candidates:
        if c.key not in best or c.score > best[c.key].score:
            best[c.key] = c
    taken: Counter[ReasonCode] = Counter()
    out: list[Candidate] = []
    for c in sorted(best.values(), key=lambda c: (-c.score, c.key)):
        if taken[c.reason_code] >= max_per_reason:
            continue
        taken[c.reason_code] += 1
        out.append(c)
        if len(out) >= limit:
            break
    return out


# ── wording ──────────────────────────────────────────────────────────────────────────────────

_TEXT: Final[dict[ReasonCode, dict[str, tuple[str, str]]]] = {
    ReasonCode.REVISION_DUE: {
        "en": (
            "Revise your mistakes",
            "{due_count} questions you got wrong are due for revision today.",
        ),
        "hi": (
            "अपनी गलतियों का दोहराव करें",
            "{due_count} प्रश्न जिनमें आपसे गलती हुई थी, आज दोहराने के लिए तैयार हैं।",
        ),
    },
    ReasonCode.LOW_MASTERY: {
        "en": (
            "Strengthen {topic_name}",
            "Your mastery of {topic_name} is {mastery_pct}% from {attempted} answers.",
        ),
        "hi": (
            "{topic_name} को मज़बूत करें",
            "{attempted} उत्तरों के आधार पर {topic_name} में आपकी पकड़ {mastery_pct}% है।",
        ),
    },
}


def wording(reason_code: ReasonCode, language: str, facts: dict[str, Any]) -> tuple[str, str]:
    """(title, reason) in the student's language, English when the language is unknown."""
    title, reason = _TEXT[reason_code].get(language, _TEXT[reason_code]["en"])
    return title.format(**facts), reason.format(**facts)
