"""Request context middleware (pure ASGI, outermost of our middleware).

For every HTTP request it: assigns a request id (accepting a well-formed incoming
X-Request-ID), binds it to logs, returns it in the response header, writes one access log
line, records metrics, and turns any unhandled exception into the standard 500 envelope
without leaking internals.
"""

import re
import time

import structlog
from starlette.datastructures import MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.metrics import HTTP_LATENCY, HTTP_REQUESTS
from app.core.errors import error_payload
from app.core.ids import uuid7
from app.core.logging import get_logger
from app.core.request_context import reset_request_id, set_request_id

log = get_logger("app.access")

REQUEST_ID_HEADER = "X-Request-ID"
_VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{8,64}$")
_QUIET_PREFIXES = ("/health/", "/metrics")


def _incoming_request_id(scope: Scope) -> str | None:
    for name, value in scope.get("headers", []):
        if name == b"x-request-id":
            candidate = value.decode("latin-1")
            return candidate if _VALID_REQUEST_ID.match(candidate) else None
    return None


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp, *, metrics_enabled: bool = True) -> None:
        self.app = app
        self.metrics_enabled = metrics_enabled

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = _incoming_request_id(scope) or str(uuid7())
        token = set_request_id(request_id)
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(request_id=request_id)
        started = time.perf_counter()
        status_code = 500
        response_started = False

        async def send_with_request_id(message: Message) -> None:
            nonlocal status_code, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status_code = message["status"]
                MutableHeaders(scope=message).append(REQUEST_ID_HEADER, request_id)
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        except Exception:
            log.exception("http.unhandled_exception", path=scope.get("path"))
            if response_started:
                raise
            response = JSONResponse(
                error_payload(
                    "internal_error", "Something went wrong on our side. Please try again."
                ),
                status_code=500,
            )
            await response(scope, receive, send_with_request_id)
        finally:
            elapsed = time.perf_counter() - started
            route = scope.get("route")
            route_label = getattr(route, "path", None) or "unmatched"
            method = scope.get("method", "")
            if self.metrics_enabled:
                HTTP_REQUESTS.labels(method, route_label, str(status_code)).inc()
                HTTP_LATENCY.labels(method, route_label).observe(elapsed)
            path = scope.get("path", "")
            log_method = log.debug if path.startswith(_QUIET_PREFIXES) else log.info
            log_method(
                "http.request",
                method=method,
                route=route_label,
                status=status_code,
                duration_ms=round(elapsed * 1000, 2),
            )
            structlog.contextvars.clear_contextvars()
            reset_request_id(token)
