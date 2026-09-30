"""Real Tesseract, when installed (the worker image and CI have it; developer machines may not)."""

import pytest
from PIL import Image, ImageDraw, ImageFont

from app.modules.pdf_extraction.ocr import TesseractOcr

pytestmark = pytest.mark.skipif(not TesseractOcr.available(), reason="tesseract is not installed")


def test_tesseract_reads_words_with_boxes() -> None:
    image = Image.new("L", (900, 160), 255)
    draw = ImageDraw.Draw(image)
    draw.text((20, 40), "MAURYA 321 BC", fill=0, font=ImageFont.load_default(size=64))
    words = TesseractOcr(languages="eng", psm=7).read(image)
    text = " ".join(w.text for w in words)
    assert "MAURYA" in text
    assert "321" in text
    assert all(w.x1 > w.x0 and w.y1 > w.y0 for w in words)
