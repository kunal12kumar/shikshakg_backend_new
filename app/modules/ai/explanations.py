"""Wrong-answer explanations (plan §12.6).

The backend decides everything factual: which question, which key, which option the student
chose. The model only explains the gap between them. Safeguards:

* Only after the attempt is submitted, only for the caller's own attempt and only for a question
  in that attempt, so an explanation can never reveal a key early or for someone else's test.
* The model is handed the key and the choice as facts and must echo both in its output; a
  mismatch is rejected. It is told to use nothing but the question, its options and the staff
  reference explanation.
* Results are cached and SHARED across students by (question, language, chosen option, prompt
  version, content hash), so a popular wrong answer costs one model call, ever. The hash covers
  the stem, options, key and reference explanation, so editing a question retires its cache.
* A concurrent miss is single-flighted through Redis, so a burst of students costs one call.
* If the model is unavailable or its output is unusable, the staff explanation is returned
  (marked as such); only when there is none either does the caller get an error.
"""

import asyncio
import hashlib
import re
import time
import uuid
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import ConflictError, ExternalServiceError, NotFoundError
from app.core.logging import get_logger
from app.core.time import utcnow
from app.modules.ai.checks import normalize, unsafe_markup
from app.modules.ai.models import QuestionExplanation
from app.modules.ai.policy import PolicyService
from app.modules.ai.quota import IST, QuotaService, explain_charge
from app.modules.assessments.models import AttemptAnswer, AttemptStatus, TestAttempt, TestQuestion
from app.modules.catalog.models import Subject, Topic
from app.modules.commerce.access import has_active_entitlement
from app.modules.commerce.models import EntitlementType
from app.modules.identity.models import Role, User
from app.modules.questions.models import Language, Question, QuestionTranslation
from app.modules.questions.validation import script_mismatch
from app.platform.llm.bedrock import BedrockClient, LLMError
from app.platform.llm.costs import estimate_cost_usd
from app.platform.llm.prompts import Prompt, load_prompt
from app.platform.llm.semaphore import DistributedSemaphore

log = get_logger(__name__)

MAX_PARAGRAPH_CHARS = 1200
_TAGS = re.compile(r"<(?P<tag>why_wrong|why_right|key|chosen)>(?P<body>.*?)</(?P=tag)>", re.S)
_FORMAT = """Return ONLY these tags, each exactly once:
<key>the correct option letter(s), exactly as given</key>
<chosen>the student's chosen option letter(s), exactly as given, or NONE</chosen>
<why_wrong>paragraph, or empty</why_wrong>
<why_right>paragraph</why_right>"""
_LANGUAGE_NAMES = {"hi": "Hindi (Devanagari script)", "en": "English"}
_SINGLE_FLIGHT_SECONDS = 25
_WAIT_STEP_SECONDS = 0.4


class ExplanationOut(BaseModel):
    question_id: uuid.UUID
    language: str
    chosen: list[str]
    correct: list[str]
    is_correct: bool
    why_wrong: str | None
    why_right: str
    # "ai": freshly written; "cache": written earlier for another student; "stored": the staff
    # explanation from the question bank (used when the model is unavailable or has no basis).
    source: Literal["ai", "cache", "stored"]


@dataclass(frozen=True, slots=True)
class _Basis:
    question: Question
    translation: QuestionTranslation
    subject: str
    topic: str
    chosen: list[str]
    language: str
    digest: bytes

    @property
    def chosen_key(self) -> str:
        return "".join(self.chosen)

    @property
    def correct(self) -> list[str]:
        return sorted(self.question.correct_options)


class ExplanationParseError(ValueError):
    pass


def parse_explanation(text: str) -> dict[str, str]:
    found: dict[str, list[str]] = {}
    for match in _TAGS.finditer(text):
        found.setdefault(match["tag"], []).append(match["body"].strip())
    for tag in ("key", "chosen", "why_wrong", "why_right"):
        if tag not in found:
            raise ExplanationParseError(f"missing tag {tag}")
        if len(found[tag]) > 1:
            raise ExplanationParseError(f"repeated tag {tag}")
    return {tag: bodies[0] for tag, bodies in found.items()}


def letters(value: str) -> list[str]:
    return sorted(set(re.findall(r"[A-D]", value.upper())))


