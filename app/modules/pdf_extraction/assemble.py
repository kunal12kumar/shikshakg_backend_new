"""Turn OCR words from question pieces into fields (stem, o1..o4, src), using the text layer's
skeleton (pure: no OCR or PDF library in here).

Rules, each measured on a real Hindi book (Phase 2b report):
* OCR words keep Tesseract's line grouping; each OCR line maps to the text-layer line it
  overlaps most, and words are ordered by (line, x).
* A word belongs to the field of the last anchor before it in reading order.
* The OCR word sitting on a known option marker is dropped (the marker comes from the layer).
* Words with no Devanagari letters that overlap text-layer ASCII runs are OCR misreads of that
  ASCII ("319", "C14", "(iii)", "BSSC"): the text layer's text is used. Mixed words keep their
  Devanagari core and take leading/trailing ASCII from the layer ("है?", "'नव").
* Trailing "." / "_" and doubled dashes the layer doesn't have are OCR noise.
"""

import re
import unicodedata
from dataclasses import dataclass

from app.modules.pdf_extraction.layout import Piece, Token
from app.modules.pdf_extraction.ocr import OcrWord

FIELDS = ("stem", "o1", "o2", "o3", "o4", "src")
LETTERS = re.compile(r"[ऄ-ह़-्ॐ-य़ॲ-ॿ]")
_ZERO_WIDTH = dict.fromkeys(map(ord, "‌‍﻿"), None)
_EDGE_ASCII = re.compile(r"^([\x21-\x7e]*)(.*?)([\x21-\x7e]*)$", re.S)
_MARKER_TEXT = re.compile(r"^\(\s*(\d)\s*\)")


