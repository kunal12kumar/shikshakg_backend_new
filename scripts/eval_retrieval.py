"""Retrieval evaluation against the real database and real Bedrock embeddings (manual / nightly,
never in PR CI: it costs a few Titan calls and needs AWS credentials).

    python -m uv run python scripts/eval_retrieval.py [--golden evals/retrieval_golden.json]
        [--reps 5] [--k 10] [--out evals/reports/retrieval_<timestamp>.json]

For every golden case it runs the ANN query and the exact (index-free) query, then reports
Recall@1/5/10, HitRate, MRR, nDCG@10, Precision@5 per slice, ANN-vs-exact overlap, and p50/p95/p99
latency of the ANN query. Irrelevant queries are reported apart: their job is a LOW top score.

The corpus is narrowed to the golden set's external-id prefix, so unrelated rows in a dev
database (test leftovers, duplicate imports) cannot distort the numbers.
"""

import argparse
import asyncio
import json
import sys
import time
import uuid
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select

from app.container import build_container
from app.core.config import ProcessRole, get_settings
from app.modules.ai import eval_metrics as m
from app.modules.ai.retrieval import retrieve_similar
from app.modules.ai.runtime import build_ai_runtime
from app.modules.catalog.models import Exam, Topic
from app.modules.questions.models import Question

KS = (1, 5, 10)


async def run(args: argparse.Namespace) -> int:
    golden = json.loads(await asyncio.to_thread(Path(args.golden).read_text, encoding="utf-8"))
    container = build_container(get_settings(), role=ProcessRole.WORKER)
    try:
        runtime = build_ai_runtime(container.settings, container.session_factory, container.redis)
        model_id = runtime.embedder.model_id
        async with container.session_factory() as session:
            exam_id = await session.scalar(select(Exam.id).where(Exam.slug == golden["exam_slug"]))
            if exam_id is None:
                print(f"exam {golden['exam_slug']!r} not found")
                return 1
            prefix = golden["corpus_prefix"]
            rows = (
                await session.execute(
                    select(Question.id, Question.external_id).where(
                        Question.exam_id == exam_id, Question.external_id.like(f"{prefix}%")
                    )
                )
            ).all()
            topics = dict(
                (await session.execute(select(Topic.slug, Topic.id))).all()  # slug -> id
            )
        id_of = {r.external_id: r.id for r in rows}
        ext_of = {str(r.id): r.external_id for r in rows}
        allow = list(id_of.values())
        if not allow:
            print(f"no questions with external_id prefix {prefix!r}; import the corpus first")
            return 1
        print(f"corpus: {len(allow)} questions, model {model_id}, k={args.k}\n")

        per_case: list[dict[str, Any]] = []
        latencies: list[float] = []
        for case in golden["cases"]:
            vector = await runtime.embedder.embed(case["query"])
            topic_id: uuid.UUID | None = None
            if case.get("filters", {}).get("topic_slug"):
                topic_id = topics[case["filters"]["topic_slug"]]

            async def search(
                *,
                exact: bool,
                topic_id: uuid.UUID | None = topic_id,
                vector: list[float] = vector,
            ) -> list[Any]:
                async with container.session_factory() as session, session.begin():
                    return await retrieve_similar(
                        session,
                        exam_id=exam_id,
                        query_vector=vector,
                        model_id=model_id,
                        k=args.k,
                        topic_id=topic_id,
                        published_only=False,
                        allow_ids=allow,
                        exact=exact,
                    )

            ann = await search(exact=False)
            exact = await search(exact=True)
            for _ in range(args.reps):
                started = time.perf_counter()
                await search(exact=False)
                latencies.append((time.perf_counter() - started) * 1000)

            ranked = [ext_of[str(h.question_id)] for h in ann]
            exact_ranked = [ext_of[str(h.question_id)] for h in exact]
            relevant = [f"{prefix}{n:03d}" for n in case["relevant"]]
            entry: dict[str, Any] = {
                "id": case["id"],
                "kind": case["kind"],
                "top": ranked[:5],
                "top1_similarity": round(ann[0].similarity, 4) if ann else None,
                "ann_overlap": m.overlap_at_k(ranked, exact_ranked, args.k),
            }
            if relevant:
                entry |= {f"recall@{k}": m.recall_at_k(ranked, relevant, k) for k in KS}
                entry |= {f"hit@{k}": m.hit_at_k(ranked, relevant, k) for k in KS}
                entry["mrr"] = m.reciprocal_rank(ranked, relevant)
                entry["ndcg@10"] = m.ndcg_at_k(ranked, relevant, 10)
                entry["precision@5"] = m.precision_at_k(ranked, relevant, 5)
                entry["missed"] = [r for r in relevant if r not in ranked[:5]]
            if topic_id is not None:
                entry["filter_respected"] = all(h.topic_id == topic_id for h in ann)
            per_case.append(entry)

        report = _summarise(per_case, latencies, len(allow), model_id)
        _print(report, per_case)
        out = Path(args.out or f"evals/reports/retrieval_{datetime.now(UTC):%Y%m%d_%H%M%S}.json")
        payload = json.dumps({**report, "cases": per_case}, ensure_ascii=False, indent=2)
        await asyncio.to_thread(_write, out, payload)
        print(f"\nreport written to {out}")
        return 0
    finally:
        await container.close()


