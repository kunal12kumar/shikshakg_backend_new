"""The layout engine on synthetic glyphs: every case here was met in a real Hindi PYQ book
(Phase 2b report): hanging-indent columns, a numbered table inside a question, sources that
continue in the next column, shifts, unclosed brackets, answer-key tables, chapter restarts."""

from datetime import date

from app.modules.pdf_extraction.layout import (
    Glyph,
    PageText,
    _source_bracket,
    columns,
    find_questions,
    key_pairs,
    leading_number,
    tokens_of,
)

W, H = 595.0, 842.0
CHAR = 5.0


def text_at(x: float, y_top: float, text: str, size: float = 10.0) -> list[Glyph]:
    """Glyphs for `text` starting at x, with its top at y_top points from the page top."""
    t = H - y_top
    return [Glyph(ch, x + i * CHAR, t - size, x + (i + 1) * CHAR, t) for i, ch in enumerate(text)]


def page(n: int, *pieces: list[Glyph]) -> PageText:
    return PageText(n, W, H, [g for piece in pieces for g in piece])


def question(
    n: int, x: float, y: float, stem: str, source: str | None = "(BSSC Auditor, 07.10.2012)"
) -> tuple[list[Glyph], float]:
    glyphs = text_at(x, y, f"{n}.") + text_at(x + 18, y, stem)
    y += 16
    for k, word in enumerate(["alpha", "beta", "gamma", "delta"], 1):
        glyphs += text_at(x + 18, y, f"({k}) {word}")
        y += 16
    if source:
        glyphs += text_at(x + 18, y, source)
        y += 16
    return glyphs, y + 6


def test_tokens_and_numbers() -> None:
    tokens = tokens_of(text_at(40, 100, "12. who ruled?"))
    assert [t.text for t in tokens] == ["12.", "who", "ruled?"]
    assert leading_number(tokens) == 12
    split = tokens_of(text_at(40, 100, "284") + text_at(58, 100, ". next"))
    assert leading_number(split) == 284  # the dot printed as its own token
    assert leading_number(tokens_of(text_at(40, 100, "A. lothal"))) is None


def test_key_pairs() -> None:
    assert key_pairs(tokens_of(text_at(40, 100, "1. (4) 26. (2) 51. (1)"))) == [
        (1, "D"),
        (26, "B"),
        (51, "A"),
    ]


def test_columns_come_from_aligned_numbers_not_from_tables() -> None:
    glyphs: list[Glyph] = []
    for i, n in enumerate((1, 2, 3)):
        glyphs += text_at(40, 100 + i * 120, f"{n}.")
        glyphs += text_at(240, 100 + i * 120, f"{n + 3}.")
    # numbered rows of a table inside a question, further right in the second column
    for i in range(4):
        glyphs += text_at(330, 500 + i * 20, f"{i + 1}.")
    tokens = [
        t
        for line_top in {g.t for g in glyphs}
        for t in tokens_of([g for g in glyphs if g.t == line_top])
    ]
    cols = columns(tokens, W)
    assert len(cols) == 2
    assert cols[0][0] < 40 < cols[0][1] <= 236 < cols[1][1]


def test_questions_flow_across_columns_and_pages() -> None:
    q1, y = question(1, 40, 100, "Who founded the Maurya empire?")
    q2, _ = question(2, 40, y, "Where is Sarnath?", source=None)
    # q2's source continues at the top of the second column
    top_of_col2 = text_at(258, 100, "(BSSC Auditor, 07.10.2012)")
    q3, _ = question(3, 240, 130, "Which script did Ashoka use?")
    q4, _ = question(4, 40, 100, "Who wrote Panchatantra?")
    result = find_questions([page(5, q1, q2, top_of_col2, q3), page(6, q4)])
    assert [q.number for q in result.questions] == [1, 2, 3, 4]
    two = result.questions[1]
    assert two.layer["src"] == "(BSSC Auditor, 07.10.2012)"
    assert two.source_date == date(2012, 10, 7)
    assert len(two.pieces) == 2  # bottom of column 1, top of column 2
    assert result.questions[3].pieces[0].page_no == 6
    assert result.questions[0].layer["o3"] == "gamma"


