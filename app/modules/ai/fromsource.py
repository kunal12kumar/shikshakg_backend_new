"""A practice quiz from a student's own notes or PDF (phase 20b).

It follows the practice-test job shape: the request authorises, charges the quota and records the
job, its test and the stored source in one step, and answers 202 with a job id; the worker reads
the source, has the model write questions, keeps only those that pass the checks in `sourcequiz`,
and fills the test. The student polls `GET /ai/practice-tests/{job_id}` as for any practice test.

What is different from a bank-first practice test, and why:

* The questions are the student's own: `USER_NOTES`, private to their test, never reviewed or
  published, with no topic (so they do not move topic mastery or readiness).
* A PDF is checked (`platform.scan`) before anything opens it, on the request, so an unsafe file
  is refused at once and never stored. Text is limited in length and cleaned.
* The source text is kept in object storage only until the job ends, then deleted. It is never
  written to a log or to the job row.
* One unit of the same AI quota as practice is charged per request and given back when the job
  produces nothing.
"""

import asyncio
import random
import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import BadRequestError, ConflictError
from app.core.ids import uuid7
from app.core.logging import get_logger
from app.core.time import utcnow
from app.db.errors import UNIQUE_VIOLATION, violation
from app.modules.ai.models import AiGenerationRun, RunMode, RunStatus
from app.modules.ai.policy import EffectivePolicy, PolicyService
from app.modules.ai.practice import _job_out, _run_by_key
from app.modules.ai.quota import QuotaService, charges_for
from app.modules.ai.schemas import PracticeJobOut
from app.modules.ai.sourcequiz import (
    OPTION_KEYS,
    PER_CALL,
    Seen,
    SourceQuizGenerator,
    check_batch,
    parse_items,
)
from app.modules.ai.sourcetext import (
    SourceTextError,
    extract_pdf_text,
    pdf_page_count,
    usable_text,
)
from app.modules.assessments.models import (
    Test,
    TestQuestion,
    TestSection,
    TestStatus,
    TestType,
)
from app.modules.assessments.service import exam_by_slug
from app.modules.catalog.models import Exam, ExamStage, ExamSyllabusTopic, Subject
from app.modules.commerce.access import has_active_entitlement
from app.modules.commerce.models import EntitlementType
from app.modules.identity.models import Role, User
from app.modules.pdf_extraction import pdf as pdflib
from app.modules.questions.models import Question, QuestionStatus, QuestionTranslation, SourceType
from app.modules.questions.validation import content_hash
from app.platform.llm.bedrock import LLMError
from app.platform.llm.costs import estimate_cost_usd
from app.platform.outbox import publish_event
from app.platform.scan import ClamAvScanner, ScanError, check_pdf_upload
from app.platform.storage import ObjectStorage

log = get_logger(__name__)

SOURCE_EVENT = "ai.source_requested"
_STAFF = {Role.ADMIN.value, Role.CONTENT_EDITOR.value}
MAX_ROUNDS = 4
type Difficulty = Literal["easy", "medium", "hard", "mixed"]


class SourceTextIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exam_slug: str = Field(min_length=1, max_length=64)
    text: str = Field(min_length=1, max_length=200_000)
    count: int = Field(ge=1, le=100)
    difficulty: Difficulty = "mixed"


class SourceLimits(BaseModel):
    model_config = ConfigDict(frozen=True)

    pdf_max_bytes: int
    pdf_max_pages: int
    text_min_chars: int
    text_max_chars: int


