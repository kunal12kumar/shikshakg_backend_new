"""Builds the embedding stack (Bedrock client, Redis cache, concurrency limit, indexer) from
settings, so the worker, the CLI, the eval harness and the API wire it identically."""

from dataclasses import dataclass

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.modules.ai.embeddings import EmbeddingService
from app.modules.ai.indexing import EmbeddingIndexer
from app.platform.llm.bedrock import BedrockClient
from app.platform.llm.semaphore import DistributedSemaphore


@dataclass(frozen=True, slots=True)
class AiRuntime:
    embedder: EmbeddingService
    indexer: EmbeddingIndexer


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
    )
