"""AI tables (plan §7.2 "AI", §12): quota counters and ledger, versioned policies, and the
provenance of every generation run (run -> per-source-question item -> per-check validation).

Every generation item is written whatever the outcome, so a missing or rejected question can
always be traced to the exact stage that stopped it (retrieval, grounding, generation,
validation, solve-check or infrastructure) instead of being blamed on "the LLM".
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Index,
    LargeBinary,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, CreatedAtMixin, TimestampMixin, UUIDPrimaryKeyMixin


class QuotaKind(StrEnum):
    DEBIT = "debit"
    REFUND = "refund"


class RunMode(StrEnum):
    TOPIC = "topic"
    FULL_EXAM = "full_exam"
    BANK_FILL = "bank_fill"
    SOURCE = "source"  # a quiz made from a student's own notes or PDF
    EVAL = "eval"


class RunStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    PARTIAL = "partial"
    FAILED = "failed"


class ItemStatus(StrEnum):
    PENDING = "pending"
    SUCCESS = "success"
    IN_REVIEW = "in_review"
    SKIPPED_NO_TOPIC = "skipped_no_topic"
    SKIPPED_NO_CONTEXT = "skipped_no_context"
    LLM_FAILED = "llm_failed"
    INVALID_OUTPUT = "invalid_output"
    VALIDATION_FAILED = "validation_failed"
    DUPLICATE = "duplicate"
    PYQ_CLONE = "pyq_clone"
    SOLVE_CHECK_FAILED = "solve_check_failed"
    OVER_BUDGET = "over_budget"


class CheckVerdict(StrEnum):
    PASS = "pass"  # noqa: S105 — a check verdict, not a password
    FAIL = "fail"  # hard: the draft is rejected
    WARN = "warn"  # soft: the draft goes to review
    SKIPPED = "skipped"


def _in(column: str, enum: type[StrEnum]) -> str:
    return f"{column} IN ({', '.join(repr(m.value) for m in enum)})"


class AiQuotaCounter(TimestampMixin, Base):
    """Current usage of one quota for one user in one period. Hot table: every AI request
    touches it, so it keeps free space on each page for HOT updates (plan §74)."""

    __tablename__ = "ai_quota_counters"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), primary_key=True
    )
    quota_key: Mapped[str] = mapped_column(String(80), primary_key=True)
    period_start: Mapped[date] = mapped_column(primary_key=True)
    used: Mapped[int] = mapped_column(server_default=text("0"))
    limit_value: Mapped[int]

    __table_args__ = (
        CheckConstraint("used >= 0", name="used_non_negative"),
        CheckConstraint("limit_value >= 0", name="limit_non_negative"),
        CheckConstraint("used <= limit_value", name="used_within_limit"),
        {"postgresql_with": {"fillfactor": 80}},
    )


class AiQuotaLedger(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """Append-only record of every debit and refund. The unique key makes both idempotent:
    replaying a request (client retry, worker redelivery) can never charge or refund twice."""

    __tablename__ = "ai_quota_ledger"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    quota_key: Mapped[str] = mapped_column(String(80))
    period_start: Mapped[date]
    kind: Mapped[str] = mapped_column(String(10))
    amount: Mapped[int] = mapped_column(SmallInteger)
    idempotency_key: Mapped[str] = mapped_column(String(200))
    reference: Mapped[str | None] = mapped_column(String(100))

    __table_args__ = (
        CheckConstraint(_in("kind", QuotaKind), name="kind_valid"),
        CheckConstraint("amount > 0", name="amount_positive"),
        UniqueConstraint("idempotency_key", "quota_key", "kind"),
        # Query: a user's recent quota activity.
        Index("ix_ai_quota_ledger_user_id_created_at", "user_id", "created_at"),
    )


class AiPolicy(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """One immutable version of the AI thresholds and limits for a scope (global when `exam_id`
    is null, else one exam). Changing a policy inserts a new version; exactly one version per
    scope is active. Runs snapshot the values they used, so they stay reproducible."""

    __tablename__ = "ai_policies"

    exam_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("exams.id", ondelete="RESTRICT"))
    version: Mapped[int]
    config: Mapped[dict[str, Any]]
    is_active: Mapped[bool] = mapped_column(server_default=text("false"))
    note: Mapped[str | None] = mapped_column(String(300))
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )

    __table_args__ = (
        CheckConstraint("version >= 1", name="version_positive"),
        CheckConstraint("jsonb_typeof(config) = 'object'", name="config_is_object"),
        Index(
            "uq_ai_policies_exam_version",
            "exam_id",
            "version",
            unique=True,
            postgresql_where=text("exam_id IS NOT NULL"),
        ),
        Index(
            "uq_ai_policies_global_version",
            "version",
            unique=True,
            postgresql_where=text("exam_id IS NULL"),
        ),
        # At most one active version per scope.
        Index(
            "uq_ai_policies_one_active_per_exam",
            "exam_id",
            unique=True,
            postgresql_where=text("is_active AND exam_id IS NOT NULL"),
        ),
        Index(
            "uq_ai_policies_one_active_global",
            "is_active",
            unique=True,
            postgresql_where=text("is_active AND exam_id IS NULL"),
        ),
    )


class AiGenerationRun(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One generation job: who asked, for what scope, with which models, prompts and policy,
    and what it cost."""

    __tablename__ = "ai_generation_runs"

    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    exam_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("exams.id", ondelete="RESTRICT"))
    mode: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(20), server_default=text(f"'{RunStatus.PENDING}'"))
    idempotency_key: Mapped[str | None] = mapped_column(String(200))
    scope: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    requested_count: Mapped[int] = mapped_column(SmallInteger)
    produced_count: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    policy_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("ai_policies.id", ondelete="RESTRICT")
    )
    policy_version: Mapped[int] = mapped_column(server_default=text("0"))
    policy_snapshot: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    # {"generate": "apac.amazon.nova-pro-v1:0", ...} and {"question_generation": "v3", ...}
    models: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    prompt_versions: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    embedding_model: Mapped[str | None] = mapped_column(String(120))
    llm_calls: Mapped[int] = mapped_column(server_default=text("0"))
    input_tokens: Mapped[int] = mapped_column(server_default=text("0"))
    output_tokens: Mapped[int] = mapped_column(server_default=text("0"))
    cache_read_tokens: Mapped[int] = mapped_column(server_default=text("0"))
    # Null when any call used an unpriced model: unknown, never a silent zero.
    estimated_cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    latency_ms: Mapped[int | None]
    error_code: Mapped[str | None] = mapped_column(String(60))
    error_detail: Mapped[str | None] = mapped_column(String(500))
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]

    __table_args__ = (
        CheckConstraint(_in("mode", RunMode), name="mode_valid"),
        CheckConstraint(_in("status", RunStatus), name="status_valid"),
        CheckConstraint("requested_count > 0", name="requested_positive"),
        CheckConstraint("produced_count >= 0", name="produced_non_negative"),
        CheckConstraint("jsonb_typeof(scope) = 'object'", name="scope_is_object"),
        # A client retry with the same key finds the same run instead of starting another.
        Index(
            "uq_ai_generation_runs_user_idempotency",
            "user_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
        # Query: a user's recent runs; the worker's pending-run sweep.
        Index("ix_ai_generation_runs_user_id_created_at", "user_id", "created_at"),
        Index(
            "ix_ai_generation_runs_status_created_at",
            "status",
            "created_at",
            postgresql_where=text("status IN ('pending', 'running')"),
        ),
    )


class AiGenerationItem(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One source question's journey through generation. Exactly one row per source question
    in a run, success or not, with the reason."""

    __tablename__ = "ai_generation_items"

    run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ai_generation_runs.id", ondelete="CASCADE")
    )
    position: Mapped[int] = mapped_column(SmallInteger)
    source_question_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("questions.id", ondelete="RESTRICT")
    )
    topic_id: Mapped[uuid.UUID | None]
    generated_question_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("questions.id", ondelete="RESTRICT")
    )
    status: Mapped[str] = mapped_column(String(30), server_default=text(f"'{ItemStatus.PENDING}'"))
    reason: Mapped[str | None] = mapped_column(String(500))
    attempts: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    repair_count: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    # {"provider", "query", "title", "url", "from_cache", "status"}; never the full text.
    grounding: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    retrieved_ids: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    warnings: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    llm_calls: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    input_tokens: Mapped[int] = mapped_column(server_default=text("0"))
    output_tokens: Mapped[int] = mapped_column(server_default=text("0"))
    cache_read_tokens: Mapped[int] = mapped_column(server_default=text("0"))
    estimated_cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    latency_ms: Mapped[int | None]
    stop_reason: Mapped[str | None] = mapped_column(String(40))

    __table_args__ = (
        CheckConstraint(_in("status", ItemStatus), name="status_valid"),
        UniqueConstraint("run_id", "position"),
        Index("ix_ai_generation_items_generated_question_id", "generated_question_id"),
        Index("ix_ai_generation_items_source_question_id", "source_question_id"),
    )


class QuestionValidation(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """Result of one validation check on one draft (plan §12.5 chain). Keyed by item, because a
    rejected draft never becomes a question; `question_id` is filled when one is created."""

    __tablename__ = "question_validations"

    item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ai_generation_items.id", ondelete="CASCADE")
    )
    question_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("questions.id", ondelete="RESTRICT")
    )
    attempt: Mapped[int] = mapped_column(SmallInteger, server_default=text("1"))
    check_name: Mapped[str] = mapped_column(String(40))
    verdict: Mapped[str] = mapped_column(String(10))
    details: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))

    __table_args__ = (
        CheckConstraint(_in("verdict", CheckVerdict), name="verdict_valid"),
        Index("ix_question_validations_item_id", "item_id"),
        Index("ix_question_validations_question_id", "question_id"),
    )


EMBEDDING_DIMENSIONS = 1024  # Titan V2; the column type is fixed, a change is a migration


class QuestionEmbedding(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One vector per (question, language, embedding model/text version). The filter columns
    are denormalised copies of the question's classification, kept in sync by the indexer, so
    an exam-scoped search is a single indexed query with no join (plan §12.4)."""

    __tablename__ = "question_embeddings"

    question_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("questions.id", ondelete="CASCADE"))
    language: Mapped[str] = mapped_column(String(2))
    model: Mapped[str] = mapped_column(String(120))
    # Version of the embedding-text format (not of the AWS model): changing how the text is
    # built re-embeds everything under a new version and leaves old rows for comparison.
    model_version: Mapped[str] = mapped_column(String(20))
    dimensions: Mapped[int] = mapped_column(SmallInteger)
    embedding: Mapped[Any] = mapped_column(Vector(EMBEDDING_DIMENSIONS))
    text_hash: Mapped[bytes] = mapped_column(LargeBinary(32))

    exam_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("exams.id", ondelete="RESTRICT"))
    exam_stage_id: Mapped[uuid.UUID | None]
    subject_id: Mapped[uuid.UUID]
    topic_id: Mapped[uuid.UUID | None]
    subtopic_id: Mapped[uuid.UUID | None]
    source_type: Mapped[str] = mapped_column(String(20))
    difficulty: Mapped[str] = mapped_column(String(10))
    # `is_active`: searchable by staff tools and duplicate checks (published or in review).
    # `is_published`: visible to students. Retired/rejected/draft questions are neither.
    is_active: Mapped[bool] = mapped_column(server_default=text("true"))
    is_published: Mapped[bool] = mapped_column(server_default=text("false"))

    __table_args__ = (
        UniqueConstraint("question_id", "language", "model", "model_version"),
        CheckConstraint(f"dimensions = {EMBEDDING_DIMENSIONS}", name="dimensions_match_column"),
        CheckConstraint("octet_length(text_hash) = 32", name="text_hash_length"),
        Index(
            "ix_question_embeddings_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_with={"m": 16, "ef_construction": 64},
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
        # Exact-search path for small filtered candidate sets (a topic inside one exam).
        Index(
            "ix_question_embeddings_exam_language_topic",
            "exam_id",
            "language",
            "topic_id",
            postgresql_where=text("is_active"),
        ),
    )


class QuestionExplanation(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """A wrong-answer explanation written once and shared by every student who makes the same
    choice (plan §12.6). `basis_hash` fingerprints the stem, options, key and staff explanation
    it was written against, so editing the question orphans the old row instead of serving it."""

    __tablename__ = "question_explanations"

    question_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("questions.id", ondelete="CASCADE"))
    language: Mapped[str] = mapped_column(String(2))
    # The chosen option letters joined in order ("B", "AC"); empty when the student skipped it.
    chosen: Mapped[str] = mapped_column(String(8), server_default=text("''"))
    prompt_version: Mapped[str] = mapped_column(String(40))
    basis_hash: Mapped[bytes] = mapped_column(LargeBinary(32))
    why_wrong: Mapped[str | None] = mapped_column(Text)
    why_right: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(String(120))
    input_tokens: Mapped[int] = mapped_column(server_default=text("0"))
    output_tokens: Mapped[int] = mapped_column(server_default=text("0"))

    __table_args__ = (
        UniqueConstraint("question_id", "language", "chosen", "prompt_version", "basis_hash"),
        CheckConstraint("octet_length(basis_hash) = 32", name="basis_hash_length"),
    )
