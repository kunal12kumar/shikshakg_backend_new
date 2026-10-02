"""9.3 refinements to adaptive practice: foundations first, measured difficulty, suspicious last."""

import random
import uuid
from decimal import Decimal

import pytest

from app.modules.analytics.adaptive_plan import (
    FOUNDATION_SHARE,
    MAX_FOUNDATION_TOPICS,
    PoolItem,
    TopicInput,
    TopicPlan,
    effective_difficulty,
    order_pool,
    plan_topics,
    with_foundations,
)


def uid(n: int) -> uuid.UUID:
    return uuid.UUID(int=n)


def topic(n: int, mastery: str, weight: str | None = None) -> TopicInput:
    return TopicInput(uid(n), Decimal(mastery), Decimal(weight) if weight else None)


def plan_of(n: int, mastery: str, allocated: int) -> TopicPlan:
    plans = plan_topics(allocated, [topic(n, mastery)])
    return plans[0]


# ── measured difficulty ──────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("authored", "rate", "expected"),
    [
        ("hard", None, "hard"),  # not enough students yet: the author's label stands
        ("easy", None, "easy"),
        ("easy", "0.70", "easy"),  # at the line counts as easy
        ("hard", "0.95", "easy"),  # measured overrides a wrong label
        ("easy", "0.39", "hard"),
        ("easy", "0.40", "medium"),  # 0.40 is not below the hard line
        ("medium", "0.69", "medium"),
    ],
)
def test_measured_difficulty_overrides_the_label_once_it_exists(
    authored: str, rate: str | None, expected: str
) -> None:
    assert effective_difficulty(authored, None if rate is None else Decimal(rate)) == expected


def item(n: int, authored: str, rate: str | None = None, suspicious: bool = False) -> PoolItem:
    return PoolItem(uid(n), authored, None if rate is None else Decimal(rate), suspicious, n)


def test_the_pool_is_ordered_by_nearness_to_the_target_using_measured_difficulty() -> None:
    items = [
        item(1, "easy", "0.20"),  # measured hard
        item(2, "medium", "0.30"),  # measured hard
        item(3, "hard", "0.90"),  # authored hard, measured easy
        item(4, "easy"),  # no measurement: easy
        item(5, "medium"),  # no measurement: medium
    ]
    assert order_pool(items, "hard") == [uid(1), uid(2), uid(5), uid(3), uid(4)]
    assert order_pool(items, "easy") == [uid(3), uid(4), uid(5), uid(1), uid(2)]


def test_suspicious_questions_go_last_whatever_their_difficulty() -> None:
    items = [item(1, "hard", "0.05", suspicious=True), item(2, "easy"), item(3, "medium")]
    assert order_pool(items, "hard") == [uid(3), uid(2), uid(1)]


def test_ties_keep_the_helpers_order_and_the_function_is_deterministic() -> None:
    items = [item(n, "medium") for n in (5, 3, 9, 1)]
    positioned = [
        PoolItem(i.question_id, "medium", None, False, pos) for pos, i in enumerate(items)
    ]
    shuffled = positioned[:]
    random.Random(2).shuffle(shuffled)
    assert (
        order_pool(positioned, "medium")
        == order_pool(shuffled, "medium")
        == [i.question_id for i in items]
    )


# ── foundations first ────────────────────────────────────────────────────────────────────────

EDGE = [(uid(1), uid(2))]  # topic 1 is a prerequisite of topic 2


def test_a_weak_topic_hands_30_percent_of_its_places_to_its_weak_foundation() -> None:
    topics = [topic(1, "20"), topic(2, "10")]
    plans = [plan_of(2, "10", 10)]
    moved, boosted = with_foundations(plans, topics, EDGE)
    by_id = {p.topic_id: p for p in moved}
    assert by_id[uid(2)].allocated == 7
    assert by_id[uid(1)].allocated == 3  # 30 % of 10
    assert boosted == {uid(1): uid(2)}
    assert sum(p.allocated for p in moved) == 10  # the total never changes
    assert [p.topic_id for p in moved] == [uid(2), uid(1)]  # the original first, foundations after
    assert by_id[uid(1)].level == "easy"
    assert by_id[uid(1)].target_difficulty == "medium"


