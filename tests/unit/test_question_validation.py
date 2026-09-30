"""The content rules shared by the importer and the admin editor."""

from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.modules.questions.models import Difficulty, Language, Pattern, QuestionType, SourceType
from app.modules.questions.validation import (
    ContentError,
    check_answer_key,
    clean_options,
    content_hash,
    normalize_paper_code,
    normalize_slug,
    parse_answer,
    parse_import_record,
    script_mismatch,
)
from tests.question_helpers import pyq_record, with_changes

SPEC_EXAMPLE: dict[str, Any] = {
    "question_id": "history_266",
    "content": {
        "question": "Which city served as the capital of the Mauryan Empire?",
        "options": {"A": "Taxila", "B": "Ujjain", "C": "Mathura", "D": "Pataliputra"},
        "answer": "D",
    },
    "embedding_text": "Exam: Bihar Inspector Examination\n...",
    "metadata": {
        "source_type": "PYQ",
        "exam_id": "bihar_inspector",
        "exam_name": "Bihar Inspector Examination",
        "exam_stage": "prelims",
        "paper_id": "BI_2025_PRELIMS_01",
        "year": 2025,
        "date": "2025-05-18",
        "question_number": 266,
        "subject_id": "history",
        "subject_name": "History",
        "topic_id": "mauryan_empire",
        "topic_name": "Mauryan Empire",
        "subtopic_id": "mauryan_capital",
        "subtopic_name": "Mauryan Capital",
        "language": "hi",
        "difficulty": "easy",
        "question_type": "direct_fact",
        "pattern": "single_correct_mcq",
    },
}


def _error(raw: Any) -> ContentError:
    with pytest.raises(ContentError) as caught:
        parse_import_record(raw)
    return caught.value


def test_the_spec_example_parses_and_normalises() -> None:
    record = parse_import_record(SPEC_EXAMPLE)
    assert record.external_id == "history_266"
    assert record.source_type == SourceType.PYQ
    assert (record.exam_slug, record.stage_slug) == ("bihar-inspector", "prelims")
    assert (record.subject_slug, record.topic_slug, record.subtopic_slug) == (
        "history",
        "mauryan-empire",
        "mauryan-capital",
    )
    assert (record.paper_code, record.year, record.question_number) == (
        "BI_2025_PRELIMS_01",
        2025,
        266,
    )
    assert record.correct_options == ["D"]
    assert record.language == Language.HINDI
    assert (record.difficulty, record.question_type, record.pattern) == (
        Difficulty.EASY,
        QuestionType.DIRECT_FACT,
        Pattern.SINGLE_CORRECT_MCQ,
    )
    # The spec's own example is labelled Hindi but written in English: flagged, not rejected.
    assert record.warnings == [{"code": "language_script_mismatch", "language": "hi"}]


def test_forgiving_about_case_and_names() -> None:
    raw = with_changes(
        pyq_record(1),
        metadata__source_type="pyq",
        metadata__language="English",
        metadata__difficulty="Medium",
        metadata__pattern="Single Correct MCQ",
        metadata__question_type="Assertion Reason",
    )
    record = parse_import_record(raw)
    assert record.source_type == SourceType.PYQ
    assert record.language == Language.ENGLISH
    assert record.difficulty == Difficulty.MEDIUM
    assert record.question_type == QuestionType.ASSERTION_REASON


def test_unknown_question_type_becomes_other_with_a_warning() -> None:
    record = parse_import_record(with_changes(pyq_record(1), metadata__question_type="riddle"))
    assert record.question_type == QuestionType.OTHER
    assert {"code": "question_type_unknown", "value": "riddle"} in record.warnings


def test_year_is_taken_from_the_date_and_must_agree() -> None:
    raw = with_changes(pyq_record(1), metadata__year=None)
    assert parse_import_record(raw).year == 2024
    assert _error(with_changes(pyq_record(1), metadata__year=2023)).code == "year_date_mismatch"


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"metadata__paper_id": None}, "pyq_fields_missing"),
        ({"metadata__question_number": None}, "pyq_fields_missing"),
        ({"metadata__source_type": "AI_GENERATED"}, "unsupported_source_type"),
        ({"metadata__source_type": "ADMIN_CREATED"}, "paper_only_for_pyq"),
        ({"metadata__topic_id": None}, "subtopic_requires_topic"),
        ({"metadata__language": "fr"}, "invalid_record"),
        ({"metadata__difficulty": None}, "invalid_record"),
        ({"content__question": "   "}, "invalid_record"),
        ({"content__answer": "E"}, "answer_not_in_options"),
        ({"content__answer": "A,B"}, "answer_pattern_mismatch"),
        ({"content__options": {"A": "x"}}, "invalid_options"),
        ({"content__options": {"A": "x", "C": "y"}}, "invalid_options"),
        ({"content__options": {"A": "x", "B": " "}}, "invalid_options"),
        ({"metadata__paper_id": "bad code!"}, "invalid_paper_code"),
    ],
)
def test_invalid_records_fail_with_a_precise_code(changes: dict[str, Any], code: str) -> None:
    assert _error(with_changes(pyq_record(1), **changes)).code == code