def test_statements_numbered_inside_a_question_are_not_questions() -> None:
    glyphs = text_at(40, 100, "7.") + text_at(58, 100, "Consider the statements:")
    glyphs += text_at(58, 116, "1. first statement") + text_at(58, 132, "2. second statement")
    y = 148.0
    for k in range(1, 5):
        glyphs += text_at(58, y, f"({k}) only {k}")
        y += 16
    glyphs += text_at(58, y, "(BPSC Exam, 10.09.2025)")
    q8, _ = question(8, 40, y + 30, "Next question?")
    result = find_questions([page(1, glyphs, q8)])
    assert [q.number for q in result.questions] == [7, 8]
    assert "1. first statement" in result.questions[0].layer["stem"]


def test_markers_are_the_last_complete_run() -> None:
    glyphs = text_at(40, 100, "9.") + text_at(
        58, 100, "Edicts use (1) Greek (2) Kharosthi (3) Aramaic"
    )
    y = 116.0
    for k in range(1, 5):
        glyphs += text_at(58, y, f"({k}) choice {k}")
        y += 16
    result = find_questions([page(1, glyphs)])
    q = result.questions[0]
    assert q.marker_count == 4
    assert q.layer["stem"] == "Edicts use (1) Greek (2) Kharosthi (3) Aramaic"
    assert q.layer["o4"] == "choice 4"


def test_source_brackets() -> None:
    plain = _source_bracket("x (BSSC Stenographer, 27.08.2006) ")
    assert plain is not None
    assert plain[1:] == (date(2006, 8, 27), "BSSC")
    shift = _source_bracket("(4) y (BSSC Inter Level (Pre) Exam, 10.12.2018 Shift 1)")
    assert shift is not None
    assert shift[1] == date(2018, 12, 10)
    unclosed = _source_bracket("(4) z (Bihar Police SI (Daroga) Exam, 22.12.2019 (Shift 1)")
    assert unclosed is not None
    assert unclosed[1] == date(2019, 12, 22)
    assert _source_bracket("a question about 1947 with no source") is None


def test_answer_key_table_closes_a_chapter() -> None:
    q1, y = question(1, 40, 100, "First?")
    q2, _ = question(2, 40, y, "Second?")
    key = text_at(40, 700, "1. (2) 2. (3) 3. (1) 4. (4)")
    heading = text_at(40, 676, "Answer Key")
    # chapter B restarts its numbering on the next page
    b1, y = question(1, 40, 100, "Chapter B first?")
    b2, _ = question(2, 40, y, "Chapter B second?")
    result = find_questions([page(10, q1, q2, heading, key), page(11, b1, b2)])
    assert [(q.section, q.number) for q in result.questions] == [(1, 1), (1, 2), (2, 1), (2, 2)]
    assert result.answer_keys == {1: {1: "B", 2: "C", 3: "A", 4: "D"}}
    assert result.key_pages == {10}
    assert all("Answer" not in q.layer.get("src", "") for q in result.questions)


def test_running_headers_and_large_headings_are_dropped() -> None:
    header = lambda n: text_at(400, 20, "History of India")  # noqa: E731
    heading = text_at(150, 60, "(A) Ancient India", size=16)
    q1, _ = question(1, 40, 100, "First?")
    q2, _ = question(2, 40, 100, "Second?")
    result = find_questions([page(1, header(1), heading, q1), page(2, header(2), q2)])
    texts = " ".join(" ".join(q.layer.values()) for q in result.questions)
    assert "History of India" not in texts
    assert "Ancient" not in texts
    assert [q.number for q in result.questions] == [1, 2]
