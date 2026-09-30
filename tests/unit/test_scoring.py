"""The pure scoring engine: rules, decimal exactness and property tests (plan §15.1)."""

from decimal import Decimal

from hypothesis import given
from hypothesis import strategies as st

from app.modules.assessments.scoring import Outcome, ScoredItem, score_attempt, score_item

D = Decimal


def item(
    correct: str,
    selected: str,
    *,
    marks: str = "2",
    negative: str = "0.5",
    key: str = "q",
) -> ScoredItem:
    return ScoredItem(
        key=key,
        marks=D(marks),
        negative_marks=D(negative),
        correct_options=frozenset(correct),
        selected_options=frozenset(selected),
    )


def test_correct_incorrect_and_skipped() -> None:
    assert score_item(item("A", "A")).marks_awarded == D("2")
    assert score_item(item("A", "B")).marks_awarded == D("-0.5")
    skipped = score_item(item("A", ""))
    assert skipped.outcome is Outcome.SKIPPED
    assert skipped.marks_awarded == 0


def test_multi_correct_needs_the_exact_set() -> None:
    assert score_item(item("AC", "AC")).outcome is Outcome.CORRECT
    assert score_item(item("AC", "A")).outcome is Outcome.INCORRECT
    assert score_item(item("AC", "ACD")).outcome is Outcome.INCORRECT


def test_a_typical_paper() -> None:
    result = score_attempt(
        [
            item("A", "A", key="1"),
            item("B", "C", key="2"),
            item("C", "", key="3"),
            item("D", "D", key="4"),
        ]
    )
    assert (result.correct, result.incorrect, result.skipped, result.attempted) == (2, 1, 1, 3)
    assert result.score == D("3.500")
    assert result.max_score == D("8.000")
    assert result.negative_marks_total == D("0.500")
    assert result.accuracy_pct == D("66.67")
    assert result.score_pct == D("43.75")
    assert [r.key for r in result.items] == ["1", "2", "3", "4"]


def test_all_wrong_makes_the_percentage_negative() -> None:
    result = score_attempt([item("A", "B"), item("A", "C")])
    assert result.score == D("-1.000")
    assert result.score_pct == D("-25.00")
    assert result.accuracy_pct == 0


def test_an_empty_or_fully_skipped_attempt_is_zero_not_a_division_error() -> None:
    assert score_attempt([]).score_pct == 0
    blank = score_attempt([item("A", ""), item("B", "")])
    assert (blank.score, blank.accuracy_pct, blank.attempted) == (0, 0, 0)


def test_decimal_math_is_exact() -> None:
    # 0.1-style floats would drift; 10 wrong answers at 0.333 must be exactly -3.330.
    result = score_attempt([item("A", "B", negative="0.333") for _ in range(10)])
    assert result.score == D("-3.330")


_OPTIONS = st.sets(st.sampled_from("ABCD"), max_size=4)


@st.composite
def _items(draw: st.DrawFn) -> list[ScoredItem]:
    count = draw(st.integers(min_value=0, max_value=40))
    return [
        ScoredItem(
            key=str(i),
            marks=draw(st.decimals(min_value="0", max_value="10", places=3)),
            negative_marks=draw(st.decimals(min_value="0", max_value="10", places=3)),
            correct_options=frozenset(draw(_OPTIONS.filter(bool))),
            selected_options=frozenset(draw(_OPTIONS)),
        )
        for i in range(count)
    ]


@given(_items())
def test_invariants_hold_for_any_attempt(items: list[ScoredItem]) -> None:
    result = score_attempt(items)
    assert result.correct + result.incorrect + result.skipped == len(items)
    assert result.attempted == result.correct + result.incorrect
    assert 0 <= result.accuracy_pct <= 100
    assert result.negative_marks_total >= 0
    # The score can never exceed the maximum, nor go below minus the total penalty.
    assert result.score <= result.max_score
    assert result.score >= -sum((i.negative_marks for i in items), D(0)) - D("0.001")
    assert result.score == sum((r.marks_awarded for r in result.items), D(0)).quantize(D("0.001"))


@given(_items())
def test_skipping_everything_scores_zero(items: list[ScoredItem]) -> None:
    blank = [
        ScoredItem(i.key, i.marks, i.negative_marks, i.correct_options, frozenset()) for i in items
    ]
    result = score_attempt(blank)
    assert result.score == 0
    assert result.skipped == len(items)


@given(_items())
def test_answering_every_question_correctly_earns_the_maximum(items: list[ScoredItem]) -> None:
    perfect = [
        ScoredItem(i.key, i.marks, i.negative_marks, i.correct_options, i.correct_options)
        for i in items
    ]
    result = score_attempt(perfect)
    assert result.score == result.max_score
    assert result.incorrect == 0
    assert result.negative_marks_total == 0
