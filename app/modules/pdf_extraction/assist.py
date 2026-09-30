"""Optional AI help for extracted questions, text in / short tags out (never images: Nova can't
read Devanagari from images and invents text instead, Phase 2b spike).

* `fuse`: Nova Pro restores the printed text from the OCR reading and the garbled text-layer
  reading. Guarded by `accept_fusion`: a suggestion is kept only if it stays close to the OCR
  text and keeps its digits. Measured on a real book: 32 → 38 of 50 questions fully exact.
* `review`: Nova Lite suggests a topic (from the subject's topic list), difficulty and question
  type, and answers the question independently. When its answer differs from the book's key the
  question is flagged `answer_disputed` for the reviewer (the key is never changed by AI).
"""

import re
from dataclasses import dataclass
from typing import Protocol

from app.modules.questions.models import Difficulty, QuestionType
from app.platform.llm.bedrock import BedrockClient

FIELDS = ("stem", "o1", "o2", "o3", "o4")

FUSION_SYSTEM = """You restore the exact printed text of Hindi exam questions from two imperfect machine readings of the same page.

READING A (OCR of the page image): usually correct. Its typical mistakes are in conjuncts and matras: ्व read as व or दृ, ्य as य, halant dropped (सम्वत् → सम्वत), extra or wrong letters (ब्राह्मी → ब्राहममी, तक्षशिला → तक्षशिल्रा).
READING B (the PDF's own text layer): every word is present in the right order, but the font maps some glyphs to wrong characters: व often appears as ि, र्य as यथ, र् (reph) as थ after the syllable, ि (i-matra) as the following consonant or क/त, त्र as र. Use it as evidence of which letters are really printed, never copy its mapping errors.

Rules:
- Output the text exactly as printed. Do not rephrase, translate, fix the author's grammar or spelling, or change any number, bracket or punctuation mark that both readings agree on.
- When READING A is already a correct Hindi word, keep it unchanged.
- Output exactly one tag per field, in the same order, and nothing else:
<stem>…</stem><o1>…</o1><o2>…</o2><o3>…</o3><o4>…</o4>"""

REVIEW_SYSTEM = """You help editors review multiple-choice questions from Indian government-exam papers.
For the question you are given:
1. Pick the best matching topic from the TOPICS list (answer with its slug), or "none".
2. Rate difficulty for an average aspirant: easy, medium or hard.
3. Classify the question type: direct_fact, conceptual, application, analytical, statement_based, assertion_reason, match_the_following, chronology, numerical, passage_based, diagram_based or other.
4. Solve the question yourself and give the number (1-4) of the correct option.
Answer only with these tags and nothing else:
<topic>slug</topic><difficulty>…</difficulty><type>…</type><answer>n</answer>"""


@dataclass(frozen=True, slots=True)
class Suggestions:
    topic_slug: str | None
    difficulty: str | None
    question_type: str | None
    answer: str | None  # "A".."D"


class ExtractionAssistant(Protocol):
    def fuse(self, ocr: dict[str, str], layer: dict[str, str]) -> dict[str, str]: ...

    def review(
        self, stem: str, options: dict[str, str], topics: list[tuple[str, str]]
    ) -> Suggestions: ...


def edit_distance(a: str, b: str) -> int:
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i]
        for j, cb in enumerate(b, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (ca != cb)))
        previous = current
    return previous[-1]


def accept_fusion(ocr: str, candidate: str) -> bool:
    """Keep an AI correction only if it is small and leaves every digit alone."""
    if not candidate or candidate == ocr:
        return False
    if re.findall(r"\d", candidate) != re.findall(r"\d", ocr):
        return False
    return edit_distance(ocr, candidate) <= max(2, round(0.2 * len(ocr)))


def _tag(text: str, name: str) -> str | None:
    m = re.search(rf"<{name}>(.*?)</{name}>", text, re.S)
    return m.group(1).strip() if m else None


class BedrockAssistant:
    def __init__(self, client: BedrockClient, *, fusion_model: str, review_model: str) -> None:
        self._client = client
        self._fusion_model = fusion_model
        self._review_model = review_model
        self.usage = {"input_tokens": 0, "output_tokens": 0, "calls": 0}

    def _count(self, input_tokens: int, output_tokens: int) -> None:
        self.usage["input_tokens"] += input_tokens
        self.usage["output_tokens"] += output_tokens
        self.usage["calls"] += 1

    def fuse(self, ocr: dict[str, str], layer: dict[str, str]) -> dict[str, str]:
        request = "\n".join(f"[{k}]\nA: {ocr.get(k, '')}\nB: {layer.get(k, '')}" for k in FIELDS)
        result = self._client.converse_text(
            model_id=self._fusion_model,
            system=FUSION_SYSTEM,
            user_text=request,
            max_tokens=1500,
            temperature=0.0,
            cache_system=True,
        )
        self._count(result.usage.input_tokens, result.usage.output_tokens)
        return {k: v for k in FIELDS if (v := _tag(result.text, k)) is not None}

    def review(
        self, stem: str, options: dict[str, str], topics: list[tuple[str, str]]
    ) -> Suggestions:
        topic_list = "\n".join(f"{slug}: {name}" for slug, name in topics) or "(none)"
        request = f"TOPICS:\n{topic_list}\n\nQUESTION:\n{stem}\n" + "\n".join(
            f"({i}) {options.get(k, '')}" for i, k in enumerate("ABCD", 1)
        )
        result = self._client.converse_text(
            model_id=self._review_model,
            system=REVIEW_SYSTEM,
            user_text=request,
            max_tokens=100,
            temperature=0.0,
            cache_system=True,
        )
        self._count(result.usage.input_tokens, result.usage.output_tokens)
        text = result.text
        topic = _tag(text, "topic")
        slugs = {slug for slug, _ in topics}
        difficulty = _tag(text, "difficulty")
        question_type = _tag(text, "type")
        answer = _tag(text, "answer")
        return Suggestions(
            topic_slug=topic if topic in slugs else None,
            difficulty=difficulty if difficulty in {d.value for d in Difficulty} else None,
            question_type=question_type
            if question_type in {t.value for t in QuestionType}
            else None,
            answer="ABCD"[int(answer) - 1]
            if answer and answer.isdigit() and 1 <= int(answer) <= 4
            else None,
        )
