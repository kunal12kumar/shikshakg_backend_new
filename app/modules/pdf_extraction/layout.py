"""Question layout from positioned glyphs (pure: no PDF or OCR library in here).

Input is every page's glyphs with boxes, either from the PDF's text layer or, for scanned pages,
from page OCR. In Hindi books the text layer's *Devanagari* is often garbled (the font maps some
glyphs to wrong characters) but its *positions, digits, Latin letters and brackets are exact*.
So the text layer is used for structure only:

* columns start where question numbers line up (hanging indent);
* lines are grouped by vertical centre (Devanagari and Latin glyph baselines differ);
* a question runs from its number to the next expected number, across column and page breaks;
* its option markers are the last complete "(1)…(4)" run before its source;
* its source is the bracket matched back from the last "dd.mm.yyyy)" date;
* answer-key tables ("1. (4)  26. (2) …") close a section and supply its answers.

The Devanagari itself is read by OCR per question piece (see `assemble.py`).
"""

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date

NUMBER = re.compile(r"^(\d{1,3})\.$")
MARKER = re.compile(r"\((\d)\)")
# "dd.mm.yyyy)" or "dd.mm.yyyy प्रथम पाली)": a shift may follow the date inside the bracket.
DATE = re.compile(r"(\d{1,2})\s*[./-]\s*(\d{1,2})\s*[./-]\s*(\d{4})[^()\d]{0,40}\)")
BODY = re.compile(r"\(\s*([A-Z][A-Z.]{1,9})\b")
KEY_PAIR = re.compile(r"(\d{1,3})\s*\.\s*\(\s*([1-4])\s*\)")
LETTER_KEY = "ABCDEFGH"

LINE_TOLERANCE = 5.0  # points between glyph centres on one line
TOKEN_GAP = 2.5  # points of horizontal gap that end a token


@dataclass(slots=True)
class Glyph:
    c: str
    l: float  # noqa: E741 — PDF box: left, bottom, right, top (points, origin bottom-left)
    b: float
    r: float
    t: float

    @property
    def mid(self) -> float:
        return (self.t + self.b) / 2


@dataclass(slots=True)
class PageText:
    page_no: int
    width: float
    height: float
    glyphs: list[Glyph]


@dataclass(slots=True)
class Token:
    text: str
    l: float  # noqa: E741
    r: float
    t: float
    b: float
    glyphs: list[Glyph]


@dataclass(slots=True)
class Line:
    page_no: int
    column: int
    x0: float
    x1: float
    t: float
    b: float
    glyphs: list[Glyph]
    tokens: list[Token]


@dataclass(slots=True)
class Anchor:
    kind: str  # "o1".."o4" or "src"
    line: int  # index into the piece's lines
    l: float  # noqa: E741
    r: float


@dataclass(slots=True)
class Piece:
    """The part of a question on one page column: the crop to OCR and its anchors."""

    page_no: int
    x0: float
    x1: float
    top: float
    bottom: float
    lines: list[tuple[float, float]]  # (top, bottom) per line
    anchors: list[Anchor]
    ascii_runs: list[Token]


@dataclass(slots=True)
class FoundQuestion:
    section: int
    number: int
    pieces: list[Piece]
    layer: dict[str, str]  # text-layer reading per field: stem, o1..o4, src
    source_date: date | None = None
    source_body: str | None = None
    marker_count: int = 0


@dataclass(slots=True)
class LayoutResult:
    questions: list[FoundQuestion] = field(default_factory=list)
    # section → {question number → answer letter}, from the answer-key tables
    answer_keys: dict[int, dict[int, str]] = field(default_factory=dict)
    key_pages: set[int] = field(default_factory=set)
    question_pages: Counter[int] = field(default_factory=Counter)


# ── lines and tokens ─────────────────────────────────────────────────────────────────────────


def tokens_of(glyphs: list[Glyph]) -> list[Token]:
    tokens: list[Token] = []
    current: list[Glyph] = []

    def flush() -> None:
        if current:
            tokens.append(
                Token(
                    text="".join(g.c for g in current),
                    l=current[0].l,
                    r=current[-1].r,
                    t=max(g.t for g in current),
                    b=min(g.b for g in current),
                    glyphs=list(current),
                )
            )
            current.clear()

    for g in glyphs:
        if g.c.isspace():
            flush()
            continue
        if current and g.l - current[-1].r > TOKEN_GAP:
            flush()
        current.append(g)
    flush()
    return tokens


