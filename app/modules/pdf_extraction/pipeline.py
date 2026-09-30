"""The ingest-worker pipeline for one uploaded PDF. Resumable in stages, each committed:

1. layout: text layer (or page OCR for scanned pages) → questions, answer keys, page images.
2. ocr:    each question's pieces are cropped at 400 dpi and read by Tesseract; fields assembled.
3. ready:  guarded AI text fusion and suggestions (optional), source → exam/paper resolution,
           review issues.

A run leases the document (conditional UPDATE, re-checked every batch), stops at its time budget
and re-queues itself. Nothing is imported or published here: staff review every question first.
"""

import asyncio
import hashlib
import io
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from typing import Any, Literal

from PIL import Image
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.ids import uuid7
from app.core.logging import get_logger
from app.modules.catalog.models import Exam, ExamStage, Subject, Topic
from app.modules.pdf_extraction import pdf as pdflib
from app.modules.pdf_extraction.assemble import PieceGeometry, assemble
from app.modules.pdf_extraction.assist import ExtractionAssistant, accept_fusion
from app.modules.pdf_extraction.layout import (
    Anchor,
    FoundQuestion,
    Glyph,
    PageText,
    Piece,
    Token,
    find_questions,
)
from app.modules.pdf_extraction.models import (
    DocumentMode,
    DocumentStatus,
    ExtractionStage,
    PageKind,
    PdfDocument,
    PdfPage,
    PdfQuestion,
)
from app.modules.pdf_extraction.ocr import OcrEngine
from app.modules.pdf_extraction.sources import (
    match_alias,
    paper_code,
    paper_title,
    parse_source,
    same_name,
)
from app.modules.questions.models import ExamPaper, ExamSourceAlias
from app.platform.storage import LocalObjectStorage

log = get_logger(__name__)

RunOutcome = Literal["completed", "partial", "skipped", "lost_lease", "failed"]
SCANNED_PAGE_GLYPHS = 30  # fewer text-layer glyphs than this: treat the page as scanned


@dataclass(frozen=True, slots=True)
class PipelineSettings:
    ocr_dpi: int = 400
    review_dpi: int = 150
    batch_size: int = 10
    lease_seconds: int = 600
    time_budget_seconds: float = 240.0
    max_runs: int = 20


@dataclass(slots=True)
class PipelineDeps:
    session_factory: async_sessionmaker[AsyncSession]
    storage: LocalObjectStorage
    ocr: OcrEngine
    assistant: ExtractionAssistant | None = None
    settings: PipelineSettings = field(default_factory=PipelineSettings)


class _LeaseLostError(Exception):
    pass


# ── (de)serialising pieces ───────────────────────────────────────────────────────────────────


def piece_to_json(piece: Piece) -> dict[str, Any]:
    return {
        "page": piece.page_no,
        "x0": piece.x0,
        "x1": piece.x1,
        "top": piece.top,
        "bottom": piece.bottom,
        "lines": [list(line) for line in piece.lines],
        "anchors": [asdict(a) for a in piece.anchors],
        "ascii": [
            {"text": t.text, "l": t.l, "r": t.r, "t": t.t, "b": t.b} for t in piece.ascii_runs
        ],
    }


def piece_from_json(data: dict[str, Any]) -> Piece:
    return Piece(
        page_no=data["page"],
        x0=data["x0"],
        x1=data["x1"],
        top=data["top"],
        bottom=data["bottom"],
        lines=[(a, b) for a, b in data["lines"]],
        anchors=[Anchor(**a) for a in data["anchors"]],
        ascii_runs=[Token(t["text"], t["l"], t["r"], t["t"], t["b"], []) for t in data["ascii"]],
    )


def page_image_key(document_id: uuid.UUID, page_no: int) -> str:
    return f"pdf/{document_id}/page-{page_no:04d}.png"


