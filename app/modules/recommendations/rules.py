"""The rules of recommendation v1: candidates, scores, access resolution, diversification and
wording. Pure functions, no database, so every rule is unit-tested.

A candidate is a *reason* to do something plus the facts behind it. Its score is only an ordering
hint: a documented base per reason code plus a small term from the strength of the signal, so a
revision that is due outranks everything, and a weaker topic outranks a stronger one.

**Entitlement-aware by construction.** Content candidates start as an `Offer` (a lecture or a
test, and which kind of access it needs). `resolve_access` turns an offer into one of exactly two
things: an *open* target the student may use, or a *locked* item that carries only a purchase
call-to-action for a product on sale, with no content id at all. If the content is locked and no
product unlocks it (or purchase prompts are switched off), the candidate is dropped, so the list
never contains a dead end or a deep link into locked content.
"""

from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import Any, Final

ALGORITHM_VERSION: Final = 2
DEFAULT_LIMIT: Final = 8
MAX_PER_REASON: Final = 3
WEAK_BELOW: Final = Decimal(60)  # mastery under this reads as a weak topic
MIN_CONFIDENCE: Final = Decimal(40)  # and only with at least medium evidence behind it
MAX_WEAK_TOPICS: Final = 3
MAX_LECTURE_TOPICS: Final = 2  # weak topics that also get a "learn it" lecture
_FOUR = Decimal("0.0001")


class ReasonCode(StrEnum):
    REVISION_DUE = "REVISION_DUE"
    LOW_MASTERY = "LOW_MASTERY"
    LECTURE_FOR_WEAK_TOPIC = "LECTURE_FOR_WEAK_TOPIC"
    CONTINUE_COURSE = "CONTINUE_COURSE"
    LECTURE_COMPLETED_PRACTICE_NEXT = "LECTURE_COMPLETED_PRACTICE_NEXT"
    NEXT_TEST = "NEXT_TEST"
    START_HERE = "START_HERE"


@dataclass(frozen=True, slots=True)
class TopicFact:
    topic_id: str
    topic_name: str
    mastery_pct: Decimal
    confidence_pct: Decimal
    attempted: int
    topic_slug: str = ""


@dataclass(frozen=True, slots=True)
class Cta:
    """A product the student can buy to unlock something."""

    product_code: str
    title: str
    amount: Decimal
    currency: str


@dataclass(frozen=True, slots=True)
class Offer:
    """A piece of content a candidate would send the student to, before access is decided."""

    kind: str  # "lecture" | "test"
    target_id: str
    title: str
    is_free_preview: bool
    entitlement: str  # "COURSE_ACCESS" | "TEST_SERIES_ACCESS"


@dataclass(frozen=True, slots=True)
class Resolved:
    access: str  # "open" | "locked"
    target: dict[str, str] | None  # {"kind", "id"} when open, None when locked
    cta: Cta | None  # when locked


@dataclass(frozen=True, slots=True)
class Candidate:
    key: str  # stable identity of the suggestion, e.g. "revision_due" or "low_mastery:<topic id>"
    reason_code: ReasonCode
    score: Decimal
    facts: dict[str, Any] = field(default_factory=dict)
    action_kind: str = ""
    action_params: dict[str, Any] = field(default_factory=dict)
    resolved: Resolved | None = None  # set for content candidates


def _key_id(resolved: Resolved, target_id: str) -> str:
    """The id part of a candidate key. A locked item's key must not contain the id of the content
    behind it (the key is served to the client and logged), so it reads `locked`."""
    return "locked" if resolved.access == "locked" else target_id


def _q(value: Decimal) -> Decimal:
    return value.quantize(_FOUR, rounding=ROUND_HALF_UP)


# ── access ───────────────────────────────────────────────────────────────────────────────────


def resolve_access(
    offer: Offer,
    *,
    held: Collection[str],
    is_staff: bool,
    ctas: Mapping[str, Cta],
    prompts: bool = True,
) -> Resolved | None:
    """Open when the content is a free preview, the student is staff, or they hold the access it
    needs. Otherwise locked with the cheapest product that unlocks it; None (drop it) when there
    is no such product or purchase prompts are off."""
    if offer.is_free_preview or is_staff or offer.entitlement in held:
        return Resolved("open", {"kind": offer.kind, "id": offer.target_id}, None)
    cta = ctas.get(offer.entitlement)
    if cta is None or not prompts:
        return None
    return Resolved("locked", None, cta)