def group_lines(glyphs: list[Glyph]) -> list[tuple[float, float, list[Glyph]]]:
    """(top, bottom, glyphs left→right), top of page first."""
    rows: list[list[Glyph]] = []
    mids: list[float] = []
    for g in sorted((g for g in glyphs if not g.c.isspace()), key=lambda g: -g.mid):
        for k, mid in enumerate(mids):
            if abs(mid - g.mid) <= LINE_TOLERANCE:
                rows[k].append(g)
                mids[k] = sum(x.mid for x in rows[k]) / len(rows[k])
                break
        else:
            rows.append([g])
            mids.append(g.mid)
    spaces = [g for g in glyphs if g.c.isspace()]
    out = []
    for row, mid in zip(rows, mids, strict=True):
        members = row + [s for s in spaces if abs(s.mid - mid) <= LINE_TOLERANCE]
        members.sort(key=lambda g: g.l)
        out.append((max(g.t for g in row), min(g.b for g in row), members))
    out.sort(key=lambda line: -line[0])
    return out


# ── page furniture ───────────────────────────────────────────────────────────────────────────


def _norm_line(glyphs: list[Glyph]) -> str:
    return re.sub(r"\d+", "#", "".join(g.c for g in glyphs if not g.c.isspace()))


def furniture(pages: list[PageText]) -> set[int]:
    """ids of glyphs in running headers/footers (the same line text, digits ignored, in the top
    or bottom band of most pages) and in headings set larger than the body text."""
    drop: set[int] = set()
    band_lines: Counter[str] = Counter()
    per_page: list[list[tuple[str, list[Glyph]]]] = []
    for page in pages:
        entries = []
        for top, bottom, glyphs in group_lines(page.glyphs):
            if top > page.height * 0.9 or bottom < page.height * 0.08:
                key = _norm_line(glyphs)
                entries.append((key, glyphs))
                band_lines[key] += 1
        per_page.append(entries)
    repeated = {key for key, n in band_lines.items() if n >= max(2, len(pages) // 2)}
    for entries in per_page:
        for key, glyphs in entries:
            if key in repeated:
                drop.update(id(g) for g in glyphs)
    # Body size over the whole document: a page that is mostly a small-print table (an answer
    # key) must not make its ordinary question text look like a heading.
    heights = sorted(g.t - g.b for page in pages for g in page.glyphs if not g.c.isspace())
    if not heights:
        return drop
    body = heights[len(heights) // 2]
    for page in pages:
        for _, _, glyphs in group_lines(page.glyphs):
            solid = sorted(g.t - g.b for g in glyphs if not g.c.isspace())
            if solid and solid[len(solid) // 2] > body * 1.25:
                drop.update(id(g) for g in glyphs)
    return drop


def leading_number(tokens: list[Token]) -> int | None:
    """A question number starting the token list: "12." or "12" followed by a "." token."""
    if not tokens:
        return None
    m = NUMBER.match(tokens[0].text)
    if m:
        return int(m.group(1))
    first = tokens[0].text
    if first.isdigit() and len(first) <= 3 and len(tokens) > 1 and tokens[1].text.startswith("."):
        return int(first)
    return None


def columns(tokens: list[Token], width: float) -> list[tuple[float, float]]:
    """Columns start where question numbers line up (one long question may fill a column). Numbered rows of
    a table or numbered statements inside a question also line up, but further right; real
    columns are at least a fifth of the page apart, so the leftmost cluster of each wins."""
    candidates = [t for i, t in enumerate(tokens) if leading_number(tokens[i : i + 2]) is not None]
    xs = sorted(round(t.l / 8) * 8 for t in candidates)
    clusters: list[list[float]] = []
    for x in xs:
        if clusters and x - clusters[-1][-1] <= 12:
            clusters[-1].append(x)
        else:
            clusters.append([x])
    starts: list[float] = []
    for cluster in clusters:
        if not starts or min(cluster) - 4 - starts[-1] >= width * 0.2:
            starts.append(min(cluster) - 4)
    if not starts:
        return [(0.0, width)]
    ends = [*(s - 2 for s in starts[1:]), width]
    return list(zip(starts, ends, strict=True))


def key_pairs(tokens: list[Token]) -> list[tuple[int, str]]:
    """("1. (4)  26. (2) …") → [(1, "D"), (26, "B"), …]"""
    return [
        (int(n), LETTER_KEY[int(k) - 1])
        for n, k in KEY_PAIR.findall(" ".join(t.text for t in tokens))
    ]


# ── questions ────────────────────────────────────────────────────────────────────────────────


def _stream(pages: list[PageText]) -> tuple[list[Line], dict[int, dict[int, str]]]:
    """Every body line in reading order (page, column, top→bottom), and the answer-key pairs
    found on each page. Key tables span the page width, so they are found (and removed, with
    their heading) before the page is split into columns."""
    drop = furniture(pages)
    lines: list[Line] = []
    keys: dict[int, dict[int, str]] = {}
    for page in pages:
        glyphs = [g for g in page.glyphs if id(g) not in drop]
        key_top = None
        for top, _bottom, gl in group_lines(glyphs):
            pairs = key_pairs(tokens_of(gl))
            if len(pairs) >= 3:
                keys.setdefault(page.page_no, {}).update(pairs)
                key_top = top if key_top is None else max(key_top, top)
        if key_top is not None:  # the table and its heading line just above it
            glyphs = [g for g in glyphs if g.b > key_top + 26]
        page_tokens = [tok for _, _, gl in group_lines(glyphs) for tok in tokens_of(gl)]
        cols = columns(page_tokens, page.width)
        # headings centred across columns (tokens straddling a column boundary)
        straddling = {
            id(g)
            for tok in page_tokens
            if any(tok.l < end - 6 and tok.r > end + 6 for _, end in cols[:-1])
            for g in tok.glyphs
        }
        for ci, (x0, x1) in enumerate(cols):
            members = [g for g in glyphs if x0 <= g.l < x1 and id(g) not in straddling]
            for top, bottom, gl in group_lines(members):
                tokens = tokens_of(gl)
                if tokens:
                    lines.append(Line(page.page_no, ci, x0, x1, top, bottom, gl, tokens))
    return lines, keys


def _choose_markers(text: str, limit: int) -> list[int]:
    """Offsets of the last complete (1)(2)(3)(4) run before `limit` (statements numbered (1)…
    inside the stem come earlier and are left alone)."""
    marks = [(m.start(), int(m.group(1))) for m in MARKER.finditer(text[:limit])]
    chosen: list[int] = []
    want = 4
    for pos, k in reversed(marks):
        if k == want:
            chosen.append(pos)
            want -= 1
            if want == 0:
                break
    return list(reversed(chosen)) if len(chosen) == 4 else []


SOURCE_DATE = re.compile(r"(?<!\d)(\d{1,2})\s*[./-]\s*(\d{1,2})\s*[./-]\s*(\d{4})(?!\d)")


def _source_bracket(text: str) -> tuple[int, date | None, str | None] | None:
    """The source is the bracket around the last date: scan back from that date to the first
    unmatched "(". Books sometimes put the shift in its own bracket and never close the outer
    one: "(बिहार पुलिस अवर निरीक्षक (दरोगा) परीक्षा, 22.12.2019 (प्रथम पाली)"."""
    for d in reversed(list(SOURCE_DATE.finditer(text))):
        depth, j = 0, d.start() - 1
        while j >= 0 and d.start() - j <= 160:
            if text[j] == ")":
                depth += 1
            elif text[j] == "(":
                if depth == 0:
                    break
                depth -= 1
            j -= 1
        else:
            continue
        if j < 0:
            continue
        try:
            when: date | None = date(int(d.group(3)), int(d.group(2)), int(d.group(1)))
        except ValueError:
            when = None
        body = BODY.search(text[j : d.end()])
        return j, when, body.group(1) if body else None
    return None


def _build_question(section: int, number: int, lines: list[Line]) -> FoundQuestion:
    text = ""
    owner: list[tuple[int, Glyph] | None] = []
    for li, line in enumerate(lines):
        for tok in line.tokens:
            for g in tok.glyphs:
                text += g.c
                owner.append((li, g))
            text += " "
            owner.append(None)
    source = _source_bracket(text)
    limit = source[0] if source else len(text)
    markers = _choose_markers(text, limit)

    anchors_by_line: dict[int, list[Anchor]] = {}
    for k, pos in enumerate(markers, 1):
        opening, closing = owner[pos], owner[pos + 2]
        if opening and closing:
            li, g = opening
            anchors_by_line.setdefault(li, []).append(Anchor(f"o{k}", li, g.l, closing[1].r))
    if source and owner[source[0]]:
        li, g = owner[source[0]]  # type: ignore[misc]
        anchors_by_line.setdefault(li, []).append(Anchor("src", li, g.l, g.l + 3))

    cuts = [(0, "stem")] + [(pos, f"o{k}") for k, pos in enumerate(markers, 1)]
    if source:
        cuts.append((source[0], "src"))
    layer: dict[str, str] = {}
    for k, (pos, kind) in enumerate(cuts):
        end = cuts[k + 1][0] if k + 1 < len(cuts) else len(text)
        chunk = text[pos:end]
        if kind.startswith("o"):
            chunk = chunk[3:]
        if kind == "stem":
            chunk = re.sub(r"^\s*\d{1,3}\s*\.", "", chunk)
        layer[kind] = re.sub(r"\s+", " ", chunk).strip()

    pieces: list[Piece] = []
    groups: list[list[int]] = []
    for li, line in enumerate(lines):
        if groups and (lines[groups[-1][0]].page_no, lines[groups[-1][0]].column) == (
            line.page_no,
            line.column,
        ):
            groups[-1].append(li)
        else:
            groups.append([li])
    for group in groups:
        group_lines_ = [lines[i] for i in group]
        body_tokens = [
            tok
            for line in group_lines_
            for n, tok in enumerate(line.tokens)
            if not (
                n <= 1
                and line is lines[0]
                and (NUMBER.match(tok.text) or tok.text.isdigit() or tok.text == ".")
            )
        ]
        if not body_tokens:
            continue
        left = min(t.l for t in body_tokens) - 2
        first = group[0]
        piece_anchors = [
            Anchor(a.kind, a.line - first, a.l, a.r)
            for li in group
            for a in anchors_by_line.get(li, [])
        ]
        runs = [tok for line in group_lines_ for tok in _ascii_runs(line) if tok.l >= left]
        pieces.append(
            Piece(
                page_no=group_lines_[0].page_no,
                x0=left,
                # just past the text, so the crop never reaches margin furniture (e.g. a
                # rotated "Page 11 # …" strip beside the last column)
                x1=min(
                    group_lines_[0].x1,
                    max(g.r for line in group_lines_ for g in line.glyphs if not g.c.isspace()) + 4,
                ),
                top=max(line.t for line in group_lines_) + 3,
                bottom=min(line.b for line in group_lines_) - 3,
                lines=[(line.t, line.b) for line in group_lines_],
                anchors=piece_anchors,
                ascii_runs=runs,
            )
        )
    return FoundQuestion(
        section=section,
        number=number,
        pieces=pieces,
        layer=layer,
        source_date=source[1] if source else None,
        source_body=source[2] if source else None,
        marker_count=len(markers),
    )


def _ascii_runs(line: Line) -> list[Token]:
    """Runs of printable ASCII (digits, Latin, brackets): exact in the text layer."""
    runs: list[Token] = []
    current: list[Glyph] = []
    for g in [*line.glyphs, None]:
        if g is not None and g.c.isascii() and not g.c.isspace():
            current.append(g)
            continue
        if current:
            runs.append(
                Token(
                    text="".join(x.c for x in current),
                    l=current[0].l,
                    r=current[-1].r,
                    t=max(x.t for x in current),
                    b=min(x.b for x in current),
                    glyphs=list(current),
                )
            )
            current = []
    return runs


def find_questions(pages: list[PageText]) -> LayoutResult:
    lines, keys = _stream(pages)
    result = LayoutResult(key_pages=set(keys))
    section = 1
    expected: int | None = None
    current: tuple[int, int, list[Line]] | None = None
    finished: list[tuple[int, int, list[Line]]] = []
    for line in lines:
        first = line.tokens[0]
        number = leading_number(line.tokens)
        at_indent = first.l <= line.x0 + 12
        if number is not None and at_indent:
            n = number
            # A new chapter: numbering restarts at 1 after an answer-key table. (Statements
            # numbered "1." inside a question never restart anything.)
            restart = (
                n == 1
                and current is not None
                and any(current[2][0].page_no <= kp <= line.page_no for kp in keys)
            )
            if expected is None or expected <= n <= expected + 2 or restart:
                if current is not None:
                    finished.append(current)
                if restart:
                    section += 1
                current = (section, n, [line])
                expected = n + 1
                continue
        if current is not None:
            current[2].append(line)
    if current is not None:
        finished.append(current)
    for sec, number, qlines in finished:
        question = _build_question(sec, number, qlines)
        result.questions.append(question)
        if question.pieces:
            result.question_pages[question.pieces[0].page_no] += 1
    # A key belongs to the section of the last question that starts on or before its page.
    for page_no in sorted(keys):
        sections = [
            q.section for q in result.questions if q.pieces and q.pieces[0].page_no <= page_no
        ]
        result.answer_keys.setdefault(sections[-1] if sections else 1, {}).update(keys[page_no])
    return result
