"""Explanation output parsing and validation: pure logic."""

from types import SimpleNamespace

import pytest

from app.modules.ai.explanations import (
    ExplanationParseError,
    _Basis,
    parse_explanation,
    validate_output,
)

RIGHT_HI = "यह विकल्प सही है क्योंकि प्रश्न में दिए गए तथ्य इसी की ओर संकेत करते हैं। इसे याद रखने के लिए संदर्भ देखें।"
WRONG_HI = "यह विकल्प गलत है क्योंकि यह प्रश्न के तथ्य से मेल नहीं खाता और अक्सर इसी से भ्रम होता है।"

# ── pure parsing and validation ──────────────────────────────────────────────────────────────


def _basis(chosen: list[str], language: str = "hi", correct: list[str] | None = None) -> _Basis:
    return _Basis(
        question=SimpleNamespace(correct_options=correct or ["D"]),  # type: ignore[arg-type]
        translation=SimpleNamespace(stem="प्रश्न 1", options={"A": "2"}, explanation=None),  # type: ignore[arg-type]
        subject="",
        topic="",
        chosen=chosen,
        language=language,
        digest=b"",
    )


def _parsed(**overrides: str) -> dict[str, str]:
    return {"key": "D", "chosen": "A", "why_wrong": WRONG_HI, "why_right": RIGHT_HI} | overrides


def test_a_well_formed_output_validates() -> None:
    assert validate_output(_parsed(), _basis(["A"])) is None


@pytest.mark.parametrize(
    ("overrides", "needle"),
    [
        ({"key": "B"}, "answer key"),
        ({"chosen": "B"}, "chosen option"),
        ({"chosen": "NONE"}, "chosen option"),
        ({"why_right": ""}, "correct answer"),
        ({"why_wrong": ""}, "wrong choice"),
        ({"why_right": "x" * 1300}, "too long"),
        ({"why_right": "This is the right answer because the facts say so."}, "language"),
    ],
)
def test_bad_outputs_are_rejected_with_a_reason(overrides: dict[str, str], needle: str) -> None:
    problem = validate_output(_parsed(**overrides), _basis(["A"]))
    assert problem is not None
    assert needle in problem


def test_skipping_expects_none_echoed() -> None:
    assert validate_output(_parsed(chosen="NONE", why_wrong=""), _basis([])) is None


def test_parser_is_strict() -> None:
    ok = "<key>D</key><chosen>A</chosen><why_wrong>w</why_wrong><why_right>r</why_right>"
    assert parse_explanation("noise " + ok)["key"] == "D"
    with pytest.raises(ExplanationParseError, match="missing"):
        parse_explanation(ok.replace("<key>D</key>", ""))
    with pytest.raises(ExplanationParseError, match="repeated"):
        parse_explanation(ok + "<key>D</key>")


def test_numbers_not_present_in_the_question_are_rejected() -> None:
    invented = _parsed(why_right=RIGHT_HI + " यह 5वीं शताब्दी की बात है।")
    problem = validate_output(invented, _basis(["A"]))
    assert problem is not None
    assert "numbers" in problem
    present = _parsed(why_right=RIGHT_HI + " विकल्प 2 देखें।")
    assert validate_output(present, _basis(["A"])) is None