def test_an_unpractised_foundation_counts_and_one_already_planned_gains_the_places() -> None:
    topics = [topic(1, "50"), topic(2, "10")]
    plans = [plan_of(2, "10", 10), plan_of(1, "50", 4)]
    moved, _ = with_foundations(plans, topics, EDGE)
    by_id = {p.topic_id: p for p in moved}
    assert by_id[uid(1)].allocated == 7  # 4 + 3, not a duplicate entry
    assert len(moved) == 2


@pytest.mark.parametrize(
    ("allocated", "stays", "moves"), [(2, 1, 1), (3, 2, 1), (4, 3, 1), (7, 5, 2)]
)
def test_at_least_one_place_moves_and_the_topic_keeps_at_least_one(
    allocated: int, stays: int, moves: int
) -> None:
    topics = [topic(1, "20"), topic(2, "10")]
    moved, _ = with_foundations([plan_of(2, "10", allocated)], topics, EDGE)
    by_id = {p.topic_id: p for p in moved}
    assert (by_id[uid(2)].allocated, by_id[uid(1)].allocated) == (stays, moves)


def test_a_single_place_is_never_moved() -> None:
    topics = [topic(1, "20"), topic(2, "10")]
    moved, boosted = with_foundations([plan_of(2, "10", 1)], topics, EDGE)
    assert [p.allocated for p in moved] == [1]
    assert boosted == {}


def test_strong_topics_and_strong_foundations_are_left_alone() -> None:
    strong_topic = [topic(1, "20"), topic(2, "75")]
    assert with_foundations([plan_of(2, "75", 10)], strong_topic, EDGE)[1] == {}
    strong_foundation = [topic(1, "80"), topic(2, "10")]
    plans = [plan_of(2, "10", 10)]
    moved, boosted = with_foundations(plans, strong_foundation, EDGE)
    assert moved == plans
    assert boosted == {}


def test_no_prerequisites_or_unknown_ones_change_nothing() -> None:
    plans = [plan_of(2, "10", 10)]
    assert with_foundations(plans, [topic(2, "10")], [])[0] == plans
    assert (
        with_foundations(plans, [topic(2, "10")], EDGE)[0] == plans
    )  # topic 1 is not a known topic


def test_at_most_two_foundations_get_places_the_deepest_first() -> None:
    # 1 -> 2 -> 3 -> 4, so topic 4 needs 3 (depth 1), 2 (depth 2) and 1 (depth 3)
    chain = [(uid(1), uid(2)), (uid(2), uid(3)), (uid(3), uid(4))]
    topics = [topic(n, "20") for n in (1, 2, 3)] + [topic(4, "10")]
    moved, boosted = with_foundations([plan_of(4, "10", 10)], topics, chain)
    given = {p.topic_id for p in moved if p.topic_id != uid(4) and p.allocated}
    assert len(given) == MAX_FOUNDATION_TOPICS == 2
    assert given == {uid(1), uid(2)}  # the deepest two
    assert set(boosted) == given
    assert sum(p.allocated for p in moved) == 10


def test_the_share_and_the_total_hold_for_many_sizes() -> None:
    topics = [topic(1, "20"), topic(2, "10")]
    for allocated in range(2, 40):
        moved, _ = with_foundations([plan_of(2, "10", allocated)], topics, EDGE)
        by_id = {p.topic_id: p for p in moved}
        assert sum(p.allocated for p in moved) == allocated
        assert by_id[uid(2)].allocated >= 1
        assert by_id[uid(1)].allocated == min(
            max(1, int(allocated * FOUNDATION_SHARE)), allocated - 1
        )
