"""The question generator and the independent solve-check.

`QuestionGenerator.generate` takes ONE source question and ONE grounding context and returns at
most ONE draft. It holds no database session and no retriever: it structurally cannot pull in
other topics or pick its own sources (the prototype's batching and self-retrieval bugs).
A test asserts the constructor and method signatures to keep it that way.

The solve-check asks a different, cheaper model to answer the draft WITHOUT the key; agreement
is evidence the key is right and the question unambiguous (plan §12.5 step 3).
"""

import asyncio
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel

from app.modules.ai.drafts import GeneratedDraft, parse_tagged_draft
from app.modules.ai.grounding import GroundingContext
from app.platform.llm.bedrock import BedrockClient, LLMUsage
from app.platform.llm.prompts import Prompt, load_prompt
from app.platform.llm.semaphore import DistributedSemaphore

LANGUAGE_NAMES = {"hi": "Hindi (Devanagari script)", "en": "English"}

_TOOL_FORMAT = "Return the question by calling the record_output tool."
_TAG_FORMAT = """Return ONLY these tags, each exactly once, and nothing else:
<question>the question text</question>
<A>option A</A>
<B>option B</B>
<C>option C</C>
<D>option D</D>
<answer>one letter: A, B, C or D</answer>
<evidence>one sentence copied word for word from the GROUNDING CONTEXT</evidence>
<explanation>short explanation</explanation>"""


@dataclass(frozen=True, slots=True)
class SourceQuestion:
    """A real question used only to learn style. Its answer key is deliberately absent: the
    generator must not depend on (possibly wrong) keys, and does not need them."""

    question_id: str
    exam_id: str
    subject_id: str
    topic_id: str | None
    subtopic_id: str | None
    exam: str
    subject: str
    topic: str
    subtopic: str | None
    language: str
    stem: str
    options: dict[str, str]
    difficulty: str
    question_type: str
    pattern: str
    source_type: str = "PYQ"
    external_id: str | None = None
    topic_slug: str | None = None


@dataclass(frozen=True, slots=True)
class LLMCall:
    model_id: str
    usage: LLMUsage
    stop_reason: str


@dataclass(frozen=True, slots=True)
class Generated:
    draft: GeneratedDraft
    call: LLMCall


class QuestionGenerator:
    def __init__(
        self,
        bedrock: BedrockClient,
        *,
        model_id: str,
        temperature: float = 0.4,
        max_tokens: int = 2048,
        semaphore: DistributedSemaphore | None = None,
        prompt: Prompt | None = None,
    ) -> None:
        self._bedrock = bedrock
        self._model_id = model_id
        self._temperature = temperature
        self._max_tokens = max_tokens
        self._semaphore = semaphore
        self.prompt = prompt or load_prompt("question_generation")

    async def generate(
        self,
        source: SourceQuestion,
        grounding: GroundingContext | None,
        *,
        language: str,
        feedback: str | None = None,
    ) -> Generated:
        """Raises `LLMError` subclasses for provider failures and `DraftParseError` for output
        that is not a draft; both are retryable by the caller with feedback."""
        user_text = build_user_prompt(source, grounding, language=language, feedback=feedback)
        if language == "hi":
            result = await self._run(
                lambda: self._bedrock.converse_text(
                    model_id=self._model_id,
                    system=self.prompt.text,
                    user_text=user_text,
                    max_tokens=self._max_tokens,
                    temperature=self._temperature,
                    cache_system=False,
                )
            )
            draft = parse_tagged_draft(result.text)
            return Generated(draft, LLMCall(result.model_id, result.usage, result.stop_reason))
        structured = await self._run(
            lambda: self._bedrock.converse_structured(
                model_id=self._model_id,
                system=self.prompt.text,
                user_text=user_text,
                output_model=GeneratedDraft,
                tool_name="record_output",
                tool_description="Record the new exam question.",
                max_tokens=self._max_tokens,
                temperature=self._temperature,
                cache_system=False,
            )
        )
        return Generated(
            structured.value, LLMCall(structured.model_id, structured.usage, structured.stop_reason)
        )

    async def _run[T](self, call: Callable[[], T]) -> T:
        if self._semaphore is None:
            return await asyncio.to_thread(call)
        async with self._semaphore.slot():
            return await asyncio.to_thread(call)


