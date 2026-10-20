"""Route-coverage guard (plan §9): every /api/v1 route must either require a signed-in user or
be explicitly listed as public here, and every admin route must require a staff role. Adding a
route without deciding its access policy fails this test instead of shipping an open endpoint."""

from collections.abc import Callable, Iterator
from typing import Any

from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute, iter_route_contexts

from app.main import create_app
from app.modules.identity.dependencies import get_current_user
from tests.conftest import make_settings

PUBLIC_ROUTES = {
    ("POST", "/api/v1/auth/register"),
    ("POST", "/api/v1/auth/resend-verification"),
    ("POST", "/api/v1/auth/set-password"),
    ("POST", "/api/v1/auth/login"),
    ("POST", "/api/v1/auth/google"),
    ("POST", "/api/v1/auth/refresh"),
    ("POST", "/api/v1/auth/forgot-password"),
    ("POST", "/api/v1/auth/reset-password"),
    ("GET", "/api/v1/exam-categories"),
    ("GET", "/api/v1/exams"),
    ("GET", "/api/v1/exams/{exam_slug}"),
    ("GET", "/api/v1/exams/{exam_slug}/syllabus"),
    ("GET", "/api/v1/exams/{exam_slug}/pattern"),
    # PYQ paper lists are public (titles and metadata only); the questions need a sign-in.
    ("GET", "/api/v1/exams/{exam_slug}/pyq/papers"),
    ("GET", "/api/v1/exams/{exam_slug}/pyq/papers/{paper_code}"),
    # Year list: counts and dates per year only; the questions of a year need a sign-in.
    ("GET", "/api/v1/exams/{exam_slug}/pyq/years"),
    # Signed, expiring file links (question images); the token is the authorisation.
    ("GET", "/api/v1/files/{token}"),
    # Commerce catalog is public; a purchase requires sign-in.
    ("GET", "/api/v1/exams/{exam_slug}/products"),
    ("GET", "/api/v1/products/{product_code}"),
    ("GET", "/api/v1/exams/{exam_slug}/test-series"),
    ("GET", "/api/v1/test-series/{series_id}"),
    ("GET", "/api/v1/exams/{exam_slug}/courses"),
    ("GET", "/api/v1/courses/{course_id}"),
    # Razorpay webhook: authenticated by HMAC signature over the raw body, not a bearer token.
    ("POST", "/api/v1/payments/webhooks/razorpay"),
}


def _calls(dependant: Dependant) -> Iterator[Callable[..., Any]]:
    for dependency in dependant.dependencies:
        if dependency.call is not None:
            yield dependency.call
        yield from _calls(dependency)


def _api_routes() -> list[tuple[str, str, set[Callable[..., Any]]]]:
    app = create_app(make_settings())
    routes = []
    # FastAPI >= 0.14x keeps included routers as wrappers instead of flattening app.routes;
    # iter_route_contexts is the public walker its own OpenAPI generator uses.
    for context in iter_route_contexts(app.routes):
        path, route = context.path, context.original_route
        if not path or not path.startswith("/api/v1") or not isinstance(route, APIRoute):
            continue
        calls = set(_calls(route.dependant))
        routes.extend((method, path, calls) for method in context.methods or set())
    assert len(routes) > 30, "found suspiciously few routes; the walker is broken"
    return routes


def test_every_route_declares_an_access_policy() -> None:
    undecided = [
        f"{method} {path}"
        for method, path, calls in _api_routes()
        if (method, path) not in PUBLIC_ROUTES and get_current_user not in calls
    ]
    assert undecided == [], "routes with no auth dependency that aren't declared public"


def test_public_routes_do_not_quietly_require_auth_and_all_exist() -> None:
    routes = {(method, path): calls for method, path, calls in _api_routes()}
    assert set(routes) >= PUBLIC_ROUTES, "PUBLIC_ROUTES lists a route that no longer exists"
    assert all(get_current_user not in routes[key] for key in PUBLIC_ROUTES)


def test_every_route_sits_under_the_baseline_rate_limit() -> None:
    """The baseline is a dependency of the /api/v1 router itself, so no route can opt out by
    forgetting it. This fails if it is removed, or if routes are mounted outside that router."""
    from app.api.router import api_v1
    from app.core.rate_limit import baseline_limit

    assert baseline_limit in [dependency.dependency for dependency in api_v1.dependencies]
    outside = [
        f"{route.path} ({route.methods})"
        for route in create_app(make_settings()).routes
        if isinstance(route, APIRoute) and route.path.startswith("/api/")
    ]
    assert outside == []  # every /api/v1 route arrives through api_v1, as a wrapped router


def test_admin_routes_require_a_staff_role() -> None:
    missing = [
        f"{method} {path}"
        for method, path, calls in _api_routes()
        if path.startswith("/api/v1/admin")
        and not any(getattr(call, "__qualname__", "").startswith("require_roles") for call in calls)
    ]
    assert missing == []


# Money and refunds are for administrators only; content editors are staff but must not reach them.
ADMIN_ONLY_PREFIXES = ("/api/v1/admin/products", "/api/v1/admin/orders", "/api/v1/admin/refunds", "/api/v1/admin/entitlements", "/api/v1/admin/ai", "/api/v1/admin/analytics", "/api/v1/admin/announcements", "/api/v1/admin/users", "/api/v1/admin/staff", "/api/v1/admin/action-log")


def _allowed_roles(calls: set[Callable[..., Any]]) -> set[str]:
    roles: set[str] = set()
    for call in calls:
        if getattr(call, "__qualname__", "").startswith("require_roles"):
            for cell in call.__closure__ or ():
                if isinstance(cell.cell_contents, set):
                    roles |= cell.cell_contents
    return roles


def test_money_and_ai_admin_routes_are_admin_only() -> None:
    wrong = [
        f"{method} {path} allows {sorted(_allowed_roles(calls))}"
        for method, path, calls in _api_routes()
        if path.startswith(ADMIN_ONLY_PREFIXES) and _allowed_roles(calls) != {"admin"}
    ]
    assert wrong == []
