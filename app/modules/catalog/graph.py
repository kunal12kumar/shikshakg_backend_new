"""The topic prerequisite graph: pure functions over `(prerequisite, topic)` edges.

An edge `(a, b)` means "learn `a` before `b`". Nodes are opaque strings, so the functions are
trivial to test and know nothing about the database. The graph must stay acyclic; `find_cycle`
and `would_create_cycle` are what the admin endpoint uses to refuse an edit that would break that,
and every other function assumes (and `topological_order` checks) that no cycle exists.
"""

import heapq
from collections import defaultdict, deque
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal

Edge = tuple[str, str]  # (prerequisite, topic)


class CycleError(ValueError):
    """The edges contain a cycle; `path` lists the nodes around it, first node repeated last."""

    def __init__(self, path: list[str]) -> None:
        super().__init__(" -> ".join(path))
        self.path = path


def _prerequisites(edges: Iterable[Edge]) -> dict[str, set[str]]:
    result: dict[str, set[str]] = defaultdict(set)
    for prerequisite, topic in edges:
        result[topic].add(prerequisite)
    return result


def find_cycle(edges: Iterable[Edge]) -> list[str] | None:
    """A cycle as a path of nodes (first repeated last), or None if the graph is acyclic.
    Iterative, so a long chain cannot overflow the stack; deterministic (sorted visiting)."""
    adjacency: dict[str, list[str]] = defaultdict(list)
    nodes: set[str] = set()
    for prerequisite, topic in edges:
        adjacency[prerequisite].append(topic)  # follow "unlocks" direction
        nodes.update((prerequisite, topic))
    for targets in adjacency.values():
        targets.sort()
    state: dict[str, int] = {}  # 1 = on the current path, 2 = finished
    for root in sorted(nodes):
        if state.get(root):
            continue
        path = [root]
        iterators = [iter(adjacency[root])]
        state[root] = 1
        while iterators:
            for nxt in iterators[-1]:
                if state.get(nxt) == 1:
                    return [*path[path.index(nxt) :], nxt]
                if not state.get(nxt):
                    state[nxt] = 1
                    path.append(nxt)
                    iterators.append(iter(adjacency[nxt]))
                    break
            else:
                state[path.pop()] = 2
                iterators.pop()
    return None


def would_create_cycle(existing: Collection[Edge], added: Collection[Edge]) -> list[str] | None:
    """The cycle the new edges would close, or None if the graph stays acyclic."""
    for prerequisite, topic in added:
        if prerequisite == topic:
            return [topic, topic]
    return find_cycle([*existing, *added])


def topological_order(nodes: Collection[str], edges: Iterable[Edge]) -> list[str]:
    """Every node, prerequisites before the topics that need them. Among the nodes that are ready
    at any moment the smallest (alphabetically) goes first, so a topic comes right after its last
    prerequisite rather than behind every unrelated ready topic, and the order is stable. Callers
    that want a different tie-break prefix their labels (the study planner ranks by priority).
    Edges with an endpoint outside `nodes` are ignored. Raises `CycleError`."""
    members = set(nodes)
    inside = [(a, b) for a, b in edges if a in members and b in members]
    indegree = dict.fromkeys(members, 0)
    unlocks: dict[str, list[str]] = defaultdict(list)
    for prerequisite, topic in set(inside):
        indegree[topic] += 1
        unlocks[prerequisite].append(topic)
    ready = [n for n, d in indegree.items() if d == 0]
    heapq.heapify(ready)
    order: list[str] = []
    while ready:
        node = heapq.heappop(ready)
        order.append(node)
        for nxt in unlocks[node]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                heapq.heappush(ready, nxt)
    if len(order) != len(members):
        cycle = find_cycle(inside)
        raise CycleError(cycle or sorted(members - set(order)))
    return order


def prerequisite_index(edges: Iterable[Edge]) -> dict[str, set[str]]:
    """topic -> its direct prerequisites. Build it once when asking about many topics."""
    return dict(_prerequisites(edges))


def depths_from_index(topic: str, needs: Mapping[str, set[str]]) -> dict[str, int]:
    """Every direct and indirect prerequisite of `topic` with its distance (1 = direct), found
    breadth-first, so a prerequisite reachable two ways gets its shortest distance."""
    depths: dict[str, int] = {}
    queue = deque([(topic, 0)])
    seen = {topic}
    while queue:
        node, depth = queue.popleft()
        for prerequisite in sorted(needs.get(node, ())):
            if prerequisite in seen:
                continue
            seen.add(prerequisite)
            depths[prerequisite] = depth + 1
            queue.append((prerequisite, depth + 1))
    return depths


def prerequisite_depths(topic: str, edges: Iterable[Edge]) -> dict[str, int]:
    """`depths_from_index` for callers that ask about a single topic."""
    return depths_from_index(topic, prerequisite_index(edges))


@dataclass(frozen=True, slots=True)
class FoundationGap:
    topic: str
    depth: int  # 1 = a direct prerequisite
    mastery_pct: Decimal | None  # None: never practised


def gaps_from_index(
    topic: str,
    needs: Mapping[str, set[str]],
    mastery_pct: Mapping[str, Decimal | None],
    *,
    weak_below: Decimal = Decimal(60),
) -> list[FoundationGap]:
    """The prerequisites of `topic`, at any depth, that are themselves weak or never practised,
    deepest foundation first (then weakest, then id). Learning these first is what makes the
    topic itself learnable. A prerequisite missing from `mastery_pct` counts as never practised."""
    gaps = []
    for prerequisite, depth in depths_from_index(topic, needs).items():
        value = mastery_pct.get(prerequisite)
        if value is None or value < weak_below:
            gaps.append(FoundationGap(prerequisite, depth, value))
    gaps.sort(
        key=lambda g: (
            -g.depth,
            g.mastery_pct if g.mastery_pct is not None else Decimal(-1),
            g.topic,
        )
    )
    return gaps


def foundation_gaps(
    topic: str,
    edges: Iterable[Edge],
    mastery_pct: Mapping[str, Decimal | None],
    *,
    weak_below: Decimal = Decimal(60),
) -> list[FoundationGap]:
    """`gaps_from_index` for callers that ask about a single topic."""
    return gaps_from_index(topic, prerequisite_index(edges), mastery_pct, weak_below=weak_below)
