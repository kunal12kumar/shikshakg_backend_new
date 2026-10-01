"""Rule set v1 for why an answer was wrong: pure and exhaustive over the quadrants."""

import pytest

from app.modules.analytics.models import ErrorClass, TimeSignal
from app.modules.analytics.signals import classify_error


@pytest.mark.parametrize("signal", [TimeSignal.FAST_CORRECT, TimeSignal.SLOW_CORRECT])
@pytest.mark.parametrize("changes", [0, 5])
def test_a_right_answer_has_no_error_class(signal: TimeSignal, changes: int) -> None:
    assert classify_error(signal, "medium", changes) is None


@pytest.mark.parametrize(
    ("signal", "difficulty", "expected"),
    [
        (TimeSignal.FAST_WRONG, "easy", ErrorClass.CARELESS),
        (TimeSignal.FAST_WRONG, "medium", ErrorClass.CARELESS),
        (TimeSignal.FAST_WRONG, "hard", ErrorClass.LIKELY_GUESS),
        (TimeSignal.SLOW_WRONG, "easy", ErrorClass.KNOWLEDGE_GAP),
        (TimeSignal.SLOW_WRONG, "medium", ErrorClass.KNOWLEDGE_GAP),
        (TimeSignal.SLOW_WRONG, "hard", ErrorClass.HARD_QUESTION),
    ],
)
def test_wrong_answers_are_classed_by_speed_and_difficulty(
    signal: TimeSignal, difficulty: str, expected: ErrorClass
) -> None:
    assert classify_error(signal, difficulty, 0) == expected
    assert classify_error(signal, difficulty, 1) == expected  # one change is not indecision


@pytest.mark.parametrize("signal", [TimeSignal.FAST_WRONG, TimeSignal.SLOW_WRONG])
@pytest.mark.parametrize("difficulty", ["easy", "medium", "hard"])
def test_switching_answers_twice_is_reported_whatever_the_speed(
    signal: TimeSignal, difficulty: str
) -> None:
    assert classify_error(signal, difficulty, 2) == ErrorClass.CHANGED_MIND
