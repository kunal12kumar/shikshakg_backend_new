"""Phase 0 Bedrock spike (plan §12.2, decision D7).

Verifies, against the real account, what later phases depend on:
  1. access to the configured Nova Pro / Nova Lite `apac.` inference profiles
  2. structured JSON through Converse tool use, in English and Hindi, with and without greedy
     decoding (repeated attempts, so flaky failures show up)
  3. prompt caching with a Converse cache point
  4. embedding models: the configured one plus the alternatives available in the region, with a
     first Hindi↔English similarity signal

Makes a handful of small, real Bedrock calls (a few cents). Run from the repo root:
    python -m uv run python scripts/bedrock_spike.py
Writes docs/phase-reports/phase-0-bedrock-spike.md.
"""

from __future__ import annotations

import json
import math
import re
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from botocore.exceptions import BotoCoreError, ClientError
from pydantic import BaseModel, Field

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import get_settings
from app.platform.llm.bedrock import BedrockClient, LLMError

REPORT = Path(__file__).resolve().parents[1] / "docs" / "phase-reports" / "phase-0-bedrock-spike.md"
DEVANAGARI = re.compile("[ऀ-ॿ]")

# ── A realistic, stable system prompt (long enough to be worth caching) ──────────────────────
EXAMPLES = [
    (
        "Which city was the capital of the Mauryan Empire?",
        ["Taxila", "Ujjain", "Mathura", "Pataliputra"],
        "D",
    ),
    (
        "Who founded the Mauryan Empire?",
        ["Bindusara", "Chandragupta Maurya", "Ashoka", "Brihadratha"],
        "B",
    ),
    ("Who wrote the Arthashastra?", ["Kalidasa", "Banabhatta", "Kautilya", "Megasthenes"], "C"),
    ("Who wrote Indica?", ["Megasthenes", "Fa-Hien", "Hiuen Tsang", "Ptolemy"], "A"),
    (
        "Which ruler fought the Kalinga War?",
        ["Chandragupta Maurya", "Bindusara", "Ashoka", "Samudragupta"],
        "C",
    ),
    (
        "Who was the last Mauryan ruler?",
        ["Dasharatha", "Brihadratha", "Samprati", "Pushyamitra"],
        "B",
    ),
    (
        "Where did Gautama Buddha attain enlightenment?",
        ["Sarnath", "Lumbini", "Kushinagar", "Bodh Gaya"],
        "D",
    ),
    ("In which year was the Battle of Plassey fought?", ["1757", "1764", "1761", "1748"], "A"),
    (
        "In which year was the First Battle of Panipat fought?",
        ["1556", "1526", "1761", "1527"],
        "B",
    ),
    (
        "Who founded the Mughal Empire in India?",
        ["Humayun", "Akbar", "Babur", "Sher Shah Suri"],
        "C",
    ),
    (
        "In which year was the Indian National Congress founded?",
        ["1905", "1885", "1920", "1875"],
        "B",
    ),
    (
        "In which year did the Jallianwala Bagh massacre take place?",
        ["1919", "1921", "1917", "1930"],
        "A",
    ),
    ("In which year did the Champaran Satyagraha begin?", ["1915", "1920", "1917", "1922"], "C"),
    (
        "Which ruler introduced the silver coin called the rupiya?",
        ["Akbar", "Sher Shah Suri", "Alauddin Khalji", "Muhammad bin Tughlaq"],
        "B",
    ),
]

STYLE_GUIDE = """You write multiple-choice questions for Indian government competitive exams
(SSC, State PSC, Bihar Inspector, Railways). Every question you write follows these rules:

1. Exactly four options labelled A, B, C and D. Exactly one option is correct.
2. Options are plausible, mutually exclusive, similar in length and grammatical form.
3. Never use "All of the above" or "None of the above".
4. The stem is self-contained and unambiguous; it tests one fact or concept.
5. Match the requested difficulty: easy = direct recall, medium = recall plus light reasoning,
   hard = comparison, chronology or application.
6. Stay inside the requested syllabus topic. Do not drift into neighbouring topics.
7. Write in the requested language. For Hindi, use standard Devanagari and the terminology used in
   Hindi-medium exam papers, not a word-for-word translation.
8. Give a short explanation that justifies the correct option and, where useful, why a tempting
   distractor is wrong.
9. Never copy a previous-year question verbatim; the examples below show style only.
10. Facts must be accurate as of standard NCERT and state-board textbooks.

Style examples (previous-year style, English):
"""

