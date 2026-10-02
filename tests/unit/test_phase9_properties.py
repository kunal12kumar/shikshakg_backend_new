"""Property tests for Phase 9: random inputs thrown at the study planner, the readiness model and
the graph, checking invariants that must hold for every input rather than for hand-picked ones."""

import json
import random
import uuid
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

from app.modules.catalog.graph import find_cycle
from app.modules.readiness.components import (
    COMPONENTS,
    MockInput,
    ReadinessInputs,
    ReadinessParams,
    compute,
)
from app.modules.readiness.components import TopicInput as ReadinessTopic
from app.modules.studyplan.plan import PlanInputs, PlanParams, TopicIn, build_plan

START = date(2026, 10, 2)
PLAN_PARAMS = PlanParams()


def tid(n: int) -> str:
    return str(uuid.UUID(int=n))


def random_plan_inputs(rng: random.Random) -> PlanInputs:
    n = rng.choice([0, 1, 2, 5, 12, 40, 70])
    topics = tuple(
        TopicIn(
            tid(i + 1),
            Decimal(str(rng.choice([0.5, 1, 1, 2, 5, 10]))),
            None if rng.random() < 0.35 else Decimal(str(round(rng.uniform(0, 100), 1))),
        )
        for i in range(n)
    )
    # edges only forward in a hidden order, so the graph is acyclic like a valid catalogue
    order = list(range(1, n + 1))
    rng.shuffle(order)
    edges = tuple(
        sorted(
            {
                (tid(order[i]), tid(order[j]))
                for i in range(n)
                for j in range(i + 1, n)
                if rng.random() < min(0.06, 3 / max(n, 1))
            }
        )
    )
    days = rng.choice([1, 2, 3, 5, 7, 8, 9, 14, 21, 30, 45, 60, 90, 91, 200])
    return PlanInputs(
        start_date=START.isoformat(),
        exam_date=(START + timedelta(days=days)).isoformat(),
        daily_minutes=rng.choice([15, 20, 30, 45, 60, 75, 90, 100, 120, 180, 300, 720]),
        topics=topics,
        edges=edges,
        open_mistakes=rng.choice([0, 0, 3, 40]),
    )


def test_every_random_plan_respects_the_basic_invariants() -> None:
    rng = random.Random(20261002)
    for case in range(400):
        inputs = random_plan_inputs(rng)
        result = build_plan(inputs, PLAN_PARAMS)
        summary = result.summary
        label = f"case {case}: {inputs.exam_date} daily={inputs.daily_minutes} topics={len(inputs.topics)}"

        # shape: one entry per planned day, consecutive dates from the start
        assert len(result.days) == summary["days_planned"] <= PLAN_PARAMS.horizon_days, label
        assert [d.day for d in result.days] == [
            (START + timedelta(days=i)).isoformat() for i in range(len(result.days))
        ], label

        keys: set[str] = set()
        for day in result.days:
            total = sum(t.minutes for t in day.tasks)
            assert total <= inputs.daily_minutes, (label, day.day, total)
            for task in day.tasks:
                assert task.minutes > 0, label
                assert task.minutes % PLAN_PARAMS.unit_minutes == 0, (label, task)
                assert task.key.startswith(day.day + ":"), label
                assert task.key not in keys, (label, task.key)
                keys.add(task.key)
                if task.topic_id is not None:
                    assert task.topic_id in {t.topic_id for t in inputs.topics}, label

        # a plan that reaches the exam ends on revision
        if not summary["truncated"] and summary["final_phase_days"]:
            assert result.days[-1].phase == "final_revision", label

        # every kept topic has real time, unless it is the only one
        planned = summary["topics"]
        if len(planned) > 1:
            assert all(t["minutes"] >= PLAN_PARAMS.min_topic_minutes for t in planned), label
        assert not set(summary["dropped_topic_ids"]) & {t["topic_id"] for t in planned}, label

        # prerequisites are never scheduled after the topics that need them
        first_day: dict[str, int] = {}
        for index, day in enumerate(result.days):
            for task in day.tasks:
                if task.topic_id is not None and day.phase == "study":
                    first_day.setdefault(task.topic_id, index)
        for prerequisite, topic in inputs.edges:
            if prerequisite in first_day and topic in first_day:
                assert first_day[prerequisite] <= first_day[topic], (label, prerequisite, topic)

        # deterministic, and it re-derives from its own stored JSON
        assert build_plan(inputs, PLAN_PARAMS).to_json() == result.to_json(), label
        again = build_plan(
            PlanInputs.from_json(json.loads(json.dumps(inputs.to_json()))),
            PlanParams.from_json(json.loads(json.dumps(PLAN_PARAMS.to_json()))),
        )
        assert again.to_json() == result.to_json(), label