class FromSourceService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        policies: PolicyService,
        quota: QuotaService,
        storage: ObjectStorage,
        scanner: ClamAvScanner | None,
        scan_required: bool,
        limits: SourceLimits,
        seconds_per_question: int,
        correct_marks: Decimal,
        negative_marks: Decimal,
    ) -> None:
        self._sessions = session_factory
        self._policies = policies
        self._quota = quota
        self._storage = storage
        self._scanner = scanner
        self._scan_required = scan_required
        self._limits = limits
        self._seconds = seconds_per_question
        self._correct = correct_marks
        self._negative = negative_marks

    @property
    def limits(self) -> SourceLimits:
        return self._limits

    # ── requests ─────────────────────────────────────────────────────────────────────────────

    async def request_text(
        self, user: User, data: SourceTextIn, idempotency_key: str
    ) -> PracticeJobOut:
        existing = await self._existing(user, idempotency_key)
        if existing is not None:
            return existing
        if len(data.text) > self._limits.text_max_chars * 2:
            raise BadRequestError(
                f"Paste at most {self._limits.text_max_chars} characters.", code="text_too_long"
            )
        try:
            text, clipped = usable_text(
                data.text,
                min_chars=self._limits.text_min_chars,
                max_chars=self._limits.text_max_chars,
                kind="text",
            )
        except SourceTextError as exc:
            raise BadRequestError(exc.message, code=exc.code) from exc
        if clipped:
            raise BadRequestError(
                f"Paste at most {self._limits.text_max_chars} characters.", code="text_too_long"
            )
        return await self._create(
            user,
            data.exam_slug,
            data.count,
            data.difficulty,
            "text",
            text.encode(),
            idempotency_key,
        )

    async def request_pdf(
        self,
        user: User,
        *,
        exam_slug: str,
        count: int,
        difficulty: Difficulty,
        body: bytes,
        idempotency_key: str,
    ) -> PracticeJobOut:
        existing = await self._existing(user, idempotency_key)
        if existing is not None:
            return existing
        if not body:
            raise BadRequestError("That file is empty.", code="empty_file")
        try:
            await check_pdf_upload(body, scanner=self._scanner, required=self._scan_required)
            pages = await asyncio.to_thread(pdf_page_count, body)
        except ScanError as exc:
            raise BadRequestError(exc.message, code=exc.code) from exc
        except pdflib.InvalidPdfError as exc:
            raise BadRequestError("That PDF can't be read.", code="invalid_pdf") from exc
        if pages > self._limits.pdf_max_pages:
            raise BadRequestError(
                f"That PDF has more than {self._limits.pdf_max_pages} pages. "
                "Upload a shorter part of it.",
                code="too_many_pages",
            )
        return await self._create(user, exam_slug, count, difficulty, "pdf", body, idempotency_key)

    async def _existing(self, user: User, key: str) -> PracticeJobOut | None:
        async with self._sessions() as session:
            run = await _run_by_key(session, user.id, key)
            if run is not None and run.mode == RunMode.SOURCE.value:
                return await _job_out(session, run)
        return None

    async def _create(
        self,
        user: User,
        exam_slug: str,
        count: int,
        difficulty: str,
        kind: str,
        blob: bytes,
        idempotency_key: str,
    ) -> PracticeJobOut:
        run_id, test_id = uuid7(), uuid7()
        source_key = f"source-uploads/{run_id}.{'pdf' if kind == 'pdf' else 'txt'}"
        stored = False
        try:
            async with self._sessions() as session, session.begin():
                exam = await exam_by_slug(session, exam_slug)
                policy = await self._policies.get_effective(exam.id, session=session)
                if count > policy.values.max_questions_per_request:
                    raise BadRequestError(
                        f"You can ask for at most {policy.values.max_questions_per_request} "
                        "questions at a time.",
                        code="count_too_large",
                    )
                subject = await _subject_for(session, exam)
                has_access = user.role in _STAFF or await has_active_entitlement(
                    session, user.id, exam.id, EntitlementType.TEST_SERIES_ACCESS
                )
                quota_key = f"{user.id}:{idempotency_key}"
                await self._quota.debit(
                    session,
                    user.id,
                    charges_for(policy.values, exam.id, has_exam_access=has_access),
                    idempotency_key=quota_key,
                    reference=idempotency_key,
                )
                await self._storage.put(source_key, blob)
                stored = True
                language = user.preferred_language
                session.add(
                    Test(
                        id=test_id,
                        exam_id=exam.id,
                        owner_user_id=user.id,
                        test_type=TestType.AI_FROM_SOURCE,
                        title="Quiz from your notes" if kind == "text" else "Quiz from your PDF",
                        language_mode=language,
                        duration_seconds=count * self._seconds,
                        total_questions=count,
                        total_marks=self._correct * count,
                        marking_scheme={
                            "correct": str(self._correct),
                            "negative": str(self._negative),
                        },
                        selection_config={"kind": "ai_from_source", "requested": count},
                        status=TestStatus.GENERATING,
                        created_by=user.id,
                    )
                )
                session.add(
                    AiGenerationRun(
                        id=run_id,
                        user_id=user.id,
                        exam_id=exam.id,
                        mode=RunMode.SOURCE.value,
                        status=RunStatus.PENDING.value,
                        idempotency_key=idempotency_key,
                        scope={
                            "test_id": str(test_id),
                            "subject_id": str(subject.id),
                            "language": language,
                            "quota_key": quota_key,
                            "source_key": source_key,
                            "source_kind": kind,
                            "difficulty": difficulty,
                        },
                        requested_count=count,
                        policy_id=policy.policy_id,
                        policy_version=policy.version,
                        policy_snapshot=policy.snapshot(),
                    )
                )
                await session.flush()
                await publish_event(
                    session,
                    event_type=SOURCE_EVENT,
                    aggregate_type="ai_run",
                    aggregate_id=run_id,
                    payload={"run_id": str(run_id)},
                )
                run = await session.get_one(AiGenerationRun, run_id)
                return await _job_out(session, run)
        except IntegrityError as exc:
            await self._discard(source_key, stored)
            if violation(exc).sqlstate != UNIQUE_VIOLATION:
                raise
            existing = await self._existing(user, idempotency_key)  # a concurrent identical request
            if existing is None:
                raise
            return existing
        except BaseException:
            await self._discard(source_key, stored)
            raise

    async def _discard(self, key: str, stored: bool) -> None:
        if stored:
            await self._storage.delete(key)


