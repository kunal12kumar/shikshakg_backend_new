"""Generation evaluation: real Nova Pro/Lite, real Wikipedia, real Titan embeddings (manual /
nightly; costs a few cents and needs AWS credentials).

    PYTHONPATH=. python -m uv run python scripts/eval_generation.py --sources 12 --config D

Configs form the ablation ladder of docs/PHASE_6_PLAN.md:
    A generator only (no grounding, no checks)        B + Wikipedia grounding
    C + deterministic + similarity checks             D + independent solve-check
    E + one targeted repair (the production setting)

Every draft is also *diagnosed* after the run with all measurements (evidence present in the
context, word/semantic similarity to the source, nearest bank question, an independent solver's
answer), so weaker configurations can be compared on the same measurements. The JSON output
holds the full drafts for human review: correctness of the key and "different fact, not reworded"
are judged by a person, never by these numbers alone.
"""

import argparse
import asyncio
import dataclasses
import json
import sys
import time
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import select

from app.container import build_container
from app.core.config import ProcessRole, get_settings
from app.modules.ai.checks import content_rules, jaccard
from app.modules.ai.generator import SourceQuestion
from app.modules.ai.models import RunMode
from app.modules.ai.pipeline import GenerationPipeline, ItemResult, PipelineOptions
from app.modules.ai.runtime import build_ai_runtime, build_generation_pipeline
from app.modules.ai.sources import load_sources
from app.modules.catalog.models import Exam
from app.modules.questions.models import Question

CONFIGS: dict[str, PipelineOptions] = {
    "A": PipelineOptions(
        use_grounding=False,
        deterministic_checks=False,
        similarity_checks=False,
        solve_check=False,
        max_repairs=0,
        persist=False,
    ),
    "B": PipelineOptions(
        use_grounding=True,
        deterministic_checks=False,
        similarity_checks=False,
        solve_check=False,
        max_repairs=0,
        persist=False,
    ),
    "C": PipelineOptions(
        use_grounding=True,
        deterministic_checks=True,
        similarity_checks=True,
        solve_check=False,
        max_repairs=0,
        persist=False,
    ),
    "D": PipelineOptions(
        use_grounding=True,
        deterministic_checks=True,
        similarity_checks=True,
        solve_check=True,
        max_repairs=0,
        persist=False,
    ),
    "E": PipelineOptions(
        use_grounding=True,
        deterministic_checks=True,
        similarity_checks=True,
        solve_check=True,
        max_repairs=None,
        persist=False,
    ),
}


async def pick_sources(container: Any, golden: dict[str, Any], n: int) -> list[SourceQuestion]:
    """One source per topic (deterministic order) until n, then a second round if needed."""
    async with container.session_factory() as session:
        exam_id = await session.scalar(select(Exam.id).where(Exam.slug == golden["exam_slug"]))
        rows = (
            await session.execute(
                select(Question.id, Question.topic_id, Question.external_id)
                .where(
                    Question.exam_id == exam_id,
                    Question.external_id.like(f"{golden['corpus_prefix']}%"),
                )
                .order_by(Question.external_id)
            )
        ).all()
        rounds: dict[uuid.UUID | None, list[uuid.UUID]] = {}
        for row in rows:
            rounds.setdefault(row.topic_id, []).append(row.id)
        chosen: list[uuid.UUID] = []
        depth = 0
        while len(chosen) < n and any(len(v) > depth for v in rounds.values()):
            for ids in rounds.values():
                if len(ids) > depth and len(chosen) < n:
                    chosen.append(ids[depth])
            depth += 1
        return await load_sources(session, chosen, language="hi")


async def corpus_ids(container: Any, golden: dict[str, Any]) -> list[uuid.UUID]:
    async with container.session_factory() as session:
        rows = await session.scalars(
            select(Question.id).where(Question.external_id.like(f"{golden['corpus_prefix']}%"))
        )
        return list(rows)


async def diagnose(pipeline: GenerationPipeline, item: ItemResult) -> dict[str, Any]:
    """Measure every property of the final draft, whether or not the config gated on it."""
    draft = item.draft
    if draft is None:
        return {}
    source = item.source
    from app.modules.ai.embedding_text import EmbeddingFields, build_embedding_text

    def vec_text(stem: str, options: dict[str, str]) -> str:
        return build_embedding_text(
            EmbeddingFields(
                stem=stem,
                options=options,
                language=item.language,
                exam=source.exam,
                subject=source.subject,
                topic=source.topic,
                subtopic=source.subtopic,
                difficulty=source.difficulty,
                question_type=source.question_type,
                pattern=source.pattern,
            )
        )

    out: dict[str, Any] = {}
    a = await pipeline._embedder.embed(vec_text(draft.question, draft.options_dict()))
    b = await pipeline._embedder.embed(vec_text(source.stem, source.options))
    out["cos_to_source"] = round(sum(x * y for x, y in zip(a, b, strict=True)), 4)
    out["jaccard_to_source"] = round(jaccard(draft.question, source.stem), 3)
    out["rules_pass"] = not any(r.failed for r in content_rules(draft, item.language))
    solved = await pipeline._solver.solve(draft)
    out["solver_answer"] = solved.answer
    out["solver_agrees"] = solved.answer == draft.answer
    item.calls.append(solved.call)  # its cost counts
    return out


