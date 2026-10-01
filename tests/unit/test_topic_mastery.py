"""Topic mastery v1: the fold is order-independent and idempotent, and the score behaves."""

import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.modules.analytics.mastery import Answer, MasteryParams, fold_topic, score
from app.modules.questions.models import SourceType

PARAMS = MasteryParams()
NOW = datetime(2026, 10, 1, 9, 0, tzinfo=UTC)


def ans(
    days_ago: float,
    correct: bool,
    difficulty: str = "medium",
    source: str = SourceType.PYQ.value,
) -> Answer:
    return Answer(NOW - timedelta(days=days_ago), correct, difficulty, source)


def test_nothing_to_fold_is_none() -> None:
    assert fold_topic([], PARAMS) is None


def test_evidence_is_taken_as_of_the_latest_answer() -> None:
    evidence = fold_topic([ans(10, True), ans(2, False)], PARAMS)
    assert evidence is not None
    assert evidence.last_answered_at == NOW - timedelta(days=2)
    assert (evidence.attempted, evidence.correct) == (2, 1)


def test_a_right_answer_to_a_hard_question_counts_for_more_than_to_an_easy_one() -> None:
    hard = fold_topic([ans(0, True, "hard")], PARAMS)
    easy = fold_topic([ans(0, True, "easy")], PARAMS)
    assert hard is not None
    assert easy is not None
    assert hard.weighted_right > easy.weighted_right


def test_a_wrong_answer_to_an_easy_question_counts_against_more_than_to_a_hard_one() -> None:
    easy = fold_topic([ans(0, False, "easy")], PARAMS)
    hard = fold_topic([ans(0, False, "hard")], PARAMS)
    assert easy is not None
    assert hard is not None
    assert easy.weighted_total > hard.weighted_total
    assert easy.weighted_right == hard.weighted_right == Decimal(0)


def test_older_answers_weigh_less_and_ai_questions_weigh_less_than_pyqs() -> None:
    old = fold_topic(
        [ans(0, False), ans(30, True)], PARAMS
    )  # the right answer is one half-life old
    assert old is not None
    assert old.weighted_right == Decimal("0.500000")
    ai = fold_topic([ans(0, True, source=SourceType.AI_GENERATED.value)], PARAMS)
    assert ai is not None
    assert ai.weighted_right == Decimal("0.700000")


def test_the_fold_ignores_input_order_and_repeats() -> None:
    history = [ans(d, d % 3 != 0, ["easy", "medium", "hard"][d % 3]) for d in range(1, 40)]
    shuffled = history.copy()
    random.Random(7).shuffle(shuffled)
    assert fold_topic(history, PARAMS) == fold_topic(shuffled, PARAMS)
    assert fold_topic(history, PARAMS) == fold_topic(list(history), PARAMS)


def test_one_lucky_answer_is_not_mastery() -> None:
    evidence = fold_topic([ans(0, True)], PARAMS)
    assert evidence is not None
    result = score(evidence, NOW, PARAMS)
    assert Decimal(50) < result.mastery_pct < Decimal(70)  # pulled toward the 50 % prior
    assert result.confidence_pct < Decimal(20)


def test_sustained_success_reads_as_high_mastery_with_high_confidence() -> None:
    evidence = fold_topic([ans(d * 0.2, True) for d in range(40)], PARAMS)
    assert evidence is not None
    result = score(evidence, NOW, PARAMS)
    assert result.mastery_pct > Decimal(85)
    assert result.confidence_pct > Decimal(60)


def test_sustained_failure_reads_as_low_mastery() -> None:
    evidence = fold_topic([ans(d * 0.2, False) for d in range(40)], PARAMS)
    assert evidence is not None
    assert score(evidence, NOW, PARAMS).mastery_pct < Decimal(15)


def test_idle_time_lowers_confidence_and_pulls_a_strong_topic_toward_the_prior() -> None:
    evidence = fold_topic([ans(d * 0.2, True) for d in range(40)], PARAMS)
    assert evidence is not None
    fresh = score(evidence, NOW, PARAMS)
    idle = score(evidence, NOW + timedelta(days=90), PARAMS)
    assert idle.confidence_pct < fresh.confidence_pct
    assert Decimal(50) < idle.mastery_pct < fresh.mastery_pct


def test_scoring_before_the_latest_answer_does_not_inflate_the_evidence() -> None:
    evidence = fold_topic([ans(0, True)], PARAMS)
    assert evidence is not None
    assert score(evidence, NOW - timedelta(days=5), PARAMS) == score(evidence, NOW, PARAMS)