def ocr_page_glyphs(words: list[Any], scale: float, page_height: float) -> list[Glyph]:
    """Scanned pages: OCR words → pseudo-glyphs (each word's box split evenly per character),
    so the same layout engine works; the 'text layer' is then the OCR text itself."""
    glyphs: list[Glyph] = []
    for w in sorted(words, key=lambda w: (w.line, w.x0)):
        width = (w.x1 - w.x0) / max(len(w.text), 1)
        for i, ch in enumerate(w.text):
            left = (w.x0 + i * width) / scale
            glyphs.append(
                Glyph(
                    ch,
                    left,
                    page_height - w.y1 / scale,
                    left + width / scale,
                    page_height - w.y0 / scale,
                )
            )
        glyphs.append(
            Glyph(
                " ",
                w.x1 / scale,
                page_height - w.y1 / scale,
                w.x1 / scale + 1,
                page_height - w.y0 / scale,
            )
        )
    return glyphs


# ── stage 1: layout ──────────────────────────────────────────────────────────────────────────


def _layout_sync(
    data: bytes, settings: dict[str, Any], ocr: OcrEngine, review_dpi: int
) -> tuple[int, list[PageText], set[int], Any, dict[int, bytes]]:
    document = pdflib.open_pdf(data)
    count = len(document)
    first = max(1, int(settings.get("page_from") or 1))
    last = min(count, int(settings.get("page_to") or count))
    pages: list[PageText] = []
    scanned: set[int] = set()
    images: dict[int, bytes] = {}
    for n in range(first, last + 1):
        text = pdflib.page_text(document, n)
        if len([g for g in text.glyphs if not g.c.isspace()]) < SCANNED_PAGE_GLYPHS:
            dpi = 300
            image = pdflib.render(document, n, dpi)
            words = ocr.read(image, psm=3)
            text = PageText(
                n, text.width, text.height, ocr_page_glyphs(words, dpi / 72, text.height)
            )
            scanned.add(n)
        pages.append(text)
        buffer = io.BytesIO()
        pdflib.render(document, n, review_dpi).save(buffer, format="PNG", optimize=True)
        images[n] = buffer.getvalue()
    return count, pages, scanned, find_questions(pages), images


async def _layout(deps: PipelineDeps, doc: PdfDocument) -> None:
    data = await deps.storage.get(doc.storage_key)
    count, pages, scanned, layout, images = await asyncio.to_thread(
        _layout_sync, data, doc.settings, deps.ocr, deps.settings.review_dpi
    )
    for n, png in images.items():
        await deps.storage.put(page_image_key(doc.id, n), png)
    file_tag = doc.file_sha256.hex()[:10]
    async with deps.session_factory() as session, session.begin():
        await session.execute(
            update(PdfDocument).where(PdfDocument.id == doc.id).values(page_count=count)
        )
        for page in pages:
            n = page.page_no
            kind = (
                PageKind.ANSWER_KEY
                if n in layout.key_pages
                else PageKind.QUESTIONS
                if layout.question_pages[n]
                else PageKind.OTHER
            )
            session.add(
                PdfPage(
                    document_id=doc.id,
                    page_no=n,
                    image_key=page_image_key(doc.id, n),
                    width_pt=page.width,
                    height_pt=page.height,
                    kind=kind,
                    layout_source="ocr" if n in scanned else "text_layer",
                    question_count=layout.question_pages[n],
                )
            )
        for q in layout.questions:
            session.add(
                _question_row(doc, q, layout.answer_keys.get(q.section, {}), scanned, file_tag)
            )
    log.info("pdf.layout_done", document_id=str(doc.id), questions=len(layout.questions))


def _question_row(
    doc: PdfDocument,
    q: FoundQuestion,
    key: dict[int, str],
    scanned: set[int],
    file_tag: str,
) -> PdfQuestion:
    from_ocr = bool(q.pieces) and all(p.page_no in scanned for p in q.pieces)
    row = PdfQuestion(
        id=uuid7(),
        document_id=doc.id,
        section=q.section,
        number=q.number,
        first_page=q.pieces[0].page_no if q.pieces else 0,
        pieces=[piece_to_json(p) for p in q.pieces],
        layer_text=q.layer,
        key_answer=key.get(q.number),
        answer=key.get(q.number),
        source_body=q.source_body,
        source_date=q.source_date,
        language=str(doc.settings.get("language") or "hi"),
        external_id=f"pdf-{file_tag}-s{q.section}-q{q.number:03d}",
        stage=ExtractionStage.OCR if from_ocr else ExtractionStage.LAYOUT,
    )
    if from_ocr:  # a scanned page's "text layer" already is OCR text
        _apply_fields(row, q.layer)
    return row


