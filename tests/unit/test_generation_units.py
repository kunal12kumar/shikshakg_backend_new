"""Generation building blocks without a database or network: tag parsing, deterministic checks,
the grounding provider (httpx mock transport), prompt assembly, and the structural isolation of the
generator."""

import inspect
from typing import Any

import httpx
import pytest

from app.modules.ai.checks import (
    content_rules,
    evidence_in_context,
    jaccard,
    lexical_overlap_with_source,
    normalize,
)
from app.modules.ai.drafts import DraftParseError, GeneratedDraft, parse_tagged_draft
from app.modules.ai.generator import (
    QuestionGenerator,
    SourceQuestion,
    build_user_prompt,
)
from app.modules.ai.grounding import (
    GroundingContext,
    WikipediaProvider,
    build_query,
    relevance_problem,
    truncate_on_word,
)
from app.modules.ai.models import CheckVerdict
from app.platform.llm.bedrock import BedrockClient, LLMUsage

TAGGED = """<question>गुप्त वंश का संस्थापक कौन था?</question>
<A>श्रीगुप्त</A>
<B>चंद्रगुप्त</B>
<C>समुद्रगुप्त</C>
<D>स्कंदगुप्त</D>
<answer>A</answer>
<evidence>Sri Gupta founded the dynasty in the third century.</evidence>
<explanation>श्रीगुप्त ने गुप्त वंश की स्थापना की।</explanation>"""


def _draft(**overrides: Any) -> GeneratedDraft:
    base: dict[str, Any] = {
        "question": "गुप्त वंश का संस्थापक कौन था?",
        "options": {"A": "श्रीगुप्त", "B": "चंद्रगुप्त", "C": "समुद्रगुप्त", "D": "स्कंदगुप्त"},
        "answer": "A",
        "evidence": "Sri Gupta founded the dynasty in the third century.",
        "explanation": "श्रीगुप्त ने गुप्त वंश की स्थापना की।",
    }
    return GeneratedDraft.model_validate({**base, **overrides})


def _source() -> SourceQuestion:
    return SourceQuestion(
        question_id="q1",
        exam_id="e1",
        subject_id="s1",
        topic_id="t1",
        subtopic_id=None,
        exam="BSSC",
        subject="History",
        topic="Gupta Empire",
        subtopic=None,
        language="hi",
        stem="भारतीय संस्कृति का स्वर्ण युग कहा जाता है",
        options={"A": "राजपूत", "B": "गुप्त", "C": "चोल", "D": "मौर्य"},
        difficulty="easy",
        question_type="direct_fact",
        pattern="single_correct_mcq",
    )


# ── tag parser ───────────────────────────────────────────────────────────────────────────────


def test_tagged_output_becomes_a_draft() -> None:
    draft = parse_tagged_draft(TAGGED)
    assert draft.answer == "A"
    assert draft.options_dict()["B"] == "चंद्रगुप्त"
    assert draft.evidence.startswith("Sri Gupta")


def test_chatter_around_the_tags_is_ignored() -> None:
    assert parse_tagged_draft("Sure, here you go:\n" + TAGGED + "\nHope that helps").answer == "A"


@pytest.mark.parametrize("tag", ["C", "answer", "evidence", "explanation", "question"])
def test_a_missing_tag_is_a_parse_error_naming_the_tag(tag: str) -> None:
    broken = TAGGED.replace(f"<{tag}>", "<x>").replace(f"</{tag}>", "</x>")
    with pytest.raises(DraftParseError, match=tag):
        parse_tagged_draft(broken)


def test_repeated_tags_are_refused() -> None:
    with pytest.raises(DraftParseError, match="repeated"):
        parse_tagged_draft(TAGGED + "\n<answer>B</answer>")


def test_answer_must_be_a_valid_letter() -> None:
    with pytest.raises(DraftParseError, match="answer"):
        parse_tagged_draft(TAGGED.replace("<answer>A</answer>", "<answer>E</answer>"))


def test_too_short_evidence_is_refused() -> None:
    with pytest.raises(DraftParseError, match="evidence"):
        parse_tagged_draft(
            TAGGED.replace("Sri Gupta founded the dynasty in the third century.", "ok")
        )


