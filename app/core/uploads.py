"""Raw request-body uploads (question JSON, PDFs, images): the file is the request body, the
size is capped while streaming (never buffered past the limit) and the content type is checked."""

from starlette.requests import Request

from app.core.errors import AppError, BadRequestError


class PayloadTooLargeError(AppError):
    status_code = 413
    code = "file_too_large"
    default_message = "The file is too large."


def require_content_type(request: Request, *allowed: str) -> str:
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type not in allowed:
        raise BadRequestError(
            f"Send the file as {' or '.join(allowed)}.", code="unsupported_media_type"
        )
    return content_type


async def read_limited_body(request: Request, max_bytes: int) -> bytes:
    limit = f"{max_bytes // (1024 * 1024)} MB" if max_bytes >= 1024 * 1024 else f"{max_bytes} bytes"
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > max_bytes:
        raise PayloadTooLargeError(f"The file is larger than {limit}.")
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > max_bytes:
            raise PayloadTooLargeError(f"The file is larger than {limit}.")
        chunks.append(chunk)
    return b"".join(chunks)