def _apply_fields(row: PdfQuestion, fields: dict[str, str]) -> None:
    row.ocr_text = fields
    row.stem = fields.get("stem") or None
    row.options = {k: fields.get(f"o{i}", "") for i, k in enumerate("ABCD", 1)}
    row.source_text = (fields.get("src") or row.layer_text.get("src") or "")[:400] or None


# ── stage 2: OCR ─────────────────────────────────────────────────────────────────────────────


def _ocr_sync(
    data: bytes,
    rows: list[tuple[uuid.UUID, list[dict[str, Any]]]],
    heights: dict[int, float],
    ocr: OcrEngine,
    dpi: int,
) -> dict[uuid.UUID, dict[str, str]]:
    document = pdflib.open_pdf(data)
    scale = dpi / 72
    rendered: dict[int, Image.Image] = {}
    out: dict[uuid.UUID, dict[str, str]] = {}
    for question_id, pieces in rows:
        parts = []
        for data_piece in pieces:
            piece = piece_from_json(data_piece)
            if piece.page_no not in rendered:
                rendered[piece.page_no] = pdflib.render(document, piece.page_no, dpi)
            geometry = PieceGeometry(piece, scale)
            crop = rendered[piece.page_no].crop(geometry.crop_box(heights[piece.page_no]))
            parts.append((geometry, ocr.read(crop)))
        out[question_id] = assemble(parts)
    return out


async def _ocr_batch(deps: PipelineDeps, doc: PdfDocument, session: AsyncSession) -> int:
    rows = (
        await session.scalars(
            select(PdfQuestion)
            .where(PdfQuestion.document_id == doc.id, PdfQuestion.stage == ExtractionStage.LAYOUT)
            .order_by(PdfQuestion.section, PdfQuestion.number)
            .limit(deps.settings.batch_size)
        )
    ).all()
    if not rows:
        return 0
    heights = {
        page_no: height or 0.0
        for page_no, height in (
            await session.execute(
                select(PdfPage.page_no, PdfPage.height_pt).where(PdfPage.document_id == doc.id)
            )
        ).all()
    }
    data = await deps.storage.get(doc.storage_key)
    fields = await asyncio.to_thread(
        _ocr_sync, data, [(r.id, r.pieces) for r in rows], heights, deps.ocr, deps.settings.ocr_dpi
    )
    for row in rows:
        _apply_fields(row, fields[row.id])
        row.stage = ExtractionStage.OCR
    return len(rows)


# ── stage 3: resolution, AI help, issues ─────────────────────────────────────────────────────


@dataclass(slots=True)
class SourceResolver:
    """Per-run caches for mapping sources to exams and papers."""

    session: AsyncSession
    document_id: uuid.UUID
    aliases: dict[str, tuple[uuid.UUID, uuid.UUID | None]] = field(default_factory=dict)
    exams: dict[uuid.UUID, tuple[str, list[uuid.UUID]]] = field(default_factory=dict)
    groups: dict[tuple[uuid.UUID, date, int | None], list[tuple[str, str]]] = field(
        default_factory=dict
    )

    async def load(self) -> None:
        rows = (
            await self.session.execute(
                select(
                    ExamSourceAlias.alias, ExamSourceAlias.exam_id, ExamSourceAlias.exam_stage_id
                )
            )
        ).all()
        self.aliases = {r.alias: (r.exam_id, r.exam_stage_id) for r in rows}

    async def exam(self, exam_id: uuid.UUID) -> tuple[str, list[uuid.UUID]]:
        if exam_id not in self.exams:
            slug = await self.session.scalar(select(Exam.slug).where(Exam.id == exam_id))
            stages = list(
                await self.session.scalars(
                    select(ExamStage.id)
                    .where(ExamStage.exam_id == exam_id)
                    .order_by(ExamStage.sequence)
                )
            )
            self.exams[exam_id] = (slug or "", stages)
        return self.exams[exam_id]

    async def paper(
        self, exam_id: uuid.UUID, on: date, shift: int | None, name: str, title: str
    ) -> str:
        key = (exam_id, on, shift)
        if key not in self.groups:
            known: list[tuple[str, str]] = []
            rows = (
                await self.session.execute(
                    select(ExamPaper.paper_code, ExamPaper.title).where(
                        ExamPaper.exam_id == exam_id, ExamPaper.exam_date == on
                    )
                )
            ).all()
            known += [(r.title, r.paper_code) for r in rows]
            drafts = (
                await self.session.execute(
                    select(PdfQuestion.paper_title, PdfQuestion.paper_code)
                    .where(
                        PdfQuestion.document_id == self.document_id,
                        PdfQuestion.exam_id == exam_id,
                        PdfQuestion.source_date == on,
                        PdfQuestion.paper_code.is_not(None),
                    )
                    .distinct()
                )
            ).all()
            known += [(r.paper_title or "", r.paper_code or "") for r in drafts]
            self.groups[key] = known
        for known_title, code in self.groups[key]:
            if same_name(known_title.split(",")[0], name) and (
                shift is None or f"_S{shift}" in code
            ):
                return code
        slug, _ = await self.exam(exam_id)
        codes = {code for _, code in self.groups[key]}
        suffix = 0
        while (code := paper_code(slug.replace("-", "_"), on, shift, suffix)) in codes:
            suffix += 1
        self.groups[key].append((title, code))
        return code


