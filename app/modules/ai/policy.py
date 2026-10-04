"""AI policies (plan §12.5): thresholds, quota limits and switches live in versioned rows, not
in code. A policy is global or per-exam; the exam's active version wins, then the global active
version, then the built-in defaults below. A change inserts a new version and deactivates the
old one in one transaction, so there is always exactly one active version per scope.

PLACEHOLDERS: the quota limits below were chosen without owner input (Phase 6.0, 2026-09-30)
and must be confirmed. Similarity thresholds are PROVISIONAL (Phase 6.2, n=10 labelled positive pairs and 86
negative pairs, see PHASE_6_2 report); setting one to `None` marks it uncalibrated and
generation then refuses to auto-publish.
"""

import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import ConflictError, NotFoundError
from app.db.errors import UNIQUE_VIOLATION, violation
from app.modules.ai.models import AiPolicy
from app.modules.catalog.models import Exam
from app.platform.audit import record_admin_action


class PolicyValues(BaseModel):
    """Every field has a safe default, so an empty stored object is a valid policy. Unknown
    fields are rejected: a typo'd threshold must not silently fall back to a default."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # ── quotas. Unit = one AI practice-test request. PLACEHOLDERS, owner to confirm. ──────────
    free_monthly_units: int = Field(default=3, ge=0)
    exam_daily_units: int = Field(default=10, ge=0)
    # Explanations delivered per day to students WITHOUT the exam's product. PLACEHOLDER (owner
    # confirmed the cap exists, 2026-10-01, but not the number). Entitled students are uncapped.
    free_explanations_daily: int = Field(default=5, ge=0)

    # ── the AI tutor (one unit = one reply). PLACEHOLDERS, owner to confirm; set the free number
    # to 0 to make the tutor paid-only. ─────────────────────────────────────────────────────────
    tutor_free_daily_units: int = Field(default=5, ge=0)
    tutor_exam_daily_units: int = Field(default=30, ge=0)
    tutor_max_output_tokens: int = Field(default=700, ge=64, le=4096)
    tutor_history_messages: int = Field(default=10, ge=0, le=40)

    # ── generation bounds (plan §12.5; starting points, tuned on the golden set) ─────────────
    max_repair_attempts: int = Field(default=1, ge=0, le=3)
    max_job_output_tokens: int = Field(default=60_000, ge=1)
    max_job_cost_usd: Decimal = Field(default=Decimal("1.00"), ge=0)
    max_questions_per_request: int = Field(default=30, ge=1, le=200)

    # ── practice tests ───────────────────────────────────────────────────────────────────────
    practice_recent_days: int = Field(
        default=30, ge=0, le=365
    )  # do not repeat questions seen lately
    # Background generation into the review queue when a practice request found too few
    # published questions. Off by default: it spends money without a student waiting for it.
    bank_fill_enabled: bool = False
    bank_fill_cooldown_hours: int = Field(default=6, ge=0, le=720)

    # ── generation parameters (starting points; tuned on the golden set) ───────────────────────
    generation_temperature: float = Field(default=0.4, ge=0, le=1)
    generation_max_tokens: int = Field(default=2048, ge=256, le=8192)

    # ── quality gates ────────────────────────────────────────────────────────────────────────
    solve_check_enabled: bool = True
    # Word-overlap pre-filter against the source stem (cheap; the embedding checks are primary).
    stem_overlap_max: float = Field(default=0.6, gt=0, le=1)
    # Uncalibrated until 6.2: `None` means "not measured", never "zero".
    dup_threshold: float | None = Field(default=0.80, ge=0, le=1)
    pyq_similarity_threshold: float | None = Field(default=0.80, ge=0, le=1)
    paraphrase_threshold: float | None = Field(default=0.80, ge=0, le=1)

    # ── publishing ───────────────────────────────────────────────────────────────────────────
    auto_publish: bool = False  # off: every generated question waits in review
    sampling_review_rate: float = Field(default=1.0, ge=0, le=1)

    # ── grounding ────────────────────────────────────────────────────────────────────────────
    grounding_provider: str = Field(default="wikipedia", pattern=r"^[a-z_]+$")
    grounding_context_chars: int = Field(default=3500, ge=500, le=20_000)
    # Topic slug -> Wikipedia page title. A topic name alone often finds the wrong page (for
    # "Ancient Places and Names" it found a list of US towns), so staff curate the page per topic;
    # unmapped topics fall back to a search, which the relevance guard below then vets.
    grounding_pages: dict[str, str] = Field(default_factory=dict)
    grounding_query_suffix: str = Field(default="India", max_length=40)
    # The grounding text must mention this term at least `grounding_min_term_hits` times, or the
    # page is treated as irrelevant and nothing is generated from it.
    grounding_required_term: str | None = Field(default="India", max_length=40)
    grounding_min_term_hits: int = Field(default=3, ge=1, le=50)
    scope_check_enabled: bool = True
    critic_enabled: bool = True

    @property
    def thresholds_calibrated(self) -> bool:
        return None not in (self.dup_threshold, self.pyq_similarity_threshold)


@dataclass(frozen=True, slots=True)
class EffectivePolicy:
    """The policy in force for a scope. `policy_id` is None (version 0) for built-in defaults."""

    policy_id: uuid.UUID | None
    version: int
    exam_id: uuid.UUID | None
    source: str  # "exam" | "global" | "default"
    values: PolicyValues

    def snapshot(self) -> dict[str, Any]:
        return self.values.model_dump(mode="json")


class PolicyService:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    async def get_effective(
        self, exam_id: uuid.UUID | None, *, session: AsyncSession | None = None
    ) -> EffectivePolicy:
        if session is not None:
            return await self._effective(session, exam_id)
        async with self._sessions() as own:
            return await self._effective(own, exam_id)

    async def _effective(self, session: AsyncSession, exam_id: uuid.UUID | None) -> EffectivePolicy:
        if exam_id is not None:
            row = await session.scalar(
                select(AiPolicy).where(AiPolicy.exam_id == exam_id, AiPolicy.is_active)
            )
            if row is not None:
                return _effective(row, "exam")
        row = await session.scalar(
            select(AiPolicy).where(AiPolicy.exam_id.is_(None), AiPolicy.is_active)
        )
        if row is not None:
            return _effective(row, "global")
        return EffectivePolicy(None, 0, exam_id, "default", PolicyValues())

    async def exam_id_for_slug(self, slug: str) -> uuid.UUID:
        """Staff name exams by slug; the policy tables key on the id."""
        async with self._sessions() as session:
            exam_id = await session.scalar(select(Exam.id).where(Exam.slug == slug))
        if exam_id is None:
            raise NotFoundError("Exam not found.", code="exam_not_found")
        return exam_id

    async def exam_slug_for_id(self, exam_id: uuid.UUID | None) -> str | None:
        if exam_id is None:
            return None
        async with self._sessions() as session:
            return await session.scalar(select(Exam.slug).where(Exam.id == exam_id))

    async def publish_version(
        self,
        actor: uuid.UUID | None,
        *,
        exam_id: uuid.UUID | None,
        values: PolicyValues,
        note: str | None = None,
    ) -> EffectivePolicy:
        """Insert the next version for the scope and make it the active one."""
        try:
            async with self._sessions() as session, session.begin():
                if exam_id is not None and await session.get(Exam, exam_id) is None:
                    raise NotFoundError("Exam not found.", code="exam_not_found")
                scope = AiPolicy.exam_id == exam_id if exam_id else AiPolicy.exam_id.is_(None)
                # Serialise concurrent publishes for the scope on the currently active row; the
                # unique indexes are the backstop if there is none yet.
                previous = await session.scalar(
                    select(AiPolicy).where(scope, AiPolicy.is_active).with_for_update()
                )
                latest = await session.scalar(select(func.max(AiPolicy.version)).where(scope))
                await session.execute(
                    update(AiPolicy).where(scope, AiPolicy.is_active).values(is_active=False)
                )
                row = AiPolicy(
                    exam_id=exam_id,
                    version=(latest or 0) + 1,
                    config=values.model_dump(mode="json"),
                    is_active=True,
                    note=note,
                    created_by=actor,
                )
                session.add(row)
                await session.flush()
                await record_admin_action(
                    session,
                    actor_user_id=actor,
                    action="ai_policy.publish",
                    entity_type="ai_policy",
                    entity_id=row.id,
                    before=previous.config if previous else None,
                    after=row.config,
                )
                return _effective(row, "exam" if exam_id else "global")
        except IntegrityError as exc:
            if violation(exc).sqlstate == UNIQUE_VIOLATION:
                raise ConflictError(
                    "Another policy change for this scope was saved first. Reload and retry.",
                    code="policy_conflict",
                ) from exc
            raise


def _effective(row: AiPolicy, source: str) -> EffectivePolicy:
    return EffectivePolicy(row.id, row.version, row.exam_id, source, PolicyValues(**row.config))