# ── deterministic checks ─────────────────────────────────────────────────────────────────────


def _failed(results: list[Any]) -> set[str]:
    return {r.name for r in results if r.verdict == CheckVerdict.FAIL}


def test_a_clean_draft_passes_the_content_rules() -> None:
    assert _failed(content_rules(_draft(), "hi")) == set()


def test_duplicate_options_fail() -> None:
    bad = _draft(options={"A": "श्रीगुप्त", "B": "श्रीगुप्त ", "C": "समुद्रगुप्त", "D": "स्कंदगुप्त"})
    assert "options_distinct" in _failed(content_rules(bad, "hi"))


def test_english_text_in_a_hindi_question_fails_the_script_check() -> None:
    bad = _draft(question="Who founded the Gupta dynasty of ancient India?")
    assert "script" in _failed(content_rules(bad, "hi"))


def test_evidence_must_appear_in_the_context_after_normalisation() -> None:
    context = "The  Guptas   ruled.\nSri Gupta founded the dynasty in the third century. More text."
    assert evidence_in_context(
        "sri gupta founded the dynasty in the third century.", context
    ).verdict == (CheckVerdict.PASS)
    smart = "It’s said that Sri Gupta founded the dynasty"  # noqa: RUF001 - the characters under test
    assert evidence_in_context(
        smart, "It's said that Sri Gupta founded the dynasty - and more"
    ).verdict == (CheckVerdict.PASS)


def test_invented_evidence_fails() -> None:
    result = evidence_in_context(
        "Ashoka built ten thousand stupas in Kashmir.", "Sri Gupta founded it."
    )
    assert result.failed
    assert "word for word" in result.message


def test_overlap_check_flags_a_near_copy_but_not_a_different_fact() -> None:
    source = "हर्षवर्धन के शासन काल में भारत में कौन आया था"
    copy = "हर्षवर्धन के शासन काल में कौन सा चीनी यात्री भारत आया था"
    other = "हर्षवर्धन की राजधानी कौन सी थी"
    assert jaccard(copy, source) > 0.4
    assert lexical_overlap_with_source(copy, source, 0.4).failed
    assert not lexical_overlap_with_source(other, source, 0.4).failed


def test_normalize_is_stable() -> None:
    assert normalize("  A–B “q” ") == 'a-b "q"'  # noqa: RUF001 - the characters under test


# ── grounding ────────────────────────────────────────────────────────────────────────────────


def _wiki_handler(
    log: list[dict[str, str]], *, search_hits: int = 1, extract: str = "Body text. " * 40
):
    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        log.append(params)
        if params.get("list") == "search":
            hits = [{"title": "Maurya Empire"}] * search_hits
            return httpx.Response(200, json={"query": {"search": hits}})
        return httpx.Response(
            200, json={"query": {"pages": {"1": {"title": "Maurya Empire", "extract": extract}}}}
        )

    return handler


def _provider(handler: Any, **kwargs: Any) -> WikipediaProvider:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def no_sleep(_seconds: float) -> None:
        return None

    return WikipediaProvider(client=client, sleep=no_sleep, **kwargs)


async def test_search_then_full_extract_without_intro_only() -> None:
    log: list[dict[str, str]] = []
    context = await _provider(_wiki_handler(log), context_chars=100).get_context(
        "History Mauryan Empire"
    )
    assert context.status == "success"
    assert context.title == "Maurya Empire"
    assert context.url == "https://en.wikipedia.org/wiki/Maurya_Empire"
    assert len(context.text) <= 104
    extract_call = next(p for p in log if p.get("prop") == "extracts")
    assert "exintro" not in extract_call  # the fuller article, not just the lead paragraph


async def test_a_curated_page_skips_the_search() -> None:
    log: list[dict[str, str]] = []
    context = await _provider(_wiki_handler(log)).get_context("ignored", page="Maurya Empire")
    assert context.status == "success"
    assert all(p.get("list") != "search" for p in log)


async def test_no_search_hit_is_a_value_not_an_exception() -> None:
    context = await _provider(_wiki_handler([], search_hits=0)).get_context("zzzz")
    assert (context.status, context.ok) == ("no_result", False)


