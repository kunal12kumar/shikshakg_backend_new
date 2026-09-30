"""Build small PDFs for tests: real text layers (pdfium standard font, ASCII text at chosen
positions) and image-only "scanned" pages, plus fake OCR engines and AI assistants."""

import ctypes
import io
from collections.abc import Callable
from dataclasses import dataclass, field

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
from PIL import Image

from app.modules.pdf_extraction.assist import Suggestions
from app.modules.pdf_extraction.ocr import OcrWord

PAGE_W, PAGE_H = 595.0, 842.0

# (x, y from the top, text, font size)
Line = tuple[float, float, str, float]


def _text_object(document: pdfium.PdfDocument, font: object, text: str, size: float) -> object:
    obj = pdfium_c.FPDFPageObj_CreateTextObj(document.raw, font, ctypes.c_float(size))
    encoded = (text + "\x00").encode("utf-16-le")
    buffer = ctypes.create_string_buffer(encoded)
    pdfium_c.FPDFText_SetText(obj, ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ushort)))
    return obj


def make_pdf(pages: list[list[Line]], *, scanned: set[int] | None = None) -> bytes:
    """Pages of text lines. Page numbers in `scanned` (1-based) get an image instead of text."""
    document = pdfium.PdfDocument.new()
    font = pdfium_c.FPDFText_LoadStandardFont(document.raw, b"Helvetica")
    for number, lines in enumerate(pages, 1):
        page = document.new_page(PAGE_W, PAGE_H)
        if scanned and number in scanned:
            image = Image.new("L", (int(PAGE_W), int(PAGE_H)), 255)
            obj = pdfium.PdfImage.new(document)
            obj.set_bitmap(pdfium.PdfBitmap.from_pil(image))
            obj.set_matrix(pdfium.PdfMatrix().scale(PAGE_W, PAGE_H))
            page.insert_obj(obj)
        else:
            for x, y, text, size in lines:
                obj = _text_object(document, font, text, size)
                pdfium_c.FPDFPageObj_Transform(obj, 1, 0, 0, 1, x, PAGE_H - y)
                pdfium_c.FPDFPage_InsertObject(page.raw, obj)
        page.gen_content()
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def question_lines(
    number: int,
    x: float,
    y: float,
    stem: str,
    options: list[str],
    source: str | None,
    *,
    size: float = 10,
    step: float = 16,
) -> tuple[list[Line], float]:
    """A question in the book layout: hanging number, stem, (1)-(4) options, source line."""
    lines: list[Line] = [(x, y, f"{number}.", size), (x + 18, y, stem, size)]
    y += step
    for k, option in enumerate(options, 1):
        lines.append((x + 18, y, f"({k}) {option}", size))
        y += step
    if source:
        lines.append((x + 18, y, source, size))
        y += step
    return lines, y + 6


@dataclass
class EmptyOcr:
    """OCR that reads nothing: fields then come only from the text layer's ASCII runs, which
    for these English test PDFs is the whole text."""

    calls: int = 0

    def read(self, image: Image.Image, *, psm: int | None = None) -> list[OcrWord]:
        self.calls += 1
        return []


@dataclass
class ScriptedOcr:
    """Page OCR for scanned pages: returns the given words (pixel boxes at 300 dpi)."""

    words: list[OcrWord]

    def read(self, image: Image.Image, *, psm: int | None = None) -> list[OcrWord]:
        return self.words if psm == 3 else []


def ocr_words(lines: list[tuple[float, float, str]], dpi: int = 300) -> list[OcrWord]:
    """Words at (x, y-from-top) points → Tesseract-like words in pixels at `dpi`."""
    scale = dpi / 72
    words = []
    for n, (x, y, text) in enumerate(lines):
        cursor = x
        for w, word in enumerate(text.split()):
            width = 5.5 * len(word)
            words.append(
                OcrWord(
                    text=word,
                    x0=round(cursor * scale),
                    y0=round((y - 8) * scale),
                    x1=round((cursor + width) * scale),
                    y1=round(y * scale),
                    line=(1, 1, n, 0),
                )
            )
            cursor += width + 3
            del w
    return words


@dataclass
class FakeAssistant:
    """Deterministic AI help: fixes 'Buddh' → 'Buddha' in stems; picks the first topic; answers
    from `answers` (else option A); can be told to fail."""

    answers: dict[str, str] = field(default_factory=dict)
    fail: bool = False
    fuse_calls: int = 0
    on_review: Callable[[str], None] | None = None

    def fuse(self, ocr: dict[str, str], layer: dict[str, str]) -> dict[str, str]:
        self.fuse_calls += 1
        if self.fail:
            raise RuntimeError("bedrock down")
        return {k: v.replace("Buddh ", "Buddha ") for k, v in ocr.items()}

    def review(
        self, stem: str, options: dict[str, str], topics: list[tuple[str, str]]
    ) -> Suggestions:
        if self.fail:
            raise RuntimeError("bedrock down")
        answer = next((a for key, a in self.answers.items() if key in stem), "A")
        return Suggestions(
            topic_slug=topics[0][0] if topics else None,
            difficulty="easy",
            question_type="direct_fact",
            answer=answer,
        )