async def _finish_batch(deps: PipelineDeps, doc: PdfDocument, session: AsyncSession) -> int:
    rows = (
        await session.scalars(
            select(PdfQuestion)
            .where(PdfQuestion.document_id == doc.id, PdfQuestion.stage == ExtractionStage.OCR)
            .order_by(PdfQuestion.section, PdfQuestion.number)
            .limit(deps.settings.batch_size)
        )
    ).all()
    if not rows:
        return 0
    settings = doc.settings
    use_ai = deps.assistant is not None and bool(settings.get("assist", True))
    subject_id = await session.scalar(
        select(Subject.id).where(Subject.slug == settings.get("subject_slug"))
    )
    topics = (
        (
            await session.execute(
                select(Topic.slug, Topic.name, Topic.id)
                .where(Topic.subject_id == subject_id)
                .order_by(Topic.name)
            )
        ).all()
        if subject_id
        else []
    )
    topic_ids = {t.slug: t.id for t in topics}
    resolver = SourceResolver(session, doc.id)
    await resolver.load()
    for row in rows:
        issues: list[str] = []
        if use_ai and deps.assistant is not None:
            try:
                fused = await asyncio.to_thread(
                    deps.assistant.fuse, dict(row.ocr_text), dict(row.layer_text)
                )
            except Exception as exc:  # AI help is optional: never fail extraction over it
                log.warning("pdf.assist_failed", step="fuse", error=type(exc).__name__)
                issues.append("assist_unavailable")
                fused = {}
            corrected = []
            for i, k in enumerate(("stem", "o1", "o2", "o3", "o4")):
                ocr_value = row.ocr_text.get(k, "")
                if accept_fusion(ocr_value, fused.get(k, "")):
                    corrected.append(k)
                    if k == "stem":
                        row.stem = fused[k]
                    else:
                        row.options = {**row.options, "ABCD"[i - 1]: fused[k]}
            row.corrected_fields = corrected
        row.subject_id = subject_id
        if doc.mode == DocumentMode.PAPER:
            await _resolve_paper_mode(session, row, settings)
        else:
            await resolve_compilation_source(resolver, row)
        if (
            use_ai
            and deps.assistant is not None
            and row.stem
            and "assist_unavailable" not in issues
        ):
            try:
                suggestions = await asyncio.to_thread(
                    deps.assistant.review,
                    row.stem,
                    dict(row.options),
                    [(t.slug, t.name) for t in topics],
                )
            except Exception as exc:
                log.warning("pdf.assist_failed", step="review", error=type(exc).__name__)
                issues.append("assist_unavailable")
            else:
                if suggestions.topic_slug:
                    row.topic_id = topic_ids.get(suggestions.topic_slug)
                row.difficulty = suggestions.difficulty
                row.question_type = suggestions.question_type
                row.solver_answer = suggestions.answer
        issues += compute_issues(row, doc)
        row.issues = issues
        row.stage = ExtractionStage.READY
    return len(rows)


