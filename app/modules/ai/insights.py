"""Performance insights (plan §12, sub-phase 6.5).

The service computes deterministic facts from ``attempt_topic_stats`` (no invented
numbers), feeds them to the LLM as JSON, parses the three coaching tags, and
post-checks that every number in the output appears in the input.

If the model produces invalid output it retries once; if the retry also fails it
returns a deterministic template so the student always sees something.
"""

import asyncio
import hashlib
import json
import re
import uuid
from dataclasses import dataclass, field

from pydantic import BaseModel
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import NotFoundError
from app.core.logging import get_logger
from app.modules.ai.checks import unsafe_markup
from app.modules.assessments.models import AttemptStatus, AttemptTopicStat, TestAttempt
from app.modules.catalog.models import Subject, Topic
from app.modules.identity.models import User
from app.platform.llm.bedrock import BedrockClient, LLMError, TextResult
from app.platform.llm.prompts import Prompt, load_prompt
from app.platform.llm.semaphore import DistributedSemaphore

log = get_logger(__name__)

_TAGS = re.compile(r"<(?P<tag>strengths|focus|next_step)>(?P<body>.*?)</(?P=tag)>", re.S)
_DIGITS = re.compile(r"[0-9" + "".join(chr(c) for c in range(0x966, 0x970)) + "]+")
_DEVANAGARI_DIGITS = str.maketrans({c: str(c - 0x966) for c in range(0x966, 0x970)})
_LANGUAGE_NAMES = {"hi": "Hindi (Devanagari script)", "en": "English"}
_MAX_SECTION_CHARS = 400
_MAX_ATTEMPTS_LOOKBACK = 20
_CACHE_SECONDS = 3600
_SMALL_SAMPLE_ATTEMPTED = 5  # fewer answered questions than this in a topic is thin evidence


class InsightOut(BaseModel):
    exam_slug: str
    language: str
    strengths: str
    focus: str
    next_step: str
    source: str  # "ai" or "template"
    attempt_count: int
    topic_count: int


@dataclass(frozen=True, slots=True)
class TopicFact:
    topic_name: str
    subject_name: str
    total: int
    attempted: int
    correct: int
    incorrect: int
    accuracy_pct: str  # pre-formatted, never computed by the LLM
    avg_seconds: int | None  # per attempted question, pre-computed
    small_sample: bool


@dataclass(frozen=True, slots=True)
class InsightFacts:
    exam_slug: str
    attempt_count: int
    language: str
    overall_attempted: int
    overall_correct: int
    overall_accuracy_pct: str
    topics: list[TopicFact] = field(default_factory=list)

    def to_json(self) -> str:
        """Build the JSON blob that goes to the LLM (no UUIDs, no IDs)."""
        return json.dumps(
            {
                "exam": self.exam_slug,
                "attempts_analysed": self.attempt_count,
                "overall": {
                    "attempted": self.overall_attempted,
                    "correct": self.overall_correct,
                    "accuracy_pct": self.overall_accuracy_pct,
                },
                "topics": [
                    {
                        "topic": t.topic_name,
                        "subject": t.subject_name,
                        "total": t.total,
                        "attempted": t.attempted,
                        "correct": t.correct,
                        "incorrect": t.incorrect,
                        "accuracy_pct": t.accuracy_pct,
                        "avg_seconds_per_question": t.avg_seconds,
                        "small_sample": t.small_sample,
                    }
                    for t in self.topics
                ],
            },
            ensure_ascii=False,
        )

    def all_numbers(self) -> set[str]:
        """Every number present in the facts, used for the post-check."""
        return _numbers(self.to_json())


def _numbers(text: str) -> set[str]:
    return {m.translate(_DEVANAGARI_DIGITS).lstrip("0") or "0" for m in _DIGITS.findall(text)}


