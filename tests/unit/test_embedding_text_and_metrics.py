"""Embedding text format and retrieval metrics: pure logic, exact expected values."""

import math

import pytest

from app.modules.ai import eval_metrics as m
from app.modules.ai.embedding_text import EmbeddingFields, build_embedding_text, text_hash


def _fields(**overrides: object) -> EmbeddingFields:
    base: dict[str, object] = {
        "stem": " गुप्त वंश का संस्थापक कौन था? ",
        "options": {"B": "चंद्रगुप्त", "A": "श्रीगुप्त"},
        "language": "hi",
        "exam": "BSSC Exams",
        "year": 2010,
        "subject": "History",
        "topic": "Gupta Empire",
        "difficulty": "medium",
        "question_type": "direct_fact",
        "pattern": "single_correct_mcq",
    }
    return EmbeddingFields(**{**base, **overrides})  # type: ignore[arg-type]


def test_text_has_the_documented_shape_and_sorted_options() -> None:
    assert build_embedding_text(_fields()) == (
        "Exam: BSSC Exams\nYear: 2010\nSubject: History\nTopic: Gupta Empire\n"
        "Difficulty: medium\nQuestion Type: direct_fact\nPattern: single_correct_mcq\n"
        "Language: hi\nQuestion:\nगुप्त वंश का संस्थापक कौन था?\nOptions:\nA. श्रीगुप्त\nB. चंद्रगुप्त"
    )


def test_missing_optional_fields_are_omitted_not_blank() -> None:
    text = build_embedding_text(_fields(subtopic=None, stage=None, year=None, exam=""))
    assert "Subtopic" not in text
    assert "Stage" not in text
    assert "Year" not in text
    assert "Exam:" not in text


def test_the_answer_can_never_appear_because_there_is_no_field_for_it() -> None:
    assert "answer" not in set(EmbeddingFields.__dataclass_fields__)
    assert "answer" not in build_embedding_text(_fields()).lower()


def test_text_is_deterministic_and_hash_tracks_content() -> None:
    a, b = build_embedding_text(_fields()), build_embedding_text(_fields())
    assert a == b
    assert text_hash(a) == text_hash(b)
    assert text_hash(a) != text_hash(build_embedding_text(_fields(topic="Mauryan Empire")))
    assert len(text_hash(a)) == 32


def test_null_option_values_keep_their_position() -> None:
    text = build_embedding_text(_fields(options={"A": "x", "B": None, "C": "z"}))  # type: ignore[dict-item]
    assert "A. x\nB. \nC. z" in text


RANKED = ["d1", "d2", "d3", "d4", "d5"]


def test_recall_hit_precision() -> None:
    relevant = {"d2", "d9"}
    assert m.recall_at_k(RANKED, relevant, 1) == 0.0
    assert m.recall_at_k(RANKED, relevant, 2) == 0.5
    assert m.hit_at_k(RANKED, relevant, 1) == 0.0
    assert m.hit_at_k(RANKED, relevant, 2) == 1.0
    assert m.precision_at_k(RANKED, relevant, 4) == 0.25


def test_reciprocal_rank() -> None:
    assert m.reciprocal_rank(RANKED, {"d3"}) == pytest.approx(1 / 3)
    assert m.reciprocal_rank(RANKED, {"zz"}) == 0.0


def test_ndcg_is_one_for_a_perfect_ranking_and_lower_otherwise() -> None:
    assert m.ndcg_at_k(["a", "b", "x"], {"a", "b"}, 3) == pytest.approx(1.0)
    worse = m.ndcg_at_k(["x", "a", "b"], {"a", "b"}, 3)
    expected = (1 / math.log2(3) + 1 / math.log2(4)) / (1 + 1 / math.log2(3))
    assert worse == pytest.approx(expected)
    assert worse < 1.0


def test_metrics_without_relevant_items_are_refused() -> None:
    with pytest.raises(ValueError, match="undefined"):
        m.recall_at_k(RANKED, set(), 5)
    with pytest.raises(ValueError, match="undefined"):
        m.ndcg_at_k(RANKED, set(), 5)


def test_overlap_is_ann_recall_against_exact() -> None:
    assert m.overlap_at_k(["a", "b", "c"], ["a", "b", "d"], 3) == pytest.approx(2 / 3)
    assert m.overlap_at_k([], [], 5) == 1.0


def test_percentile_nearest_rank() -> None:
    values = [10.0, 20.0, 30.0, 40.0, 50.0]
    assert m.percentile(values, 50) == 30.0
    assert m.percentile(values, 95) == 50.0
    assert m.percentile(values, 1) == 10.0
    with pytest.raises(ValueError, match="no values"):
        m.percentile([], 50)