STRUCTURED_CASES = [
    # (model, mode, language, greedy, attempts)
    # mode "tool"/"any" = Converse tool use with that toolChoice; "text" = JSON in plain text,
    # parsed and validated with the same Pydantic schema.
    ("Nova Pro", "tool", "en", False, 1),
    ("Nova Lite", "tool", "en", False, 1),
    ("Nova Lite", "any", "en", False, 1),
    ("Nova Pro", "tool", "hi", False, 3),
    ("Nova Pro", "tool", "hi", True, 3),
    ("Nova Lite", "tool", "hi", True, 3),
    ("Nova Pro", "text", "hi", False, 3),
    ("Nova Lite", "text", "hi", False, 3),
    ("Nova Pro", "tags", "hi", False, 3),
    ("Nova Lite", "tags", "hi", False, 3),
    ("Nova Pro", "tags", "en", False, 1),
]

TAG_INSTRUCTIONS = """

Output format: no JSON. Write each question as one block using exactly these tags:
<q>
<question>…</question>
<A>…</A>
<B>…</B>
<C>…</C>
<D>…</D>
<answer>A, B, C or D</answer>
<explanation>…</explanation>
<difficulty>easy, medium or hard</difficulty>
</q>"""
_TAG_BLOCK = re.compile(r"<q>(.*?)</q>", re.S)

JSON_TEXT_INSTRUCTIONS = (
    "\n\nOutput format: reply with ONLY a JSON object, no prose and no code fences, shaped as "
    '{"questions": [{"question": str, "options": [{"label": "A", "text": str}, ... four options A-D], '
    '"answer": "A"|"B"|"C"|"D", "explanation": str, "difficulty": "easy"|"medium"|"hard"}]}'
)
_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$")

EMBED_TEXTS = {
    "en_capital": "Which city served as the capital of the Mauryan Empire?",
    "hi_capital": "मौर्य साम्राज्य की राजधानी कौन-सा नगर था?",
    "en_paraphrase": "Name the capital city of the empire founded by Chandragupta Maurya.",
    "en_unrelated": "What is the chemical formula of common salt?",
    "hi_unrelated": "साधारण नमक का रासायनिक सूत्र क्या है?",
}
EMBED_PAIRS = {
    "EN↔HI same question": ("en_capital", "hi_capital"),
    "EN↔EN paraphrase": ("en_capital", "en_paraphrase"),
    "EN↔EN unrelated": ("en_capital", "en_unrelated"),
    "HI↔HI unrelated": ("hi_capital", "hi_unrelated"),
    "EN↔HI unrelated": ("en_capital", "hi_unrelated"),
}
EMBED_ALTERNATIVES = ["amazon.titan-embed-text-v2:0", "cohere.embed-multilingual-v3"]


def system_prompt() -> str:
    lines = [STYLE_GUIDE]
    for number, (stem, options, answer) in enumerate(EXAMPLES, start=1):
        rendered = "  ".join(
            f"{label}. {text}" for label, text in zip("ABCD", options, strict=True)
        )
        lines.append(f"Example {number}: {stem}\n  {rendered}\n  Answer: {answer}\n")
    return "\n".join(lines)


class Option(BaseModel):
    label: Literal["A", "B", "C", "D"]
    text: str = Field(min_length=1)


class GeneratedMCQ(BaseModel):
    question: str = Field(min_length=10)
    options: list[Option] = Field(min_length=4, max_length=4)
    answer: Literal["A", "B", "C", "D"]
    explanation: str = Field(min_length=10)
    difficulty: Literal["easy", "medium", "hard"]


class GeneratedBatch(BaseModel):
    questions: list[GeneratedMCQ] = Field(min_length=1, max_length=5)


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    return dot / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)))


def describe_error(exc: Exception) -> str:
    if isinstance(exc, ClientError):
        error = exc.response.get("Error", {})
        return f"{error.get('Code', 'ClientError')}: {error.get('Message', '')}"
    return f"{type(exc).__name__}: {exc}"


def embed_raw(runtime: Any, model_id: str, text: str) -> list[float]:
    """Spike-only request shapes for the candidate embedding models."""
    if model_id.endswith("titan-embed-text-v1"):
        body: dict[str, Any] = {"inputText": text}
    elif "titan-embed-text-v2" in model_id:
        body = {"inputText": text, "dimensions": 1024, "normalize": True}
    else:  # Cohere Embed v3
        body = {"texts": [text], "input_type": "search_document", "truncate": "END"}
    response = runtime.invoke_model(
        modelId=model_id,
        body=json.dumps(body),
        contentType="application/json",
        accept="application/json",
    )
    payload = json.loads(response["body"].read())
    vector = payload["embedding"] if "embedding" in payload else payload["embeddings"][0]
    return [float(x) for x in vector]