async def _subject_for(session: AsyncSession, exam: Exam) -> Subject:
    """A question needs a subject. Notes have none, so use the exam's first syllabus subject
    (no topic is set, so nothing about mastery or readiness is touched)."""
    subject = await session.scalar(
        select(Subject)
        .join(ExamSyllabusTopic, ExamSyllabusTopic.subject_id == Subject.id)
        .join(ExamStage, ExamStage.id == ExamSyllabusTopic.exam_stage_id)
        .where(ExamStage.exam_id == exam.id)
        .order_by(Subject.name)
        .limit(1)
    )
    if subject is None:
        subject = await session.scalar(select(Subject).order_by(Subject.name).limit(1))
    if subject is None:
        raise ConflictError("This exam is not ready for quizzes yet.", code="exam_not_ready")
    return subject


# ── worker side ──────────────────────────────────────────────────────────────────────────────


async def run_source_job(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
    *,
    policies: PolicyService,
    quota: QuotaService,
    storage: ObjectStorage,
    generator: SourceQuizGenerator,
    limits: SourceLimits,
    seconds_per_question: int,
    correct_marks: Decimal,
    negative_marks: Decimal,
    lease_seconds: int = 900,
) -> str:
    """Claim and finish one job. Returns "done", "failed" or "skipped". Safe to repeat."""
    now = utcnow()
    async with session_factory() as session, session.begin():
        claimed = await session.scalar(
            update(AiGenerationRun)
            .where(
                AiGenerationRun.id == run_id,
                AiGenerationRun.mode == RunMode.SOURCE.value,
                or_(
                    AiGenerationRun.status == RunStatus.PENDING.value,
                    and_(
                        AiGenerationRun.status == RunStatus.RUNNING.value,
                        AiGenerationRun.updated_at < now - timedelta(seconds=lease_seconds),
                    ),
                ),
            )
            .values(status=RunStatus.RUNNING.value, started_at=now)
            .returning(AiGenerationRun.id)
        )
    if claimed is None:
        return "skipped"
    async with session_factory() as session:
        run = await session.get_one(AiGenerationRun, run_id)
        scope, requested, exam_id = dict(run.scope), run.requested_count, run.exam_id
        policy = await policies.get_effective(exam_id, session=session)
    try:
        return await _produce(
            session_factory, run_id, scope, requested, policy, quota, generator, limits,
            storage, seconds_per_question, correct_marks, negative_marks,
        )  # fmt: skip
    except SourceTextError as exc:
        await _fail(session_factory, run_id, quota, exc.code)
        return "failed"
    except Exception:
        log.exception("ai.source_job_crashed", run_id=str(run_id))
        await _fail(session_factory, run_id, quota, "internal_error")
        return "failed"
    finally:
        try:
            await storage.delete(scope["source_key"])
        except OSError:
            log.warning("ai.source_blob_not_deleted", run_id=str(run_id))


