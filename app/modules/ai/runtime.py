"""Builds the embedding stack (Bedrock client, Redis cache, concurrency limit, indexer) from
settings, so the worker, the CLI, the eval harness and the API wire it identically."""

from dataclasses import dataclass

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.modules.ai.embeddings import EmbeddingService
from app.modules.ai.generator import DraftCritic, QuestionGenerator, ScopeChecker, SolveChecker
from app.modules.ai.grounding import GroundingProvider, WikipediaProvider
from app.modules.ai.indexing import EmbeddingIndexer
from app.modules.ai.pipeline import GenerationPipeline
from app.modules.ai.policy import EffectivePolicy
from app.platform.llm.bedrock import BedrockClient
from app.platform.llm.semaphore import DistributedSemaphore


@dataclass(frozen=True, slots=True)
class AiRuntime:
    embedder: EmbeddingService
    indexer: EmbeddingIndexer
    redis: Redis | None = None


def build_ai_runtime(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    redis: Redis,
    *,
    bedrock: BedrockClient | None = None,
) -> AiRuntime:
    embedder = EmbeddingService(
        bedrock or BedrockClient(settings),
        model_id=settings.EMBEDDING_MODEL_ID,
        dimensions=settings.EMBEDDING_DIMENSIONS,
        redis=redis,
        semaphore=DistributedSemaphore(
            redis,
            name="bedrock",
            limit=settings.BEDROCK_MAX_CONCURRENCY,
            lease_seconds=settings.BEDROCK_READ_TIMEOUT_SECONDS * settings.BEDROCK_MAX_ATTEMPTS
            + 30,
        ),
        cache_ttl_seconds=settings.EMBEDDING_CACHE_TTL_SECONDS,
    )
    return AiRuntime(
        embedder,
        EmbeddingIndexer(session_factory, embedder, concurrency=settings.BEDROCK_MAX_CONCURRENCY),
        redis,
    )


def build_generation_pipeline(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    redis: Redis,
    runtime: AiRuntime,
    policy: EffectivePolicy,
    *,
    bedrock: BedrockClient | None = None,
    grounding: GroundingProvider | None = None,
) -> GenerationPipeline:
    """The generation stack. Generation parameters come from the policy in force, so a policy
    change needs no deploy."""
    client = bedrock or BedrockClient(settings)
    semaphore = DistributedSemaphore(
        redis,
        name="bedrock",
        limit=settings.BEDROCK_MAX_CONCURRENCY,
        lease_seconds=settings.BEDROCK_READ_TIMEOUT_SECONDS * settings.BEDROCK_MAX_ATTEMPTS + 30,
    )
    values = policy.values
    return GenerationPipeline(
        session_factory,
        settings=settings,
        generator=QuestionGenerator(
            client,
            model_id=settings.LLM_MODEL_GENERATE,
            temperature=values.generation_temperature,
            max_tokens=values.generation_max_tokens,
            semaphore=semaphore,
        ),
        solver=SolveChecker(client, model_id=settings.LLM_MODEL_VALIDATE, semaphore=semaphore),
        critic=DraftCritic(client, model_id=settings.LLM_MODEL_CRITIC, semaphore=semaphore),
        scope_checker=ScopeChecker(
            client, model_id=settings.LLM_MODEL_VALIDATE, semaphore=semaphore
        ),
        embedder=runtime.embedder,
        grounding=grounding
        or WikipediaProvider(
            context_chars=values.grounding_context_chars,
            redis=redis,
            timeout_seconds=settings.WIKIPEDIA_TIMEOUT_SECONDS,
            max_concurrency=settings.WIKIPEDIA_MAX_CONCURRENCY,
            user_agent=settings.WIKIPEDIA_USER_AGENT,
        ),
        indexer=runtime.indexer,
    )
