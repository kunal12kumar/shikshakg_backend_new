"""The study-plan builder: phases, time budgets, topic selection, prerequisites, and the property
that the stored inputs and parameters re-derive the stored plan exactly."""

import json
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.modules.studyplan.plan import PlanInputs, PlanParams, TopicIn, build_plan

START = date(2026, 10, 2)
PARAMS = PlanParams()


def tid(n: int) -> str:
    return str(uuid.UUID(int=n))


def topic(n: int, mastery: str | None, weight: str = "1") -> TopicIn:
    return TopicIn(tid(n), Decimal(weight), None if mastery is None else Decimal(mastery))


def make(
    days: int = 30,
    daily: int = 90,
    topics: tuple[TopicIn, ...] | None = None,
    edges: tuple[tuple[str, str], ...] = (),
    mistakes: int = 10,
) -> PlanInputs:
    return PlanInputs(
        start_date=START.isoformat(),
        exam_date=(START + timedelta(days=days)).isoformat(),
        daily_minutes=daily,
        topics=topics if topics is not None else tuple(topic(n, "30") for n in range(1, 6)),
        edges=edges,
        open_mistakes=mistakes,
    )


def kinds(result, day: int) -> list[str]:  # type: ignore[no-untyped-def]
    return [t.kind for t in result.days[day].tasks]


def test_an_exam_date_that_is_not_after_the_start_is_refused() -> None:
    with pytest.raises(ValueError, match="after the start"):
        build_plan(make(days=0), PARAMS)


def test_a_thirty_day_plan_has_study_weekly_mocks_and_a_final_phase_ending_on_revision() -> None:
    result = build_plan(make(days=30), PARAMS)
    phases = [d.phase for d in result.days]
    assert len(phases) == 30
    assert result.summary["final_phase_days"] == 5  # 15 % of 30 = 4.5, rounded half up
    assert phases[-1] == "final_revision"
    assert phases[-2] == "final_mock"
    assert phases[-5:] == [
        "final_revision",
        "final_mock",
        "final_revision",
        "final_mock",
        "final_revision",
    ]
    assert [i for i, p in enumerate(phases) if p == "mock"] == [6, 13, 20]  # one day a week
    assert phases[:6] == ["study"] * 6


def test_no_day_exceeds_the_daily_minutes_and_study_days_use_them_fully() -> None:
    result = build_plan(make(days=30, daily=90), PARAMS)
    for day in result.days:
        total = sum(t.minutes for t in day.tasks)
        assert total <= 90
        assert all(t.minutes % 5 == 0 and t.minutes > 0 for t in day.tasks)
    assert sum(t.minutes for t in result.days[0].tasks) == 90  # a study day: topics + revision


def test_revision_is_15_percent_of_the_day_in_5_minute_units_capped_at_15_and_only_with_mistakes() -> (
    None
):
    assert (
        build_plan(make(daily=90), PARAMS).summary["revision_minutes_per_day"] == 10
    )  # 13.5 -> 10
    assert (
        build_plan(make(daily=120), PARAMS).summary["revision_minutes_per_day"] == 15
    )  # 18, capped
    assert build_plan(make(daily=60), PARAMS).summary["revision_minutes_per_day"] == 5  # 9 -> 5
    with_mistakes = build_plan(make(mistakes=4), PARAMS)
    without = build_plan(make(mistakes=0), PARAMS)
    assert "revise" in kinds(with_mistakes, 0)
    assert without.summary["revision_minutes_per_day"] == 0
    assert "revise" not in kinds(without, 0)
    assert "no_open_mistakes" in without.summary["warnings"]


def test_a_weak_heavily_weighted_topic_gets_the_most_time_and_strong_topics_none() -> None:
    topics = (
        topic(1, "20", "5"),  # weak, important
        topic(2, "50", "1"),  # middling, ordinary
        topic(3, "90", "5"),  # already strong: not planned
        topic(4, "40", "1"),
    )
    result = build_plan(make(days=40, topics=topics), PARAMS)
    minutes = {t["topic_id"]: t["minutes"] for t in result.summary["topics"]}
    assert tid(3) not in minutes
    assert minutes[tid(1)] == max(minutes.values())
    assert minutes[tid(1)] > minutes[tid(2)]


def test_unpractised_topics_are_planned_and_start_with_learning() -> None:
    result = build_plan(make(days=30, topics=(topic(1, None),)), PARAMS)
    first_topic_tasks = [t for d in result.days for t in d.tasks if t.topic_id == tid(1)]
    assert first_topic_tasks[0].kind == "learn"
    assert any(t.kind == "practice" for t in first_topic_tasks)


def test_a_weak_topic_after_its_prerequisite_and_the_prerequisite_inherits_urgency() -> None:
    # topic 1 is the foundation of topic 2; the foundation is only mildly weak and lightly weighted
    topics = (topic(1, "55", "1"), topic(2, "10", "10"), topic(3, "35", "3"))
    edges = ((tid(1), tid(2)),)
    result = build_plan(make(days=40, topics=topics, edges=edges), PARAMS)
    by_topic = {t["topic_id"]: t for t in result.summary["topics"]}
    assert by_topic[tid(1)]["foundation_for"] == tid(2)
    assert by_topic[tid(1)]["priority"] == by_topic[tid(2)]["priority"]  # inherited
    first_day = {}
    for index, day in enumerate(result.days):
        for task in day.tasks:
            if task.topic_id is not None:
                first_day.setdefault(task.topic_id, index)
    assert first_day[tid(1)] <= first_day[tid(2)]  # the foundation is scheduled first
    order = [t["topic_id"] for t in result.summary["topics"]]
    assert order.index(tid(1)) < order.index(tid(2))


