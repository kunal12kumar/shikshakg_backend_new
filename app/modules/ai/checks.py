"""Deterministic draft checks (plan §12.5 chain, steps 1-2 and the evidence check).

Anything normal code can verify is verified here, before any LLM is asked: shape, distinct
options, script matches language, and that the quoted evidence really appears in the grounding
text. A check returns a `CheckResult`; `FAIL` is a hard rejection (and the feedback for the one
repair attempt), `WARN` sends the draft to human review.
"""

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from app.modules.ai.drafts import OPTION_KEYS, GeneratedDraft
from app.modules.ai.models import CheckVerdict
from app.modules.questions.models import Language
from app.modules.questions.validation import script_mismatch

MAX_OPTION_CHARS = 300
MIN_EVIDENCE_CHARS = 10


@dataclass(frozen=True, slots=True)
class CheckResult:
    name: str
    verdict: CheckVerdict
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def failed(self) -> bool:
        return self.verdict == CheckVerdict.FAIL


_SPACE = re.compile(r"\s+")
_QUOTES = str.maketrans(
    {0x2018: "'", 0x2019: "'", 0x201C: '"', 0x201D: '"', 0x2013: "-", 0x2014: "-"}
)
_WORD = re.compile(r"[\wऀ-ॿ]+", re.UNICODE)


def normalize(text: str) -> str:
    """NFKC, straight quotes and dashes, single spaces, case-folded."""
    text = unicodedata.normalize("NFKC", text).translate(_QUOTES)
    return _SPACE.sub(" ", text).strip().casefold()


def words(text: str) -> set[str]:
    return {w for w in _WORD.findall(normalize(text)) if len(w) > 1}


def jaccard(a: str, b: str) -> float:
    wa, wb = words(a), words(b)
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / len(wa | wb)


_MARKUP = re.compile(
    r"https?://|(?<!\w)www\.|(?<!\w)javascript:|(?<!\w)data:text|</?[a-zA-Z!][^>]*>|\]\(|(?<!\w)mailto:",
    re.I,
)


def unsafe_markup(*texts: str) -> str | None:
    """A reason when model output carries a link, HTML or a markdown link, else None. Output
    is shown to students and may be injected by hostile context; none of these has a place in a
    short explanation, so they are refused rather than escaped."""
    for text in texts:
        found = _MARKUP.search(text)
        if found:
            return f"output contains a link or markup ({found.group(0)[:20]!r})"
    return None


def content_rules(draft: GeneratedDraft, language: str) -> list[CheckResult]:
    results: list[CheckResult] = []
    options = draft.options_dict()
    normalized = [normalize(options[k]) for k in OPTION_KEYS]
    if len(set(normalized)) != len(normalized):
        results.append(
            CheckResult("options_distinct", CheckVerdict.FAIL, "two options are identical")
        )
    else:
        results.append(CheckResult("options_distinct", CheckVerdict.PASS))
    too_long = [k for k in OPTION_KEYS if len(options[k]) > MAX_OPTION_CHARS]
    if too_long:
        results.append(
            CheckResult("option_length", CheckVerdict.FAIL, f"options too long: {too_long}")
        )
    lang = Language(language)
    texts = [draft.question, draft.explanation, *options.values()]
    if any(script_mismatch(t, lang) for t in texts if len(t) > 12):
        results.append(
            CheckResult(
                "script",
                CheckVerdict.FAIL,
                f"the question must be written in {lang.name.title()}, but part of it is not",
            )
        )
    else:
        results.append(CheckResult("script", CheckVerdict.PASS))
    markup = unsafe_markup(draft.question, draft.explanation, *options.values())
    if markup:
        results.append(CheckResult("markup", CheckVerdict.FAIL, markup))
    if normalize(draft.explanation) == normalize(draft.question):
        results.append(
            CheckResult("explanation", CheckVerdict.FAIL, "explanation repeats the stem")
        )
    return results


def evidence_in_context(evidence: str, context: str) -> CheckResult:
    """The quoted evidence must appear, after whitespace/quote normalisation, in the grounding
    text. This is the deterministic anti-fabrication check: a model cannot cite a sentence the
    source does not contain."""
    needle = normalize(evidence).strip(" .\"'")
    if len(needle) < MIN_EVIDENCE_CHARS:
        return CheckResult("evidence", CheckVerdict.FAIL, "evidence quote is too short")
    if needle in normalize(context):
        return CheckResult("evidence", CheckVerdict.PASS)
    return CheckResult(
        "evidence",
        CheckVerdict.FAIL,
        "the evidence quote does not appear word for word in the supplied context; quote a "
        "sentence exactly as written there",
    )


def lexical_overlap_with_source(draft_stem: str, source_stem: str, threshold: float) -> CheckResult:
    score = jaccard(draft_stem, source_stem)
    if score >= threshold:
        return CheckResult(
            "stem_overlap",
            CheckVerdict.FAIL,
            "the stem shares most of its words with the source question",
            {"jaccard": round(score, 3), "threshold": threshold},
        )
    return CheckResult("stem_overlap", CheckVerdict.PASS, details={"jaccard": round(score, 3)})