def test_non_pyq_records_need_a_stable_id() -> None:
    raw = with_changes(
        pyq_record(1),
        metadata__source_type="ADMIN_CREATED",
        metadata__paper_id=None,
        metadata__question_number=None,
    )
    assert parse_import_record(raw).paper_code is None
    raw["question_id"] = None
    assert _error(raw).code == "question_id_required"


def test_a_record_must_be_an_object() -> None:
    assert _error(["not", "an", "object"]).code == "invalid_record"
    assert _error({"content": {}}).code == "invalid_record"


def test_multi_correct_answers() -> None:
    raw = with_changes(pyq_record(1), metadata__pattern="multi_correct_mcq", content__answer="c, a")
    assert parse_import_record(raw).correct_options == ["A", "C"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [("D", ["D"]), ("d", ["D"]), ("A,C", ["A", "C"]), ("C; A", ["A", "C"]), (["b"], ["B"])],
)
def test_parse_answer(value: Any, expected: list[str]) -> None:
    assert parse_answer(value) == expected


@pytest.mark.parametrize("value", ["", "Z", 3, None, ["A", 1]])
def test_parse_answer_rejects(value: Any) -> None:
    with pytest.raises(ContentError):
        parse_answer(value)


def test_clean_options_normalises_keys_and_order() -> None:
    assert clean_options({"b": " two ", "a": "one"}) == {"A": "one", "B": "two"}
    with pytest.raises(ContentError):
        clean_options({"A": "one", "a": "again"})


def test_check_answer_key() -> None:
    check_answer_key(["B"], ["A", "B"], Pattern.SINGLE_CORRECT_MCQ)
    with pytest.raises(ContentError):
        check_answer_key(["C"], ["A", "B"], Pattern.SINGLE_CORRECT_MCQ)


def test_slug_and_paper_code_normalisation() -> None:
    assert normalize_slug(" Mauryan_Empire ") == "mauryan-empire"
    assert normalize_slug("SSC  CGL") == "ssc-cgl"
    assert normalize_paper_code(" bi 2025 prelims 01") == "BI_2025_PRELIMS_01"


def test_script_mismatch() -> None:
    assert script_mismatch("Which city?", Language.HINDI)
    assert not script_mismatch("कौन सा नगर?", Language.HINDI)
    assert script_mismatch("कौन सा नगर?", Language.ENGLISH)
    assert not script_mismatch("Which city? (H2O)", Language.ENGLISH)


# The scripts question text is written in: English (Latin) and Hindi (Devanagari). Not "all of
# Unicode": e.g. Turkish dotless i (U+0131) upper-cases to "I", which case-folds to "i", so no caseless
# hash could make `upper()` invisible for every script (Hypothesis found exactly that).
_ALPHABET = st.sampled_from(
    [chr(c) for c in range(0x20, 0x7F)] + [chr(c) for c in range(0x0900, 0x0980)]
)
_TEXT = st.text(alphabet=_ALPHABET, min_size=1, max_size=40).filter(lambda t: t.strip() != "")


@given(stem=_TEXT, a=_TEXT, b=_TEXT)
def test_content_hash_ignores_case_and_spacing(stem: str, a: str, b: str) -> None:
    base = content_hash(stem, {"A": a, "B": b})
    assert content_hash(f"  {stem.upper()}  ", {"B": f" {b} ", "A": a.upper()}) == base
    assert len(base) == 32


@given(stem=_TEXT, a=_TEXT, b=_TEXT)
def test_content_hash_depends_on_which_option_says_what(stem: str, a: str, b: str) -> None:
    if a.casefold() != b.casefold():
        assert content_hash(stem, {"A": a, "B": b}) != content_hash(stem, {"A": b, "B": a})


def test_content_hash_is_unicode_form_insensitive() -> None:
    composed, decomposed = "été", "été"  # été, NFC vs NFD
    assert content_hash(composed, {"A": "x", "B": "y"}) == content_hash(
        decomposed, {"A": "x", "B": "y"}
    )