def check_access(client: BedrockClient, models: dict[str, str]) -> dict[str, Any]:
    results: dict[str, Any] = {}
    for name, model_id in models.items():
        try:
            reply = client.converse_text(
                model_id=model_id,
                system="Reply with one short sentence.",
                user_text="Say hello to an SSC aspirant.",
                max_tokens=40,
            )
            results[name] = {
                "ok": True,
                "latency_ms": reply.usage.latency_ms,
                "tokens": f"{reply.usage.input_tokens} in / {reply.usage.output_tokens} out",
            }
        except (ClientError, BotoCoreError, LLMError) as exc:
            results[name] = {"ok": False, "error": describe_error(exc)}
    return results


def _text_json(
    client: BedrockClient, model_id: str, system: str, request: str
) -> tuple[GeneratedBatch, int, int]:
    reply = client.converse_text(
        model_id=model_id,
        system=system + JSON_TEXT_INSTRUCTIONS,
        user_text=request,
        max_tokens=5000,
    )
    raw = _FENCE.sub("", reply.text.strip())
    # json.JSONDecodeError and pydantic.ValidationError are both ValueError subclasses
    return (
        GeneratedBatch.model_validate(json.loads(raw)),
        reply.usage.latency_ms,
        reply.usage.output_tokens,
    )


def _tag(block: str, name: str) -> str:
    match = re.search(rf"<{name}>(.*?)</{name}>", block, re.S)
    if match is None:
        raise ValueError(f"missing <{name}>")
    return match.group(1).strip()


def _tagged(
    client: BedrockClient, model_id: str, system: str, request: str
) -> tuple[GeneratedBatch, int, int]:
    reply = client.converse_text(
        model_id=model_id, system=system + TAG_INSTRUCTIONS, user_text=request, max_tokens=3000
    )
    questions = [
        {
            "question": _tag(block, "question"),
            "options": [{"label": label, "text": _tag(block, label)} for label in "ABCD"],
            "answer": _tag(block, "answer"),
            "explanation": _tag(block, "explanation"),
            "difficulty": _tag(block, "difficulty").lower(),
        }
        for block in _TAG_BLOCK.findall(reply.text)
    ]
    return (
        GeneratedBatch.model_validate({"questions": questions}),
        reply.usage.latency_ms,
        reply.usage.output_tokens,
    )


def check_structured(client: BedrockClient, models: dict[str, str], system: str) -> dict[str, Any]:
    results: dict[str, Any] = {}
    for name, choice, language, greedy, attempts in STRUCTURED_CASES:
        key = f"{name} · {choice} · {language}{' · greedy' if greedy else ''}"
        request = (
            "Write 2 medium-difficulty questions on the administration of the Mauryan Empire "
            f"for the Bihar Inspector prelims. Language: {'Hindi' if language == 'hi' else 'English'}."
        )
        successes = 0
        errors: list[str] = []
        latencies: list[int] = []
        token_counts: list[int] = []
        sample = ""
        devanagari = False
        for _ in range(attempts):
            try:
                if choice == "text":
                    batch, latency, out_tokens = _text_json(client, models[name], system, request)
                elif choice == "tags":
                    batch, latency, out_tokens = _tagged(client, models[name], system, request)
                else:
                    out = client.converse_structured(
                        model_id=models[name],
                        system=system,
                        user_text=request,
                        output_model=GeneratedBatch,
                        tool_name="record_questions",
                        tool_description="Record the generated exam questions.",
                        tool_choice=choice,  # type: ignore[arg-type]
                        max_tokens=2000,
                        temperature=0.0 if greedy else 0.3,
                        top_k=1 if greedy else None,
                    )
                    batch, latency, out_tokens = (
                        out.value,
                        out.usage.latency_ms,
                        out.usage.output_tokens,
                    )
            except (ClientError, BotoCoreError, LLMError, ValueError) as exc:
                errors.append(describe_error(exc).split(":")[0])
                continue
            successes += 1
            latencies.append(latency)
            token_counts.append(out_tokens)
            first = batch.questions[0]
            sample = sample or f"{first.question} → {first.answer}"
            devanagari = devanagari or bool(DEVANAGARI.search(first.question))
        results[key] = {
            "ok": successes == attempts,
            "passed": f"{successes}/{attempts}",
            "latency_ms": round(sum(latencies) / len(latencies)) if latencies else None,
            "out_tokens": round(sum(token_counts) / len(token_counts)) if token_counts else None,
            "errors": sorted(set(errors)),
            "devanagari": devanagari,
            "sample": sample,
        }
    return results


def check_cache(client: BedrockClient, models: dict[str, str], system: str) -> dict[str, Any]:
    results: dict[str, Any] = {}
    for name, model_id in models.items():
        try:
            reads: list[int] = []
            writes: list[int] = []
            for question in (
                "Name one Mauryan official.",
                "Name one Mauryan province.",
                "Name one Mauryan port.",
            ):
                reply = client.converse_text(
                    model_id=model_id,
                    system=system,
                    user_text=question,
                    max_tokens=30,
                    cache_system=True,
                )
                reads.append(reply.usage.cache_read_tokens)
                writes.append(reply.usage.cache_write_tokens)
                time.sleep(2)
            results[name] = {"ok": True, "writes": writes, "reads": reads}
        except (ClientError, BotoCoreError, LLMError) as exc:
            results[name] = {"ok": False, "error": describe_error(exc)}
    return results


