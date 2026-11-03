"""Builds the recommendation list for one student and exam, and logs what was served.

Read-only over existing state (the mistake book, topic mastery, the course and test catalogue, the
student's progress and entitlements, and the products on sale); the only thing it writes is the
impression log. The number of queries is a small constant, not a function of how much content
exists (a test asserts it).
"""

import hashlib
import time
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from pydantic import BaseModel
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import NotFoundError
from app.core.ids import uuid7
from app.core.logging import get_logger
from app.core.time import utcnow
from app.modules.analytics.mastery import MasteryParams, score_stored
from app.modules.analytics.models import MistakeBookEntry, MistakeStatus, UserTopicMastery
from app.modules.assessments.service import exam_by_slug
from app.modules.catalog.models import Topic
from app.modules.identity.models import Role, User
from app.modules.recommendations import content, rules
from app.modules.recommendations.cache import RecommendationCache
from app.modules.recommendations.models import Outcome, RecommendationImpression

log = get_logger(__name__)

DEDUPE_WINDOW = timedelta(minutes=30)
_STAFF = {Role.ADMIN.value, Role.CONTENT_EDITOR.value}
_PRACTICE = {
    "practice_mistakes": "/api/v1/analytics/practice/mistakes",
    "practice_adaptive": "/api/v1/analytics/practice/adaptive",
    "practice_topic": "/api/v1/ai/practice-tests",
}


class ActionOut(BaseModel):
    """What the client should do when the student taps the item. `body` is ready to send; the
    practice endpoints also need an `Idempotency-Key` header. A locked item's action is always
    `purchase`: it never carries the id or path of the locked content."""

    kind: str
    method: str
    path: str
    body: dict[str, Any] | None = None
    requires_idempotency_key: bool = False


class CtaOut(BaseModel):
    product_code: str
    title: str
    amount: Decimal
    currency: str
    path: str  # the public product page; the order quote and checkout start from it


class RecommendationOut(BaseModel):
    key: str
    reason_code: str
    score: Decimal
    access: str  # "open" or "locked"
    title: str
    reason: str
    facts: dict[str, Any]
    action: ActionOut
    cta: CtaOut | None = None  # only on locked items


class RecommendationsOut(BaseModel):
    exam_slug: str
    batch_id: uuid.UUID  # send this back with feedback
    algorithm_version: int
    generated_at: datetime
    cached: bool = False  # true when served from the short-lived cache
    items: list[RecommendationOut]


class FeedbackOut(BaseModel):
    recorded: bool  # false when this item already had an outcome (the first one stands)
    outcome: str


