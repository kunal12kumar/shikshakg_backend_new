"""Grounding: the trusted-ish text a generated question must be built from (plan §12.5).

`GroundingProvider` is the seam: Phase 6.2 ships Wikipedia as the interim source (owner decision,
2026-09-30); Phase 6b adds the platform's own learning material behind the same protocol.

Rules carried over from the prototype, each of which was a real bug there:
* fetch the fuller article body, not just the lead paragraph (the lead is usually the very fact a
  source question already tests, so the model could only reword it);
* honour `Retry-After` and back off on 429/5xx instead of hammering a rate-limited API;
* never raise: a missing or failed lookup is a value (`no_result` / `error`), so one topic's miss
  cannot break a batch, and the caller skips generation rather than inventing facts.

The query is built from the catalogue's topic names only, never from question text, so the
same topic always maps to the same article and results can be cached per topic.
"""

import asyncio
import hashlib
import json
import random
from dataclasses import dataclass
from typing import Any, Literal, Protocol

import httpx
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.logging import get_logger

log = get_logger(__name__)

GroundingStatus = Literal["success", "no_result", "error"]
WIKIPEDIA_API = "https://en.wikipedia.org/w/api.php"
_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
_MAX_RETRY_AFTER_SECONDS = 20.0


@dataclass(frozen=True, slots=True)
class GroundingContext:
    provider: str
    query: str
    status: GroundingStatus
    title: str | None = None
    url: str | None = None
    text: str = ""
    from_cache: bool = False
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == "success" and bool(self.text.strip())

    def provenance(self) -> dict[str, object]:
        """What is stored on the generation item: where the facts came from, never the text."""
        return {
            "provider": self.provider,
            "query": self.query,
            "status": self.status,
            "title": self.title,
            "url": self.url,
            "from_cache": self.from_cache,
            "chars": len(self.text),
            "error": self.error,
        }


class GroundingProvider(Protocol):
    name: str

    async def get_context(self, query: str, *, page: str | None = None) -> GroundingContext: ...


def build_query(*parts: str | None) -> str:
    return " ".join(p.strip() for p in parts if p and p.strip())


