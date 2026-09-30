"""Async embedding service: Titan V2 through the shared Bedrock adapter, with an optional Redis
cache and the cross-process concurrency limit.

The Bedrock client is synchronous (boto3), so each call runs in a worker thread. The cache key
contains the model, dimension and a hash of the text, so a model change never serves old
vectors and one tenant's text can never collide with another's. A cache outage fails open: it
costs a call, never a request.
"""

import asyncio
import hashlib
import json

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.logging import get_logger
from app.platform.llm.bedrock import BedrockClient
from app.platform.llm.semaphore import DistributedSemaphore

log = get_logger(__name__)


class EmbeddingService:
    def __init__(
        self,
        bedrock: BedrockClient,
        *,
        model_id: str,
        dimensions: int,
        redis: Redis | None = None,
        semaphore: DistributedSemaphore | None = None,
        cache_ttl_seconds: int = 86_400,
    ) -> None:
        self._bedrock = bedrock
        self.model_id = model_id
        self.dimensions = dimensions
        self._redis = redis
        self._semaphore = semaphore
        self._ttl = cache_ttl_seconds

    def _cache_key(self, text: str) -> str:
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        return f"embedding:{self.model_id}:{self.dimensions}:{digest}"

    async def embed(self, text: str) -> list[float]:
        key = self._cache_key(text)
        if self._redis is not None and self._ttl > 0:
            try:
                cached = await self._redis.get(key)
            except RedisError:
                log.warning("embedding.cache_unavailable")
                cached = None
            if cached:
                vector: list[float] = json.loads(cached)
                if len(vector) == self.dimensions:
                    return vector
        vector = await self._call(text)
        if self._redis is not None and self._ttl > 0:
            try:
                await self._redis.set(key, json.dumps(vector), ex=self._ttl)
            except RedisError:
                log.warning("embedding.cache_unavailable")
        return vector

    async def _call(self, text: str) -> list[float]:
        def call() -> list[float]:
            return self._bedrock.embed(
                text, model_id=self.model_id, expected_dimensions=self.dimensions
            )

        if self._semaphore is None:
            return await asyncio.to_thread(call)
        async with self._semaphore.slot():
            return await asyncio.to_thread(call)
