"""Turning a student's notes or PDF into clean text for question writing (phase 20b).

Everything here is deterministic. The text is later handed to the model as data inside a fence;
`clean_text` removes the fence markers so the notes cannot close it, and control characters that
have no place in notes.
"""

import re
import unicodedata

from app.modules.pdf_extraction import pdf as pdflib

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f​-‏‪-‮⁠﻿]")
_FENCE = re.compile(r"</?\s*(notes|context|conversation|student_message)\s*>", re.I)
_BLANK_RUNS = re.compile(r"\n{3,}")
_SPACES = re.compile(r"[ \t ]+")
_LETTER = re.compile(r"[^\W\d_]|[ऀ-ॿ]")


class SourceTextError(Exception):
    """The source cannot be used. `code` is the API / job error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def clean_text(text: str) -> str:
    text = unicodedata.normalize("NFC", text).replace("\r\n", "\n").replace("\r", "\n")
    text = _FENCE.sub("", _CONTROL.sub("", text))
    lines = (_SPACES.sub(" ", line).strip() for line in text.split("\n"))
    return _BLANK_RUNS.sub("\n\n", "\n".join(lines)).strip()


def usable_text(text: str, *, min_chars: int, max_chars: int, kind: str) -> tuple[str, bool]:
    """Clean text, check it is long enough to write questions from, and clip it to `max_chars`.
    Returns the text and whether it was clipped."""
    text = clean_text(text)
    letters = len(_LETTER.findall(text))
    if letters < min_chars:
        if kind == "pdf":
            raise SourceTextError(
                "no_text_layer",
                "We could not find enough readable text in that PDF. Scanned pages are not "
                "supported yet; paste the text instead.",
            )
        raise SourceTextError(
            "text_too_short", f"Paste at least {min_chars} characters of notes."
        )
    if len(text) <= max_chars:
        return text, False
    clipped = text[:max_chars]
    cut = max(clipped.rfind("\n"), clipped.rfind(". "), clipped.rfind("। "))
    return (clipped[: cut + 1] if cut > max_chars // 2 else clipped).strip(), True


def pdf_page_count(data: bytes) -> int:
    document = pdflib.open_pdf(data)
    try:
        return len(document)
    finally:
        document.close()


def extract_pdf_text(data: bytes, *, max_pages: int) -> str:
    """The text layer of a PDF, page by page. Blocking: call it from a thread."""
    try:
        document = pdflib.open_pdf(data)
    except pdflib.InvalidPdfError as exc:
        raise SourceTextError("invalid_pdf", "That PDF can't be read.") from exc
    try:
        if len(document) > max_pages:
            raise SourceTextError(
                "too_many_pages", f"That PDF has more than {max_pages} pages."
            )
        pages = []
        for index in range(len(document)):
            textpage = document[index].get_textpage()
            try:
                pages.append(textpage.get_text_range())
            finally:
                textpage.close()
        return "\n\n".join(pages)
    finally:
        document.close()