# ── candidates ───────────────────────────────────────────────────────────────────────────────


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


def _weak_score(t: TopicFact) -> Decimal:
    gap = (Decimal(100) - t.mastery_pct) / Decimal(100)
    evidence = min(t.confidence_pct / Decimal(100), Decimal(1))
    return Decimal("0.50") + Decimal("0.30") * gap + Decimal("0.10") * evidence


def _topic_facts(t: TopicFact) -> dict[str, Any]:
    return {
        "topic_id": t.topic_id,
        "topic_name": t.topic_name,
        "topic_slug": t.topic_slug,
        "mastery_pct": str(t.mastery_pct),
        "confidence_pct": str(t.confidence_pct),
        "attempted": t.attempted,
    }


def weak_topics(topics: Sequence[TopicFact]) -> list[TopicFact]:
    """Up to three weak topics with enough evidence, weakest (highest score) first."""
    found = [t for t in topics if t.mastery_pct < WEAK_BELOW and t.confidence_pct >= MIN_CONFIDENCE]
    found.sort(key=lambda t: (-_weak_score(t), t.topic_id))
    return found[:MAX_WEAK_TOPICS]


def weak_topic_candidates(topics: Sequence[TopicFact]) -> list[Candidate]:
    """One practice item per weak topic: 0.50 + 0.30 x (1 - mastery) + 0.10 x evidence, so
    0.50-0.90, pointing at topic practice for that topic."""
    return [
        Candidate(
            key=f"low_mastery:{t.topic_id}",
            reason_code=ReasonCode.LOW_MASTERY,
            score=_q(_weak_score(t)),
            facts=_topic_facts(t),
            action_kind="practice_topic",
            action_params={"topic_slug": t.topic_slug, "count": 10},
        )
        for t in weak_topics(topics)
    ]


def lecture_for_weak_topic_candidates(
    topics: Sequence[TopicFact],
    offers: Mapping[str, Offer],
    resolve: Mapping[str, Resolved | None],
) -> list[Candidate]:
    """A lecture on each of the two weakest topics that has one, 0.45 + 0.30 x (1 - mastery)."""
    out = []
    for t in weak_topics(topics)[:MAX_LECTURE_TOPICS]:
        offer, resolved = offers.get(t.topic_id), resolve.get(t.topic_id)
        if offer is None or resolved is None:
            continue
        gap = (Decimal(100) - t.mastery_pct) / Decimal(100)
        out.append(
            Candidate(
                key=f"lecture_for_topic:{t.topic_id}",
                reason_code=ReasonCode.LECTURE_FOR_WEAK_TOPIC,
                score=_q(Decimal("0.45") + Decimal("0.30") * gap),
                facts={**_topic_facts(t), "lecture_title": offer.title},
                action_kind="lecture" if resolved.access == "open" else "purchase",
                resolved=resolved,
            )
        )
    return out


def continue_course_candidate(
    course_id: str,
    course_title: str,
    progress_pct: Decimal,
    offer: Offer,
    resolved: Resolved | None,
) -> Candidate | None:
    """Pick up the unfinished course where the student left off: a flat 0.75."""
    if resolved is None:
        return None
    return Candidate(
        key=f"continue_course:{_key_id(resolved, course_id)}",
        reason_code=ReasonCode.CONTINUE_COURSE,
        score=Decimal("0.7500"),
        facts={
            "course_title": course_title,
            "progress_pct": str(progress_pct.quantize(Decimal("0.1"))),
            "lecture_title": offer.title,
        },
        action_kind="lecture" if resolved.access == "open" else "purchase",
        resolved=resolved,
    )


