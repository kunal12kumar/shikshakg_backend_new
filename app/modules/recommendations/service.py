"""Builds the recommendation list for one student and exam, and logs what was served.

Read-only over existing state (the mistake book, topic mastery, and from 8.1 the course and test
catalogue and the student's entitlements); the only thing it writes is the impression log.
"""

import hashlib
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.ids import uuid7
from app.core.time import utcnow
from app.modules.analytics.mastery import MasteryParams, score_stored
from app.modules.analytics.models import MistakeBookEntry, MistakeStatus, UserTopicMastery
from app.modules.assessments.service import exam_by_slug
from app.modules.catalog.models import Topic
from app.modules.identity.models import User
from app.modules.recommendations import rules
from app.modules.recommendations.models import RecommendationImpression

DEDUPE_WINDOW = timedelta(minutes=30)
_ENDPOINTS = {
    "practice_mistakes": "/api/v1/analytics/practice/mistakes",
    "practice_adaptive": "/api/v1/analytics/practice/adaptive",
}


class ActionOut(BaseModel):
    """What the client should do when the student taps the item. `body` is ready to send; the two
    practice endpoints also need an `Idempotency-Key` header."""

    kind: str
    method: str
    path: str
    body: dict[str, Any] | None = None
    requires_idempotency_key: bool = False


class RecommendationOut(BaseModel):
    key: str
    reason_code: str
    score: Decimal
    title: str
    reason: str
    facts: dict[str, Any]
    action: ActionOut


class RecommendationsOut(BaseModel):
    exam_slug: str
    batch_id: uuid.UUID  # send this back with feedback
    algorithm_version: int
    generated_at: datetime
    items: list[RecommendationOut]


class RecommendationService:
    def __init__(
        self, session_factory: async_sessionmaker[AsyncSession], mastery_params: MasteryParams
    ) -> None:
        self._sessions = session_factory
        self._params = mastery_params

    async def recommend(
        self, user: User, exam_slug: str, *, limit: int = rules.DEFAULT_LIMIT
    ) -> RecommendationsOut:
        now = utcnow()
        language = user.preferred_language if user.preferred_language in ("hi", "en") else "en"
        async with self._sessions() as session, session.begin():
            exam = await exam_by_slug(session, exam_slug)
            candidates = await self._candidates(session, user, exam.id, now)
            ranked = rules.rank(candidates, limit=limit)
            items = [self._item(c, exam_slug, language) for c in ranked]
            batch_id = await self._log(session, user.id, exam.id, items, now)
        return RecommendationsOut(
            exam_slug=exam_slug,
            batch_id=batch_id,
            algorithm_version=rules.ALGORITHM_VERSION,
            generated_at=now,
            items=items,
        )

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
                select(UserTopicMastery, Topic.name)
                .join(Topic, Topic.id == UserTopicMastery.topic_id)
                .where(UserTopicMastery.user_id == user.id, UserTopicMastery.exam_id == exam_id)
            )
        ).all()
        facts = []
        for row, name in rows:
            result = score_stored(row, now, self._params)
            facts.append(
                rules.TopicFact(
                    topic_id=str(row.topic_id),
                    topic_name=name,
                    mastery_pct=result.mastery_pct,
                    confidence_pct=result.confidence_pct,
                    attempted=row.attempted,
                )
            )
        out.extend(rules.weak_topic_candidates(facts))
        return out

    @staticmethod
    def _item(candidate: rules.Candidate, exam_slug: str, language: str) -> RecommendationOut:
        title, reason = rules.wording(candidate.reason_code, language, candidate.facts)
        body = {"exam_slug": exam_slug, "language": language, **candidate.action_params}
        action = ActionOut(
            kind=candidate.action_kind,
            method="POST",
            path=_ENDPOINTS[candidate.action_kind],
            body=body,
            requires_idempotency_key=True,
        )
        return RecommendationOut(
            key=candidate.key,
            reason_code=candidate.reason_code.value,
            score=candidate.score,
            title=title,
            reason=reason,
            facts=candidate.facts,
            action=action,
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
                    payload={"facts": item.facts, "action": item.action.model_dump(mode="json")},
                    algorithm_version=rules.ALGORITHM_VERSION,
                    served_at=now,
                )
                for position, item in enumerate(items)
            )
        return batch_id
