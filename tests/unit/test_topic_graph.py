"""The prerequisite graph: cycles, ordering, depths and foundation gaps (pure, no database)."""

import random
from decimal import Decimal
from itertools import pairwise

import pytest

from app.modules.catalog.graph import (
    CycleError,
    find_cycle,
    foundation_gaps,
    prerequisite_depths,
    topological_order,
    would_create_cycle,
)

# (prerequisite, topic): "arithmetic" before "algebra" before "geometry"
CHAIN = [("arithmetic", "algebra"), ("algebra", "geometry")]


def test_a_chain_and_a_diamond_are_acyclic() -> None:
    assert find_cycle(CHAIN) is None
    diamond = [("a", "b"), ("a", "c"), ("b", "d"), ("c", "d")]
    assert find_cycle(diamond) is None


@pytest.mark.parametrize(
    "edges",
    [
        [("a", "b"), ("b", "a")],
        [("a", "b"), ("b", "c"), ("c", "a")],
        [("a", "a")],
        [("x", "a"), ("a", "b"), ("b", "c"), ("c", "b")],  # a cycle not at the start
    ],
)
def test_cycles_are_found_and_reported_as_a_closed_path(edges: list[tuple[str, str]]) -> None:
    cycle = find_cycle(edges)
    assert cycle is not None
    assert cycle[0] == cycle[-1]
    assert len(cycle) >= 2
    pairs = set(edges)
    # every step of the reported path is a real edge, followed in the "unlocks" direction
    assert all((a, b) in pairs for a, b in pairwise(cycle))


def test_a_very_long_chain_does_not_overflow_the_stack() -> None:
    edges = [(f"n{i:05d}", f"n{i + 1:05d}") for i in range(5000)]
    assert find_cycle(edges) is None
    assert find_cycle([*edges, ("n05000", "n00000")]) is not None


def test_would_create_cycle_looks_at_the_graph_with_the_new_edges() -> None:
    assert would_create_cycle(CHAIN, [("arithmetic", "geometry")]) is None  # redundant, fine
    closing = would_create_cycle(CHAIN, [("geometry", "arithmetic")])
    assert closing is not None
    assert would_create_cycle([], [("a", "a")]) == ["a", "a"]  # a topic cannot need itself


def test_topological_order_puts_prerequisites_first_and_is_stable() -> None:
    order = topological_order(["geometry", "algebra", "arithmetic", "history"], CHAIN)
    assert order.index("arithmetic") < order.index("algebra") < order.index("geometry")
    # smallest ready node first: a topic follows its prerequisite as soon as it is released
    assert order == ["arithmetic", "algebra", "geometry", "history"]
    assert topological_order(["geometry", "algebra", "arithmetic", "history"], CHAIN) == order


def test_edges_to_nodes_outside_the_set_are_ignored() -> None:
    assert topological_order(["algebra", "geometry"], CHAIN) == ["algebra", "geometry"]


def test_a_cycle_makes_ordering_fail_with_the_path() -> None:
    with pytest.raises(CycleError) as raised:
        topological_order(["a", "b"], [("a", "b"), ("b", "a")])
    assert raised.value.path[0] == raised.value.path[-1]


def test_random_acyclic_graphs_are_ordered_correctly() -> None:
    rng = random.Random(11)
    for _ in range(50):
        nodes = [f"t{i:02d}" for i in range(30)]
        hidden = nodes[:]
        rng.shuffle(hidden)  # an edge only goes forward in a hidden order: always acyclic
        edges = {
            (hidden[i], hidden[j])
            for i in range(30)
            for j in range(i + 1, 30)
            if rng.random() < 0.08
        }
        assert find_cycle(edges) is None
        position = {n: i for i, n in enumerate(topological_order(nodes, edges))}
        assert all(position[a] < position[b] for a, b in edges)


def test_depths_are_shortest_distances_and_exclude_the_topic_itself() -> None:
    edges = [("a", "b"), ("b", "c"), ("a", "c"), ("z", "a")]
    assert prerequisite_depths("c", edges) == {"b": 1, "a": 1, "z": 2}  # a is direct AND via b
    assert prerequisite_depths("z", edges) == {}


def test_foundation_gaps_are_the_weak_or_unpractised_prerequisites_deepest_first() -> None:
    edges = [("number", "algebra"), ("algebra", "calculus"), ("trig", "calculus")]
    mastery = {"number": Decimal("30"), "algebra": Decimal("55"), "trig": Decimal("90")}
    gaps = foundation_gaps("calculus", edges, mastery)
    assert [(g.topic, g.depth) for g in gaps] == [("number", 2), ("algebra", 1)]  # trig is strong
    assert gaps[0].mastery_pct == Decimal("30")


def test_an_unpractised_prerequisite_is_a_gap_and_the_line_is_not_weak() -> None:
    edges = [("a", "t"), ("b", "t")]
    gaps = foundation_gaps("t", edges, {"a": Decimal("60"), "b": None})
    assert [(g.topic, g.mastery_pct) for g in gaps] == [("b", None)]  # 60 is not below 60
    assert [g.topic for g in foundation_gaps("t", edges, {})] == ["a", "b"]  # unknown = unpractised


def test_a_topic_with_no_prerequisites_has_no_gaps() -> None:
    assert foundation_gaps("a", [("a", "b")], {}) == []


def test_a_released_topic_is_not_queued_behind_every_unrelated_ready_topic() -> None:
    # "a2" needs "a1"; fifty unrelated topics are ready from the start. a2 must come straight
    # after a1 (the smallest ready node), not after all fifty.
    others = [f"m{i:02d}" for i in range(50)]
    order = topological_order(["a1", "a2", *others], [("a1", "a2")])
    assert order[:2] == ["a1", "a2"]
    assert sorted(order) == sorted(["a1", "a2", *others])


def test_labels_decide_the_tie_break_among_ready_topics() -> None:
    # how the study planner ranks: lower label = higher priority; the prerequisite chain still holds
    labels = {"00|b": 0, "01|a": 1, "02|c": 2}
    order = topological_order(list(labels), [("02|c", "00|b")])  # b needs c
    assert order == ["01|a", "02|c", "00|b"]


def test_the_prebuilt_index_gives_exactly_the_same_answers_as_the_per_call_functions() -> None:
    from app.modules.catalog.graph import depths_from_index, gaps_from_index, prerequisite_index

    rng = random.Random(3)
    nodes = [f"t{i:02d}" for i in range(40)]
    hidden = nodes[:]
    rng.shuffle(hidden)
    edges = {
        (hidden[i], hidden[j]) for i in range(40) for j in range(i + 1, 40) if rng.random() < 0.07
    }
    mastery = {n: (None if rng.random() < 0.3 else Decimal(rng.randint(0, 100))) for n in nodes}
    index = prerequisite_index(edges)
    for node in nodes:
        assert depths_from_index(node, index) == prerequisite_depths(node, edges)
        assert gaps_from_index(node, index, mastery) == foundation_gaps(node, edges, mastery)
