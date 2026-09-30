"""OCR adapter. Tesseract (with its Hindi model) reads printed Devanagari well; Amazon Nova does
not (it invents plausible text from page images: Phase 2b spike), so OCR is local.

Words come back with boxes and Tesseract's own line grouping (TSV output), which `assemble.py`
needs: a word's box is skewed by matras below the line, its line is not."""

import io
import shutil
import subprocess
from dataclasses import dataclass
from typing import Protocol

from PIL import Image


class OcrError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class OcrWord:
    text: str
    x0: int
    y0: int
    x1: int
    y1: int
    line: tuple[int, int, int, int]  # (page, block, paragraph, line) from Tesseract


class OcrEngine(Protocol):
    def read(self, image: Image.Image, *, psm: int | None = None) -> list[OcrWord]: ...


def parse_tsv(tsv: str) -> list[OcrWord]:
    words = []
    for row in tsv.splitlines()[1:]:
        parts = row.split("\t")
        if len(parts) < 12 or parts[0] != "5" or not parts[11].strip():
            continue  # level 5 = word
        left, top, width, height = (int(x) for x in parts[6:10])
        words.append(
            OcrWord(
                text=parts[11].strip(),
                x0=left,
                y0=top,
                x1=left + width,
                y1=top + height,
                line=(int(parts[1]), int(parts[2]), int(parts[3]), int(parts[4])),
            )
        )
    return words


class TesseractOcr:
    """`psm 6` = one uniform block of text: right for a single question's crop."""

    def __init__(
        self,
        *,
        languages: str = "hin",
        psm: int = 6,
        timeout_seconds: int = 60,
        binary: str = "tesseract",
    ) -> None:
        self._languages = languages
        self._psm = psm
        self._timeout = timeout_seconds
        self._binary = binary

    @staticmethod
    def available(binary: str = "tesseract") -> bool:
        return shutil.which(binary) is not None

    def read(self, image: Image.Image, *, psm: int | None = None) -> list[OcrWord]:
        """`psm=3` (automatic layout) for whole scanned pages; the default for crops."""
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        try:
            result = subprocess.run(  # noqa: S603 — fixed binary and arguments, image on stdin
                [
                    self._binary,
                    "stdin",
                    "stdout",
                    "-l",
                    self._languages,
                    "--psm",
                    str(psm or self._psm),
                    "tsv",
                ],
                input=buffer.getvalue(),
                capture_output=True,
                timeout=self._timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise OcrError(f"tesseract failed: {type(exc).__name__}") from exc
        if result.returncode != 0:
            raise OcrError(f"tesseract exited with {result.returncode}")
        return parse_tsv(result.stdout.decode("utf-8", errors="replace"))