def test_too_little_time_drops_the_lowest_priority_topics_and_says_so() -> None:
    topics = tuple(topic(n, "20", str(n)) for n in range(1, 31))  # 30 weak topics, rising weight
    result = build_plan(make(days=6, daily=60, topics=topics), PARAMS)  # ~6 x 45 minutes
    included = {t["topic_id"] for t in result.summary["topics"]}
    dropped = set(result.summary["dropped_topic_ids"])
    assert dropped
    assert included.isdisjoint(dropped)
    assert "time_constrained" in result.summary["warnings"]
    assert all(t["minutes"] >= 30 for t in result.summary["topics"])
    assert tid(30) in included  # the heaviest weight survives
    assert tid(1) in dropped


def test_a_horizon_beyond_ninety_days_is_truncated_without_a_final_phase() -> None:
    result = build_plan(make(days=200), PARAMS)
    assert len(result.days) == 90
    assert result.summary["truncated"] is True
    assert result.summary["final_phase_days"] == 0
    assert "truncated_horizon" in result.summary["warnings"]
    assert not any(d.phase.startswith("final") for d in result.days)


def test_a_very_short_horizon_has_no_final_phase_and_one_day_still_works() -> None:
    week = build_plan(make(days=5), PARAMS)
    assert "short_horizon" in week.summary["warnings"]
    assert week.summary["final_phase_days"] == 0
    assert {d.phase for d in week.days} == {"study"}
    tomorrow = build_plan(make(days=1), PARAMS)
    assert len(tomorrow.days) == 1
    assert sum(t.minutes for t in tomorrow.days[0].tasks) <= 90


def test_when_everything_is_strong_the_days_are_mixed_practice() -> None:
    strong = tuple(topic(n, "92") for n in range(1, 4))
    result = build_plan(make(days=10, topics=strong), PARAMS)
    assert "no_topics_to_study" in result.summary["warnings"]
    assert "practice_mixed" in kinds(result, 0)


def test_task_keys_are_unique_and_follow_the_date() -> None:
    result = build_plan(make(days=30), PARAMS)
    keys = [t.key for d in result.days for t in d.tasks]
    assert len(keys) == len(set(keys))
    assert all(t.key.startswith(d.day + ":") for d in result.days for t in d.tasks)
    assert result.days[0].day == START.isoformat()
    assert result.days[-1].day == (START + timedelta(days=29)).isoformat()


def test_the_plan_is_deterministic_and_reproducible_from_stored_json() -> None:
    inputs = make(
        days=45,
        topics=(topic(1, "25", "3"), topic(2, None, "1"), topic(3, "50", "2"), topic(4, "88")),
        edges=((tid(1), tid(3)),),
    )
    first = build_plan(inputs, PARAMS)
    assert build_plan(inputs, PARAMS) == first
    stored_inputs = json.loads(json.dumps(inputs.to_json()))
    stored_params = json.loads(json.dumps(PARAMS.to_json()))
    again = build_plan(PlanInputs.from_json(stored_inputs), PlanParams.from_json(stored_params))
    assert again.to_json() == first.to_json()


def test_changing_a_parameter_changes_the_plan_and_round_trips() -> None:
    lighter = PlanParams(revision_cap_minutes=10)
    assert PlanParams.from_json(lighter.to_json()) == lighter
    a = build_plan(make(days=30, daily=120), PARAMS)
    b = build_plan(make(days=30, daily=120), lighter)
    assert a.summary["revision_minutes_per_day"] == 15
    assert b.summary["revision_minutes_per_day"] == 10


def test_study_tasks_are_never_split_into_fragments_shorter_than_15_minutes() -> None:
    topics = (topic(1, "20", "3"), topic(2, None, "1"), topic(3, "45", "2"), topic(4, "35", "2"))
    for days in (21, 30, 45):
        for daily in (60, 75, 90, 120):
            result = build_plan(make(days=days, daily=daily, topics=topics), PARAMS)
            for day in result.days:
                assert sum(t.minutes for t in day.tasks) <= daily
                if day.phase == "study":
                    assert all(
                        t.minutes >= 15 for t in day.tasks if t.kind in ("learn", "practice")
                    ), (days, daily, day)


def test_a_weak_chain_among_many_untouched_topics_is_planned_and_ordered_first() -> None:
    # A realistic syllabus: 66 never-practised topics, plus a mildly weak foundation and the
    # badly weak topic that needs it. The dependent must not be pushed behind the untouched ones
    # and cut off for lack of time.
    topics = (
        *(topic(n, None) for n in range(3, 69)),
        topic(1, "50"),  # foundation
        topic(2, "14.3"),  # the badly weak topic that needs it
    )
    result = build_plan(make(days=40, topics=topics, edges=((tid(1), tid(2)),), mistakes=0), PARAMS)
    order = [t["topic_id"] for t in result.summary["topics"]]
    assert tid(1) in order
    assert tid(2) in order
    assert tid(2) not in result.summary["dropped_topic_ids"]
    assert order[:2] == [tid(1), tid(2)]  # foundation, then the topic that needs it, then the rest