def parse_insight(text: str) -> dict[str, str]:
    """Extract the three coaching tags from model output."""
    found: dict[str, list[str]] = {}
    for match in _TAGS.finditer(text):
        found.setdefault(match["tag"], []).append(match["body"].strip())
    for tag in ("strengths", "focus", "next_step"):
        if tag not in found:
            raise ValueError(f"missing tag {tag}")
        if len(found[tag]) > 1:
            raise ValueError(f"repeated tag {tag}")
    return {tag: bodies[0] for tag, bodies in found.items()}


def validate_insight(parsed: dict[str, str], facts: InsightFacts) -> str | None:
    """None when usable, else the reason it is not."""
    for tag in ("strengths", "focus", "next_step"):
        if not parsed[tag].strip():
            return f"{tag} is empty"
        if len(parsed[tag]) > _MAX_SECTION_CHARS:
            return f"{tag} is too long"
    markup = unsafe_markup(*parsed.values())
    if markup:
        return markup
    # Every number in the output must come from the facts.
    fact_nums = facts.all_numbers()
    output_text = " ".join(parsed.values())
    invented = _numbers(output_text) - fact_nums
    if invented:
        return f"invented numbers: {sorted(invented)}"
    return None


def _template(facts: InsightFacts, language: str) -> dict[str, str]:
    """Deterministic fallback when the LLM fails twice."""
    sorted_topics = sorted(facts.topics, key=lambda t: (float(t.accuracy_pct), t.topic_name))
    weakest = [t.topic_name for t in sorted_topics[:3] if t.attempted > 0]
    strongest = [
        t.topic_name
        for t in reversed(sorted_topics)
        if t.attempted > 0 and float(t.accuracy_pct) >= 50
    ][:3]

    if language == "hi":
        strengths = (
            f"आपने {', '.join(strongest)} में अच्छा प्रदर्शन किया।"
            if strongest
            else "अभी तक पर्याप्त डेटा नहीं है।"
        )
        focus = f"{', '.join(weakest)} पर अधिक ध्यान दें।" if weakest else "सभी विषयों का अभ्यास करें।"
        next_step = f"{weakest[0]} के प्रश्नों का अभ्यास करें।" if weakest else "एक और अभ्यास परीक्षा दें।"
    else:
        strengths = (
            f"You performed well in {', '.join(strongest)}."
            if strongest
            else "Not enough data yet to identify strengths."
        )
        focus = f"Focus more on {', '.join(weakest)}." if weakest else "Practice across all topics."
        next_step = (
            f"Attempt more questions in {weakest[0]} to build confidence."
            if weakest
            else "Take another practice test."
        )
    return {"strengths": strengths, "focus": focus, "next_step": next_step}


