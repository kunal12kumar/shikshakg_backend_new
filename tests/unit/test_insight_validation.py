"""Insight parsing, the number guard and the deterministic fallback (no database, no model)."""

import json

import pytest

from app.modules.ai.insights import (
    InsightFacts,
    TopicFact,
    _template,
    parse_insight,
    validate_insight,
)


def _topic(
    name: str, attempted: int, correct: int, *, small: bool = False, seconds: int | None = 30
) -> TopicFact:
    accuracy = f"{correct / attempted * 100:.1f}" if attempted else "0"
    return TopicFact(
        topic_name=name,
        subject_name="History",
        total=attempted,
        attempted=attempted,
        correct=correct,
        incorrect=attempted - correct,
        accuracy_pct=accuracy,
        avg_seconds=seconds,
        small_sample=small,
    )


def _facts(*topics: TopicFact, language: str = "en") -> InsightFacts:
    attempted = sum(t.attempted for t in topics)
    correct = sum(t.correct for t in topics)
    return InsightFacts(
        exam_slug="ssc-cgl",
        attempt_count=2,
        language=language,
        overall_attempted=attempted,
        overall_correct=correct,
        overall_accuracy_pct=f"{correct / attempted * 100:.1f}" if attempted else "0",
        topics=list(topics),
    )


FACTS = _facts(_topic("Mauryan Empire", 10, 3), _topic("Gupta Age", 8, 7))
GOOD = {
    "strengths": "Gupta Age went well: 7 of 8 correct.",
    "focus": "Mauryan Empire needs work, with 3 of 10 correct.",
    "next_step": "Revisit Mauryan Empire notes, then try a short quiz.",
}


def test_parser_reads_three_tags() -> None:
    text = "<strengths>a</strengths>\n<focus>b</focus><next_step>c</next_step>"
    assert parse_insight(text) == {"strengths": "a", "focus": "b", "next_step": "c"}


@pytest.mark.parametrize(
    "text",
    [
        "no tags at all",
        "<strengths>a</strengths><focus>b</focus>",
        "<strengths>a</strengths><strengths>a2</strengths><focus>b</focus><next_step>c</next_step>",
    ],
)
def test_parser_rejects_missing_or_repeated_tags(text: str) -> None:
    with pytest.raises(ValueError, match="tag"):
        parse_insight(text)


def test_a_clean_note_passes() -> None:
    assert validate_insight(GOOD, FACTS) is None


def test_numbers_from_the_facts_pass_including_devanagari_digits() -> None:
    parsed = {**GOOD, "focus": "मौर्य साम्राज्य में १० में से ३ सही।"}
    assert validate_insight(parsed, FACTS) is None


def test_an_invented_number_is_rejected() -> None:
    parsed = {**GOOD, "focus": "Mauryan Empire: you are 99 percent ready."}
    reason = validate_insight(parsed, FACTS)
    assert reason is not None
    assert "99" in reason


def test_a_rounded_percentage_is_rejected() -> None:
    # facts say 30.0 and 87.5; "88" or "30%" computed by the model is not in the facts
    parsed = {**GOOD, "strengths": "Gupta Age accuracy is about 88 percent."}
    assert validate_insight(parsed, FACTS) is not None


def test_empty_or_oversized_sections_are_rejected() -> None:
    assert validate_insight({**GOOD, "next_step": "  "}, FACTS) == "next_step is empty"
    assert validate_insight({**GOOD, "focus": "x" * 401}, FACTS) == "focus is too long"


def test_facts_json_carries_no_ids_and_keeps_hindi_readable() -> None:
    facts = _facts(_topic("मौर्य साम्राज्य", 5, 2, small=False), language="hi")
    blob = facts.to_json()
    assert "मौर्य साम्राज्य" in blob  # not \u-escaped
    data = json.loads(blob)
    assert set(data) == {"exam", "attempts_analysed", "overall", "topics"}
    assert set(data["topics"][0]) == {
        "topic",
        "subject",
        "total",
        "attempted",
        "correct",
        "incorrect",
        "accuracy_pct",
        "avg_seconds_per_question",
        "small_sample",
    }


def test_template_orders_numerically_not_as_text() -> None:
    # As strings "9.0" sorts after "50.0"; the weakest topic must still come first.
    facts = _facts(_topic("Strong", 10, 5), _topic("Weakest", 100, 9))
    note = _template(facts, "en")
    assert "Weakest" in note["focus"]
    assert "Weakest" in note["next_step"]
    assert "Strong" in note["strengths"]


def test_template_in_hindi_and_with_no_strengths() -> None:
    facts = _facts(_topic("Only", 10, 1), language="hi")
    note = _template(facts, "hi")
    assert "Only" in note["focus"]
    assert all(note.values())
    assert validate_insight(note, facts) is None  # the fallback obeys its own number rule


def test_template_ignores_topics_with_nothing_attempted() -> None:
    facts = _facts(_topic("Untouched", 0, 0, seconds=None))
    note = _template(facts, "en")
    assert "Untouched" not in note["focus"]