async def run(args: argparse.Namespace) -> int:
    golden = json.loads(await asyncio.to_thread(Path(args.golden).read_text, encoding="utf-8"))
    container = build_container(get_settings(), role=ProcessRole.WORKER)
    try:
        runtime = build_ai_runtime(container.settings, container.session_factory, container.redis)
        async with container.session_factory() as session:
            exam_id = await session.scalar(select(Exam.id).where(Exam.slug == golden["exam_slug"]))
        policy = await container.ai_policies.get_effective(exam_id)
        if args.paraphrase is not None or args.dup is not None:
            values = policy.values.model_copy(
                update={
                    "paraphrase_threshold": args.paraphrase,
                    "dup_threshold": args.dup,
                    "pyq_similarity_threshold": args.pyq,
                }
            )
            policy = type(policy)(
                policy.policy_id, policy.version, policy.exam_id, policy.source, values
            )
        sources = await pick_sources(container, golden, args.sources)
        print(
            f"{len(sources)} sources; config {args.config}; policy v{policy.version} ({policy.source})\n"
        )
        pipeline = build_generation_pipeline(
            container.settings, container.session_factory, container.redis, runtime, policy
        )
        options = dataclasses.replace(
            CONFIGS[args.config], bank_allow_ids=tuple(await corpus_ids(container, golden))
        )
        if args.persist:
            options = dataclasses.replace(options, persist=True)
        started = time.perf_counter()
        result = await pipeline.run(sources, policy=policy, mode=RunMode.EVAL, options=options)
        elapsed = time.perf_counter() - started

        records: list[dict[str, Any]] = []
        for item in result.items:
            diag = await diagnose(pipeline, item)
            draft = item.draft
            records.append(
                {
                    "position": item.position,
                    "source_external_id": item.source.external_id,
                    "topic": item.source.topic,
                    "source_stem": item.source.stem,
                    "source_options": item.source.options,
                    "status": item.status.value,
                    "reason": item.reason,
                    "attempts": item.attempts,
                    "grounding": item.grounding,
                    "draft": None
                    if draft is None
                    else {
                        "question": draft.question,
                        "options": draft.options_dict(),
                        "answer": draft.answer,
                        "evidence": draft.evidence,
                        "explanation": draft.explanation,
                    },
                    "checks": [
                        {
                            "attempt": a,
                            "name": c.name,
                            "verdict": c.verdict.value,
                            "message": c.message,
                            "details": c.details,
                        }
                        for a, c in item.checks
                    ],
                    "similarity": item.similarity,
                    "diagnostics": diag,
                    "tokens": {"in": item.input_tokens, "out": item.output_tokens},
                    "cost_usd": None if item.cost_usd is None else str(item.cost_usd),
                    "latency_ms": item.latency_ms,
                }
            )
        _summarise(records, result, elapsed)
        out = Path(
            args.out
            or f"evals/reports/generation_{args.config}_{datetime.now(UTC):%Y%m%d_%H%M%S}.json"
        )
        await asyncio.to_thread(
            _write, out, json.dumps(records, ensure_ascii=False, indent=2, default=str)
        )
        print(f"\nfull drafts written to {out}")
        return 0
    finally:
        await container.close()


def _write(path: Path, payload: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload, encoding="utf-8")


def _summarise(records: list[dict[str, Any]], result: Any, elapsed: float) -> None:
    drafts = [r for r in records if r["draft"]]
    by_status: dict[str, int] = {}
    for r in records:
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
    print("status counts:", by_status)
    print(f"drafts produced: {len(drafts)}/{len(records)}")
    if drafts:
        diag = [r["diagnostics"] for r in drafts]
        print(f"rules pass:      {sum(d['rules_pass'] for d in diag)}/{len(diag)}")
        print(f"solver agrees:   {sum(d['solver_agrees'] for d in diag)}/{len(diag)}")
        sims = sorted(d["cos_to_source"] for d in diag)
        print(f"cosine to source: min {sims[0]}  median {sims[len(sims) // 2]}  max {sims[-1]}")
    cost = result.cost_usd
    total = sum(Decimal(r["cost_usd"]) for r in records if r["cost_usd"])
    print(
        f"LLM calls {result.llm_calls}, pipeline cost ${cost if cost is not None else 'unknown'}, "
        f"incl. diagnostics ${total}, wall {elapsed:.1f}s"
    )
    print()
    for r in records:
        d = r["draft"]
        print(
            f"[{r['position']:>2}] {r['topic']:<28} {r['status']:<20} "
            f"{'' if not d else d['question'][:70]}"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--golden", default="evals/retrieval_golden.json")
    parser.add_argument("--sources", type=int, default=12)
    parser.add_argument("--config", choices=sorted(CONFIGS), default="E")
    parser.add_argument("--persist", action="store_true", help="write questions to the database")
    parser.add_argument("--paraphrase", type=float)
    parser.add_argument("--dup", type=float)
    parser.add_argument("--pyq", type=float)
    parser.add_argument("--out")
    args = parser.parse_args()
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    return asyncio.run(run(args), loop_factory=loop_factory)


if __name__ == "__main__":
    raise SystemExit(main())