def validate_output(parsed: dict[str, str], basis: _Basis) -> str | None:
    """None when usable, else the reason it is not."""
    if letters(parsed["key"]) != basis.correct:
        return "the model restated a different answer key"
    expected = basis.chosen if basis.chosen else []
    echoed = [] if parsed["chosen"].strip().upper() == "NONE" else letters(parsed["chosen"])
    if echoed != expected:
        return "the model restated a different chosen option"
    if not parsed["why_right"].strip():
        return "no explanation of the correct answer"
    is_correct = set(basis.chosen) == set(basis.correct)
    if not is_correct and basis.chosen and not parsed["why_wrong"].strip():
        return "no explanation of the wrong choice"
    for field in ("why_wrong", "why_right"):
        if len(parsed[field]) > MAX_PARAGRAPH_CHARS:
            return f"{field} is too long"
    markup = unsafe_markup(parsed["why_wrong"], parsed["why_right"])
    if markup:
        return markup
    leaked = _invented_numbers(parsed, basis)
    if leaked:
        return f"the explanation uses numbers not in the question: {sorted(leaked)}"
    language = Language(basis.language)
    if any(
        script_mismatch(parsed[f], language)
        for f in ("why_right", "why_wrong")
        if len(parsed[f]) > 20
    ):
        return "the explanation is not in the requested language"
    return None


_DIGITS = re.compile(r"[0-9" + "".join(chr(c) for c in range(0x966, 0x970)) + "]+")
_DEVANAGARI_DIGITS = str.maketrans({c: str(c - 0x966) for c in range(0x966, 0x970)})


def _numbers(text: str) -> set[str]:
    return {m.translate(_DEVANAGARI_DIGITS).lstrip("0") or "0" for m in _DIGITS.findall(text)}


def _invented_numbers(parsed: dict[str, str], basis: "_Basis") -> set[str]:
    """Numbers (years, centuries, counts) in the output that are nowhere in the input. A cheap,
    deterministic guard against remembered "facts"; option letters are not digits so they pass."""
    translation = basis.translation
    source = " ".join(
        [translation.stem, *map(str, translation.options.values()), translation.explanation or ""]
    )
    return _numbers(parsed["why_wrong"] + " " + parsed["why_right"]) - _numbers(source)