async def _produce(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
    scope: dict[str, str],
    requested: int,
    policy: EffectivePolicy,
    quota: QuotaService,
    generator: SourceQuizGenerator,
    limits: SourceLimits,
    storage: ObjectStorage,
    seconds_per_question: int,
    correct_marks: Decimal,
    negative_marks: Decimal,
) -> str:
    values = policy.values
    blob = await storage.get(scope["source_key"])
    if scope["source_kind"] == "pdf":
        raw = await asyncio.to_thread(extract_pdf_text, blob, max_pages=limits.pdf_max_pages)
    else:
        raw = blob.decode("utf-8", "replace")
    notes, clipped = usable_text(
        raw,
        min_chars=limits.text_min_chars,
        max_chars=limits.text_max_chars,
        kind=scope["source_kind"],
    )
    language, difficulty = scope["language"], scope["difficulty"]
    accepted = []
    seen: Seen = []
    refused: list[str] = []
    calls = input_tokens = output_tokens = 0
    last_error: LLMError | None = None
    while len(accepted) < requested and calls < MAX_ROUNDS:
        if output_tokens >= values.max_job_output_tokens:
            break
        need = min(requested - len(accepted) + 1, PER_CALL)
        try:
            text, tokens_in, tokens_out = await generator.ask(
                notes,
                need=need,
                difficulty=difficulty,
                language=language,
                already=[d.question for d in accepted],
            )
        except LLMError as exc:
            last_error = exc
            calls += 1
            continue
        calls += 1
        input_tokens += tokens_in
        output_tokens += tokens_out
        drafts, malformed = parse_items(text)
        refused += malformed
        batch = check_batch(
            drafts, notes, language=language, seen=seen, limit=requested - len(accepted)
        )
        accepted += batch.accepted
        refused += batch.refused
    log.info(
        "ai.source_generated",
        run_id=str(run_id),
        requested=requested,
        accepted=len(accepted),
        refused=len(refused),
        calls=calls,
        clipped=clipped,
    )
    if not accepted:
        code = (
            "model_unavailable"
            if last_error is not None and calls == MAX_ROUNDS
            else "no_questions_generated"
        )
        await _fail(session_factory, run_id, quota, code)
        return "failed"
    async with session_factory() as session, session.begin():
        run = await session.get_one(AiGenerationRun, run_id, with_for_update=True)
        if run.status != RunStatus.RUNNING.value or run.user_id is None:
            return "skipped"
        test = await session.get_one(Test, uuid.UUID(scope["test_id"]), with_for_update=True)
        rng = random.Random(run_id.int)  # noqa: S311 - a reproducible shuffle, not a secret
        chosen = list(accepted)
        rng.shuffle(chosen)
        stored_difficulty = difficulty if difficulty in ("easy", "medium", "hard") else "medium"
        question_ids = []
        for draft in chosen:
            # Put the options in a random order. The notes cannot steer where the key sits (a
            # hostile note can ask for "always A"), and models favour some letters anyway.
            order = list(OPTION_KEYS)
            rng.shuffle(order)
            options = {key: draft.options[order[i]] for i, key in enumerate(OPTION_KEYS)}
            answer = OPTION_KEYS[order.index(draft.answer)]
            question = Question(
                exam_id=run.exam_id,
                subject_id=uuid.UUID(scope["subject_id"]),
                topic_id=None,
                source_type=SourceType.USER_NOTES.value,
                difficulty=stored_difficulty,
                question_type="direct_fact",
                pattern="single_correct_mcq",
                correct_options=[answer],
                status=QuestionStatus.DRAFT.value,
                review_note="Written from the student's own notes. Private; never published.",
                created_by=run.user_id,
            )
            session.add(question)
            await session.flush()
            session.add(
                QuestionTranslation(
                    question_id=question.id,
                    language=language,
                    stem=draft.question,
                    options=options,
                    explanation=(f"{draft.explanation}\n\n" if draft.explanation else "")
                    + f"From your notes: “{draft.evidence}”",
                    content_hash=content_hash(draft.question, options),
                )
            )
            question_ids.append(question.id)
        count = len(question_ids)
        section = TestSection(
            id=uuid7(),
            test_id=test.id,
            position=1,
            name="From your notes",
            subject_id=uuid.UUID(scope["subject_id"]),
            question_count=count,
            correct_marks=correct_marks,
            negative_marks=negative_marks,
        )
        session.add(section)
        await session.flush()
        session.add_all(
            TestQuestion(
                test_id=test.id,
                position=index,
                question_id=question_id,
                section_id=section.id,
                marks=correct_marks,
                negative_marks=negative_marks,
            )
            for index, question_id in enumerate(question_ids, start=1)
        )
        await session.flush()
        finished = await session.scalar(
            update(Test)
            .where(Test.id == test.id, Test.status == TestStatus.GENERATING)
            .values(
                status=TestStatus.READY,
                total_questions=count,
                duration_seconds=count * seconds_per_question,
                total_marks=correct_marks * count,
                selection_config={
                    "kind": "ai_from_source",
                    "requested": requested,
                    "selected": count,
                    "shortfall": requested - count,
                    "run_id": str(run_id),
                    "source_clipped": clipped,
                },
            )
            .returning(Test.id)
        )
        if finished is None:
            return "skipped"
        run.status = RunStatus.SUCCEEDED.value if count >= requested else RunStatus.PARTIAL.value
        run.produced_count = count
        run.finished_at = utcnow()
        run.llm_calls = calls
        run.input_tokens = input_tokens
        run.output_tokens = output_tokens
        run.models = {"generate": generator.model_id}
        run.prompt_versions = {"source_quiz": generator.prompt.label}
        run.estimated_cost_usd = estimate_cost_usd(
            generator.model_id, input_tokens=input_tokens, output_tokens=output_tokens
        )
        run.scope = {**run.scope, "refused": len(refused), "source_clipped": clipped}
    return "done"


