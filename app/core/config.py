"""Application settings, read from environment variables (and `.env` for local runs).

Deployed environments refuse to start with unsafe values: a weak or placeholder JWT
secret, SQL echo (which would log student rows), or a wildcard CORS origin.
"""

from __future__ import annotations

from decimal import Decimal
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import parse_qs, urlparse

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Environment(StrEnum):
    LOCAL = "local"
    TEST = "test"
    STAGING = "staging"
    PRODUCTION = "production"


class ProcessRole(StrEnum):
    API = "api"
    WORKER = "worker"
    MIGRATE = "migrate"


_PLACEHOLDER_FRAGMENTS = (
    "change-me",
    "changeme",
    "change_this",
    "placeholder",
    "your-secret",
    "xxxx",
)
_MIN_SECRET_LENGTH = 32
_TITAN_V2_DIMENSIONS = frozenset({256, 512, 1024})
_VERIFYING_SSLMODES = frozenset({"require", "verify-ca", "verify-full"})


def _sslmode(url: str) -> str | None:
    values = parse_qs(urlparse(url).query).get("sslmode")
    return values[0] if values else None


class Settings(BaseSettings):
    # env_ignore_empty: `AWS_ACCESS_KEY_ID=` means "unset", not "the empty string".
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", env_ignore_empty=True
    )

    # ── Application ──────────────────────────────────────────────────────────
    ENV: Environment = Environment.LOCAL
    APP_NAME: str = "Shikshag API"
    APP_VERSION: str = "0.1.0"
    PROCESS_ROLE: ProcessRole = ProcessRole.API
    LOG_LEVEL: str = "INFO"
    LOG_JSON: bool | None = None  # None → JSON when deployed, console text locally
    CORS_ORIGINS: Annotated[list[str], NoDecode] = Field(default_factory=list)
    TRUSTED_PROXY_HOPS: int = Field(default=0, ge=0, le=5)
    # A baseline for every /api/v1 route, on top of the stricter limits some routes set for
    # themselves: requests per minute per bearer token and per client address (0 turns one
    # off). An address limit must stay generous, since a campus or a mobile carrier shares one.
    BASELINE_LIMIT_PER_TOKEN: int = Field(default=240, ge=0)
    BASELINE_LIMIT_PER_IP: int = Field(default=1200, ge=0)
    METRICS_ENABLED: bool = True
    # Bearer token the Prometheus scraper must send to /metrics. Required when deployed and
    # metrics are on, because /metrics shares the public port.
    METRICS_TOKEN: SecretStr | None = None

    # ── Security / auth ──────────────────────────────────────────────────────
    JWT_SECRET_KEY: SecretStr
    JWT_ISSUER: str = "shikshag"
    JWT_AUDIENCE: str = "shikshag-api"
    ACCESS_TOKEN_TTL_MINUTES: int = Field(default=15, ge=1, le=60)
    REFRESH_TOKEN_TTL_DAYS: int = Field(default=30, ge=1, le=90)
    # A refresh token that was just rotated may be used again for this long (two tabs racing)
    # before reuse counts as theft and revokes the whole session family.
    REFRESH_REUSE_GRACE_SECONDS: int = Field(default=30, ge=0, le=300)
    VERIFY_EMAIL_TOKEN_TTL_HOURS: int = Field(default=48, ge=1)
    RESET_PASSWORD_TOKEN_TTL_MINUTES: int = Field(default=60, ge=5, le=24 * 60)
    ARGON2_TIME_COST: int = Field(default=2, ge=1)  # OWASP: m=19 MiB, t=2, p=1
    ARGON2_MEMORY_KIB: int = Field(default=19_456, ge=8_192)
    ARGON2_PARALLELISM: int = Field(default=1, ge=1)
    # Google OAuth client IDs accepted as the ID-token audience (comma-separated). Both of the
    # organisation's client IDs are allowed (plan Q1). Empty disables Google sign-in.
    GOOGLE_CLIENT_ID: Annotated[list[str], NoDecode] = Field(default_factory=list)
    GOOGLE_JWKS_URL: str = "https://www.googleapis.com/oauth2/v3/certs"
    LEGAL_TERMS_VERSION: str = "2026-09"
    LEGAL_PRIVACY_VERSION: str = "2026-09"

    # ── Email ────────────────────────────────────────────────────────────────
    # console = log the message (local/test only; it would print account links);
    # resend = send through the Resend API.
    EMAIL_PROVIDER: Literal["console", "resend"] = "console"
    RESEND_API_KEY: SecretStr | None = None
    NOTIFICATION_FROM_EMAIL: str = "no-reply@shikshag.local"
    NOTIFICATION_FROM_NAME: str = "Shikshag"
    FRONTEND_URL: str = "http://localhost:3000"

    # ── Push notifications (ADR 003) ─────────────────────────────────────────
    # console = log the title and body, send nothing (local/test only);
    # fcm = Firebase Cloud Messaging HTTP v1 with a service account.
    PUSH_PROVIDER: Literal["console", "fcm"] = "console"
    # Off by default: sending starts only when someone turns it on (with PUSH_PROVIDER=fcm when
    # deployed). Turning it off again leaves due notifications waiting, unsent.
    PUSH_ENABLED: bool = False
    FCM_SERVICE_ACCOUNT_JSON: SecretStr | None = None
    # Alternative to the JSON above: the path of the service-account file (kept outside the repo).
    FCM_SERVICE_ACCOUNT_FILE: Path | None = None
    PUSH_DAILY_CAP: int = Field(default=3, ge=1, le=20)  # per student per local day (placeholder)
    PUSH_QUIET_START_HOUR: int = Field(default=21, ge=0, le=23)  # local time, placeholder
    PUSH_QUIET_END_HOUR: int = Field(default=7, ge=0, le=23)
    PUSH_MAX_ATTEMPTS: int = Field(default=5, ge=1, le=20)
    PUSH_SEND_BATCH: int = Field(default=200, ge=1, le=2000)
    PUSH_MAX_DEVICES_PER_USER: int = Field(default=10, ge=1, le=50)

    # ── Catalog ──────────────────────────────────────────────────────────────
    CATALOG_CACHE_TTL_SECONDS: int = Field(default=600, ge=0)

    # ── Commerce (Phase 3) ────────────────────────────────────────────────────
    # RAZORPAY_KEY_ID is not sensitive on its own (the frontend gets it back in every order
    # response to open Checkout); RAZORPAY_KEY_SECRET and the webhook secret are.
    RAZORPAY_KEY_ID: str | None = None
    RAZORPAY_KEY_SECRET: SecretStr | None = None
    RAZORPAY_WEBHOOK_SECRET: SecretStr | None = None
    # A created-but-unpaid Razorpay order is left open this long before the reconciliation
    # sweep (below) gives up on it and expires ours.
    ORDER_PENDING_TTL_MINUTES: int = Field(default=30, ge=5)
    ORDER_RECONCILE_INTERVAL_SECONDS: float = Field(default=600.0, gt=0)
    ORDER_RECONCILE_MIN_AGE_MINUTES: int = Field(default=15, ge=1)
    REFUND_REQUEST_WINDOW_DAYS: int = Field(default=14, ge=1)

    # ── Test engine (Phase 4) ────────────────────────────────────────────────
    # A save may arrive this long after the deadline (network latency); later ones are refused.
    ATTEMPT_SAVE_GRACE_SECONDS: int = Field(default=15, ge=0, le=120)
    ATTEMPT_SWEEP_INTERVAL_SECONDS: float = Field(default=60.0, gt=0)
    ATTEMPT_SWEEP_BATCH: int = Field(default=200, ge=1, le=2000)
    # Mistake book / spaced revision (placeholders until real learner data says otherwise).
    ANALYTICS_REVISION_LADDER_DAYS: str = "1,3,7,21"
    ANALYTICS_RESOLVE_STREAK: int = Field(default=3, ge=1, le=10)
    # Time quadrants and question stats. Below the benchmark minimum a question is judged against
    # the test's own seconds per question; "suspicious" means a very low correct rate.
    ANALYTICS_MIN_BENCHMARK_ATTEMPTS: int = Field(default=30, ge=5)
    ANALYTICS_SUSPICIOUS_MIN_ATTEMPTS: int = Field(default=20, ge=5)
    ANALYTICS_SUSPICIOUS_MAX_CORRECT_RATE: Decimal = Field(default=Decimal("0.10"), gt=0, lt=1)
    # Topic mastery v1: weights are placeholders; the stored evidence records the half-life used.
    ANALYTICS_MASTERY_HALF_LIFE_DAYS: float = Field(default=30.0, gt=1, le=365)
    ANALYTICS_MASTERY_PRIOR_RIGHT: float = Field(default=2.0, gt=0)
    ANALYTICS_MASTERY_PRIOR_WRONG: float = Field(default=2.0, gt=0)
    ANALYTICS_MASTERY_CONFIDENCE_K: float = Field(default=5.0, gt=0)
    ANALYTICS_MASTERY_AI_WEIGHT: float = Field(default=0.7, gt=0, le=1)
    # Safety net for attempts whose analytics event was lost or that predate analytics.
    ANALYTICS_SWEEP_GRACE_MINUTES: int = Field(default=5, ge=1, le=240)
    ANALYTICS_SWEEP_BATCH: int = Field(default=500, ge=1, le=1000)
    # Recommendations may show a purchase call-to-action in place of locked content.
    RECOMMENDATION_PURCHASE_PROMPTS: bool = True
    RECOMMENDATION_CACHE_TTL_SECONDS: int = Field(default=300, ge=0, le=3600)
    RECOMMENDATION_DISMISS_DAYS: int = Field(default=7, ge=0, le=90)
    RECOMMENDATION_IMPRESSION_RETENTION_DAYS: int = Field(default=180, ge=7, le=3650)
    ANALYTICS_STATS_BATCH: int = Field(default=500, ge=10, le=5000)
    PRACTICE_SECONDS_PER_QUESTION: int = Field(default=60, ge=10, le=600)
    PRACTICE_CORRECT_MARKS: Decimal = Field(default=Decimal(1), gt=0)
    PRACTICE_NEGATIVE_MARKS: Decimal = Field(default=Decimal("0.25"), ge=0)

    # ── Courses (Phase 5) ────────────────────────────────────────────────────
    # Uploads are buffered in memory until the S3 presigned flow exists: keep the caps modest.
    LECTURE_VIDEO_MAX_BYTES: int = Field(default=200 * 1024 * 1024, ge=1024)
    LECTURE_RESOURCE_MAX_BYTES: int = Field(default=25 * 1024 * 1024, ge=1024)
    LECTURE_PLAYBACK_URL_TTL_SECONDS: int = Field(default=3600, ge=60)
    LECTURE_DOWNLOAD_URL_TTL_SECONDS: int = Field(default=300, ge=30)
    # A lecture counts as completed once this share of it has been watched.
    LECTURE_COMPLETE_THRESHOLD_PCT: int = Field(default=90, ge=50, le=100)

    # ── Question bank ────────────────────────────────────────────────────────
    QUESTION_IMPORT_MAX_BYTES: int = Field(default=25 * 1024 * 1024, ge=1024)
    QUESTION_IMPORT_MAX_RECORDS: int = Field(default=20_000, ge=1)
    QUESTION_IMPORT_BATCH_SIZE: int = Field(default=200, ge=1, le=2000)
    QUESTION_IMPORT_LEASE_SECONDS: int = Field(default=300, ge=30)
    # Must stay below CELERY_TASK_SOFT_TIME_LIMIT_SECONDS: a run stops at its budget and
    # re-queues itself instead of being killed mid-batch.
    QUESTION_IMPORT_TIME_BUDGET_SECONDS: float = Field(default=240.0, gt=0)
    QUESTION_REPORT_REVIEW_THRESHOLD: int = Field(default=5, ge=1)
    QUESTION_MEDIA_MAX_BYTES: int = Field(default=2 * 1024 * 1024, ge=1024)

    # ── Files and PDF extraction (Phase 2b) ──────────────────────────────────
    # `local` keeps files in a directory (development, tests). Deployed environments must use
    # `s3`: tasks share no disk, and the API hands out presigned S3 URLs instead of serving bytes.
    STORAGE_BACKEND: Literal["local", "s3"] = "local"
    STORAGE_LOCAL_ROOT: str = "var/files"
    STORAGE_S3_BUCKET: str | None = None
    STORAGE_S3_PREFIX: str = ""
    # Only for a local S3 stand-in (MinIO, LocalStack); leave unset on AWS.
    STORAGE_S3_ENDPOINT_URL: str | None = None
    FILE_URL_TTL_SECONDS: int = Field(default=900, ge=30)
    PDF_MAX_BYTES: int = Field(default=50 * 1024 * 1024, ge=1024)
    PDF_MAX_PAGES: int = Field(default=400, ge=1)
    PDF_OCR_LANGUAGES: str = "hin"
    # Guarded AI help while extracting (text fusion, topic/answer suggestions via Bedrock).
    PDF_ASSIST_ENABLED: bool = True
    PDF_TIME_BUDGET_SECONDS: float = Field(default=240.0, gt=0)

    # ── Attempt content cache ────────────────────────────────────────────────
    # A locked test's questions never change, so every student who starts it can share one copy:
    # in this process for a few seconds, in Redis for the TTL below (0 turns the cache off).
    # Question edits bump a shared epoch, which retires every cached copy at once.
    ATTEMPT_CONTENT_CACHE_TTL_SECONDS: int = Field(default=3600, ge=0)
    ATTEMPT_CONTENT_LOCAL_TTL_SECONDS: float = Field(default=15.0, ge=0)

    # ── Quiz from a student's notes or PDF (Phase 20b) ───────────────────────
    SOURCE_PDF_MAX_BYTES: int = Field(default=10 * 1024 * 1024, ge=1024)
    SOURCE_PDF_MAX_PAGES: int = Field(default=30, ge=1)
    SOURCE_TEXT_MIN_CHARS: int = Field(default=200, ge=1)
    SOURCE_TEXT_MAX_CHARS: int = Field(default=20_000, ge=200)
    # An antivirus scan of every uploaded PDF through a clamd server. With the scan required and no
    # server reachable, uploads are refused (fail closed). Turn the requirement on in staging and
    # production once ClamAV runs there.
    CLAMAV_HOST: str | None = None
    CLAMAV_PORT: int = Field(default=3310, ge=1, le=65535)
    UPLOAD_SCAN_REQUIRED: bool = False

    # ── PostgreSQL ───────────────────────────────────────────────────────────
    DATABASE_URL: SecretStr
    DB_ECHO: bool = False
    DB_POOL_TIMEOUT_SECONDS: float = 3.0  # fail fast with 503 instead of queueing requests
    DB_POOL_RECYCLE_SECONDS: int = 1800
    API_DB_POOL_SIZE: int = 5
    API_DB_MAX_OVERFLOW: int = 5
    WORKER_DB_POOL_SIZE: int = 2
    WORKER_DB_MAX_OVERFLOW: int = 1
    API_DB_STATEMENT_TIMEOUT_MS: int = 5_000
    WORKER_DB_STATEMENT_TIMEOUT_MS: int = 120_000
    DB_IDLE_IN_TRANSACTION_TIMEOUT_MS: int = 30_000

    # ── Redis / Celery ───────────────────────────────────────────────────────
    REDIS_URL: SecretStr
    CELERY_BROKER_URL: SecretStr | None = None  # defaults to REDIS_URL
    CELERY_TASK_SOFT_TIME_LIMIT_SECONDS: int = 300
    CELERY_TASK_TIME_LIMIT_SECONDS: int = 360
    CELERY_WORKER_MAX_TASKS_PER_CHILD: int = 200
    CELERY_VISIBILITY_TIMEOUT_SECONDS: int = 3_600

    # ── Operational metrics (queue depth, outbox lag) ────────────────────────
    # Off locally (values go to the log); on in AWS, where alarms and autoscaling read them.
    CLOUDWATCH_METRICS_ENABLED: bool = False
    CLOUDWATCH_NAMESPACE: str = "Shikshag"

    # ── Transactional outbox ─────────────────────────────────────────────────
    OUTBOX_RELAY_INTERVAL_SECONDS: float = 1.0
    OUTBOX_RELAY_BATCH_SIZE: int = Field(default=100, ge=1, le=1000)
    OUTBOX_MAX_ATTEMPTS: int = Field(default=10, ge=1)
    OUTBOX_RETENTION_DAYS: int = Field(default=14, ge=1)

    # ── AWS / Bedrock (plan decision D7) ─────────────────────────────────────
    AWS_REGION: str = "ap-south-1"
    AWS_BEDROCK_REGION: str = "ap-south-1"
    AWS_ACCESS_KEY_ID: str | None = None  # local dev only; ECS tasks use IAM roles
    AWS_SECRET_ACCESS_KEY: SecretStr | None = None
    BEDROCK_READ_TIMEOUT_SECONDS: int = 60
    BEDROCK_MAX_CONCURRENCY: int = Field(default=8, ge=1)
    BEDROCK_MAX_ATTEMPTS: int = Field(default=4, ge=1, le=10)
    BEDROCK_RETRY_BASE_SECONDS: float = Field(default=0.5, gt=0)
    LLM_MODEL_GENERATE: str = "apac.amazon.nova-pro-v1:0"
    LLM_MODEL_EXTRACT: str = "apac.amazon.nova-pro-v1:0"
    LLM_MODEL_INSIGHT: str = "apac.amazon.nova-pro-v1:0"
    LLM_MODEL_VALIDATE: str = "apac.amazon.nova-lite-v1:0"
    # The grounded critic compares two questions across Hindi and English text; Nova Lite
    # conflated them in the Phase 6.2 eval, so it defaults to Nova Pro.
    LLM_MODEL_CRITIC: str = "apac.amazon.nova-pro-v1:0"
    # Phase 6.4 eval (10 real PYQs): Nova Lite ignored the "no outside facts" rules or returned
    # unusable output (1 of 10 usable) while Nova Pro gave 10 of 10, so explanations use Pro. They
    # are cached and shared, so the cost is a one-off per question and wrong choice.
    LLM_MODEL_EXPLAIN: str = "apac.amazon.nova-pro-v1:0"
    # The tutor chats with students, so it needs the instruction-following of Pro (see the
    # injection tests); it is quota-limited per student per day.
    LLM_MODEL_TUTOR: str = "apac.amazon.nova-pro-v1:0"
    LLM_MODEL_CLASSIFY: str = "apac.amazon.nova-lite-v1:0"
    # Titan V2 (Q11, 2026-09-29): Titan V1 from D7 is not offered in ap-south-1. V2 runs
    # on-demand in-region (no apac. profile needed), normalized, 256/512/1024 dimensions.
    EMBEDDING_MODEL_ID: str = "amazon.titan-embed-text-v2:0"
    EMBEDDING_DIMENSIONS: int = 1024
    WIKIPEDIA_TIMEOUT_SECONDS: float = Field(default=10.0, gt=0)
    WIKIPEDIA_MAX_CONCURRENCY: int = Field(default=5, ge=1, le=20)
    WIKIPEDIA_USER_AGENT: str = (
        "shikshag-ai/1.0 (exam question generation; contact: ops@shikshag.example)"
    )
    EMBEDDING_CACHE_TTL_SECONDS: int = Field(default=86_400, ge=0)
    EMBEDDING_SWEEP_BATCH: int = Field(default=200, ge=1, le=2000)

    @field_validator("CORS_ORIGINS", "GOOGLE_CLIENT_ID", mode="before")
    @classmethod
    def _split_comma_list(cls, value: object) -> object:
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

    @field_validator("FRONTEND_URL")
    @classmethod
    def _strip_trailing_slash(cls, value: str) -> str:
        return value.rstrip("/")

    @field_validator("EMBEDDING_DIMENSIONS")
    @classmethod
    def _titan_v2_dimensions(cls, value: int) -> int:
        if value not in _TITAN_V2_DIMENSIONS:
            raise ValueError(f"EMBEDDING_DIMENSIONS must be one of {sorted(_TITAN_V2_DIMENSIONS)}")
        return value

    @field_validator("DATABASE_URL")
    @classmethod
    def _require_psycopg_driver(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().startswith("postgresql+psycopg://"):
            raise ValueError("DATABASE_URL must use the psycopg 3 driver: postgresql+psycopg://…")
        return value

    @model_validator(mode="after")
    def _require_bucket_for_s3(self) -> Settings:
        if self.STORAGE_BACKEND == "s3" and not self.STORAGE_S3_BUCKET:
            raise ValueError("STORAGE_S3_BUCKET is required when STORAGE_BACKEND=s3")
        return self

    @model_validator(mode="after")
    def _refuse_unsafe_deployed_config(self) -> Settings:
        if not self.is_deployed:
            return self
        problems: list[str] = []
        secret = self.JWT_SECRET_KEY.get_secret_value()
        if len(secret) < _MIN_SECRET_LENGTH:
            problems.append(f"JWT_SECRET_KEY must be at least {_MIN_SECRET_LENGTH} characters")
        if any(fragment in secret.lower() for fragment in _PLACEHOLDER_FRAGMENTS):
            problems.append("JWT_SECRET_KEY is a placeholder value")
        if self.DB_ECHO:
            problems.append(
                "DB_ECHO must be off when deployed (it logs every statement, student data included)"
            )
        if "*" in self.CORS_ORIGINS:
            problems.append("CORS_ORIGINS must list explicit origins when deployed, not '*'")
        if self.EMAIL_PROVIDER == "console":
            problems.append(
                "EMAIL_PROVIDER=console would write account links to logs; use resend when deployed"
            )
        if self.EMAIL_PROVIDER == "resend" and self.RESEND_API_KEY is None:
            problems.append("RESEND_API_KEY is required when EMAIL_PROVIDER=resend")
        if self.PUSH_PROVIDER == "console" and self.PUSH_ENABLED:
            problems.append(
                "PUSH_PROVIDER=console sends nothing; use fcm when deployed, or set PUSH_ENABLED=false"
            )
        if self.PUSH_PROVIDER == "fcm" and not self.fcm_credentials_configured:
            problems.append(
                "FCM_SERVICE_ACCOUNT_JSON or FCM_SERVICE_ACCOUNT_FILE is required "
                "when PUSH_PROVIDER=fcm"
            )
        if not self.FRONTEND_URL.startswith("https://"):
            problems.append("FRONTEND_URL must be https when deployed (it goes into emailed links)")
        problems += self._launch_gate_problems()
        if problems:
            raise ValueError("Refusing to start: " + "; ".join(problems))
        return self

    def _launch_gate_problems(self) -> list[str]:
        """What a deployment (staging mirrors production) must have, found by the launch review
        (phase 21): each item is a way the service would run but be unsafe or wrong."""
        problems: list[str] = []
        if _sslmode(self.DATABASE_URL.get_secret_value()) not in _VERIFYING_SSLMODES:
            problems.append(
                "DATABASE_URL must set sslmode=require (or verify-ca / verify-full) when "
                "deployed: without it psycopg may connect to RDS without encryption"
            )
        if not self.REDIS_URL.get_secret_value().startswith("rediss://"):
            problems.append(
                "REDIS_URL must be rediss:// (TLS) when deployed: ElastiCache is created with "
                "in-transit encryption, and the rate limiter and broker carry session state"
            )
        if self.STORAGE_BACKEND != "s3":
            problems.append(
                "STORAGE_BACKEND must be s3 when deployed (tasks share no disk, so files "
                "written by one task would be missing for the others)"
            )
        if not self.CORS_ORIGINS or any(
            not origin.startswith("https://") for origin in self.CORS_ORIGINS
        ):
            problems.append(
                "CORS_ORIGINS must list the real https origins when deployed (none, or a "
                "non-https one, was given)"
            )
        if self.METRICS_ENABLED and self.METRICS_TOKEN is None:
            problems.append(
                "METRICS_TOKEN is required when deployed with METRICS_ENABLED (/metrics is on "
                "the public port and would otherwise show every route and its traffic to anyone)"
            )
        if self.TRUSTED_PROXY_HOPS < 1:
            problems.append(
                "TRUSTED_PROXY_HOPS must be at least 1 when deployed: behind a load balancer "
                "with 0 every client shares the balancer's address, so rate limits and logs "
                "see one person"
            )
        if not self.CLAMAV_HOST or not self.UPLOAD_SCAN_REQUIRED:
            problems.append(
                "CLAMAV_HOST and UPLOAD_SCAN_REQUIRED=true are required when deployed "
                "(uploaded PDFs must be scanned, and refused when the scanner is down)"
            )
        payments = (self.RAZORPAY_KEY_ID, self.RAZORPAY_KEY_SECRET, self.RAZORPAY_WEBHOOK_SECRET)
        if any(payments) and not all(payments):
            problems.append(
                "RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET and RAZORPAY_WEBHOOK_SECRET must be set "
                "together (a missing webhook secret means paid orders are never confirmed)"
            )
        if self.ENV is Environment.PRODUCTION:
            if not all(payments):
                problems.append("Razorpay keys and the webhook secret are required in production")
            elif not (self.RAZORPAY_KEY_ID or "").startswith("rzp_live_"):
                problems.append("RAZORPAY_KEY_ID must be a live key (rzp_live_...) in production")
        return problems

    @property
    def fcm_credentials_configured(self) -> bool:
        return (
            self.FCM_SERVICE_ACCOUNT_JSON is not None or self.FCM_SERVICE_ACCOUNT_FILE is not None
        )

    @property
    def is_deployed(self) -> bool:
        return self.ENV in (Environment.STAGING, Environment.PRODUCTION)

    @property
    def log_json(self) -> bool:
        return self.LOG_JSON if self.LOG_JSON is not None else self.is_deployed

    @property
    def docs_enabled(self) -> bool:
        return self.ENV is not Environment.PRODUCTION

    @property
    def analytics_ladder_days(self) -> tuple[int, ...]:
        days = tuple(
            int(part) for part in self.ANALYTICS_REVISION_LADDER_DAYS.split(",") if part.strip()
        )
        if not days or any(d < 1 for d in days) or list(days) != sorted(days):
            raise ValueError("ANALYTICS_REVISION_LADDER_DAYS must be ascending positive integers")
        return days

    @property
    def celery_broker_url(self) -> str:
        broker = self.CELERY_BROKER_URL or self.REDIS_URL
        return broker.get_secret_value()


@lru_cache
def get_settings() -> Settings:
    # Required fields (DATABASE_URL, REDIS_URL, JWT_SECRET_KEY) come from the environment.
    return Settings()
