"""Background bank-fill: generate new questions for a topic into the review queue.

Triggered when a practice request found too few published questions (and the policy allows it),
or by staff. It only ever PRODUCES in-review questions: students never see them until a human
(or, later, a calibrated auto-publish policy) publishes them. The caller supplies the pipeline,
so this module holds no model or network code.
"""

import uuid
from collections.abc import Awaitable, Callable

from sqlalchemy import String, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.time import utcnow
from app.modules.ai.models import RunMode
from app.modules.ai.pipeline import GenerationPipeline, RunResult
from app.modules.ai.policy import EffectivePolicy, PolicyService
from app.modules.ai.sources import load_sources
from app.modules.questions.models import Question, QuestionStatus, SourceType

MAX_SOURCES = 10


async def run_bank_fill(
    session_factory: async_sessionmaker[AsyncSession],
    policies: PolicyService,
    build_pipeline: Callable[[EffectivePolicy], Awaitable[GenerationPipeline]],
    *,
    exam_id: uuid.UUID,
    topic_id: uuid.UUID,
    count: int,
    language: str = "hi",
) -> RunResult | None:
    """Pick `count` published PYQs of the topic as style sources (a different sample each day)
    and run the pipeline on them. Returns None when disabled or there is nothing to start from."""
    policy = await policies.get_effective(exam_id)
    if not policy.values.bank_fill_enabled:
        return None
    day = utcnow().date().isoformat()
    async with session_factory() as session:
        ids = list(
            await session.scalars(
                select(Question.id)
                .where(
                    Question.exam_id == exam_id,
                    Question.topic_id == topic_id,
                    Question.source_type == SourceType.PYQ,
                    Question.status == QuestionStatus.PUBLISHED,
                )
                .order_by(func.md5(cast(Question.id, String) + day))
                .limit(max(1, min(count, MAX_SOURCES)))
            )
        )
        sources = await load_sources(session, ids, language=language)
    if not sources:
        return None
    pipeline = await build_pipeline(policy)
    try:
        return await pipeline.run(sources, policy=policy, mode=RunMode.BANK_FILL, language=language)
    finally:
        await pipeline.aclose()