def truncate_on_word(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(None, 1)[0] if " " in text[:limit] else text[:limit]
    return cut.rstrip() + " ..."


class WikipediaProvider:
    name = "wikipedia"

    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        user_agent: str = "shikshag-ai/1.0 (exam question generation)",
        timeout_seconds: float = 10.0,
        max_attempts: int = 3,
        max_concurrency: int = 5,
        context_chars: int = 3500,
        redis: Redis | None = None,
        cache_ttl_seconds: int = 30 * 86_400,
        base_delay_seconds: float = 1.0,
        sleep: object = asyncio.sleep,
    ) -> None:
        self._client = client or httpx.AsyncClient(
            timeout=timeout_seconds, headers={"User-Agent": user_agent}, follow_redirects=True
        )
        self._owns_client = client is None
        self._max_attempts = max(max_attempts, 1)
        self._gate = asyncio.Semaphore(max_concurrency)
        self._chars = context_chars
        self._redis = redis
        self._ttl = cache_ttl_seconds
        self._base_delay = base_delay_seconds
        self._sleep = sleep

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    # ── public ───────────────────────────────────────────────────────────────────────────────

    async def get_context(self, query: str, *, page: str | None = None) -> GroundingContext:
        """`page` names an exact article (curated per topic); otherwise `query` is searched."""
        cache_key = f"page:{page}" if page else query
        cached = await self._cache_get(query, cache_key)
        if cached is not None:
            return cached
        try:
            async with self._gate:
                title = page or await self._search(query)
                if title is None:
                    return GroundingContext(self.name, query, "no_result")
                text = await self._extract(title)
        except Exception as exc:  # grounding must never raise into the pipeline
            log.warning("grounding.wikipedia_failed", query=query, error=type(exc).__name__)
            return GroundingContext(self.name, query, "error", error=type(exc).__name__)
        if not text:
            return GroundingContext(self.name, query, "no_result", title=title)
        context = GroundingContext(
            self.name,
            query,
            "success",
            title=title,
            url="https://en.wikipedia.org/wiki/" + title.replace(" ", "_"),
            text=truncate_on_word(text, self._chars),
        )
        await self._cache_set(cache_key, context)
        return context

    # ── Wikipedia API ────────────────────────────────────────────────────────────────────────

    async def _search(self, query: str) -> str | None:
        data = await self._get(
            {
                "action": "query",
                "list": "search",
                "srsearch": query,
                "srnamespace": 0,
                "srlimit": 1,
                "format": "json",
            }
        )
        hits = data.get("query", {}).get("search", [])
        return str(hits[0]["title"]) if hits else None

    async def _extract(self, title: str) -> str:
        # No `exintro`: the lead paragraph alone is usually the fact a source question tests.
        data = await self._get(
            {
                "action": "query",
                "prop": "extracts",
                "explaintext": 1,
                "redirects": 1,
                "titles": title,
                "format": "json",
            }
        )
        pages = data.get("query", {}).get("pages", {})
        for page in pages.values():
            extract = page.get("extract")
            if extract:
                return str(extract)
        return ""

    async def _get(self, params: dict[str, object]) -> dict[str, Any]:
        last_error: Exception | None = None
        for attempt in range(1, self._max_attempts + 1):
            try:
                response = await self._client.get(WIKIPEDIA_API, params=params)  # type: ignore[arg-type]
            except httpx.TransportError as exc:
                last_error = exc
                delay = self._backoff(attempt, None)
            else:
                if response.status_code not in _RETRYABLE_STATUS:
                    response.raise_for_status()
                    payload: dict[str, Any] = response.json()
                    return payload
                last_error = httpx.HTTPStatusError(
                    f"HTTP {response.status_code}", request=response.request, response=response
                )
                delay = self._backoff(attempt, response.headers.get("Retry-After"))
            if attempt < self._max_attempts:
                await self._sleep(delay)  # type: ignore[operator]
        assert last_error is not None  # noqa: S101 — loop ran at least once
        raise last_error

    def _backoff(self, attempt: int, retry_after: str | None) -> float:
        if retry_after:
            try:
                return float(min(float(retry_after), _MAX_RETRY_AFTER_SECONDS))
            except ValueError:
                pass
        ceiling = float(self._base_delay * 2 ** (attempt - 1))
        return ceiling / 2 + random.uniform(0, ceiling / 2)  # noqa: S311 — jitter only

    # ── cache ────────────────────────────────────────────────────────────────────────────────

    def _key(self, query: str) -> str:
        digest = hashlib.sha256(query.strip().casefold().encode("utf-8")).hexdigest()
        return f"grounding:{self.name}:{self._chars}:{digest}"

    async def _cache_get(self, query: str, cache_key: str) -> GroundingContext | None:
        if self._redis is None or self._ttl <= 0:
            return None
        try:
            raw = await self._redis.get(self._key(cache_key))
        except RedisError:
            return None
        if not raw:
            return None
        data = json.loads(raw)
        return GroundingContext(
            self.name,
            query,
            "success",
            title=data["title"],
            url=data["url"],
            text=data["text"],
            from_cache=True,
        )

    async def _cache_set(self, cache_key: str, context: GroundingContext) -> None:
        if self._redis is None or self._ttl <= 0:
            return
        payload = json.dumps({"title": context.title, "url": context.url, "text": context.text})
        try:
            await self._redis.set(self._key(cache_key), payload, ex=self._ttl)
        except RedisError:
            log.warning("grounding.cache_unavailable")


def relevance_problem(context: GroundingContext, term: str | None, min_hits: int) -> str | None:
    """None when the page is on-topic enough; else why not. A page that never mentions the
    exam's country is almost certainly the wrong article."""
    if term is None or not context.ok:
        return None
    hits = context.text.casefold().count(term.casefold())
    if hits >= min_hits:
        return None
    return f"page {context.title!r} mentions {term!r} only {hits} time(s); likely the wrong article"