def _write(path: Path, payload: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload, encoding="utf-8")


def _mean(values: list[float]) -> float:
    return round(sum(values) / len(values), 4) if values else float("nan")


def _summarise(
    cases: list[dict[str, Any]], latencies: list[float], corpus: int, model_id: str
) -> dict[str, Any]:
    scored = [c for c in cases if c["kind"] != "irrelevant"]
    metrics = [f"recall@{k}" for k in KS] + [
        "hit@5",
        "mrr",
        "ndcg@10",
        "precision@5",
        "ann_overlap",
    ]
    by_slice: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for c in scored:
        by_slice[c["kind"]].append(c)
    irrelevant = [c["top1_similarity"] for c in cases if c["kind"] == "irrelevant"]
    relevant_top1 = [c["top1_similarity"] for c in scored if c["top1_similarity"] is not None]
    return {
        "corpus_size": corpus,
        "model": model_id,
        "cases_scored": len(scored),
        "overall": {name: _mean([c[name] for c in scored]) for name in metrics},
        "slices": {
            kind: {"n": len(items), **{name: _mean([c[name] for c in items]) for name in metrics}}
            for kind, items in by_slice.items()
        },
        "irrelevant": {
            "top1_similarity": irrelevant,
            "lowest_top1_of_relevant_queries": min(relevant_top1) if relevant_top1 else None,
        },
        "filter_respected": all(c.get("filter_respected", True) for c in cases),
        "ann_latency_ms": {
            "n": len(latencies),
            "p50": round(m.percentile(latencies, 50), 2),
            "p95": round(m.percentile(latencies, 95), 2),
            "p99": round(m.percentile(latencies, 99), 2),
        },
    }


def _print(report: dict[str, Any], cases: list[dict[str, Any]]) -> None:
    cols = ["n", "recall@1", "recall@5", "recall@10", "mrr", "ndcg@10", "ann_overlap"]
    print(f"{'slice':<14}" + "".join(f"{c:>12}" for c in cols))
    rows = {"OVERALL": {"n": report["cases_scored"], **report["overall"]}, **report["slices"]}
    for name, row in rows.items():
        print(f"{name:<14}" + "".join(f"{row.get(c, float('nan')):>12}" for c in cols))
    print(f"\nANN latency ms: {report['ann_latency_ms']}")
    print(f"irrelevant top-1 similarities: {report['irrelevant']}")
    print(f"topic filter respected: {report['filter_respected']}")
    misses = [c for c in cases if c.get("missed")]
    if misses:
        print("\ncases with relevant items outside the top 5:")
        for c in misses:
            print(f"  {c['id']:<22} missed {c['missed']}  top5 {c['top']}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--golden", default="evals/retrieval_golden.json")
    parser.add_argument("--k", type=int, default=10)
    parser.add_argument("--reps", type=int, default=5, help="timed repeats of each ANN query")
    parser.add_argument("--out")
    args = parser.parse_args()
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    return asyncio.run(run(args), loop_factory=loop_factory)


if __name__ == "__main__":
    raise SystemExit(main())