def test_a_plan_for_an_exam_with_no_syllabus_is_still_valid() -> None:
    inputs = PlanInputs(
        start_date=START.isoformat(),
        exam_date=(START + timedelta(days=20)).isoformat(),
        daily_minutes=60,
        topics=(),
        edges=(),
        open_mistakes=0,
    )
    result = build_plan(inputs, PLAN_PARAMS)
    assert "no_topics_to_study" in result.summary["warnings"]
    assert result.summary["topics"] == []
    assert any(t.kind == "practice_mixed" for d in result.days for t in d.tasks)


def random_readiness_inputs(rng: random.Random) -> ReadinessInputs:
    n = rng.choice([0, 1, 4, 30])
    topics = tuple(
        ReadinessTopic(
            tid(i + 1),
            Decimal(str(rng.choice([0.5, 1, 2, 5]))),
            attempts := rng.choice([0, 0, 2, 5, 40]),
            None if attempts == 0 else Decimal(str(round(rng.uniform(0, 100), 1))),
            None if attempts == 0 else Decimal(str(round(rng.uniform(0, 100), 1))),
            None
            if attempts == 0
            else (date(2026, 10, 2) - timedelta(days=rng.randint(0, 120))).isoformat()
            + "T08:00:00+00:00",
        )
        for i in range(n)
    )
    answered = rng.choice([0, 10, 30, 80])
    pyq = rng.choice([0, 10, 30, 90])
    correct_total = rng.choice([0, 10, 25, 60])
    return ReadinessInputs(
        as_of="2026-10-02T10:00:00+00:00",
        topics=topics,
        pyq_answered=pyq,
        pyq_correct=rng.randint(0, pyq),
        mocks=tuple(
            MockInput(
                tid(1000 + k),
                f"2026-09-0{k + 1}T00:00:00+00:00",
                Decimal(str(rng.uniform(-20, 110))),
            )
            for k in range(rng.choice([0, 1, 3, 8]))
        ),
        accuracy_answered=answered,
        accuracy_correct=rng.randint(0, answered),
        fast_correct=rng.randint(0, correct_total),
        slow_correct=correct_total - rng.randint(0, correct_total) if correct_total else 0,
        open_mistakes=rng.choice([0, 3, 6, 50]),
        overdue_mistakes=0,
    )


def test_every_random_readiness_result_is_bounded_consistent_and_reproducible() -> None:
    rng = random.Random(77)
    params = ReadinessParams()
    for case in range(400):
        inputs = random_readiness_inputs(rng)
        inputs = replace(inputs, overdue_mistakes=rng.randint(0, inputs.open_mistakes))
        result = compute(inputs, params)
        label = f"case {case}"

        assert [c.code for c in result.components] == [code for code, _l, _w in COMPONENTS], label
        for c in result.components:
            if c.score is not None:
                assert Decimal(0) <= c.score <= Decimal(100), (label, c.code, c.score)
        assert Decimal(0) <= result.data_completeness_pct <= Decimal(100), label

        available = [c for c in result.components if c.score is not None]
        performance = [c for c in available if c.code != "syllabus_coverage"]
        if not performance:
            assert result.overall is None, label  # coverage alone never makes an overall
            assert result.band is None, label
        else:
            assert result.overall is not None, label
            scores = [c.score for c in available if c.score is not None]
            assert min(scores) <= result.overall <= max(scores), (label, result.overall, scores)
            assert result.band is not None, label

        stored = json.loads(json.dumps(result.to_json()))
        again = compute(
            ReadinessInputs.from_json(json.loads(json.dumps(inputs.to_json()))),
            ReadinessParams.from_json(json.loads(json.dumps(params.to_json()))),
        )
        assert again.to_json() == stored, label


def test_random_prerequisite_edits_keep_the_graph_acyclic_or_are_refused() -> None:
    from app.modules.catalog.graph import would_create_cycle

    rng = random.Random(5)
    nodes = [f"n{i:02d}" for i in range(25)]
    edges: set[tuple[str, str]] = set()
    refused = accepted = 0
    for _ in range(600):
        a, b = rng.choice(nodes), rng.choice(nodes)
        if would_create_cycle(edges, [(a, b)]) is None:
            edges.add((a, b))
            accepted += 1
        else:
            refused += 1
        assert find_cycle(edges) is None  # whatever was accepted, the graph never cycles
    assert accepted > 20
    assert refused > 20
