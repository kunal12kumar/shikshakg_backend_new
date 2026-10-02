"""The readiness component model: every formula, every missing-evidence case, and the property the
phase promises: the result can be re-derived from stored inputs and parameters."""

import json
from decimal import Decimal

import pytest

from app.modules.readiness.components import (
    COMPONENTS,
    MockInput,
    ReadinessInputs,
    ReadinessParams,
    TopicInput,
    band_for,
    compute,
)

NOW = "2026-10-02T10:00:00+00:00"
PARAMS = ReadinessParams()


def topic(
    n: int,
    attempted: int = 0,
    mastery: str | None = None,
    confidence: str | None = None,
    weight: str = "1",
    last: str | None = None,
) -> TopicInput:
    return TopicInput(
        f"t{n}",
        Decimal(weight),
        attempted,
        None if mastery is None else Decimal(mastery),
        None if confidence is None else Decimal(confidence),
        last,
    )


def inputs(**overrides: object) -> ReadinessInputs:
    base: dict[str, object] = {
        "as_of": NOW,
        "topics": (),
        "pyq_answered": 0,
        "pyq_correct": 0,
        "mocks": (),
        "accuracy_answered": 0,
        "accuracy_correct": 0,
        "fast_correct": 0,
        "slow_correct": 0,
        "open_mistakes": 0,
        "overdue_mistakes": 0,
    }
    base.update(overrides)
    return ReadinessInputs(**base)  # type: ignore[arg-type]


def comp(result, code: str):  # type: ignore[no-untyped-def]
    return next(c for c in result.components if c.code == code)


def test_a_student_with_no_data_has_no_overall_and_every_component_unavailable() -> None:
    result = compute(inputs(), PARAMS)
    assert result.overall is None
    assert result.band is None
    assert result.data_completeness_pct == Decimal("0.0")
    assert all(c.score is None for c in result.components)
    assert [c.code for c in result.components] == [code for code, _l, _w in COMPONENTS]


def test_coverage_is_the_weight_share_of_topics_with_enough_answers() -> None:
    topics = (topic(1, 5, weight="3"), topic(2, 4, weight="1"), topic(3, 0, weight="1"))
    result = compute(inputs(topics=topics), PARAMS)
    c = comp(result, "syllabus_coverage")
    assert c.score == Decimal("60.0")  # 3 of 5 weight; the topic with 4 answers is not covered
    assert c.evidence["covered_topics"] == 1


def test_topic_mastery_weights_topics_and_counts_unpractised_ones_as_zero() -> None:
    topics = (
        topic(1, 10, "80", "70", weight="3"),
        topic(2, 10, "40", "70", weight="1"),
        topic(3, 0, weight="1"),  # never practised
    )
    c = comp(compute(inputs(topics=topics), PARAMS), "topic_mastery")
    assert c.score == Decimal("56.0")  # (3x80 + 1x40 + 0) / 5
    assert c.evidence == {"topics": 3, "practised_topics": 2}


def test_topic_mastery_needs_at_least_one_practised_topic() -> None:
    c = comp(compute(inputs(topics=(topic(1), topic(2))), PARAMS), "topic_mastery")
    assert c.score is None


def test_pyq_and_recent_accuracy_need_enough_answers() -> None:
    thin = compute(
        inputs(pyq_answered=29, pyq_correct=29, accuracy_answered=29, accuracy_correct=29), PARAMS
    )
    assert comp(thin, "pyq_accuracy").score is None
    assert comp(thin, "pyq_accuracy").evidence == {"answered": 29, "needed": 30}
    assert comp(thin, "accuracy").score is None
    enough = compute(
        inputs(pyq_answered=40, pyq_correct=30, accuracy_answered=30, accuracy_correct=21), PARAMS
    )
    assert comp(enough, "pyq_accuracy").score == Decimal("75.0")
    assert comp(enough, "accuracy").score == Decimal("70.0")


def test_mock_performance_weights_newer_tests_more_and_clamps_negative_scores() -> None:
    mocks = (
        MockInput("a", "2026-10-01T00:00:00+00:00", Decimal("80")),  # newest, weight 1
        MockInput("b", "2026-09-20T00:00:00+00:00", Decimal("50")),  # weight 0.8
        MockInput("c", "2026-09-10T00:00:00+00:00", Decimal("-12")),  # weight 0.64, clamps to 0
    )
    c = comp(compute(inputs(mocks=mocks), PARAMS), "mock_performance")
    expected = (Decimal(80) + Decimal("0.8") * 50 + Decimal("0.64") * 0) / (
        Decimal(1) + Decimal("0.8") + Decimal("0.64")
    )
    assert c.score == expected.quantize(Decimal("0.1"))
    assert c.evidence["attempt_ids"] == ["a", "b", "c"]


def test_only_the_configured_number_of_mocks_is_used() -> None:
    mocks = tuple(MockInput(str(i), NOW, Decimal(100 if i == 0 else 0)) for i in range(8))
    c = comp(compute(inputs(mocks=mocks), PARAMS), "mock_performance")
    assert c.evidence["mocks_used"] == 5