async def _resolve_paper_mode(
    session: AsyncSession, row: PdfQuestion, settings: dict[str, Any]
) -> None:
    exam = await session.scalar(select(Exam).where(Exam.slug == settings.get("exam_slug")))
    if exam is None:
        return
    stage = await session.scalar(
        select(ExamStage).where(
            ExamStage.exam_id == exam.id, ExamStage.slug == settings.get("stage_slug")
        )
    )
    row.exam_id, row.exam_stage_id = exam.id, stage.id if stage else None
    row.paper_code = settings.get("paper_code")
    row.paper_title = settings.get("paper_title")
    if settings.get("exam_date"):
        row.source_date = date.fromisoformat(settings["exam_date"])


async def resolve_compilation_source(resolver: SourceResolver, row: PdfQuestion) -> None:
    text = row.source_text or row.layer_text.get("src") or ""
    if not text:
        return
    parsed = parse_source(text)
    if parsed.on is None and row.source_date is not None:
        parsed = type(parsed)(name=parsed.name, on=row.source_date, shift=parsed.shift)
    row.source_date = parsed.on
    alias = match_alias(parsed.name, row.source_body, list(resolver.aliases))
    if alias is None or parsed.on is None:
        return
    exam_id, stage_id = resolver.aliases[alias]
    _, stages = await resolver.exam(exam_id)
    row.exam_id = exam_id
    row.exam_stage_id = stage_id or (stages[0] if len(stages) == 1 else None)
    row.paper_title = paper_title(parsed)
    row.paper_code = await resolver.paper(
        exam_id, parsed.on, parsed.shift, parsed.name, row.paper_title
    )


def compute_issues(row: PdfQuestion, doc: PdfDocument) -> list[str]:
    issues = []
    if not row.stem:
        issues.append("stem_missing")
    if any(not (row.options or {}).get(k) for k in "ABCD"):
        issues.append("options_missing")
    if row.answer is None:
        issues.append("answer_missing")
    elif row.solver_answer and row.solver_answer != row.answer:
        issues.append("answer_disputed")
    if doc.mode == DocumentMode.COMPILATION and row.source_date is None:
        issues.append("source_missing")
    if row.exam_id is None:
        issues.append("source_exam_unknown")
    elif row.exam_stage_id is None:
        issues.append("source_stage_unknown")
    if row.topic_id is None:
        issues.append("topic_missing")
    if row.corrected_fields:
        issues.append("text_corrected")
    return issues


# ── the run ──────────────────────────────────────────────────────────────────────────────────


async def _claim(
    deps: PipelineDeps, document_id: uuid.UUID, token: uuid.UUID
) -> PdfDocument | None:
    lease_free = or_(PdfDocument.locked_until.is_(None), PdfDocument.locked_until < func.now())
    async with deps.session_factory() as session, session.begin():
        claimed = await session.scalar(
            update(PdfDocument)
            .where(
                PdfDocument.id == document_id,
                or_(
                    PdfDocument.status == DocumentStatus.UPLOADED,
                    and_(PdfDocument.status == DocumentStatus.PROCESSING, lease_free),
                ),
            )
            .values(
                status=DocumentStatus.PROCESSING,
                lease_token=token,
                locked_until=func.now() + timedelta(seconds=deps.settings.lease_seconds),
                runs=PdfDocument.runs + 1,
            )
            .returning(PdfDocument)
            .execution_options(synchronize_session=False)
        )
        if claimed is not None:
            session.expunge(claimed)
        return claimed


async def _renew(
    session: AsyncSession, deps: PipelineDeps, document_id: uuid.UUID, token: uuid.UUID
) -> None:
    ok = await session.scalar(
        update(PdfDocument)
        .where(
            PdfDocument.id == document_id,
            PdfDocument.lease_token == token,
            PdfDocument.status == DocumentStatus.PROCESSING,
        )
        .values(locked_until=func.now() + timedelta(seconds=deps.settings.lease_seconds))
        .returning(PdfDocument.id)
    )
    if ok is None:
        raise _LeaseLostError