def practice_after_lecture_candidate(
    lecture_id: str, lecture_title: str, topic_id: str, topic_name: str, topic_slug: str
) -> Candidate:
    """Strike while it is fresh: practise the topic of a lecture finished in the last three days
    (0.80; practice, so it needs no entitlement)."""
    return Candidate(
        key=f"practice_after_lecture:{lecture_id}",
        reason_code=ReasonCode.LECTURE_COMPLETED_PRACTICE_NEXT,
        score=Decimal("0.8000"),
        facts={"lecture_title": lecture_title, "topic_id": topic_id, "topic_name": topic_name},
        action_kind="practice_topic",
        action_params={"topic_slug": topic_slug, "count": 10},
    )


def next_test_candidate(
    offer: Offer, series_title: str, resolved: Resolved | None
) -> Candidate | None:
    """The next test in the series the student has not taken: a flat 0.60."""
    if resolved is None:
        return None
    return Candidate(
        key=f"next_test:{_key_id(resolved, offer.target_id)}",
        reason_code=ReasonCode.NEXT_TEST,
        score=Decimal("0.6000"),
        facts={"test_title": offer.title, "series_title": series_title},
        action_kind="test" if resolved.access == "open" else "purchase",
        resolved=resolved,
    )


def start_here_candidates(
    offers: Sequence[Offer], resolved: Sequence[Resolved | None]
) -> list[Candidate]:
    """For a student with no attempts yet: a first test and a first lecture, 0.65 and 0.64."""
    out = []
    for index, (offer, res) in enumerate(zip(offers, resolved, strict=True)):
        if res is None:
            continue
        out.append(
            Candidate(
                key=f"start_here:{offer.kind}:{_key_id(res, offer.target_id)}",
                reason_code=ReasonCode.START_HERE,
                score=Decimal("0.6500") - Decimal("0.0100") * index,
                facts={"title": offer.title, "kind": offer.kind},
                action_kind=offer.kind if res.access == "open" else "purchase",
                resolved=res,
            )
        )
    return out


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
    ReasonCode.LECTURE_FOR_WEAK_TOPIC: {
        "en": (
            "Learn {topic_name}",
            "A lecture on {topic_name} can help: your mastery is {mastery_pct}%.",
        ),
        "hi": (
            "{topic_name} सीखें",
            "{topic_name} पर एक लेक्चर मदद करेगा: आपकी पकड़ {mastery_pct}% है।",
        ),
    },
    ReasonCode.CONTINUE_COURSE: {
        "en": (
            "Continue {course_title}",
            "You are {progress_pct}% through the course.",
        ),
        "hi": (
            "{course_title} जारी रखें",
            "आप कोर्स का {progress_pct}% पूरा कर चुके हैं।",
        ),
    },
    ReasonCode.LECTURE_COMPLETED_PRACTICE_NEXT: {
        "en": (
            "Practise {topic_name}",
            "You finished a lecture on {topic_name} recently: practise while it is fresh.",
        ),
        "hi": (
            "{topic_name} का अभ्यास करें",
            "आपने हाल ही में {topic_name} का लेक्चर पूरा किया है: याद ताज़ा है, अभ्यास करें।",
        ),
    },
    ReasonCode.NEXT_TEST: {
        "en": ("Take {test_title}", "Your next test in {series_title}."),
        "hi": ("{test_title} दें", "{series_title} में आपका अगला टेस्ट।"),
    },
    ReasonCode.START_HERE: {
        "en": ("Start with {title}", "A good first step for this exam."),
        "hi": ("{title} से शुरू करें", "इस परीक्षा के लिए एक अच्छी शुरुआत।"),
    },
}

_UNLOCK: Final = {
    "en": " Included in {product_title}.",
    "hi": " {product_title} में शामिल।",
}


def wording(
    reason_code: ReasonCode,
    language: str,
    facts: dict[str, Any],
    *,
    product_title: str | None = None,
) -> tuple[str, str]:
    """(title, reason) in the student's language, English when the language is unknown. A locked
    item's reason says which product includes it."""
    title, reason = _TEXT[reason_code].get(language, _TEXT[reason_code]["en"])
    text = reason.format(**facts)
    if product_title:
        text += _UNLOCK.get(language, _UNLOCK["en"]).format(product_title=product_title)
    return title.format(**facts), text
