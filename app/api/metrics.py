"""Prometheus metrics. Route labels use the matched route template, never the raw path, so ids
in URLs can't explode label cardinality. Serve /metrics on the internal network only."""

import hmac

from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from starlette.requests import Request
from starlette.responses import Response

HTTP_REQUESTS = Counter(
    "shikshag_http_requests_total",
    "HTTP requests handled",
    ["method", "route", "status"],
)
HTTP_LATENCY = Histogram(
    "shikshag_http_request_duration_seconds",
    "HTTP request latency",
    ["method", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
)


async def metrics_endpoint(request: Request) -> Response:
    """Prometheus scrape. With `METRICS_TOKEN` set the scraper must send it as a bearer token;
    without one the route is open, which is only acceptable on an internal network (deployed
    settings refuse that: see `Settings._launch_gate_problems`)."""
    expected = request.app.state.settings.METRICS_TOKEN
    if expected is not None:
        scheme, _, given = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(
            given.strip().encode(), expected.get_secret_value().encode()
        ):
            # Not 401 with a challenge: nothing here is for a browser, and 404 says nothing.
            return Response(status_code=404)
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