async def _set_status(
    deps: PipelineDeps,
    document_id: uuid.UUID,
    token: uuid.UUID,
    *,
    status: DocumentStatus | None = None,
    error: dict[str, Any] | None = None,
    release: bool = True,
) -> None:
    async with deps.session_factory() as session, session.begin():
        values: dict[str, Any] = {"locked_until": None} if release else {}
        if status is not None:
            values |= {"status": status, "error": error, "lease_token": None}
            if status == DocumentStatus.EXTRACTED:
                stats = dict(
                    (
                        await session.execute(
                            select(PdfQuestion.review_status, func.count())
                            .where(PdfQuestion.document_id == document_id)
                            .group_by(PdfQuestion.review_status)
                        )
                    ).all()
                )
                issue_rows = (
                    await session.execute(
                        select(func.jsonb_array_elements_text(PdfQuestion.issues), func.count())
                        .where(PdfQuestion.document_id == document_id)
                        .group_by(func.jsonb_array_elements_text(PdfQuestion.issues))
                    )
                ).all()
                values["stats"] = {
                    "questions": sum(stats.values()),
                    "issues": dict(issue_rows),
                }
        await session.execute(
            update(PdfDocument)
            .where(PdfDocument.id == document_id, PdfDocument.lease_token == token)
            .values(**values)
        )


async def run_document(
    deps: PipelineDeps, document_id: uuid.UUID, *, clock: Callable[[], float] = time.monotonic
) -> RunOutcome:
    token = uuid7()
    doc = await _claim(deps, document_id, token)
    if doc is None:
        return "skipped"
    if doc.runs > deps.settings.max_runs:
        await _set_status(
            deps,
            document_id,
            token,
            status=DocumentStatus.FAILED,
            error={"code": "too_many_runs", "message": "Processing kept failing; see the logs."},
        )
        return "failed"
    started = clock()
    try:
        async with deps.session_factory() as session:
            has_rows = await session.scalar(
                select(func.count())
                .select_from(PdfQuestion)
                .where(PdfQuestion.document_id == doc.id)
            )
            pages = await session.scalar(
                select(func.count()).select_from(PdfPage).where(PdfPage.document_id == doc.id)
            )
        if not has_rows and not pages:
            try:
                await _layout(deps, doc)
            except pdflib.InvalidPdfError:
                await _set_status(
                    deps,
                    document_id,
                    token,
                    status=DocumentStatus.FAILED,
                    error={"code": "invalid_pdf", "message": "The file isn't a readable PDF."},
                )
                return "failed"
        for step in (_ocr_batch, _finish_batch):
            while True:
                if clock() - started > deps.settings.time_budget_seconds:
                    await _set_status(deps, document_id, token)
                    return "partial"
                async with deps.session_factory() as session, session.begin():
                    await _renew(session, deps, document_id, token)
                    done = await step(deps, doc, session)
                if not done:
                    break
    except _LeaseLostError:
        log.warning("pdf.lease_lost", document_id=str(document_id))
        return "lost_lease"
    except BaseException:
        await _set_status(deps, document_id, token)  # let a retry start at once
        raise
    finally:
        usage = getattr(deps.assistant, "usage", None)
        if usage and usage.get("calls"):
            log.info("pdf.assist_usage", document_id=str(document_id), **usage)
    await _set_status(deps, document_id, token, status=DocumentStatus.EXTRACTED)
    log.info("pdf.extracted", document_id=str(document_id))
    return "completed"


def file_digest(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


async def stale_document_ids(
    session_factory: async_sessionmaker[AsyncSession], limit: int = 20
) -> list[uuid.UUID]:
    async with session_factory() as session:
        rows = await session.scalars(
            select(PdfDocument.id)
            .where(
                PdfDocument.status.in_([DocumentStatus.UPLOADED, DocumentStatus.PROCESSING]),
                or_(
                    and_(
                        PdfDocument.status == DocumentStatus.UPLOADED,
                        PdfDocument.created_at < func.now() - timedelta(minutes=2),
                    ),
                    and_(
                        PdfDocument.status == DocumentStatus.PROCESSING,
                        or_(
                            PdfDocument.locked_until.is_(None),
                            PdfDocument.locked_until < func.now(),
                        ),
                    ),
                ),
            )
            .order_by(PdfDocument.id)
            .limit(limit)
        )
        return list(rows)
