"""The arithmetic of an adaptive test: priorities, levels, allocation and revision slots."""

import uuid
from decimal import Decimal

import pytest

from app.modules.analytics.adaptive_plan import (
    MAX_TOPICS,
    TopicInput,
    allocate,
    current_level,
    difficulty_distance,
    due_slots,
    plan_topics,
    priorities,
    target_difficulty,
)


def topic(n: int, mastery: int, weight: str | None = None) -> TopicInput:
    return TopicInput(uuid.UUID(int=n), Decimal(mastery), Decimal(weight) if weight else None)


@pytest.mark.parametrize(
    ("mastery", "level", "target"),
    [
        (0, "easy", "medium"),
        (39, "easy", "medium"),
        (40, "medium", "hard"),
        (69, "medium", "hard"),
        (70, "hard", "hard"),
        (100, "hard", "hard"),
    ],
)
def test_the_target_is_one_step_above_the_current_level_capped_at_hard(
    mastery: int, level: str, target: str
) -> None:
    assert current_level(Decimal(mastery)) == level
    assert target_difficulty(level) == target


def test_difficulty_distance_prefers_the_target_then_neighbours() -> None:
    assert [difficulty_distance(d, "medium") for d in ("medium", "easy", "hard")] == [0, 1, 1]
    assert difficulty_distance("hard", "easy") == 2
    assert difficulty_distance("weird", "easy") > 2


def test_weak_topics_outrank_strong_ones() -> None:
    p = priorities([topic(1, 20), topic(2, 90)])
    assert p[uuid.UUID(int=1)] > p[uuid.UUID(int=2)]


def test_an_exam_weight_can_lift_a_slightly_stronger_topic_above_a_weaker_one() -> None:
    # Mastery 40 with weight 30 beats mastery 20 with weight 5 once weights are relative.
    p = priorities([topic(1, 20, "5"), topic(2, 40, "30")])
    assert p[uuid.UUID(int=2)] > p[uuid.UUID(int=1)]


def test_topics_without_a_weight_count_as_average_and_all_unweighted_is_pure_weakness() -> None:
    mixed = priorities([topic(1, 50, "10"), topic(2, 50, "30"), topic(3, 50)])
    assert mixed[uuid.UUID(int=3)] == priorities([topic(9, 50)])[uuid.UUID(int=9)]  # weight 1
    flat = priorities([topic(1, 20), topic(2, 60)])
    assert flat[uuid.UUID(int=1)] == Decimal("0.8000")
    assert flat[uuid.UUID(int=2)] == Decimal("0.4000")


@pytest.mark.parametrize("total", [1, 2, 7, 20, 99])
def test_allocation_always_adds_up_and_is_proportional(total: int) -> None:
    weights = {
        uuid.UUID(int=1): Decimal("0.8"),
        uuid.UUID(int=2): Decimal("0.5"),
        uuid.UUID(int=3): Decimal("0.1"),
    }
    counts = allocate(total, weights)
    assert sum(counts.values()) == total
    ordered = [counts.get(uuid.UUID(int=i), 0) for i in (1, 2, 3)]
    assert ordered == sorted(ordered, reverse=True)


def test_allocation_is_deterministic_and_splits_all_zero_weights_evenly() -> None:
    zero = {uuid.UUID(int=i): Decimal(0) for i in (1, 2, 3)}
    assert allocate(6, zero) == {uuid.UUID(int=i): 2 for i in (1, 2, 3)}
    tied = {uuid.UUID(int=i): Decimal(1) for i in (1, 2, 3)}
    assert allocate(2, tied) == allocate(2, dict(reversed(list(tied.items()))))


def test_allocation_of_nothing_is_empty() -> None:
    assert allocate(0, {uuid.UUID(int=1): Decimal(1)}) == {}
    assert allocate(5, {}) == {}


def test_the_plan_keeps_only_the_top_topics_and_fills_the_request() -> None:
    topics = [topic(n, 10 + n * 5) for n in range(1, 11)]  # topic 1 is the weakest
    plans = plan_topics(12, topics)
    assert len(plans) == MAX_TOPICS
    assert sum(p.allocated for p in plans) == 12
    assert plans[0].topic_id == uuid.UUID(int=1)
    assert plans[0].level == "easy"
    assert plans[0].target_difficulty == "medium"


def test_nothing_to_plan() -> None:
    assert plan_topics(0, [topic(1, 10)]) == []
    assert plan_topics(5, []) == []


@pytest.mark.parametrize(
    ("total", "due", "slots"),
    [(10, 0, 0), (10, 2, 2), (10, 9, 3), (3, 5, 1), (1, 5, 0), (0, 5, 0), (20, 6, 6), (20, 7, 6)],
)
def test_overdue_mistakes_take_at_most_30_percent_of_a_test(
    total: int, due: int, slots: int
) -> None:
    assert due_slots(total, due) == slots