class ExplanationService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        bedrock: BedrockClient | None = None,
        model_id: str,
        redis: Redis | None = None,
        semaphore: DistributedSemaphore | None = None,
        prompt: Prompt | None = None,
        policies: PolicyService | None = None,
        quota: QuotaService | None = None,
        temperature: float = 0.2,
        max_tokens: int = 700,
    ) -> None:
        self._sessions = session_factory
        self._bedrock = bedrock
        self._model_id = model_id
        self._redis = redis
        self._semaphore = semaphore
        self._prompt = prompt
        self._policies = policies
        self._quota = quota
        self._temperature = temperature
        self._max_tokens = max_tokens

    # ── public ───────────────────────────────────────────────────────────────────────────────

    async def explain(
        self,
        user: User,
        attempt_id: uuid.UUID,
        question_id: uuid.UUID,
        language: str | None = None,
    ) -> ExplanationOut:
        async with self._sessions() as session:
            basis = await self._basis(session, user, attempt_id, question_id, language)
        charged_key = await self._charge(user, attempt_id, question_id, basis)
        try:
            return await self._deliver(basis)
        except ExternalServiceError:
            await self._refund(user, charged_key)  # nothing was delivered: give the unit back
            raise

    async def _charge(
        self, user: User, attempt_id: uuid.UUID, question_id: uuid.UUID, basis: "_Basis"
    ) -> str | None:
        """Free students spend one unit of a daily cap per question explained. The key includes
        the (India) date, so looking at the same question again the same day is free."""
        if self._quota is None or self._policies is None:
            return None
        async with self._sessions() as session, session.begin():
            exam_id = basis.question.exam_id
            policy = await self._policies.get_effective(exam_id, session=session)
            has_access = user.role in (Role.ADMIN.value, Role.CONTENT_EDITOR.value) or (
                await has_active_entitlement(
                    session, user.id, exam_id, EntitlementType.TEST_SERIES_ACCESS
                )
            )
            charge = explain_charge(policy.values, has_exam_access=has_access)
            if charge is None:
                return None
            today = utcnow().astimezone(IST).date().isoformat()
            key = f"explain:{user.id}:{attempt_id}:{question_id}:{today}"
            await self._quota.debit(session, user.id, [charge], idempotency_key=key)
            return key

    async def _refund(self, user: User, key: str | None) -> None:
        if key is None or self._quota is None:
            return
        async with self._sessions() as session, session.begin():
            await self._quota.refund(session, user.id, idempotency_key=key)

    async def _deliver(self, basis: "_Basis") -> ExplanationOut:
        async with self._sessions() as session:
            cached = await self._cached(session, basis)
        if cached is not None:
            return self._out(basis, cached.why_wrong, cached.why_right, "cache")

        if await self._acquire(basis):
            try:
                return await self._generate(basis)
            finally:
                await self._release(basis)
        # Another request is already writing it: wait briefly for its row.
        deadline = time.monotonic() + _SINGLE_FLIGHT_SECONDS
        while time.monotonic() < deadline:
            await asyncio.sleep(_WAIT_STEP_SECONDS)
            async with self._sessions() as session:
                cached = await self._cached(session, basis)
            if cached is not None:
                return self._out(basis, cached.why_wrong, cached.why_right, "cache")
        return await self._generate(basis)

    # ── internals ────────────────────────────────────────────────────────────────────────────

    async def _basis(
        self,
        session: AsyncSession,
        user: User,
        attempt_id: uuid.UUID,
        question_id: uuid.UUID,
        language: str | None,
    ) -> _Basis:
        attempt = await session.scalar(
            select(TestAttempt).where(TestAttempt.id == attempt_id, TestAttempt.user_id == user.id)
        )
        if attempt is None:
            raise NotFoundError("Attempt not found.", code="attempt_not_found")
        if attempt.status == AttemptStatus.IN_PROGRESS.value:
            raise ConflictError(
                "Explanations are available once the attempt is submitted.",
                code="attempt_in_progress",
            )
        in_test = await session.scalar(
            select(TestQuestion.question_id).where(
                TestQuestion.test_id == attempt.test_id, TestQuestion.question_id == question_id
            )
        )
        if in_test is None:
            raise NotFoundError(
                "That question is not part of this attempt.", code="question_not_found"
            )
        question = await session.get_one(Question, question_id)
        wanted = language or attempt.language
        translations = {
            t.language: t
            for t in await session.scalars(
                select(QuestionTranslation).where(QuestionTranslation.question_id == question_id)
            )
        }
        translation = translations.get(wanted) or next(iter(translations.values()), None)
        if translation is None:
            raise NotFoundError("Question not found.", code="question_not_found")
        answer = await session.get(AttemptAnswer, (attempt_id, question_id))
        chosen = sorted(set(answer.selected_options or [])) if answer else []
        subject = await session.get(Subject, question.subject_id)
        topic = await session.get(Topic, question.topic_id) if question.topic_id else None
        digest = hashlib.sha256(
            "\x1f".join(
                [
                    normalize(translation.stem),
                    *(
                        f"{k}\x1e{normalize(str(v))}"
                        for k, v in sorted(translation.options.items())
                    ),
                    "".join(sorted(question.correct_options)),
                    normalize(translation.explanation or ""),
                ]
            ).encode()
        ).digest()
        return _Basis(
            question,
            translation,
            subject.name if subject else "",
            topic.name if topic else "",
            chosen,
            translation.language,
            digest,
        )

    def _prompt_obj(self) -> Prompt:
        if self._prompt is None:
            self._prompt = load_prompt("explanation")
        return self._prompt

    async def _cached(self, session: AsyncSession, basis: _Basis) -> QuestionExplanation | None:
        return await session.scalar(
            select(QuestionExplanation).where(
                QuestionExplanation.question_id == basis.question.id,
                QuestionExplanation.language == basis.language,
                QuestionExplanation.chosen == basis.chosen_key,
                QuestionExplanation.prompt_version == self._prompt_obj().label,
                QuestionExplanation.basis_hash == basis.digest,
            )
        )

    def _out(
        self,
        basis: _Basis,
        why_wrong: str | None,
        why_right: str,
        source: Literal["ai", "cache", "stored"],
    ) -> ExplanationOut:
        return ExplanationOut(
            question_id=basis.question.id,
            language=basis.language,
            chosen=basis.chosen,
            correct=basis.correct,
            is_correct=set(basis.chosen) == set(basis.correct),
            why_wrong=why_wrong or None,
            why_right=why_right,
            source=source,
        )

    async def _generate(self, basis: _Basis) -> ExplanationOut:
        stored = (basis.translation.explanation or "").strip()
        try:
            parsed, usage = await self._ask(basis)
        except (LLMError, ExplanationParseError) as exc:
            log.warning(
                "ai.explanation_failed",
                error=type(exc).__name__,
                question_id=str(basis.question.id),
            )
            return self._fallback(basis, stored)
        problem = validate_output(parsed, basis)
        if problem is not None:
            log.warning(
                "ai.explanation_rejected", reason=problem, question_id=str(basis.question.id)
            )
            return self._fallback(basis, stored)
        async with self._sessions() as session, session.begin():
            await session.execute(
                pg_insert(QuestionExplanation)
                .values(
                    question_id=basis.question.id,
                    language=basis.language,
                    chosen=basis.chosen_key,
                    prompt_version=self._prompt_obj().label,
                    basis_hash=basis.digest,
                    why_wrong=parsed["why_wrong"].strip() or None,
                    why_right=parsed["why_right"].strip(),
                    model=self._model_id,
                    input_tokens=usage[0],
                    output_tokens=usage[1],
                )
                .on_conflict_do_nothing()
            )
        log.info(
            "ai.explanation",
            question_id=str(basis.question.id),
            model=self._model_id,
            input_tokens=usage[0],
            output_tokens=usage[1],
            cost_usd=str(
                estimate_cost_usd(self._model_id, input_tokens=usage[0], output_tokens=usage[1])
            ),
        )
        return self._out(basis, parsed["why_wrong"].strip(), parsed["why_right"].strip(), "ai")

    def _fallback(self, basis: _Basis, stored: str) -> ExplanationOut:
        if not stored:
            raise ExternalServiceError(
                "We couldn't write an explanation for this question right now. Please try again later.",
                code="explanation_unavailable",
            )
        return self._out(basis, None, stored, "stored")

    async def _ask(self, basis: _Basis) -> tuple[dict[str, str], tuple[int, int]]:
        if self._bedrock is None:
            raise LLMError("no model client configured")
        client = self._bedrock
        prompt = self._prompt_obj()
        user_text = self._user_prompt(basis)

        def call() -> tuple[str, tuple[int, int]]:
            result = client.converse_text(
                model_id=self._model_id,
                system=prompt.text,
                user_text=user_text,
                max_tokens=self._max_tokens,
                temperature=self._temperature,
            )
            return result.text, (result.usage.input_tokens, result.usage.output_tokens)

        if self._semaphore is None:
            text, usage = await asyncio.to_thread(call)
        else:
            async with self._semaphore.slot():
                text, usage = await asyncio.to_thread(call)
        return parse_explanation(text), usage

    def _user_prompt(self, basis: _Basis) -> str:
        t, q = basis.translation, basis.question
        options = "\n".join(f"{k}. {v}" for k, v in sorted(t.options.items()))
        chosen = ", ".join(basis.chosen) if basis.chosen else "NONE (the student skipped it)"
        reference = (t.explanation or "").strip()
        return (
            f"Language to write in: {_LANGUAGE_NAMES.get(basis.language, basis.language)}\n"
            f"Subject: {basis.subject}\nTopic: {basis.topic}\n\n"
            f"QUESTION:\n{t.stem}\n{options}\n\n"
            f"CORRECT OPTION(S): {', '.join(sorted(q.correct_options))}\n"
            f"STUDENT CHOSE: {chosen}\n\n"
            f"REFERENCE EXPLANATION: {reference or '(none)'}\n\n{_FORMAT}"
        )

    # ── single flight ────────────────────────────────────────────────────────────────────────

    def _lock_key(self, basis: _Basis) -> str:
        return (
            f"explain-lock:{basis.question.id}:{basis.language}:{basis.chosen_key}:"
            f"{basis.digest.hex()[:16]}"
        )

    async def _acquire(self, basis: _Basis) -> bool:
        if self._redis is None:
            return True
        try:
            return bool(
                await self._redis.set(
                    self._lock_key(basis), "1", nx=True, ex=_SINGLE_FLIGHT_SECONDS
                )
            )
        except RedisError:
            return True  # fail open: one extra call is cheaper than a stuck student

    async def _release(self, basis: _Basis) -> None:
        if self._redis is None:
            return
        try:
            await self._redis.delete(self._lock_key(basis))
        except RedisError:
            return
