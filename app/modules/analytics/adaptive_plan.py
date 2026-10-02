"""The arithmetic of an adaptive practice test (plan §12, AI_ADAPTIVE): which topics, how many
questions each, and how hard. Pure functions, no database, so every rule is unit-tested.

* Priority of a topic = (1 - mastery) x relative exam weight. A weak topic the exam cares about
  comes first; a mastered one barely registers. A topic never practised sits at the 50 % prior, so
  untouched syllabus areas are visible but do not outrank a topic the student is demonstrably bad at.
* Difficulty is one step above the student's current level in the topic (easy -> medium ->
  hard), the "stretch" the plan asks for. It is a preference, not a filter: the pool is ordered by
  closeness to the target, so a topic with no medium questions still gets filled.
* Slots are split by largest remainder, so the counts always add up to the request.
"""

import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Final

from app.modules.catalog import graph

ALGORITHM_VERSION: Final = 1
DIFFICULTY_ORDER: Final = ("easy", "medium", "hard")
DUE_SHARE: Final = 0.3  # at most this share of a test is overdue mistakes (revision)
MAX_TOPICS: Final = 5  # spread over this many topics at most, so the test stays focused
EASY_BELOW: Final = Decimal(40)
MEDIUM_BELOW: Final = Decimal(70)


@dataclass(frozen=True, slots=True)
class TopicInput:
    topic_id: uuid.UUID
    mastery_pct: Decimal  # 0-100
    weightage: Decimal | None  # the exam's weight for the topic; None when staff set none


@dataclass(frozen=True, slots=True)
class TopicPlan:
    topic_id: uuid.UUID
    mastery_pct: Decimal
    weightage: Decimal | None
    priority: Decimal
    level: str
    target_difficulty: str
    allocated: int


def current_level(mastery_pct: Decimal) -> str:
    if mastery_pct < EASY_BELOW:
        return "easy"
    return "medium" if mastery_pct < MEDIUM_BELOW else "hard"


def target_difficulty(level: str) -> str:
    """One step up, capped at hard."""
    index = DIFFICULTY_ORDER.index(level)
    return DIFFICULTY_ORDER[min(index + 1, len(DIFFICULTY_ORDER) - 1)]


def difficulty_distance(difficulty: str, target: str) -> int:
    """0 for the target, 1 for the next level either way. Unknown values sort last."""
    if difficulty not in DIFFICULTY_ORDER:
        return len(DIFFICULTY_ORDER)
    return abs(DIFFICULTY_ORDER.index(difficulty) - DIFFICULTY_ORDER.index(target))


def priorities(topics: Sequence[TopicInput]) -> dict[uuid.UUID, Decimal]:
    """(1 - mastery) x weight / mean weight. Topics with no weight count as average."""
    known = [t.weightage for t in topics if t.weightage is not None and t.weightage > 0]
    mean = (sum(known, Decimal(0)) / len(known)) if known else Decimal(1)
    result: dict[uuid.UUID, Decimal] = {}
    for t in topics:
        weight = (
            t.weightage / mean
            if t.weightage is not None and t.weightage > 0 and known
            else Decimal(1)
        )
        result[t.topic_id] = ((Decimal(100) - t.mastery_pct) / Decimal(100) * weight).quantize(
            Decimal("0.0001")
        )
    return result


def allocate(total: int, weights: Mapping[uuid.UUID, Decimal]) -> dict[uuid.UUID, int]:
    """Largest-remainder split of `total` over the keys in proportion to their weights. All-zero
    weights split evenly. Ties break on the key so the result is deterministic."""
    if total <= 0 or not weights:
        return {}
    keys = sorted(weights, key=lambda k: (-weights[k], str(k)))
    mass = sum(weights.values())
    shares = {
        k: (Decimal(total) / len(keys)) if mass == 0 else Decimal(total) * weights[k] / mass
        for k in keys
    }
    counts = {k: int(shares[k]) for k in keys}
    leftover = total - sum(counts.values())
    for key in sorted(keys, key=lambda k: (-(shares[k] - counts[k]), keys.index(k)))[:leftover]:
        counts[key] += 1
    return {k: n for k, n in counts.items() if n > 0}


def plan_topics(total: int, topics: Sequence[TopicInput]) -> list[TopicPlan]:
    """The top `MAX_TOPICS` topics by priority with their slots, highest priority first."""
    if total <= 0 or not topics:
        return []
    scored = priorities(topics)
    by_id = {t.topic_id: t for t in topics}
    ranked = sorted(scored, key=lambda k: (-scored[k], str(k)))[:MAX_TOPICS]
    counts = allocate(total, {k: scored[k] for k in ranked})
    plans = []
    for topic_id in ranked:
        topic = by_id[topic_id]
        level = current_level(topic.mastery_pct)
        plans.append(
            TopicPlan(
                topic_id=topic_id,
                mastery_pct=topic.mastery_pct,
                weightage=topic.weightage,
                priority=scored[topic_id],
                level=level,
                target_difficulty=target_difficulty(level),
                allocated=counts.get(topic_id, 0),
            )
        )
    return plans


