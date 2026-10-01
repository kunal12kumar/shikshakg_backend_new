"""Recommendation rules v1: candidates, scores, diversification and wording (no database)."""

from decimal import Decimal

import pytest

from app.modules.recommendations.rules import (
    Candidate,
    ReasonCode,
    TopicFact,
    rank,
    revision_candidate,
    weak_topic_candidates,
    wording,
)


def fact(n: int, mastery: str, confidence: str = "60", attempted: int = 10) -> TopicFact:
    return TopicFact(f"t{n}", f"Topic {n}", Decimal(mastery), Decimal(confidence), attempted)


def cand(key: str, reason: ReasonCode, score: str) -> Candidate:
    return Candidate(key, reason, Decimal(score))


def test_no_revision_candidate_without_anything_due() -> None:
    assert revision_candidate(0, 5) is None


def test_revision_scores_rise_with_the_backlog_and_cap_at_one() -> None:
    small = revision_candidate(1, 1)
    big = revision_candidate(30, 40)
    huge = revision_candidate(500, 600)
    assert small is not None
    assert big is not None
    assert huge is not None
    assert Decimal("0.9") < small.score < big.score
    assert big.score == huge.score == Decimal("1.0000")
    assert small.action_kind == "practice_mistakes"
    assert big.action_params == {"count": 20}  # never asks for more than 20 at a time


def test_only_weak_topics_with_enough_evidence_are_candidates() -> None:
    found = weak_topic_candidates(
        [
            fact(1, "30"),  # weak, solid evidence
            fact(2, "80"),  # strong
            fact(3, "60"),  # exactly on the line is not weak
            fact(4, "20", confidence="39"),  # weak but too little evidence
            fact(5, "59.9", confidence="40"),  # just weak, just enough evidence
        ]
    )
    assert {c.facts["topic_id"] for c in found} == {"t1", "t5"}


def test_weaker_topics_score_higher_and_at_most_three_are_kept() -> None:
    topics = [fact(n, str(10 + n * 8)) for n in range(1, 7)]  # 18, 26, 34, 42, 50, 58
    found = weak_topic_candidates(topics)
    assert [c.facts["topic_id"] for c in found] == ["t1", "t2", "t3"]
    assert found[0].score > found[1].score > found[2].score
    assert all(Decimal("0.5") <= c.score <= Decimal("0.9") for c in found)
    assert found[0].action_kind == "practice_adaptive"


def test_more_evidence_lifts_the_score_of_an_equally_weak_topic() -> None:
    light = weak_topic_candidates([fact(1, "30", confidence="40")])[0]
    heavy = weak_topic_candidates([fact(1, "30", confidence="90")])[0]
    assert heavy.score > light.score


def test_revision_always_outranks_any_weak_topic() -> None:
    revision = revision_candidate(1, 1)
    weakest = weak_topic_candidates([fact(1, "0", confidence="100")])
    assert revision is not None
    assert revision.score > weakest[0].score


def test_rank_orders_by_score_then_key_and_is_deterministic() -> None:
    items = [
        cand("b", ReasonCode.LOW_MASTERY, "0.7"),
        cand("a", ReasonCode.LOW_MASTERY, "0.7"),
        cand("c", ReasonCode.REVISION_DUE, "0.95"),
    ]
    assert [c.key for c in rank(items)] == ["c", "a", "b"]
    assert [c.key for c in rank(list(reversed(items)))] == ["c", "a", "b"]


def test_rank_caps_each_reason_and_the_total() -> None:
    items = [cand(f"w{n}", ReasonCode.LOW_MASTERY, f"0.{50 + n}") for n in range(6)]
    items.append(cand("r", ReasonCode.REVISION_DUE, "0.91"))
    kept = rank(items, max_per_reason=2)
    assert [c.key for c in kept] == ["r", "w5", "w4"]
    assert len(rank(items, limit=2, max_per_reason=9)) == 2


def test_duplicate_keys_keep_the_best_score() -> None:
    kept = rank(
        [cand("x", ReasonCode.LOW_MASTERY, "0.6"), cand("x", ReasonCode.LOW_MASTERY, "0.8")]
    )
    assert [(c.key, c.score) for c in kept] == [("x", Decimal("0.8"))]


@pytest.mark.parametrize("language", ["en", "hi", "fr"])
def test_wording_fills_in_the_facts_in_every_language(language: str) -> None:
    title, reason = wording(
        ReasonCode.LOW_MASTERY,
        language,
        {"topic_name": "Gupta Age", "mastery_pct": "42.5", "attempted": 12},
    )
    assert "Gupta Age" in title
    assert "42.5" in reason
    assert "12" in reason


def test_hindi_wording_is_in_devanagari_and_unknown_languages_fall_back_to_english() -> None:
    hi_title, _ = wording(ReasonCode.REVISION_DUE, "hi", {"due_count": 3})
    en_title, _ = wording(ReasonCode.REVISION_DUE, "en", {"due_count": 3})
    assert any("ऀ" <= ch <= "ॿ" for ch in hi_title)
    assert wording(ReasonCode.REVISION_DUE, "fr", {"due_count": 3})[0] == en_title