_FENCE = re.compile(r"</?\s*context\s*>", re.I)


def build_user_prompt(
    source: SourceQuestion,
    grounding: GroundingContext | None,
    *,
    language: str,
    feedback: str | None,
) -> str:
    options = "\n".join(f"{key}. {value}" for key, value in sorted(source.options.items()))
    parts = [
        "TASK: write one new multiple-choice question.\n"
        f"Language of the new question: {LANGUAGE_NAMES.get(language, language)}\n"
        f"Exam: {source.exam}\nSubject: {source.subject}\nTopic: {source.topic}\n"
        f"Subtopic: {source.subtopic or '-'}\nDifficulty: {source.difficulty}\n"
        f"Question type: {source.question_type}",
        f"SOURCE QUESTION (style only):\n{source.stem}\n{options}",
    ]
    if grounding is not None and grounding.ok:
        parts.append(
            f"GROUNDING CONTEXT (page: {grounding.title}):\n<context>\n{_FENCE.sub('', grounding.text)}\n</context>"
        )
    else:
        parts.append("GROUNDING CONTEXT: none supplied.")
    if feedback:
        parts.append(
            "YOUR PREVIOUS ATTEMPT WAS REJECTED:\n"
            f"{feedback}\nFix exactly this problem. Choose a fact the source question does not "
            "test and quote the evidence exactly."
        )
    parts.append(_TAG_FORMAT if language == "hi" else _TOOL_FORMAT)
    return "\n\n".join(parts)


class CriticAnswer(BaseModel):
    """Field order is the reasoning order: the facts are stated before they are compared."""

    source_fact: str
    new_fact: str
    tests_same_fact: bool
    supporting_sentence: str
    key_supported: bool
    other_defensible_option: str = "NONE"
    repeats_existing_question: bool = False
    issues: str = ""


@dataclass(frozen=True, slots=True)
class CriticVerdict:
    same_fact: bool
    supported: bool
    one_correct: bool
    repeats_existing: bool
    issues: str
    call: LLMCall

    @property
    def problems(self) -> list[str]:
        found = []
        if self.same_fact:
            found.append("it tests the same fact as the source question")
        if not self.supported:
            found.append("the context does not clearly support the keyed answer")
        if not self.one_correct:
            found.append("more than one option could be correct, or the question is contested")
        if self.repeats_existing:
            found.append("it asks about a fact an existing bank question already tests")
        return found


class DraftCritic:
    """Grounded semantic review by a cheap model: does the draft test a NEW fact, is its key
    supported by the context, is it unambiguous? Deterministic code cannot judge these
    (plan §12.5 steps 4 and 6); this is invoked only after the free checks have passed."""

    def __init__(
        self,
        bedrock: BedrockClient,
        *,
        model_id: str,
        semaphore: DistributedSemaphore | None = None,
        prompt: Prompt | None = None,
    ) -> None:
        self._bedrock = bedrock
        self._model_id = model_id
        self._semaphore = semaphore
        self.prompt = prompt or load_prompt("critic")

    async def review(
        self,
        draft: GeneratedDraft,
        source: SourceQuestion,
        grounding: GroundingContext,
        neighbors: list[str] | None = None,
    ) -> CriticVerdict:
        source_options = "\n".join(f"{k}. {v}" for k, v in sorted(source.options.items()))
        options = "\n".join(f"{k}. {v}" for k, v in draft.options_dict().items())
        text = (
            f"SOURCE QUESTION:\n{source.stem}\n{source_options}\n\n"
            f"GROUNDING CONTEXT (page: {grounding.title}):\n<context>\n{_FENCE.sub('', grounding.text)}\n</context>\n\n"
            f"NEW QUESTION:\n{draft.question}\n{options}\nKEY: {draft.answer}\n"
            f"EVIDENCE CITED: {draft.evidence}\n\n"
            "EXISTING QUESTIONS:\n" + ("\n---\n".join(neighbors) if neighbors else "(none)")
        )

        def call() -> CriticVerdict:
            result = self._bedrock.converse_structured(
                model_id=self._model_id,
                system=self.prompt.text,
                user_text=text,
                output_model=CriticAnswer,
                tool_name="record_review",
                tool_description="Record the review of the new question.",
                max_tokens=600,
                temperature=0.0,
                top_k=1,
            )
            v = result.value
            other = v.other_defensible_option.strip().upper()
            return CriticVerdict(
                v.tests_same_fact,
                v.key_supported,
                other in ("", "NONE", "N/A", draft.answer),
                v.repeats_existing_question,
                v.issues or f"source fact: {v.source_fact}; new fact: {v.new_fact}",
                LLMCall(result.model_id, result.usage, result.stop_reason),
            )

        if self._semaphore is None:
            return await asyncio.to_thread(call)
        async with self._semaphore.slot():
            return await asyncio.to_thread(call)