def due_slots(total: int, due_available: int) -> int:
    """How many places overdue mistakes may take: up to 30 % of the test, rounded down, but at
    least one when any are due and the test has room for more than one question."""
    if total <= 0 or due_available <= 0:
        return 0
    cap = int(total * DUE_SHARE)
    if cap == 0 and total > 1:
        cap = 1
    return min(cap, due_available)


# ── 9.3 refinements: foundations first, measured difficulty ──────────────────────────────────

FOUNDATION_SHARE: Final = Decimal("0.3")  # of a weak topic's places that go to its foundations
MAX_FOUNDATION_TOPICS: Final = 2  # foundations helped per weak topic
MEASURED_EASY_FROM: Final = Decimal("0.70")  # a correct rate at or above this reads as easy
MEASURED_HARD_BELOW: Final = Decimal("0.40")  # and below this as hard


def effective_difficulty(authored: str, correct_rate: Decimal | None) -> str:
    """The difficulty to plan with: what students actually achieved once enough have answered
    (`correct_rate` is None before that), otherwise the label the author gave."""
    if correct_rate is None:
        return authored
    if correct_rate >= MEASURED_EASY_FROM:
        return "easy"
    if correct_rate < MEASURED_HARD_BELOW:
        return "hard"
    return "medium"


@dataclass(frozen=True, slots=True)
class PoolItem:
    question_id: uuid.UUID
    authored_difficulty: str
    correct_rate: Decimal | None  # None until enough students have answered
    suspicious: bool  # almost nobody gets it right: the key may be wrong
    position: int  # the order the pool helpers produced (a stable, shuffled order)


def order_pool(items: Sequence[PoolItem], target: str) -> list[uuid.UUID]:
    """Questions in the order to use them: suspicious ones last, then nearest the target
    difficulty (measured when known, authored otherwise), then the helpers' own order."""
    return [
        item.question_id
        for item in sorted(
            items,
            key=lambda i: (
                i.suspicious,
                difficulty_distance(
                    effective_difficulty(i.authored_difficulty, i.correct_rate), target
                ),
                i.position,
            ),
        )
    ]


def with_foundations(
    plans: Sequence[TopicPlan],
    topics: Sequence[TopicInput],
    edges: Iterable[tuple[uuid.UUID, uuid.UUID]],
    *,
    weak_below: Decimal = Decimal(60),
) -> tuple[list[TopicPlan], dict[uuid.UUID, uuid.UUID]]:
    """Move some of each weak topic's places to its weak or untouched prerequisites.

    For every planned topic that is weak and has at least two places, 30 % of them (at least
    one, always leaving the topic one) go to its deepest foundation gaps, up to two. A gap that
    is already planned gains the places; one that is not is added to the plan. Returns the new
    plans (original order, new foundation topics appended) and which topic each foundation was
    added or boosted for."""
    by_id = {t.topic_id: t for t in topics}
    mastery = {str(t.topic_id): t.mastery_pct for t in topics}
    needs = graph.prerequisite_index((str(a), str(b)) for a, b in edges)  # once, not per topic
    priority = priorities(topics)
    result: dict[uuid.UUID, TopicPlan] = {p.topic_id: p for p in plans}
    order = [p.topic_id for p in plans]
    boosted: dict[uuid.UUID, uuid.UUID] = {}
    for p in sorted(plans, key=lambda p: (-p.priority, str(p.topic_id))):
        current = result[p.topic_id]
        if current.mastery_pct >= weak_below or current.allocated < 2:
            continue
        gaps = [
            uuid.UUID(g.topic)
            for g in graph.gaps_from_index(str(p.topic_id), needs, mastery, weak_below=weak_below)
            if uuid.UUID(g.topic) in by_id
        ][:MAX_FOUNDATION_TOPICS]
        if not gaps:
            continue
        move = min(max(1, int(current.allocated * FOUNDATION_SHARE)), current.allocated - 1)
        result[p.topic_id] = replace(current, allocated=current.allocated - move)
        for gap, n in allocate(move, dict.fromkeys(gaps, Decimal(1))).items():
            existing = result.get(gap)
            if existing is not None:
                result[gap] = replace(existing, allocated=existing.allocated + n)
            else:
                source = by_id[gap]
                level = current_level(source.mastery_pct)
                result[gap] = TopicPlan(
                    topic_id=gap,
                    mastery_pct=source.mastery_pct,
                    weightage=source.weightage,
                    priority=priority[gap],
                    level=level,
                    target_difficulty=target_difficulty(level),
                    allocated=n,
                )
                order.append(gap)
            boosted.setdefault(gap, p.topic_id)
    return [result[i] for i in order], boosted