class RecommendationService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        mastery_params: MasteryParams,
        *,
        purchase_prompts: bool = True,
        cache: RecommendationCache | None = None,
        dismiss_days: int = 7,
    ) -> None:
        self._sessions = session_factory
        self._params = mastery_params
        self._prompts = purchase_prompts
        self._cache = cache or RecommendationCache(None)
        self._dismiss = timedelta(days=dismiss_days)

    async def recommend(
        self, user: User, exam_slug: str, *, limit: int = rules.DEFAULT_LIMIT
    ) -> RecommendationsOut:
        started = time.perf_counter()
        language = user.preferred_language if user.preferred_language in ("hi", "en") else "en"
        # The version is taken before computing, so a change that lands meanwhile retires the
        # list we are about to store instead of being overwritten by it.
        version, cached = await self._cache.lookup(user.id, exam_slug, language, limit)
        if cached is not None:
            out = RecommendationsOut.model_validate_json(cached)
            out.cached = True
            self._log_served(user, out, hit=True, started=started)
            return out

        now = utcnow()
        async with self._sessions() as session, session.begin():
            exam = await exam_by_slug(session, exam_slug)
            candidates = await self._candidates(session, user, exam.id, now)
            hidden = await self._dismissed_keys(session, user.id, exam.id, now)
            ranked = rules.rank([c for c in candidates if c.key not in hidden], limit=limit)
            items = [self._item(c, exam_slug, language) for c in ranked]
            batch_id = await self._log(session, user.id, exam.id, items, now)
        out = RecommendationsOut(
            exam_slug=exam_slug,
            batch_id=batch_id,
            algorithm_version=rules.ALGORITHM_VERSION,
            generated_at=now,
            items=items,
        )
        await self._cache.store(user.id, exam_slug, language, limit, version, out.model_dump_json())
        self._log_served(user, out, hit=False, started=started)
        return out

    @staticmethod
    def _log_served(user: User, out: RecommendationsOut, *, hit: bool, started: float) -> None:
        """One structured line per serve: who, which exam, what, and whether the cache answered.
        Titles and facts are deliberately not logged."""
        log.info(
            "recommendations.served",
            user_id=str(user.id),
            exam=out.exam_slug,
            batch_id=str(out.batch_id),
            items=len(out.items),
            reasons=[i.reason_code for i in out.items],
            locked=sum(1 for i in out.items if i.access == "locked"),
            cache="hit" if hit else "miss",
            latency_ms=int((time.perf_counter() - started) * 1000),
        )

    async def feedback(
        self, user: User, batch_id: uuid.UUID, key: str, outcome: Outcome
    ) -> FeedbackOut:
        """Record what the student did with a served item. The first outcome stands; a repeat is a
        harmless no-op. Another student's batch looks like an unknown one (404). Any feedback
        retires the student's cached lists, so a dismissal takes effect on the next request."""
        now = utcnow()
        async with self._sessions() as session, session.begin():
            updated = await session.execute(
                update(RecommendationImpression)
                .where(
                    RecommendationImpression.user_id == user.id,
                    RecommendationImpression.batch_id == batch_id,
                    RecommendationImpression.rec_key == key,
                    RecommendationImpression.outcome.is_(None),
                )
                .values(outcome=outcome.value, outcome_at=now)
                .returning(RecommendationImpression.id)
            )
            if updated.first() is not None:
                recorded, result = True, outcome.value
            else:
                existing = await session.scalar(
                    select(RecommendationImpression.outcome).where(
                        RecommendationImpression.user_id == user.id,
                        RecommendationImpression.batch_id == batch_id,
                        RecommendationImpression.rec_key == key,
                    )
                )
                if existing is None:
                    raise NotFoundError(
                        "No such recommendation was shown to you.", code="recommendation_not_found"
                    )
                recorded, result = False, existing
        if recorded:
            await self._cache.invalidate(user.id)
            log.info(
                "recommendations.feedback",
                user_id=str(user.id),
                batch_id=str(batch_id),
                key=key,
                outcome=result,
            )
        return FeedbackOut(recorded=recorded, outcome=result)

    async def _dismissed_keys(
        self, session: AsyncSession, user_id: uuid.UUID, exam_id: uuid.UUID, now: datetime
    ) -> set[str]:
        """Items the student dismissed recently, hidden for `dismiss_days` (one query)."""
        rows = await session.scalars(
            select(RecommendationImpression.rec_key)
            .where(
                RecommendationImpression.user_id == user_id,
                RecommendationImpression.exam_id == exam_id,
                RecommendationImpression.outcome == Outcome.DISMISSED.value,
                RecommendationImpression.outcome_at > now - self._dismiss,
            )
            .distinct()
        )
        return set(rows)

    # ── candidates ───────────────────────────────────────────────────────────────────────────

    async def _candidates(
        self, session: AsyncSession, user: User, exam_id: uuid.UUID, now: datetime
    ) -> list[rules.Candidate]:
        out: list[rules.Candidate] = []
        due, open_count = (
            await session.execute(
                select(
                    func.count().filter(MistakeBookEntry.next_review_at <= now),
                    func.count(),
                ).where(
                    MistakeBookEntry.user_id == user.id,
                    MistakeBookEntry.exam_id == exam_id,
                    MistakeBookEntry.status == MistakeStatus.OPEN,
                )
            )
        ).one()
        revision = rules.revision_candidate(due, open_count)
        if revision is not None:
            out.append(revision)

        rows = (
            await session.execute(
                select(UserTopicMastery, Topic.name, Topic.slug)
                .join(Topic, Topic.id == UserTopicMastery.topic_id)
                .where(UserTopicMastery.user_id == user.id, UserTopicMastery.exam_id == exam_id)
            )
        ).all()
        topics = []
        for row, name, slug in rows:
            result = score_stored(row, now, self._params)
            topics.append(
                rules.TopicFact(
                    topic_id=str(row.topic_id),
                    topic_name=name,
                    mastery_pct=result.mastery_pct,
                    confidence_pct=result.confidence_pct,
                    attempted=row.attempted,
                    topic_slug=slug,
                )
            )
        out.extend(rules.weak_topic_candidates(topics))

        # Content: what the student holds and what can be bought, once, then every candidate is
        # resolved against it.
        held = await content.entitlement_types(session, user.id, exam_id)
        ctas = await content.cheapest_products(session, exam_id, now)
        is_staff = user.role in _STAFF

        def resolve(offer: rules.Offer) -> rules.Resolved | None:
            return rules.resolve_access(
                offer, held=held, is_staff=is_staff, ctas=ctas, prompts=self._prompts
            )

        weak = rules.weak_topics(topics)[: rules.MAX_LECTURE_TOPICS]
        offers = await content.lectures_for_topics(
            session, user.id, exam_id, [uuid.UUID(t.topic_id) for t in weak]
        )
        out.extend(
            rules.lecture_for_weak_topic_candidates(
                weak, offers, {tid: resolve(offer) for tid, offer in offers.items()}
            )
        )

        resume = await content.continue_course(session, user.id, exam_id)
        if resume is not None:
            candidate = rules.continue_course_candidate(
                resume.course_id,
                resume.course_title,
                resume.progress_pct,
                resume.offer,
                resolve(resume.offer),
            )
            if candidate is not None:
                out.append(candidate)

        for done in await content.recent_completions(session, user.id, exam_id, now):
            out.append(
                rules.practice_after_lecture_candidate(
                    done.lecture_id,
                    done.lecture_title,
                    done.topic_id,
                    done.topic_name,
                    done.topic_slug,
                )
            )

        upcoming = await content.next_test(session, user.id, exam_id)
        if upcoming is not None:
            offer, series_title = upcoming
            candidate = rules.next_test_candidate(offer, series_title, resolve(offer))
            if candidate is not None:
                out.append(candidate)

        if not await content.has_attempts(session, user.id, exam_id):
            starts = await content.first_steps(session, exam_id)
            out.extend(rules.start_here_candidates(starts, [resolve(o) for o in starts]))
        return out

    # ── presentation ─────────────────────────────────────────────────────────────────────────

    @staticmethod
    def _item(candidate: rules.Candidate, exam_slug: str, language: str) -> RecommendationOut:
        resolved = candidate.resolved
        locked = resolved is not None and resolved.access == "locked"
        cta = resolved.cta if resolved is not None else None
        title, reason = rules.wording(
            candidate.reason_code,
            language,
            candidate.facts,
            product_title=cta.title if cta is not None else None,
        )
        if locked and cta is not None:
            # No content id, no content path: only the way to buy it.
            action = ActionOut(
                kind="purchase", method="GET", path=f"/api/v1/products/{cta.product_code}"
            )
        elif resolved is not None and resolved.target is not None:
            kind, target_id = resolved.target["kind"], resolved.target["id"]
            if kind == "lecture":
                action = ActionOut(
                    kind="lecture", method="GET", path=f"/api/v1/lectures/{target_id}"
                )
            else:
                action = ActionOut(
                    kind="test", method="POST", path=f"/api/v1/tests/{target_id}/attempts"
                )
        else:
            body = {"exam_slug": exam_slug, "language": language, **candidate.action_params}
            action = ActionOut(
                kind=candidate.action_kind,
                method="POST",
                path=_PRACTICE[candidate.action_kind],
                body=body,
                requires_idempotency_key=True,
            )
        return RecommendationOut(
            key=candidate.key,
            reason_code=candidate.reason_code.value,
            score=candidate.score,
            access="locked" if locked else "open",
            title=title,
            reason=reason,
            facts=candidate.facts,
            action=action,
            cta=(
                CtaOut(
                    product_code=cta.product_code,
                    title=cta.title,
                    amount=cta.amount,
                    currency=cta.currency,
                    path=f"/api/v1/products/{cta.product_code}",
                )
                if locked and cta is not None
                else None
            ),
        )

    # ── impressions ──────────────────────────────────────────────────────────────────────────

    async def _log(
        self,
        session: AsyncSession,
        user_id: uuid.UUID,
        exam_id: uuid.UUID,
        items: list[RecommendationOut],
        now: datetime,
    ) -> uuid.UUID:
        """Log the served list as one batch, unless it is the same list the student was shown
        in the last half hour, in which case that batch is reused (no duplicate rows)."""
        list_hash = hashlib.sha256("|".join(i.key for i in items).encode()).hexdigest()
        # Concurrent first requests wait here, then see the first one's batch and share it.
        digest = hashlib.sha256(f"rec-log:{user_id}:{exam_id}".encode()).digest()
        await session.execute(
            text("SELECT pg_advisory_xact_lock(:k)"),
            {"k": int.from_bytes(digest[:8], "big", signed=True)},
        )
        last = (
            await session.execute(
                select(
                    RecommendationImpression.batch_id,
                    RecommendationImpression.list_hash,
                    RecommendationImpression.served_at,
                )
                .where(
                    RecommendationImpression.user_id == user_id,
                    RecommendationImpression.exam_id == exam_id,
                )
                .order_by(RecommendationImpression.served_at.desc())
                .limit(1)
            )
        ).first()
        if (
            last is not None
            and last.list_hash == list_hash
            and now - last.served_at < DEDUPE_WINDOW
        ):
            reused: uuid.UUID = last.batch_id
            return reused
        batch_id = uuid7()
        if items:
            session.add_all(
                RecommendationImpression(
                    id=uuid7(),
                    user_id=user_id,
                    exam_id=exam_id,
                    batch_id=batch_id,
                    list_hash=list_hash,
                    position=position,
                    rec_key=item.key,
                    reason_code=item.reason_code,
                    score=item.score,
                    payload={
                        "access": item.access,
                        "facts": item.facts,
                        "action": item.action.model_dump(mode="json"),
                    },
                    algorithm_version=rules.ALGORITHM_VERSION,
                    served_at=now,
                )
                for position, item in enumerate(items)
            )
        return batch_id