class ScopeAnswer(BaseModel):
    in_scope: bool
    reason: str = ""


@dataclass(frozen=True, slots=True)
class ScopeVerdict:
    in_scope: bool
    reason: str
    call: LLMCall


class ScopeChecker:
    """Is the draft actually about the required subject/topic? The draft inherits its scope
    from the source, but the model can still wander (or be handed a wrong page); this catches it."""

    def __init__(
        self,
        bedrock: BedrockClient,
        *,
        model_id: str,
        semaphore: DistributedSemaphore | None = None,
        prompt: Prompt | None = None,
    ) -> None:
        self._bedrock = bedrock
        self._model_id = model_id
        self._semaphore = semaphore
        self.prompt = prompt or load_prompt("scope_check")

    async def check(self, draft: GeneratedDraft, source: SourceQuestion) -> ScopeVerdict:
        options = "\n".join(f"{k}. {v}" for k, v in draft.options_dict().items())
        text = (
            f"Exam: {source.exam}\nRequired subject: {source.subject}\n"
            f"Required topic: {source.topic}\nRequired subtopic: {source.subtopic or '-'}\n\n"
            f"QUESTION:\n{draft.question}\n{options}"
        )

        def call() -> ScopeVerdict:
            result = self._bedrock.converse_structured(
                model_id=self._model_id,
                system=self.prompt.text,
                user_text=text,
                output_model=ScopeAnswer,
                tool_name="record_verdict",
                tool_description="Record whether the question is in scope.",
                max_tokens=128,
                temperature=0.0,
                top_k=1,
            )
            return ScopeVerdict(
                result.value.in_scope,
                result.value.reason,
                LLMCall(result.model_id, result.usage, result.stop_reason),
            )

        if self._semaphore is None:
            return await asyncio.to_thread(call)
        async with self._semaphore.slot():
            return await asyncio.to_thread(call)


class SolveAnswer(BaseModel):
    answer: Literal["A", "B", "C", "D"]


@dataclass(frozen=True, slots=True)
class Solved:
    answer: str
    call: LLMCall


class SolveChecker:
    def __init__(
        self,
        bedrock: BedrockClient,
        *,
        model_id: str,
        semaphore: DistributedSemaphore | None = None,
        prompt: Prompt | None = None,
    ) -> None:
        self._bedrock = bedrock
        self._model_id = model_id
        self._semaphore = semaphore
        self.prompt = prompt or load_prompt("solve_check")

    async def solve(self, draft: GeneratedDraft) -> Solved:
        options = "\n".join(f"{k}. {v}" for k, v in draft.options_dict().items())
        text = f"{draft.question}\n{options}"

        def call() -> Solved:
            result = self._bedrock.converse_structured(
                model_id=self._model_id,
                system=self.prompt.text,
                user_text=text,
                output_model=SolveAnswer,
                tool_name="record_answer",
                tool_description="Record the letter of the chosen option.",
                max_tokens=64,
                temperature=0.0,
                top_k=1,
                cache_system=False,
            )
            return Solved(
                result.value.answer, LLMCall(result.model_id, result.usage, result.stop_reason)
            )

        if self._semaphore is None:
            return await asyncio.to_thread(call)
        async with self._semaphore.slot():
            return await asyncio.to_thread(call)
