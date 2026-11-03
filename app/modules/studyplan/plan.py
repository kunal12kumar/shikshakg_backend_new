"""The study-plan builder: a pure, deterministic function from an inputs document to a day-by-day
schedule. No database, no clock: the start date is part of the inputs. The stored inputs and
parameters re-derive the stored plan exactly (a verify endpoint and a test do this).

Shape of a plan:

* The days between the start date and the exam are split into a **study phase**, then a short
  **final phase** (only when there are at least 8 days and the plan reaches the exam) that
  alternates mock tests and revision and ends on a revision day.
* In the study phase, a daily slice goes to revising open mistakes (when there are any), a mock
  test takes one day a week on longer plans, and the remaining minutes are shared over topics.
* **Topics** are the exam's syllabus topics that are not already strong, weighted by
  (1 - mastery) x the exam's weight for the topic. A weak topic whose prerequisites are weak or
  untouched pulls those prerequisites in, at its own priority, so foundations are learned first.
  Time is split in 5-minute units by largest remainder; if a topic would get less than 30 minutes
  the lowest-priority topics are dropped and reported. Topics are scheduled prerequisites first,
  highest priority first among equals.
* Each topic gets "learn" time (40 % when mastery is under 40 % or unknown, 20 % under 60 %, none
  above) and the rest as "practice".

It is a schedule of suggestions built from the student's own numbers, not a promise about the exam.
"""

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Final

from app.modules.analytics import adaptive_plan
from app.modules.catalog import graph

ALGORITHM_VERSION: Final = 1
_ZERO = Decimal(0)


