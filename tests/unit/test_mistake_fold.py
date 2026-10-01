"""The mistake-book fold: pure, deterministic, and the same however often it is replayed."""

import uuid
from datetime import UTC, datetime, timedelta

from app.modules.analytics.mistakes import Answered, due_at, fold_history
from app.modules.analytics.models import MistakeStatus

T0 = datetime(2026, 10, 1, 9, 0, tzinfo=UTC)


def answer(day: int, correct: bool) -> Answered:
    return Answered(uuid.UUID(int=day + 1), T0 + timedelta(days=day), correct)


def test_a_question_never_answered_wrongly_has_no_entry() -> None:
    assert fold_history([]) is None
    assert fold_history([answer(0, True), answer(1, True)]) is None


def test_a_wrong_answer_opens_an_entry_due_the_next_ist_day() -> None:
    state = fold_history([answer(0, False)])
    assert state is not None
    assert (state.status, state.wrong_count, state.correct_streak, state.step) == (
        MistakeStatus.OPEN,
        1,
        0,
        0,
    )
    assert state.next_review_at == due_at(T0, 1)


def test_due_is_ist_midnight_whatever_the_hour() -> None:
    late = datetime(2026, 10, 1, 20, 0, tzinfo=UTC)  # 01:30 IST on 2 Oct
    assert due_at(late, 1) == datetime(2026, 10, 2, 18, 30, tzinfo=UTC)  # 00:00 IST on 3 Oct
    early = datetime(2026, 10, 1, 0, 30, tzinfo=UTC)  # 06:00 IST on 1 Oct
    assert due_at(early, 1) == datetime(2026, 10, 1, 18, 30, tzinfo=UTC)  # 00:00 IST on 2 Oct


def test_correct_answers_climb_the_ladder_then_resolve() -> None:
    steps = fold_history([answer(0, False), answer(2, True)])
    assert steps is not None
    assert (steps.step, steps.correct_streak, steps.status) == (1, 1, MistakeStatus.OPEN)
    assert steps.next_review_at == due_at(T0 + timedelta(days=2), 3)

    done = fold_history([answer(0, False), answer(2, True), answer(6, True), answer(14, True)])
    assert done is not None
    assert done.status == MistakeStatus.RESOLVED
    assert done.next_review_at is None
    assert done.resolved_at == T0 + timedelta(days=14)
    assert done.wrong_count == 1


def test_a_wrong_answer_restarts_the_ladder_and_reopens_a_resolved_entry() -> None:
    state = fold_history(
        [answer(0, False), answer(1, True), answer(2, True), answer(3, True), answer(10, False)]
    )
    assert state is not None
    assert (state.status, state.wrong_count, state.correct_streak, state.step) == (
        MistakeStatus.OPEN,
        2,
        0,
        0,
    )
    assert state.resolved_at is None
    assert state.first_wrong_at == T0
    assert state.last_wrong_at == T0 + timedelta(days=10)


def test_a_correct_answer_after_resolution_changes_nothing() -> None:
    base = [answer(0, False), answer(1, True), answer(2, True), answer(3, True)]
    assert fold_history([*base, answer(30, True)]) == fold_history(base)


def test_the_ladder_stops_at_its_last_rung() -> None:
    state = fold_history(
        [answer(0, False), answer(1, True), answer(2, True)], ladder_days=(1, 3), resolve_streak=9
    )
    assert state is not None
    assert state.step == 1
    assert state.next_review_at == due_at(T0 + timedelta(days=2), 3)


def test_folding_the_same_history_twice_gives_the_same_state() -> None:
    history = [answer(0, False), answer(1, True), answer(5, False), answer(6, True)]
    assert fold_history(history) == fold_history(list(history))