async def test_retry_after_is_honoured_and_attempts_are_bounded() -> None:
    sleeps: list[float] = []
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, headers={"Retry-After": "7"})

    async def record(seconds: float) -> None:
        sleeps.append(seconds)

    provider = WikipediaProvider(
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        sleep=record,
        max_attempts=3,
    )
    context = await provider.get_context("anything")
    assert context.status == "error"
    assert calls == 3
    assert sleeps == [7.0, 7.0]  # waited what the server asked, and not after the last try


async def test_transient_error_then_success() -> None:
    state = {"n": 0}
    inner = _wiki_handler([])

    def handler(request: httpx.Request) -> httpx.Response:
        state["n"] += 1
        return httpx.Response(503) if state["n"] == 1 else inner(request)

    assert (await _provider(handler).get_context("q")).status == "success"


def test_truncation_stops_on_a_word_boundary() -> None:
    assert truncate_on_word("alpha beta gamma delta", 12) == "alpha beta ..."
    assert truncate_on_word("short", 50) == "short"


def test_query_uses_catalogue_names_only() -> None:
    assert build_query("History", "Mauryan Empire", None, "India") == "History Mauryan Empire India"


def test_relevance_guard() -> None:
    page = GroundingContext("w", "q", "success", title="Belgium", text="Belgium and India once.")
    assert relevance_problem(page, "India", 3) is not None
    assert relevance_problem(page, "India", 1) is None
    assert relevance_problem(page, None, 3) is None


# ── prompts and isolation ────────────────────────────────────────────────────────────────────


def test_prompt_contains_one_source_one_context_and_not_the_key() -> None:
    context = GroundingContext("w", "q", "success", title="Gupta Empire", text="The Guptas ruled.")
    prompt = build_user_prompt(_source(), context, language="hi", feedback=None)
    assert prompt.count("SOURCE QUESTION") == 1
    assert prompt.count("<context>") == 1
    assert "The Guptas ruled." in prompt
    assert "Hindi" in prompt
    assert "<evidence>" in prompt  # tag format for Hindi


def test_english_prompt_asks_for_a_tool_call_and_feedback_is_included() -> None:
    context = GroundingContext("w", "q", "success", title="T", text="text")
    prompt = build_user_prompt(_source(), context, language="en", feedback="evidence missing")
    assert "record_output" in prompt
    assert "PREVIOUS ATTEMPT WAS REJECTED" in prompt
    assert "evidence missing" in prompt


def test_generator_holds_no_database_or_retriever_handle() -> None:
    init = set(inspect.signature(QuestionGenerator.__init__).parameters)
    generate = set(inspect.signature(QuestionGenerator.generate).parameters)
    forbidden = {"session", "session_factory", "retriever", "vector_store", "engine", "redis"}
    assert not (init & forbidden)
    assert not (generate & forbidden)
    # exactly one source and one context per call: singular parameters, no collections
    assert {"source", "grounding"} <= generate
    assert inspect.signature(QuestionGenerator.generate).parameters["source"].annotation in (
        SourceQuestion,
        "SourceQuestion",
    )


class _FakeClient(BedrockClient):
    def __init__(self, text: str) -> None:
        self.text = text
        self.calls: list[str] = []

    def converse_text(self, **kwargs: Any) -> Any:  # type: ignore[override]
        self.calls.append("text")
        usage = LLMUsage(10, 5, 0, 0, 1)

        class R:
            text = self._text
            model_id = "m"
            stop_reason = "end_turn"

        R.usage = usage  # type: ignore[attr-defined]
        return R

    @property
    def _text(self) -> str:
        return self.text


async def test_hindi_generation_parses_tagged_text() -> None:
    generator = QuestionGenerator(_FakeClient(TAGGED), model_id="m")
    context = GroundingContext("w", "q", "success", title="T", text="text")
    result = await generator.generate(_source(), context, language="hi")
    assert result.draft.answer == "A"
    assert result.call.usage.output_tokens == 5


async def test_unparseable_hindi_output_raises_a_parse_error() -> None:
    generator = QuestionGenerator(_FakeClient("no tags at all"), model_id="m")
    with pytest.raises(DraftParseError):
        await generator.generate(_source(), None, language="hi")
