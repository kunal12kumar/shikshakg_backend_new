"""Recommendation rules v1: candidates, scores, diversification and wording (no database)."""

from decimal import Decimal

import pytest

from app.modules.recommendations.rules import (
    Candidate,
    Cta,
    Offer,
    ReasonCode,
    TopicFact,
    continue_course_candidate,
    lecture_for_weak_topic_candidates,
    next_test_candidate,
    practice_after_lecture_candidate,
    rank,
    resolve_access,
    revision_candidate,
    start_here_candidates,
    weak_topic_candidates,
    wording,
)


def fact(n: int, mastery: str, confidence: str = "60", attempted: int = 10) -> TopicFact:
    return TopicFact(
        f"t{n}", f"Topic {n}", Decimal(mastery), Decimal(confidence), attempted, f"topic-{n}"
    )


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
    assert found[0].action_kind == "practice_topic"
    assert found[0].action_params == {"topic_slug": "topic-1", "count": 10}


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


# ── access resolution and content candidates (8.1) ────────────────────────────────────────────


CTA = Cta("CGL_COURSE", "CGL Course", Decimal("999.00"), "INR")
CTAS = {"COURSE_ACCESS": CTA}


def lecture(free: bool = False, entitlement: str = "COURSE_ACCESS") -> Offer:
    return Offer("lecture", "lec-1", "Linear equations", free, entitlement)


def test_content_is_open_for_free_previews_staff_and_holders() -> None:
    held: set[str] = set()
    assert resolve_access(lecture(free=True), held=held, is_staff=False, ctas={}) is not None
    assert resolve_access(lecture(), held=held, is_staff=True, ctas={}) is not None
    opened = resolve_access(lecture(), held={"COURSE_ACCESS"}, is_staff=False, ctas={})
    assert opened is not None
    assert (opened.access, opened.target, opened.cta) == (
        "open",
        {"kind": "lecture", "id": "lec-1"},
        None,
    )


def test_locked_content_carries_only_a_purchase_prompt_and_never_its_id() -> None:
    locked = resolve_access(lecture(), held=set(), is_staff=False, ctas=CTAS)
    assert locked is not None
    assert (locked.access, locked.target, locked.cta) == ("locked", None, CTA)


def test_the_wrong_kind_of_access_does_not_unlock() -> None:
    # A test-series entitlement does not open a lecture, and the prompt is for the right product.
    locked = resolve_access(lecture(), held={"TEST_SERIES_ACCESS"}, is_staff=False, ctas=CTAS)
    assert locked is not None
    assert locked.access == "locked"


def test_locked_content_with_no_product_or_prompts_off_is_dropped() -> None:
    assert resolve_access(lecture(), held=set(), is_staff=False, ctas={}) is None
    assert resolve_access(lecture(), held=set(), is_staff=False, ctas=CTAS, prompts=False) is None
    # prompts off never hides content the student can actually open
    assert (
        resolve_access(lecture(free=True), held=set(), is_staff=False, ctas={}, prompts=False)
        is not None
    )


def test_weak_topic_lectures_cover_only_the_two_weakest_topics_that_have_one() -> None:
    topics = [fact(1, "10"), fact(2, "20"), fact(3, "30")]
    open_res = resolve_access(lecture(free=True), held=set(), is_staff=False, ctas={})
    offers = {t.topic_id: lecture(free=True) for t in topics}
    found = lecture_for_weak_topic_candidates(
        topics, offers, {t.topic_id: open_res for t in topics}
    )
    assert [c.facts["topic_id"] for c in found] == ["t1", "t2"]
    assert found[0].score > found[1].score
    assert all(c.action_kind == "lecture" for c in found)
    # no lecture, or one that resolved to nothing, means no candidate for that topic
    assert lecture_for_weak_topic_candidates(topics, {"t1": lecture(free=True)}, {"t1": None}) == []


def test_a_locked_candidate_is_a_purchase_and_has_no_content_target() -> None:
    topics = [fact(1, "10")]
    locked = resolve_access(lecture(), held=set(), is_staff=False, ctas=CTAS)
    (item,) = lecture_for_weak_topic_candidates(topics, {"t1": lecture()}, {"t1": locked})
    assert item.action_kind == "purchase"
    assert item.resolved is not None
    assert item.resolved.target is None


def test_continue_course_and_next_test_need_a_resolved_offer() -> None:
    locked = resolve_access(lecture(), held=set(), is_staff=False, ctas={})
    assert continue_course_candidate("c1", "Maths", Decimal("40"), lecture(), locked) is None
    test = Offer("test", "t-9", "Mock 3", True, "TEST_SERIES_ACCESS")
    open_res = resolve_access(test, held=set(), is_staff=False, ctas={})
    item = next_test_candidate(test, "CGL series", open_res)
    assert item is not None
    assert (item.action_kind, item.score) == ("test", Decimal("0.6000"))
    assert next_test_candidate(test, "CGL series", None) is None


def test_practice_after_a_lecture_is_open_practice_for_that_topic() -> None:
    item = practice_after_lecture_candidate("l1", "Gupta Age", "t1", "Gupta Age", "gupta-age")
    assert item.action_kind == "practice_topic"
    assert item.action_params["topic_slug"] == "gupta-age"
    assert item.resolved is None  # practice is not gated by content access


def test_start_here_orders_the_offers_and_skips_unresolved_ones() -> None:
    a = Offer("test", "t1", "Free mock", True, "TEST_SERIES_ACCESS")
    b = Offer("lecture", "l1", "Intro", True, "COURSE_ACCESS")
    ra = resolve_access(a, held=set(), is_staff=False, ctas={})
    rb = resolve_access(b, held=set(), is_staff=False, ctas={})
    first, second = start_here_candidates([a, b], [ra, rb])
    assert first.score > second.score
    assert [c.key for c in start_here_candidates([a, b], [None, rb])] == ["start_here:lecture:l1"]


def test_wording_of_a_locked_item_names_the_product_that_includes_it() -> None:
    facts = {"topic_name": "Gupta Age", "mastery_pct": "40.0"}
    _, reason = wording(ReasonCode.LECTURE_FOR_WEAK_TOPIC, "en", facts, product_title="CGL Course")
    assert reason.endswith("Included in CGL Course.")
    _, hindi = wording(ReasonCode.LECTURE_FOR_WEAK_TOPIC, "hi", facts, product_title="CGL Course")
    assert "CGL Course" in hindi


def test_no_locked_candidate_carries_a_content_id_anywhere_including_its_key() -> None:
    secret = "SECRET-ID-123"
    lec = Offer("lecture", secret, "Linear equations", False, "COURSE_ACCESS")
    tst = Offer("test", secret, "Mock 1", False, "TEST_SERIES_ACCESS")
    ctas = {"COURSE_ACCESS": CTA, "TEST_SERIES_ACCESS": CTA}
    locked_lec = resolve_access(lec, held=set(), is_staff=False, ctas=ctas)
    locked_tst = resolve_access(tst, held=set(), is_staff=False, ctas=ctas)
    items = [
        *lecture_for_weak_topic_candidates([fact(1, "10")], {"t1": lec}, {"t1": locked_lec}),
        continue_course_candidate(secret, "Maths", Decimal(10), lec, locked_lec),
        next_test_candidate(tst, "Series", locked_tst),
        *start_here_candidates([tst, lec], [locked_tst, locked_lec]),
    ]
    assert len(items) == 5
    for item in items:
        assert item is not None
        assert secret not in repr(item), item.key
