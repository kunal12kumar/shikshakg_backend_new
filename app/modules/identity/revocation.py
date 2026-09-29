"""Immediate revocation of access tokens.

Access tokens are stateless JWTs, so revoking a session in PostgreSQL alone would leave its
access token usable until it expires (≤ ACCESS_TOKEN_TTL). Revoked session ids are also written
to Redis for exactly that long and checked on every authenticated request. If Redis is
unavailable the check fails open and logs it: the token still expires within minutes.
"""

import uuid
from collections.abc import Iterable

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.logging import get_logger

log = get_logger(__name__)

_PREFIX = "auth:revoked-sid:"


class SessionRevocations:
    def __init__(self, redis: Redis, *, ttl_seconds: int) -> None:
        self._redis = redis
        self._ttl = ttl_seconds

    async def revoke(self, session_ids: Iterable[uuid.UUID]) -> None:
        ids = list(session_ids)
        if not ids:
            return
        try:
            async with self._redis.pipeline(transaction=False) as pipe:
                for session_id in ids:
                    pipe.set(f"{_PREFIX}{session_id}", "1", ex=self._ttl)
                await pipe.execute()
        except RedisError:
            log.error("auth.revocation_cache_unavailable", sessions=len(ids))

    async def is_revoked(self, session_id: uuid.UUID) -> bool:
        try:
            return bool(await self._redis.exists(f"{_PREFIX}{session_id}"))
        except RedisError:
            log.warning("auth.revocation_check_unavailable_fail_open")
            return False
