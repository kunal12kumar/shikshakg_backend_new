"""Application factory. Run with `uvicorn app.main:create_app --factory`.

A factory (not a module-level `app`) keeps imports free of side effects: tests build apps with
their own settings, and importing a module never connects to anything.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.health import router as health_router
from app.api.metrics import metrics_endpoint
from app.api.middleware import REQUEST_ID_HEADER, RequestContextMiddleware
from app.api.router import api_v1
from app.container import build_container
from app.core.config import Settings, get_settings
from app.core.errors import install_exception_handlers
from app.core.logging import configure_logging, get_logger
from app.modules.identity.google import KeyResolver

log = get_logger(__name__)


def create_app(
    settings: Settings | None = None, *, google_key_resolver: KeyResolver | None = None
) -> FastAPI:
    """`google_key_resolver` lets tests verify Google tokens against a local test key."""
    settings = settings or get_settings()
    configure_logging(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        container = build_container(settings, google_key_resolver=google_key_resolver)
        app.state.container = container
        app.state.engine = container.engine
        app.state.session_factory = container.session_factory
        app.state.redis = container.redis
        app.state.rate_limiter = container.rate_limiter
        app.state.identity = container.identity
        app.state.catalog = container.catalog
        app.state.questions = container.questions
        app.state.question_admin = container.question_admin
        app.state.storage = container.storage
        app.state.file_signer = container.file_signer
        app.state.curation = container.curation
        app.state.pdf_extraction = container.pdf_extraction
        app.state.commerce = container.commerce
        app.state.commerce_admin = container.commerce_admin
        app.state.assessments = container.assessments
        app.state.assessments_admin = container.assessments_admin
        app.state.courses = container.courses
        app.state.courses_admin = container.courses_admin
        app.state.ai_policies = container.ai_policies
        app.state.ai_quota = container.ai_quota
        app.state.ai_practice = container.ai_practice
        app.state.ai_explanations = container.ai_explanations
        app.state.ai_tutor = container.ai_tutor
        app.state.ai_from_source = container.ai_from_source
        app.state.ai_insights = container.ai_insights
        app.state.analytics = container.analytics
        app.state.mistake_practice = container.mistake_practice
        app.state.adaptive_practice = container.adaptive_practice
        app.state.recommendations = container.recommendations
        app.state.readiness = container.readiness
        app.state.prerequisites = container.prerequisites
        app.state.exam_events = container.exam_events
        app.state.notifications = container.notifications
        app.state.inbox = container.inbox
        app.state.engagement = container.engagement
        app.state.daily_quiz = container.daily_quiz
        app.state.announcements = container.announcements
        app.state.current_affairs = container.current_affairs
        app.state.staff_users = container.staff_users
        app.state.action_log = container.action_log
        app.state.dashboard = container.dashboard
        app.state.study_plans = container.study_plans
        log.info("app.startup", env=settings.ENV.value, version=settings.APP_VERSION)
        try:
            yield
        finally:
            await container.close()
            log.info("app.shutdown")

    app = FastAPI(
        title=settings.APP_NAME,
        version=settings.APP_VERSION,
        lifespan=lifespan,
        docs_url="/docs" if settings.docs_enabled else None,
        redoc_url=None,
        openapi_url="/openapi.json" if settings.docs_enabled else None,
    )
    app.state.settings = settings

    install_exception_handlers(app)

    if settings.CORS_ORIGINS:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.CORS_ORIGINS,
            allow_credentials=False,  # Bearer tokens, not cookies
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type", "Idempotency-Key", REQUEST_ID_HEADER],
            expose_headers=[REQUEST_ID_HEADER, "Retry-After"],
            max_age=600,
        )
    # Added last so it is the outermost of our middleware and sees every response.
    app.add_middleware(RequestContextMiddleware, metrics_enabled=settings.METRICS_ENABLED)

    app.include_router(health_router)
    app.include_router(api_v1)
    if settings.METRICS_ENABLED:
        app.add_route("/metrics", metrics_endpoint, include_in_schema=False)
    return app
