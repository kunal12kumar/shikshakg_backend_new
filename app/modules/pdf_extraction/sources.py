"""Printed source lines → exam, paper, shift (pure).

"(BSSC अंकेक्षण (Auditor) परीक्षा, 07.10.2012)" → body BSSC, name, date 2012-10-07.
"(बिहार पुलिस अवर निरीक्षक (दरोगा) परीक्षा, 22.12.2019 (प्रथम पाली)" → shift 1.

Papers from compilation books are grouped by (exam, date, shift, name): two different
recruitments can sit on the same day (e.g. BSSC Amin and BSSC Stenographer on 23.11.2013), and
OCR can spell the same name slightly differently, so names are compared by similarity.
"""

import difflib
import re
import unicodedata
from dataclasses import dataclass
from datetime import date

from app.modules.pdf_extraction.layout import SOURCE_DATE

_SHIFTS = {
    "प्रथम": 1,
    "पहली": 1,
    "द्वितीय": 2,
    "दूसरी": 2,
    "तृतीय": 3,
    "तीसरी": 3,
    "चतुर्थ": 4,
}
_SHIFT_WORD = re.compile(r"(प्रथम|पहली|द्वितीय|दूसरी|तृतीय|तीसरी|चतुर्थ)\s*(?:पाली|शिफ्ट)")
_SHIFT_EN = re.compile(r"shift\s*[-:]?\s*(\d)", re.I)
NAME_SIMILARITY = 0.8


@dataclass(frozen=True, slots=True)
class ParsedSource:
    name: str  # the exam name as printed, without the date or shift
    on: date | None
    shift: int | None


def parse_source(text: str) -> ParsedSource:
    text = unicodedata.normalize("NFC", text).strip()
    shift: int | None = None
    if m := _SHIFT_WORD.search(text):
        shift = _SHIFTS[m.group(1)]
    elif m := _SHIFT_EN.search(text):
        shift = int(m.group(1))
    when: date | None = None
    name = text
    dates = list(SOURCE_DATE.finditer(text))
    if dates:
        d = dates[-1]
        try:
            when = date(int(d.group(3)), int(d.group(2)), int(d.group(1)))
        except ValueError:
            when = None
        name = text[: d.start()]
    name = re.sub(r"^\(\s*", "", name)
    name = re.sub(r"[\s,;:]+$", "", name).strip()
    return ParsedSource(name=re.sub(r"\s+", " ", name), on=when, shift=shift)


def _key(name: str) -> str:
    return re.sub(r"[\s()\[\],.:;/-]+", "", unicodedata.normalize("NFC", name)).casefold()


def same_name(a: str, b: str) -> bool:
    return difflib.SequenceMatcher(None, _key(a), _key(b)).ratio() >= NAME_SIMILARITY


def match_alias(name: str, body: str | None, aliases: list[str]) -> str | None:
    """The longest alias the printed source starts with (Latin body token first)."""
    candidates = [a for a in aliases if body and a.casefold() == body.casefold()]
    if candidates:
        return candidates[0]
    key = _key(name)
    starts = [a for a in aliases if key.startswith(_key(a))]
    return max(starts, key=len) if starts else None


def paper_code(prefix: str, on: date, shift: int | None, suffix: int) -> str:
    """BSSC_2012_10_07, BSSC_2018_12_10_S1, BSSC_2013_11_23_B (a second sitting that day)."""
    code = f"{prefix}_{on:%Y_%m_%d}"
    if shift:
        code += f"_S{shift}"
    if suffix:
        code += f"_{chr(ord('A') + suffix)}"
    return re.sub(r"[^A-Z0-9_]", "", code.upper())[:64]


def paper_title(parsed: ParsedSource) -> str:
    title = parsed.name
    if parsed.on:
        title += f", {parsed.on:%d.%m.%Y}"
    if parsed.shift:
        title += f" (पाली {parsed.shift})"
    return title[:200]