class InsightService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        bedrock: BedrockClient | None = None,
        model_id: str,
        redis: Redis | None = None,
        semaphore: DistributedSemaphore | None = None,
        prompt: Prompt | None = None,
        temperature: float = 0.3,
        max_tokens: int = 500,
    ) -> None:
        self._sessions = session_factory
        self._bedrock = bedrock
        self._model_id = model_id
        self._redis = redis
        self._semaphore = semaphore
        self._prompt = prompt
        self._temperature = temperature
        self._max_tokens = max_tokens

    # ── public ───────────────────────────────────────────────────────────────────────────────

    async def get_insights(
        self,
        user: User,
        exam_slug: str,
        language: str | None = None,
    ) -> InsightOut:
        """Build performance insights for the student's recent attempts on this exam."""
        async with self._sessions() as session:
            facts = await self._build_facts(session, user, exam_slug, language)

        if not facts.topics:
            raise NotFoundError("No submitted attempts found for this exam.", code="no_attempts")

        parsed = await self._cache_get(facts)
        if parsed is None:
            parsed = await self._generate(facts)
            if parsed is not None:
                await self._cache_put(facts, parsed)
        source = "ai" if parsed is not None else "template"
        if parsed is None:
            parsed = _template(facts, facts.language)

        return InsightOut(
            exam_slug=facts.exam_slug,
            language=facts.language,
            strengths=parsed["strengths"],
            focus=parsed["focus"],
            next_step=parsed["next_step"],
            source=source,
            attempt_count=facts.attempt_count,
            topic_count=len(facts.topics),
        )

    # ── facts ────────────────────────────────────────────────────────────────────────────────

    async def _build_facts(
        self,
        session: AsyncSession,
        user: User,
        exam_slug: str,
        language: str | None,
    ) -> InsightFacts:
        """Aggregate topic stats across the student's recent submitted attempts."""
        from app.modules.catalog.models import Exam

        # Resolve exam slug.
        exam_row = (
            await session.execute(select(Exam.id, Exam.slug).where(Exam.slug == exam_slug))
        ).first()
        if exam_row is None:
            raise NotFoundError("Exam not found.", code="exam_not_found")
        exam_id: uuid.UUID = exam_row.id

        # Get the student's most recent submitted attempts for this exam.
        submitted_statuses = (AttemptStatus.SUBMITTED.value, AttemptStatus.AUTO_SUBMITTED.value)
        recent_attempts = (
            await session.execute(
                select(TestAttempt.id, TestAttempt.language)
                .where(
                    TestAttempt.user_id == user.id,
                    TestAttempt.exam_id == exam_id,
                    TestAttempt.status.in_(submitted_statuses),
                )
                .order_by(TestAttempt.submitted_at.desc())
                .limit(_MAX_ATTEMPTS_LOOKBACK)
            )
        ).all()

        if not recent_attempts:
            return InsightFacts(
                exam_slug=exam_slug,
                attempt_count=0,
                language=language or "hi",
                overall_attempted=0,
                overall_correct=0,
                overall_accuracy_pct="0",
                topics=[],
            )

        attempt_ids = [a.id for a in recent_attempts]
        # Use the explicitly requested language, else the most recent attempt's language.
        effective_language = language or recent_attempts[0].language

        # Aggregate topic stats across attempts.
        stats_query = (
            select(
                AttemptTopicStat.topic_id,
                func.sum(AttemptTopicStat.total).label("total"),
                func.sum(AttemptTopicStat.attempted).label("attempted"),
                func.sum(AttemptTopicStat.correct).label("correct"),
                func.sum(AttemptTopicStat.incorrect).label("incorrect"),
                func.sum(AttemptTopicStat.time_ms).label("time_ms"),
            )
            .where(AttemptTopicStat.attempt_id.in_(attempt_ids))
            .group_by(AttemptTopicStat.topic_id)
        )
        rows = (await session.execute(stats_query)).all()

        if not rows:
            return InsightFacts(
                exam_slug=exam_slug,
                attempt_count=len(attempt_ids),
                language=effective_language,
                overall_attempted=0,
                overall_correct=0,
                overall_accuracy_pct="0",
                topics=[],
            )

        # Look up topic and subject names.
        topic_ids = [r.topic_id for r in rows]
        name_rows = (
            await session.execute(
                select(Topic.id, Topic.name, Subject.name.label("subject_name"))
                .join(Subject, Subject.id == Topic.subject_id)
                .where(Topic.id.in_(topic_ids))
            )
        ).all()
        name_map: dict[uuid.UUID, tuple[str, str]] = {
            r.id: (r.name, r.subject_name) for r in name_rows
        }

        overall_attempted = 0
        overall_correct = 0
        topics: list[TopicFact] = []
        for r in rows:
            topic_name, subject_name = name_map.get(r.topic_id, ("Unknown", "Unknown"))
            attempted = int(r.attempted)
            correct = int(r.correct)
            overall_attempted += attempted
            overall_correct += correct
            acc = f"{correct / attempted * 100:.1f}" if attempted > 0 else "0"
            small = attempted < _SMALL_SAMPLE_ATTEMPTED
            avg_seconds = round(int(r.time_ms) / attempted / 1000) if attempted else None
            topics.append(
                TopicFact(
                    topic_name=topic_name,
                    subject_name=subject_name,
                    total=int(r.total),
                    attempted=attempted,
                    correct=correct,
                    incorrect=int(r.incorrect),
                    accuracy_pct=acc,
                    avg_seconds=avg_seconds,
                    small_sample=small,
                )
            )

        # Sort by accuracy ascending so weakest are first.
        topics.sort(key=lambda t: (float(t.accuracy_pct), t.topic_name))

        overall_acc = (
            f"{overall_correct / overall_attempted * 100:.1f}" if overall_attempted > 0 else "0"
        )
        return InsightFacts(
            exam_slug=exam_slug,
            attempt_count=len(attempt_ids),
            language=effective_language,
            overall_attempted=overall_attempted,
            overall_correct=overall_correct,
            overall_accuracy_pct=overall_acc,
            topics=topics,
        )

    # ── cache ────────────────────────────────────────────────────────────────────────────────
    # Keyed by the facts themselves (no user id), so a student whose numbers have not changed
    # costs no model call, and any new submitted attempt changes the facts and the key. Only
    # validated model output is stored; a template is never cached so a recovered model is used.

    def _cache_key(self, facts: InsightFacts) -> str:
        prompt = self._prompt or load_prompt("insight")
        digest = hashlib.sha256(
            f"{prompt.label}|{prompt.sha256}|{facts.language}|{facts.to_json()}".encode()
        ).hexdigest()
        return f"ai:insight:{digest}"

    async def _cache_get(self, facts: InsightFacts) -> dict[str, str] | None:
        if self._redis is None:
            return None
        try:
            raw = await self._redis.get(self._cache_key(facts))
            if raw is None:
                return None
            parsed = json.loads(raw)
        except (RedisError, ValueError):
            return None
        if not isinstance(parsed, dict) or validate_insight(parsed, facts) is not None:
            return None
        return {k: str(parsed[k]) for k in ("strengths", "focus", "next_step")}

    async def _cache_put(self, facts: InsightFacts, parsed: dict[str, str]) -> None:
        if self._redis is None:
            return
        try:
            await self._redis.set(
                self._cache_key(facts), json.dumps(parsed, ensure_ascii=False), ex=_CACHE_SECONDS
            )
        except RedisError:
            log.warning("insight.cache_write_failed")

    # ── generation ───────────────────────────────────────────────────────────────────────────

    async def _generate(self, facts: InsightFacts) -> dict[str, str] | None:
        """Call the LLM up to twice; return None on persistent failure (template fallback)."""
        if self._bedrock is None:
            return None
        for attempt in range(2):
            try:
                parsed = await self._call_model(facts)
                reason = validate_insight(parsed, facts)
                if reason is None:
                    return parsed
                log.warning("insight.rejected", attempt=attempt + 1, reason=reason)
            except (LLMError, ValueError) as exc:
                log.warning("insight.failed", attempt=attempt + 1, error=str(exc))
        return None

    async def _call_model(self, facts: InsightFacts) -> dict[str, str]:
        prompt = self._prompt or load_prompt("insight")
        lang_name = _LANGUAGE_NAMES.get(facts.language, "English")
        user_text = (
            f"Language to write in: {lang_name}\n\n"
            f"FACTS:\n{facts.to_json()}\n\n"
            f"Output format:\n"
            f"<strengths>…</strengths>\n<focus>…</focus>\n<next_step>…</next_step>"
        )

        if self._bedrock is None:
            raise LLMError("no model client configured")
        client = self._bedrock

        def call() -> TextResult:
            return client.converse_text(
                model_id=self._model_id,
                system=prompt.text,
                user_text=user_text,
                max_tokens=self._max_tokens,
                temperature=self._temperature,
            )

        if self._semaphore is None:
            result = await asyncio.to_thread(call)
        else:
            async with self._semaphore.slot():
                result = await asyncio.to_thread(call)
        log.info(
            "insight.llm_call",
            model=result.model_id,
            input_tokens=result.usage.input_tokens,
            output_tokens=result.usage.output_tokens,
        )
        return parse_insight(result.text)