def check_embeddings(client: BedrockClient, configured: str) -> dict[str, Any]:
    results: dict[str, Any] = {}
    runtime = client._client  # spike only: raw request shapes differ per candidate model
    for model_id in dict.fromkeys([configured, *EMBED_ALTERNATIVES]):
        try:
            vectors = {key: embed_raw(runtime, model_id, text) for key, text in EMBED_TEXTS.items()}
        except (ClientError, BotoCoreError, KeyError) as exc:
            results[model_id] = {"ok": False, "error": describe_error(exc)}
            continue
        results[model_id] = {
            "ok": True,
            "dimensions": len(vectors["en_capital"]),
            "similarities": {
                label: round(cosine(vectors[a], vectors[b]), 3)
                for label, (a, b) in EMBED_PAIRS.items()
            },
        }
    return results


def main() -> int:
    settings = get_settings()
    client = BedrockClient(settings)
    system = system_prompt()
    models = {"Nova Lite": settings.LLM_MODEL_VALIDATE, "Nova Pro": settings.LLM_MODEL_GENERATE}
    results = {
        "text": check_access(client, models),
        "structured": check_structured(client, models, system),
        "cache": check_cache(client, models, system),
        "embeddings": check_embeddings(client, settings.EMBEDDING_MODEL_ID),
    }
    write_report(results, settings.AWS_BEDROCK_REGION, models)
    print(f"Report written to {REPORT.relative_to(REPORT.parents[2])}")
    return 0


def _mark(ok: bool) -> str:
    return "✅" if ok else "❌"


def write_report(results: dict[str, Any], region: str, models: dict[str, str]) -> None:
    now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    out = [
        "# Phase 0 — Bedrock spike results",
        "",
        f"Run: {now} · region `{region}` · generated by `scripts/bedrock_spike.py` (re-run any time).",
        "",
        "LLMs: " + ", ".join(f"{name} `{mid}`" for name, mid in models.items()) + ".",
        "",
        "## 1. Model access",
        "",
        "| Model | Result | Latency | Tokens |",
        "|---|---|---|---|",
    ]
    for name, entry in results["text"].items():
        if entry["ok"]:
            out.append(f"| {name} | ✅ | {entry['latency_ms']} ms | {entry['tokens']} |")
        else:
            out.append(f"| {name} | ❌ {entry['error']} | | |")
    out += [
        "",
        "## 2. Structured output (2 questions per request, validated with Pydantic)",
        "",
        "Modes: `tool`/`any` = Converse tool use with that toolChoice · `text` = JSON in plain text · "
        "`tags` = tag-delimited blocks parsed server-side. Greedy = temperature 0, topK 1.",
        "",
        "| Case | Passed | Avg latency | Avg output tokens | Errors | Devanagari | Sample (first question → key) |",
        "|---|---|---|---|---|---|---|",
    ]
    for key, entry in results["structured"].items():
        latency = f"{entry['latency_ms']} ms" if entry["latency_ms"] is not None else ""
        tokens = entry["out_tokens"] if entry["out_tokens"] is not None else ""
        out.append(
            f"| {key} | {_mark(entry['ok'])} {entry['passed']} | {latency} | {tokens} | "
            f"{', '.join(entry['errors'])} | {'yes' if entry['devanagari'] else 'no'} | {entry['sample']} |"
        )
    out += [
        "",
        "## 3. Prompt caching (cache point after a ~900-token system prompt, three calls)",
        "",
        "| Model | Result | Tokens written per call | Tokens read per call |",
        "|---|---|---|---|",
    ]
    for name, entry in results["cache"].items():
        if entry["ok"]:
            out.append(f"| {name} | ✅ | {entry['writes']} | {entry['reads']} |")
        else:
            out.append(f"| {name} | ❌ {entry['error']} | | |")
    out += [
        "",
        "## 4. Embedding models",
        "",
        "| Model | Result | Dims | " + " | ".join(EMBED_PAIRS) + " |",
        "|---|---|---|" + "---|" * len(EMBED_PAIRS),
    ]
    for model_id, entry in results["embeddings"].items():
        if entry["ok"]:
            sims = " | ".join(str(entry["similarities"][label]) for label in EMBED_PAIRS)
            out.append(f"| `{model_id}` | ✅ | {entry['dimensions']} | {sims} |")
        else:
            out.append(f"| `{model_id}` | ❌ {entry['error']} | |" + " |" * len(EMBED_PAIRS))
    out.append("")
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text("\n".join(out), encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