def test_speed_is_the_fast_share_of_correct_answers() -> None:
    c = comp(compute(inputs(fast_correct=15, slow_correct=5), PARAMS), "speed")
    assert c.score == Decimal("75.0")
    assert comp(compute(inputs(fast_correct=5, slow_correct=5), PARAMS), "speed").score is None


def test_revision_consistency_is_the_on_time_share_of_open_mistakes() -> None:
    c = comp(compute(inputs(open_mistakes=8, overdue_mistakes=2), PARAMS), "revision_consistency")
    assert c.score == Decimal("75.0")
    assert (
        comp(
            compute(inputs(open_mistakes=4, overdue_mistakes=4), PARAMS), "revision_consistency"
        ).score
        is None
    )


def test_weak_topic_coverage_counts_only_weak_topics_practised_recently() -> None:
    topics = (
        topic(1, 9, "30", "60", weight="2", last="2026-10-01T00:00:00+00:00"),  # weak, recent
        topic(2, 9, "30", "60", weight="2", last="2026-08-01T00:00:00+00:00"),  # weak, long ago
        topic(3, 9, "90", "80", weight="5", last="2026-10-01T00:00:00+00:00"),  # strong: ignored
        topic(
            4, 9, "20", "10", weight="9", last="2026-10-01T00:00:00+00:00"
        ),  # weak but thin evidence
    )
    c = comp(compute(inputs(topics=topics), PARAMS), "weak_topic_coverage")
    assert c.score == Decimal("50.0")
    assert c.evidence["weak_topics"] == 2


def test_no_weak_topics_is_a_full_score_but_only_once_something_is_practised() -> None:
    strong = (topic(1, 9, "90", "80", last="2026-10-01T00:00:00+00:00"),)
    assert comp(compute(inputs(topics=strong), PARAMS), "weak_topic_coverage").score == Decimal(
        "100"
    )
    assert comp(compute(inputs(topics=(topic(1),)), PARAMS), "weak_topic_coverage").score is None


def test_the_overall_uses_only_available_components_and_reports_completeness() -> None:
    result = compute(
        inputs(pyq_answered=30, pyq_correct=15, accuracy_answered=30, accuracy_correct=24),
        PARAMS,
    )
    # pyq 50 (weight 0.15) and accuracy 80 (weight 0.10): (50x0.15 + 80x0.10) / 0.25 = 62.0
    assert result.overall == Decimal("62.0")
    assert result.band == "solid"
    assert result.data_completeness_pct == Decimal("25.0")  # 0.25 of the 1.00 intended weight


@pytest.mark.parametrize(
    ("overall", "band"),
    [
        ("0", "early"),
        ("39.9", "early"),
        ("40", "developing"),
        ("59.9", "developing"),
        ("60", "solid"),
        ("79.9", "solid"),
        ("80", "strong"),
        ("100", "strong"),
    ],
)
def test_bands(overall: str, band: str) -> None:
    assert band_for(Decimal(overall)) == band


def full_inputs() -> ReadinessInputs:
    return inputs(
        topics=(
            topic(1, 9, "35.5", "60", weight="2.5", last="2026-10-01T00:00:00+00:00"),
            topic(2, 3, "70", "30", weight="1", last="2026-09-01T00:00:00+00:00"),
            topic(3),
        ),
        pyq_answered=45,
        pyq_correct=31,
        mocks=(MockInput("m1", "2026-10-01T08:00:00+00:00", Decimal("61.25")),),
        accuracy_answered=60,
        accuracy_correct=39,
        fast_correct=22,
        slow_correct=11,
        open_mistakes=9,
        overdue_mistakes=3,
    )


def test_inputs_and_params_survive_a_json_round_trip_and_the_result_is_identical() -> None:
    original = compute(full_inputs(), PARAMS)
    inputs_doc = json.loads(json.dumps(full_inputs().to_json()))  # as stored in jsonb
    params_doc = json.loads(json.dumps(PARAMS.to_json()))
    again = compute(ReadinessInputs.from_json(inputs_doc), ReadinessParams.from_json(params_doc))
    assert again == original
    assert again.to_json() == original.to_json()


def test_the_model_is_deterministic() -> None:
    assert compute(full_inputs(), PARAMS) == compute(full_inputs(), PARAMS)


def test_changing_a_parameter_changes_the_result_and_the_stored_parameters_explain_it() -> None:
    strict = ReadinessParams(pyq_min_answers=50)
    assert comp(compute(full_inputs(), PARAMS), "pyq_accuracy").score is not None
    assert comp(compute(full_inputs(), strict), "pyq_accuracy").score is None
    assert ReadinessParams.from_json(strict.to_json()) == strict


def test_coverage_alone_never_produces_an_overall_score() -> None:
    # A syllabus with nothing practised: coverage is a true 0, but "not started" is not a score.
    result = compute(inputs(topics=(topic(1), topic(2), topic(3))), PARAMS)
    assert comp(result, "syllabus_coverage").score == Decimal("0.0")
    assert result.overall is None
    assert result.band is None
    assert result.data_completeness_pct == Decimal("15.0")  # the coverage weight was available


def test_one_performance_component_is_enough_for_an_overall() -> None:
    result = compute(
        inputs(topics=(topic(1, 5, "50", "60"),), pyq_answered=30, pyq_correct=30), PARAMS
    )
    assert result.overall is not None
