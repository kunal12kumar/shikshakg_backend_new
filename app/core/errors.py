"""Application errors and the single error envelope every endpoint returns:

    {"error": {"code": "...", "message": "...", "details": ..., "request_id": "..."}}

Validation errors never echo the submitted input back (it may contain a password), and
unexpected exceptions never leak SQL, stack traces or infrastructure details.
"""

from typing import Any, ClassVar

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.request_context import get_request_id


class AppError(Exception):
    status_code: ClassVar[int] = 500
    code: ClassVar[str] = "internal_error"
    default_message: ClassVar[str] = "Something went wrong on our side. Please try again."

    def __init__(
        self,
        message: str | None = None,
        *,
        details: Any = None,
        headers: dict[str, str] | None = None,
        code: str | None = None,
    ) -> None:
        self.message = message or self.default_message
        self.details = details
        self.headers = headers or {}
        self.error_code = code or self.code
        super().__init__(self.message)


class BadRequestError(AppError):
    status_code = 400
    code = "bad_request"
    default_message = "The request could not be processed."


class InvalidCursorError(BadRequestError):
    code = "invalid_cursor"
    default_message = "The pagination cursor is invalid. Start again from the first page."


class AuthenticationError(AppError):
    status_code = 401
    code = "authentication_required"
    default_message = "Sign in to continue."


class PermissionDeniedError(AppError):
    status_code = 403
    code = "permission_denied"
    default_message = "You don't have access to this."


class NotFoundError(AppError):
    status_code = 404
    code = "not_found"
    default_message = "Not found."


class ConflictError(AppError):
    status_code = 409
    code = "conflict"
    default_message = "This conflicts with the current state. Refresh and try again."


class RateLimitedError(AppError):
    status_code = 429
    code = "rate_limited"
    default_message = "Too many requests. Wait a moment and try again."


class ExternalServiceError(AppError):
    status_code = 502
    code = "external_service_error"
    default_message = "A service we depend on failed. Please try again shortly."


class ServiceUnavailableError(AppError):
    status_code = 503
    code = "service_unavailable"
    default_message = "The service is temporarily unavailable. Please try again shortly."


_HTTP_STATUS_CODES: dict[int, str] = {
    400: "bad_request",
    401: "authentication_required",
    403: "permission_denied",
    404: "not_found",
    405: "method_not_allowed",
    406: "not_acceptable",
    409: "conflict",
    413: "payload_too_large",
    415: "unsupported_media_type",
    429: "rate_limited",
}


def error_payload(code: str, message: str, details: Any = None) -> dict[str, Any]:
    return {
        "error": {
            "code": code,
            "message": message,
            "details": details,
            "request_id": get_request_id(),
        }
    }


async def _handle_app_error(_request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, AppError)  # noqa: S101 — registered for AppError only
    return JSONResponse(
        error_payload(exc.error_code, exc.message, exc.details),
        status_code=exc.status_code,
        headers=exc.headers,
    )


async def _handle_validation_error(_request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)  # noqa: S101
    details = [
        {
            "loc": list(err.get("loc", ())),
            "message": err.get("msg", ""),
            "type": err.get("type", ""),
        }
        for err in exc.errors()
    ]  # "input" is deliberately dropped: it can contain passwords or tokens
    return JSONResponse(
        error_payload("validation_error", "Some fields are missing or invalid.", details),
        status_code=422,
    )


async def _handle_http_exception(_request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, StarletteHTTPException)  # noqa: S101
    code = _HTTP_STATUS_CODES.get(exc.status_code, "http_error")
    message = exc.detail if isinstance(exc.detail, str) else "The request could not be processed."
    return JSONResponse(
        error_payload(code, message),
        status_code=exc.status_code,
        headers=dict(exc.headers) if exc.headers else None,
    )


def install_exception_handlers(app: FastAPI) -> None:
    app.add_exception_handler(AppError, _handle_app_error)
    app.add_exception_handler(RequestValidationError, _handle_validation_error)
    app.add_exception_handler(StarletteHTTPException, _handle_http_exception)
    # Unexpected exceptions are handled by RequestContextMiddleware so the 500 response still
    # carries the request id header.
