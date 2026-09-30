"""pypdfium2 adapter: page count, text-layer glyphs with boxes, page rendering. pdfium is not
thread-safe, so a document is only ever used from one thread at a time."""

import math
from typing import Any

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
from PIL import Image

from app.modules.pdf_extraction.layout import Glyph, PageText

POINTS_PER_INCH = 72


class InvalidPdfError(ValueError):
    pass


def open_pdf(data: bytes) -> Any:
    try:
        return pdfium.PdfDocument(data)
    except pdfium.PdfiumError as exc:
        raise InvalidPdfError("not a readable PDF") from exc


def page_text(document: Any, page_no: int) -> PageText:
    page = document[page_no - 1]
    width, height = page.get_size()
    textpage = page.get_textpage()
    glyphs = []
    for i in range(textpage.count_chars()):
        ch = textpage.get_text_range(i, 1)
        if not ch or ch in "\r\n":
            continue
        # Rotated text (e.g. a vertical "Page 11 # …" strip in the margin) is page furniture.
        # Italic glyphs report a small angle too, so only turns beyond 45° count.
        angle = pdfium_c.FPDFText_GetCharAngle(textpage.raw, i)
        if math.cos(angle) < 0.7:
            continue
        left, bottom, right, top = textpage.get_charbox(i, loose=True)
        glyphs.append(Glyph(ch, left, bottom, right, top))
    return PageText(page_no=page_no, width=width, height=height, glyphs=glyphs)


def render(document: Any, page_no: int, dpi: int) -> Image.Image:
    """Grayscale render at `dpi` (OCR wants ~400 dpi; review images ~150)."""
    page = document[page_no - 1]
    image: Image.Image = page.render(scale=dpi / POINTS_PER_INCH).to_pil().convert("L")
    return image
