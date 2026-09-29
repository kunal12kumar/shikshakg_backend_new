"""Composition root: builds the long-lived services once, so the API, the CLI and tests wire
them identically."""

from dataclasses import dataclass

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import ProcessRole, Settings
from app.core.rate_limit import RateLimiter
from app.core.redis import create_redis
from app.core.security import AccessTokenService, PasswordService
from app.db.session import create_engine, create_session_factory
from app.modules.catalog.cache import CatalogCache
from app.modules.catalog.service import CatalogService
from app.modules.identity.google import GoogleTokenVerifier, KeyResolver, google_jwks_resolver
from app.modules.identity.revocation import SessionRevocations
from app.modules.identity.service import IdentityService


@dataclass(slots=True)
class Container:
    settings: Settings
    engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]
    redis: Redis
    rate_limiter: RateLimiter
    identity: IdentityService
    catalog: CatalogService

    async def close(self) -> None:
        await self.redis.aclose()
        await self.engine.dispose()


def build_container(
    settings: Settings,
    *,
    role: ProcessRole | None = None,
    google_key_resolver: KeyResolver | None = None,
) -> Container:
    engine = create_engine(settings, role=role)
    session_factory = create_session_factory(engine)
    redis = create_redis(settings.REDIS_URL.get_secret_value())
    access_tokens = AccessTokenService(settings)
    identity = IdentityService(
        settings=settings,
        session_factory=session_factory,
        redis=redis,
        passwords=PasswordService(settings),
        access_tokens=access_tokens,
        google=GoogleTokenVerifier(
            settings.GOOGLE_CLIENT_ID,
            google_key_resolver or google_jwks_resolver(settings.GOOGLE_JWKS_URL),
        ),
        # Revocation marks live as long as the longest access token they must block.
        revocations=SessionRevocations(
            redis, ttl_seconds=int(access_tokens.ttl.total_seconds()) + 60
        ),
    )
    catalog = CatalogService(
        session_factory, CatalogCache(redis, ttl_seconds=settings.CATALOG_CACHE_TTL_SECONDS)
    )
    return Container(
        settings=settings,
        engine=engine,
        session_factory=session_factory,
        redis=redis,
        rate_limiter=RateLimiter(redis),
        identity=identity,
        catalog=catalog,
    )