@dataclass(frozen=True, slots=True)
class PlanParams:
    horizon_days: int = 90
    revision_share: Decimal = Decimal("0.15")
    revision_cap_minutes: int = 15
    tail_needs_days: int = 8
    tail_share: Decimal = Decimal("0.15")
    tail_min_days: int = 2
    tail_max_days: int = 7
    mock_every_days: int = 7
    mock_min_plan_days: int = 14
    strong_from_pct: Decimal = Decimal(85)
    weak_below_pct: Decimal = Decimal(60)
    low_below_pct: Decimal = Decimal(40)
    learn_share_low: Decimal = Decimal("0.4")
    learn_share_mid: Decimal = Decimal("0.2")
    min_topic_minutes: int = 30
    min_chunk_minutes: int = 15
    unit_minutes: int = 5
    unpractised_mastery_pct: Decimal = Decimal(50)

    def to_json(self) -> dict[str, Any]:
        return {
            k: (str(v) if isinstance(v, Decimal) else v)
            for k, v in {
                "horizon_days": self.horizon_days,
                "revision_share": self.revision_share,
                "revision_cap_minutes": self.revision_cap_minutes,
                "tail_needs_days": self.tail_needs_days,
                "tail_share": self.tail_share,
                "tail_min_days": self.tail_min_days,
                "tail_max_days": self.tail_max_days,
                "mock_every_days": self.mock_every_days,
                "mock_min_plan_days": self.mock_min_plan_days,
                "strong_from_pct": self.strong_from_pct,
                "weak_below_pct": self.weak_below_pct,
                "low_below_pct": self.low_below_pct,
                "learn_share_low": self.learn_share_low,
                "learn_share_mid": self.learn_share_mid,
                "min_topic_minutes": self.min_topic_minutes,
                "min_chunk_minutes": self.min_chunk_minutes,
                "unit_minutes": self.unit_minutes,
                "unpractised_mastery_pct": self.unpractised_mastery_pct,
            }.items()
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "PlanParams":
        defaults = cls()
        values: dict[str, Any] = {}
        for name in data:
            default = getattr(defaults, name)
            values[name] = Decimal(data[name]) if isinstance(default, Decimal) else int(data[name])
        return cls(**values)


@dataclass(frozen=True, slots=True)
class TopicIn:
    topic_id: str  # a UUID string
    weight: Decimal
    mastery_pct: Decimal | None  # None: never practised


@dataclass(frozen=True, slots=True)
class PlanInputs:
    start_date: str  # ISO date, the first day of the plan
    exam_date: str  # ISO date; the exam day itself is not planned
    daily_minutes: int
    topics: tuple[TopicIn, ...]
    edges: tuple[tuple[str, str], ...]  # (prerequisite, topic)
    open_mistakes: int

    def to_json(self) -> dict[str, Any]:
        return {
            "start_date": self.start_date,
            "exam_date": self.exam_date,
            "daily_minutes": self.daily_minutes,
            "topics": [
                {
                    "topic_id": t.topic_id,
                    "weight": str(t.weight),
                    "mastery_pct": None if t.mastery_pct is None else str(t.mastery_pct),
                }
                for t in self.topics
            ],
            "edges": [list(e) for e in self.edges],
            "open_mistakes": self.open_mistakes,
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "PlanInputs":
        return cls(
            start_date=data["start_date"],
            exam_date=data["exam_date"],
            daily_minutes=int(data["daily_minutes"]),
            topics=tuple(
                TopicIn(
                    t["topic_id"],
                    Decimal(t["weight"]),
                    None if t["mastery_pct"] is None else Decimal(t["mastery_pct"]),
                )
                for t in data["topics"]
            ),
            edges=tuple((a, b) for a, b in data["edges"]),
            open_mistakes=int(data["open_mistakes"]),
        )


@dataclass(frozen=True, slots=True)
class Task:
    key: str  # "<date>:<n>", unique within the plan
    kind: str  # learn | practice | practice_mixed | revise | mock
    topic_id: str | None
    minutes: int


@dataclass(frozen=True, slots=True)
class PlanDay:
    day: str  # ISO date
    phase: str  # study | mock | final_mock | final_revision
    tasks: tuple[Task, ...]


@dataclass(frozen=True, slots=True)
class PlanResult:
    days: tuple[PlanDay, ...]
    summary: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {
            "days": [
                {
                    "day": d.day,
                    "phase": d.phase,
                    "tasks": [
                        {"key": t.key, "kind": t.kind, "topic_id": t.topic_id, "minutes": t.minutes}
                        for t in d.tasks
                    ],
                }
                for d in self.days
            ],
            "summary": self.summary,
        }


def _round(value: Decimal) -> int:
    return int(value.to_integral_value(rounding=ROUND_HALF_UP))


def _floor_unit(minutes: int, unit: int) -> int:
    return (minutes // unit) * unit


def _split_units(total_units: int, weights: list[Decimal]) -> list[int]:
    """Largest-remainder split of `total_units` in proportion to `weights` (stable on ties)."""
    mass = sum(weights, _ZERO)
    shares = [Decimal(total_units) * w / mass for w in weights]
    counts = [int(s) for s in shares]
    order = sorted(range(len(weights)), key=lambda i: (-(shares[i] - counts[i]), i))
    for i in order[: total_units - sum(counts)]:
        counts[i] += 1
    return counts


def build_plan(inputs: PlanInputs, params: PlanParams) -> PlanResult:
    """The whole planner. Raises ValueError for an exam date that is not after the start date."""
    start = date.fromisoformat(inputs.start_date)
    exam = date.fromisoformat(inputs.exam_date)
    total_days = (exam - start).days
    if total_days < 1:
        raise ValueError("the exam date must be after the start date")
    plan_days = min(total_days, params.horizon_days)
    truncated = total_days > plan_days
    tail = 0
    if not truncated and total_days >= params.tail_needs_days:
        tail = min(
            params.tail_max_days,
            max(params.tail_min_days, _round(Decimal(total_days) * params.tail_share)),
        )
    study_days = plan_days - tail
    unit = params.unit_minutes
    daily = inputs.daily_minutes
    warnings: list[str] = []
    if truncated:
        warnings.append("truncated_horizon")
    if total_days < params.tail_needs_days:
        warnings.append("short_horizon")

    revision = (
        min(
            params.revision_cap_minutes,
            _floor_unit(_round(Decimal(daily) * params.revision_share), unit),
        )
        if inputs.open_mistakes > 0
        else 0
    )
    if inputs.open_mistakes == 0:
        warnings.append("no_open_mistakes")

    def phase_of(index: int) -> str:
        if index < study_days:
            weekly = (
                plan_days >= params.mock_min_plan_days and (index + 1) % params.mock_every_days == 0
            )
            return "mock" if weekly else "study"
        position_from_end = plan_days - 1 - index
        return "final_revision" if position_from_end % 2 == 0 else "final_mock"

    phases = [phase_of(i) for i in range(plan_days)]
    capacity = [
        _floor_unit(daily - revision, unit) if phases[i] == "study" else 0 for i in range(plan_days)
    ]
    budget = sum(capacity)

    # ── topics ───────────────────────────────────────────────────────────────────────────────
    mastery = {
        t.topic_id: (t.mastery_pct if t.mastery_pct is not None else params.unpractised_mastery_pct)
        for t in inputs.topics
    }
    practised = {t.topic_id for t in inputs.topics if t.mastery_pct is not None}
    priority_by_uuid = adaptive_plan.priorities(
        [
            adaptive_plan.TopicInput(uuid.UUID(t.topic_id), mastery[t.topic_id], t.weight)
            for t in inputs.topics
        ]
    )
    priority = {str(k): v for k, v in priority_by_uuid.items()}
    reason: dict[str, str] = {}
    for t in inputs.topics:
        already_strong = t.topic_id in practised and mastery[t.topic_id] >= params.strong_from_pct
        if not already_strong and priority[t.topic_id] > 0:
            reason[t.topic_id] = "unpractised" if t.topic_id not in practised else "weak"
    known = {t.topic_id for t in inputs.topics}
    inside_edges = [(a, b) for a, b in inputs.edges if a in known and b in known]
    mastery_for_gaps: dict[str, Decimal | None] = {t.topic_id: t.mastery_pct for t in inputs.topics}
    # A weak topic's weak or untouched prerequisites are studied at least as urgently as the topic
    # itself (they inherit its priority), so foundations come first and are not squeezed out.
    boosted_for: dict[str, str] = {}
    needs = graph.prerequisite_index(inside_edges)  # once, not per weak topic
    for topic_id in sorted(priority, key=lambda i: (-priority[i], i)):
        if topic_id not in reason or mastery[topic_id] >= params.weak_below_pct:
            continue
        for gap in graph.gaps_from_index(
            topic_id, needs, mastery_for_gaps, weak_below=params.weak_below_pct
        ):
            if gap.topic in reason and priority[gap.topic] < priority[topic_id]:
                priority[gap.topic] = priority[topic_id]
                boosted_for[gap.topic] = topic_id

    ranked = sorted(reason, key=lambda i: (-priority[i], i))
    dropped: list[str] = []
    allocation: dict[str, int] = {}
    if budget >= unit and ranked:
        selected = ranked[:]
        while True:
            units = _split_units(budget // unit, [priority[i] for i in selected])
            too_small = [
                i
                for i, u in zip(selected, units, strict=True)
                if u * unit < params.min_topic_minutes
            ]
            if not too_small or len(selected) == 1:
                allocation = {i: u * unit for i, u in zip(selected, units, strict=True)}
                break
            dropped.append(selected.pop())  # the lowest priority goes first
        dropped.reverse()
        dropped = sorted(dropped, key=lambda i: (-priority[i], i))
        if dropped:
            warnings.append("time_constrained")
    if not allocation and budget >= unit:
        warnings.append("no_topics_to_study")

    # topics in learning order: prerequisites first, then highest priority
    order = list(allocation)
    rank = {i: n for n, i in enumerate(sorted(order, key=lambda i: (-priority[i], i)))}
    label = {i: f"{rank[i]:05d}|{i}" for i in order}
    ordered = [
        s.split("|", 1)[1]
        for s in graph.topological_order(
            list(label.values()),
            [(label[a], label[b]) for a, b in inside_edges if a in label and b in label],
        )
    ]

    # ── fill the study days ──────────────────────────────────────────────────────────────────
    day_tasks: list[list[tuple[str, str | None, int]]] = [[] for _ in range(plan_days)]
    study_slots = [i for i in range(plan_days) if capacity[i] > 0]
    remaining = {i: capacity[i] for i in study_slots}
    cursor = 0

    def place(kind: str, topic_id: str | None, minutes: int) -> None:
        """Put a task on the next days with room. A task is never split so that a piece shorter
        than `min_chunk_minutes` is left for the next day: the earlier piece is trimmed instead,
        which can leave up to 10 minutes unused at a hand-over."""
        nonlocal cursor
        while minutes > 0 and cursor < len(study_slots):
            slot = study_slots[cursor]
            room = remaining[slot]
            if room <= 0 or (room < params.min_chunk_minutes <= minutes):
                cursor += 1  # no room, or only a sliver: not worth starting a fragment here
                continue
            take = min(minutes, room)
            leftover = minutes - take
            sliver = False
            if 0 < leftover < params.min_chunk_minutes:
                trimmed = take - (params.min_chunk_minutes - leftover)
                if trimmed >= params.min_chunk_minutes:
                    take, sliver = trimmed, True
            day_tasks[slot].append((kind, topic_id, take))
            remaining[slot] = (
                0 if sliver else room - take
            )  # a sliver of room is not worth a fragment
            minutes -= take

    for topic_id in ordered:
        total = allocation[topic_id]
        value = mastery[topic_id]
        if topic_id not in practised or value < params.low_below_pct:
            share = params.learn_share_low
        elif value < params.weak_below_pct:
            share = params.learn_share_mid
        else:
            share = _ZERO
        learn = _floor_unit(_round(Decimal(total) * share), unit)
        if learn < params.min_chunk_minutes:
            learn = 0  # too little to be its own task: it is folded into practice
        if learn:
            place("learn", topic_id, learn)
        if total - learn:
            place("practice", topic_id, total - learn)
    # Hand-over slack can leave the last topic(s) short of the minimum: drop and report them
    # rather than keep a stub (a lone topic is always kept).
    placed: dict[str, int] = {}
    for slot_tasks in day_tasks:
        for _kind, owner, minutes in slot_tasks:
            if owner is not None:
                placed[owner] = placed.get(owner, 0) + minutes
    short = {i for i in ordered if placed.get(i, 0) < params.min_topic_minutes}
    if short and len(ordered) > 1:
        for slot_tasks in day_tasks:
            slot_tasks[:] = [t for t in slot_tasks if t[1] not in short]
        ordered = [i for i in ordered if i not in short]
        allocation = {i: m for i, m in allocation.items() if i not in short}
        dropped = sorted({*dropped, *short}, key=lambda i: (-priority[i], i))
        if "time_constrained" not in warnings:
            warnings.append("time_constrained")
    if not allocation:  # nothing specific to study: keep the days useful
        for slot in study_slots:
            day_tasks[slot].append(("practice_mixed", None, capacity[slot]))
            remaining[slot] = 0

    # ── revision, mock and final-phase days ──────────────────────────────────────────────────
    weak_ranked = [i for i in ranked if reason.get(i) != "unpractised"][:3] or ranked[:3]
    days: list[PlanDay] = []
    for index in range(plan_days):
        phase = phases[index]
        day_iso = (start + timedelta(days=index)).isoformat()
        tasks: list[tuple[str, str | None, int]] = list(day_tasks[index])
        if phase == "study":
            if revision:
                tasks.append(("revise", None, revision))
        elif phase == "mock" or phase == "final_mock":
            tasks.append(("mock", None, _floor_unit(daily - revision, unit)))
            if revision:
                tasks.append(("revise", None, revision))
        else:  # final_revision
            rev = (
                _floor_unit(_round(Decimal(daily) * Decimal("0.4")), unit)
                if inputs.open_mistakes > 0
                else 0
            )
            if rev:
                tasks.append(("revise", None, rev))
            rest = _floor_unit(daily - rev, unit)
            if rest and weak_ranked:
                each = _split_units(rest // unit, [Decimal(1)] * len(weak_ranked))
                for topic_id, units_ in zip(weak_ranked, each, strict=True):
                    if units_:
                        tasks.append(("practice", topic_id, units_ * unit))
            elif rest:
                tasks.append(("practice_mixed", None, rest))
        days.append(
            PlanDay(
                day_iso,
                phase,
                tuple(
                    Task(f"{day_iso}:{n}", k, t, m) for n, (k, t, m) in enumerate(tasks) if m > 0
                ),
            )
        )

    minutes_by_topic: dict[str, int] = {}
    for plan_day in days:
        for task in plan_day.tasks:
            if task.topic_id is not None and plan_day.phase == "study":
                minutes_by_topic[task.topic_id] = (
                    minutes_by_topic.get(task.topic_id, 0) + task.minutes
                )
    summary: dict[str, Any] = {
        "total_days_to_exam": total_days,
        "days_planned": plan_days,
        "study_days": study_days,
        "final_phase_days": tail,
        "truncated": truncated,
        "daily_minutes": daily,
        "revision_minutes_per_day": revision,
        "total_minutes": sum(task.minutes for plan_day in days for task in plan_day.tasks),
        "topics": [
            {
                "topic_id": i,
                "reason": reason[i],
                "foundation_for": boosted_for.get(i),
                "priority": str(priority[i]),
                "minutes": minutes_by_topic.get(i, 0),
            }
            for i in ordered
        ],
        "dropped_topic_ids": dropped,
        "warnings": warnings,
    }
    return PlanResult(tuple(days), summary)
