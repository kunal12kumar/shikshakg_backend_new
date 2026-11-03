"""Checks on an uploaded file before anything reads it (phase 20b).

Two layers, in this order:

1. `pdf_findings`: a cheap structural check on the raw bytes. A PDF that asks a reader to run
   script, launch a program, embed a file or play rich media is refused. This is a screen, not a
   scanner: active content can hide inside compressed object streams.
2. `ClamAvScanner`: a real antivirus scan through a `clamd` server (the INSTREAM protocol), used
   when `CLAMAV_HOST` is set. When `UPLOAD_SCAN_REQUIRED` is on and no scanner answers, the
   upload is refused (fail closed) rather than let through unscanned.

Text extraction uses pdfium, which never runs script, so the structural check is defence in depth.
"""

import asyncio
import re
import struct

_CHUNK = 64 * 1024
# `#41` style escapes are legal inside PDF names, so `/J#61vaScript` is `/JavaScript`.
_NAME_ESCAPE = re.compile(rb"#([0-9A-Fa-f]{2})")
_ACTIVE = re.compile(
    rb"/(JavaScript|JS|Launch|EmbeddedFile|EmbeddedFiles|RichMedia|XFA)(?![A-Za-z])"
)


class ScanUnavailableError(Exception):
    """No scanner could be reached, or it answered with an error."""


class ScanError(Exception):
    """The file must not be used. `code` is the API error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def pdf_findings(data: bytes) -> str | None:
    """The first reason the bytes are not a plain PDF, else None."""
    if not data.startswith(b"%PDF-"):
        return "not_pdf"
    decoded = _NAME_ESCAPE.sub(lambda m: bytes([int(m.group(1), 16)]), data)
    if _ACTIVE.search(decoded):
        return "active_content"
    return None


class ClamAvScanner:
    def __init__(self, host: str, port: int = 3310, *, timeout_seconds: float = 20.0) -> None:
        self._host = host
        self._port = port
        self._timeout = timeout_seconds

    async def scan(self, data: bytes) -> str | None:
        """None when clean, else the signature name. Raises `ScanUnavailableError`."""
        try:
            return await asyncio.wait_for(self._scan(data), self._timeout)
        except (TimeoutError, OSError) as exc:
            raise ScanUnavailableError("the scanner did not answer") from exc

    async def _scan(self, data: bytes) -> str | None:
        reader, writer = await asyncio.open_connection(self._host, self._port)
        try:
            writer.write(b"zINSTREAM\0")
            for start in range(0, len(data), _CHUNK):
                chunk = data[start : start + _CHUNK]
                writer.write(struct.pack(">I", len(chunk)) + chunk)
            writer.write(struct.pack(">I", 0))
            await writer.drain()
            reply = (await reader.read(4096)).rstrip(b"\0\n").decode("utf-8", "replace")
        finally:
            writer.close()
        if reply.endswith("OK"):
            return None
        if reply.endswith("FOUND"):
            signature = reply.removeprefix("stream:").removesuffix("FOUND").strip()
            return signature or "unknown"
        raise ScanUnavailableError(f"the scanner answered: {reply[:80]}")


async def check_pdf_upload(
    data: bytes, *, scanner: ClamAvScanner | None, required: bool
) -> None:
    """Raise `ScanError` when the PDF must not be read. Runs before anything opens the file."""
    finding = pdf_findings(data)
    if finding == "not_pdf":
        raise ScanError("invalid_pdf", "That isn't a PDF file.")
    if finding == "active_content":
        raise ScanError(
            "unsafe_file",
            "That PDF contains scripts or embedded files, so we can't use it. "
            "Export a plain copy (print to PDF) and try again.",
        )
    if scanner is None:
        if required:
            raise ScanError(
                "scan_unavailable", "We can't check uploaded files right now. Try again later."
            )
        return
    try:
        signature = await scanner.scan(data)
    except ScanUnavailableError as exc:
        if required:
            raise ScanError(
                "scan_unavailable", "We can't check uploaded files right now. Try again later."
            ) from exc
        return
    if signature is not None:
        raise ScanError("unsafe_file", "That file did not pass our safety check.")