async def _fail(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
    quota: QuotaService,
    code: str,
) -> None:
    async with session_factory() as session, session.begin():
        run = await session.get_one(AiGenerationRun, run_id, with_for_update=True)
        if run.status not in (RunStatus.RUNNING.value, RunStatus.PENDING.value):
            return
        await session.execute(
            update(Test)
            .where(Test.id == uuid.UUID(run.scope["test_id"]), Test.status == TestStatus.GENERATING)
            .values(status=TestStatus.FAILED)
        )
        run.status = RunStatus.FAILED.value
        run.error_code = code
        run.finished_at = utcnow()
        if run.user_id is not None:
            await quota.refund(
                session, run.user_id, idempotency_key=run.scope["quota_key"], reference=str(run.id)
            )


async def stale_source_job_ids(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    pending_after_seconds: int = 120,
    lease_seconds: int = 900,
    limit: int = 100,
) -> list[uuid.UUID]:
    """Jobs whose wake-up message was lost or whose worker died: re-dispatch them."""
    now = utcnow()
    async with session_factory() as session:
        rows = await session.scalars(
            select(AiGenerationRun.id)
            .where(
                AiGenerationRun.mode == RunMode.SOURCE.value,
                or_(
                    and_(
                        AiGenerationRun.status == RunStatus.PENDING.value,
                        AiGenerationRun.created_at < now - timedelta(seconds=pending_after_seconds),
                    ),
                    and_(
                        AiGenerationRun.status == RunStatus.RUNNING.value,
                        AiGenerationRun.updated_at < now - timedelta(seconds=lease_seconds),
                    ),
                ),
            )
            .limit(limit)
        )
        return list(rows)