def clean(text: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFC", text.translate(_ZERO_WIDTH))).strip()


@dataclass(slots=True)
class _Box:
    text: str
    x0: float
    y0: float
    x1: float
    y1: float
    line: int = 0


def _overlap(a: _Box, b: _Box) -> float:
    w = min(a.x1, b.x1) - max(a.x0, b.x0)
    h = min(a.y1, b.y1) - max(a.y0, b.y0)
    return max(w, 0.0) * max(h, 0.0)


def _strip_noise(text: str) -> str:
    text = re.sub(r"[._]+$", "", text)
    return re.sub(r"-{2,}$", "-", text)


class PieceGeometry:
    """Converts a piece's PDF-point geometry into the pixel space of its crop."""

    def __init__(self, piece: Piece, scale: float) -> None:
        self.piece = piece
        self.scale = scale

    def x(self, value: float) -> float:
        return (value - self.piece.x0) * self.scale

    def y(self, value: float) -> float:
        return (self.piece.top - value) * self.scale

    def crop_box(self, page_height: float) -> tuple[int, int, int, int]:
        p = self.piece
        return (
            round(p.x0 * self.scale),
            round((page_height - p.top) * self.scale),
            round(p.x1 * self.scale),
            round((page_height - p.bottom) * self.scale),
        )

    def lines(self) -> list[tuple[float, float]]:
        return [(self.y(top), self.y(bottom)) for top, bottom in self.piece.lines]

    def run(self, token: Token) -> _Box:
        return _Box(token.text, self.x(token.l), self.y(token.t), self.x(token.r), self.y(token.b))


def _items(geometry: PieceGeometry, words: list[OcrWord]) -> list[_Box]:
    lines = geometry.lines()

    def layer_line(y0: float, y1: float) -> int:
        best, score = 0, float("-inf")
        for k, (top, bottom) in enumerate(lines):
            ov = min(y1, bottom) - max(y0, top)
            if ov > score:
                best, score = k, ov
        return best

    markers = [
        (a, lines[a.line])
        for a in geometry.piece.anchors
        if a.kind.startswith("o") and a.line < len(lines)
    ]
    runs = [geometry.run(t) for t in geometry.piece.ascii_runs]
    used: set[int] = set()
    items: list[_Box] = []
    by_line: dict[tuple[int, int, int, int], list[OcrWord]] = {}
    for w in words:
        by_line.setdefault(w.line, []).append(w)
    for ws in by_line.values():
        ln = layer_line(min(w.y0 for w in ws), max(w.y1 for w in ws))
        for w in ws:
            box = _Box(w.text, w.x0, w.y0, w.x1, w.y1, ln)
            on_marker = any(
                geometry.x(a.l) - 1.5 * geometry.scale
                <= w.x0
                <= geometry.x(a.r) + 0.75 * geometry.scale
                and len(w.text) <= 4
                and abs((top + bottom) / 2 - (w.y0 + w.y1) / 2) < 7 * geometry.scale
                for a, (top, bottom) in markers
            )
            if on_marker:
                continue
            area = max((w.x1 - w.x0) * (w.y1 - w.y0), 1)
            covering = [
                i
                for i, r in enumerate(runs)
                if _overlap(box, r) > 0.3 * min(area, max((r.x1 - r.x0) * (r.y1 - r.y0), 1))
            ]
            if not covering:
                items.append(_Box(_strip_noise(w.text), w.x0, w.y0, w.x1, w.y1, ln))
                continue
            fresh = sorted((runs[i] for i in covering if i not in used), key=lambda r: r.x0)
            used.update(covering)
            width = max(w.x1 - w.x0, 1)
            covered = sum(max(0.0, min(w.x1, r.x1) - max(w.x0, r.x0)) for r in fresh) / width
            if not LETTERS.search(w.text) or covered >= 0.7:  # an ASCII misread
                items.extend(_Box(r.text, r.x0, r.y0, r.x1, r.y1, ln) for r in fresh)
                continue
            m = _EDGE_ASCII.match(w.text)
            lead, core, trail = (m.group(1), m.group(2), m.group(3)) if m else ("", w.text, "")
            mid = (w.x0 + w.x1) / 2
            before = [r.text for r in fresh if r.x1 <= mid and r.text not in core]
            after = [r.text for r in fresh if r.x1 > mid and r.text not in core]
            text = (
                ("".join(before) if before else lead) + core + ("".join(after) if after else trail)
            )
            items.append(_Box(text, w.x0, w.y0, w.x1, w.y1, ln))
    for i, r in enumerate(runs):  # ASCII the OCR missed entirely (markers come from anchors)
        if (
            i not in used
            and not _MARKER_TEXT.fullmatch(r.text)
            and not any(_overlap(r, _Box(w.text, w.x0, w.y0, w.x1, w.y1)) for w in words)
        ):
            items.append(_Box(r.text, r.x0, r.y0, r.x1, r.y1, layer_line(r.y0, r.y1)))
    return sorted(items, key=lambda it: (it.line, it.x0))


def assemble(pieces: list[tuple[PieceGeometry, list[OcrWord]]]) -> dict[str, str]:
    """Fields of one question from its pieces (in reading order) and their OCR words."""
    parts: dict[str, list[str]] = {k: [] for k in FIELDS}
    owner = "stem"
    for geometry, words in pieces:
        anchors = sorted(geometry.piece.anchors, key=lambda a: (a.line, a.l))
        ai = 0
        for item in _items(geometry, words):
            while ai < len(anchors) and (
                anchors[ai].line < item.line
                or (
                    anchors[ai].line == item.line
                    and geometry.x(anchors[ai].l) <= item.x0 + 0.5 * geometry.scale
                )
            ):
                owner = anchors[ai].kind
                ai += 1
            text = item.text
            if owner.startswith("o"):
                text = re.sub(r"^\(\s*" + owner[1] + r"\s*\)", "", text)  # the marker itself
            if text:
                parts[owner].append(text)
        while ai < len(anchors):  # an anchor with no words after it (e.g. an empty option)
            owner = anchors[ai].kind
            ai += 1
    return {k: clean(" ".join(v)) for k, v in parts.items()}
