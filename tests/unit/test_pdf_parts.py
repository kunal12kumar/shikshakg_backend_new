"""OCR assembly, source parsing, the AI-fusion guard, the Bedrock assistant's parsing, local
storage and signed file URLs, and Tesseract TSV parsing."""

from datetime import date
from pathlib import Path
from typing import Any

import pytest

from app.modules.pdf_extraction.assemble import PieceGeometry, assemble
from app.modules.pdf_extraction.assist import BedrockAssistant, accept_fusion
from app.modules.pdf_extraction.layout import Anchor, Piece, Token
from app.modules.pdf_extraction.ocr import OcrError, OcrWord, TesseractOcr, parse_tsv
from app.modules.pdf_extraction.sources import (
    match_alias,
    paper_code,
    paper_title,
    parse_source,
    same_name,
)
from app.platform.llm.bedrock import LLMUsage, TextResult
from app.platform.storage import (
    FileUrlSigner,
    InvalidFileTokenError,
    InvalidKeyError,
    LocalObjectStorage,
    ObjectNotFoundError,
)

# ── assembly ─────────────────────────────────────────────────────────────────────────────────

SCALE = 2.0  # pixels per point in these tests


def _word(text: str, x_pt: float, line: int, piece_top: float = 700.0, x0: float = 50.0) -> OcrWord:
    """An OCR word at x (points) on text-layer line `line` (lines are 16pt apart)."""
    y_top = (piece_top - 3 - line * 16) + 1
    y0 = round((piece_top - y_top) * SCALE)
    return OcrWord(
        text,
        round((x_pt - x0) * SCALE),
        y0,
        round((x_pt - x0 + 5 * len(text)) * SCALE),
        y0 + 20,
        (1, 1, line, 0),
    )


def _piece(anchors: list[Anchor], ascii_runs: list[Token]) -> Piece:
    lines = [(700 - 3 - k * 16, 700 - 3 - k * 16 - 10) for k in range(6)]
    return Piece(
        page_no=1,
        x0=50,
        x1=300,
        top=700,
        bottom=600,
        lines=lines,
        anchors=anchors,
        ascii_runs=ascii_runs,
    )


def _run(text: str, x: float, line: int) -> Token:
    top = 700 - 3 - line * 16
    return Token(text, x, x + 5 * len(text), top, top - 10, [])


def test_words_go_to_the_field_of_the_anchor_before_them() -> None:
    anchors = [Anchor(f"o{k}", k, 60, 72) for k in range(1, 5)] + [Anchor("src", 5, 60, 63)]
    runs = [_run(f"({k})", 60, k) for k in range(1, 5)] + [
        _run("319", 75, 2),
        _run(".", 101, 2),  # the text layer has the dot of "ई."
        _run("(BSSC", 60, 5),
        _run("27.08.2006)", 110, 5),
    ]
    words = [
        _word("बुद्ध", 60, 0),
        _word("किससे?", 90, 0),
        _word("(।)", 60, 1),  # the marker, misread: dropped
        _word("आत्मा", 75, 1),
        _word("39", 75, 2),  # misread digits: replaced by the text layer's "319"
        _word("ई.", 95, 2),
        _word("गुप्त", 75, 3),
        _word("वाराणसी.", 75, 4),  # trailing OCR dot the layer doesn't have: dropped
        _word("9530", 60, 5),  # misread "(BSSC"
        _word("स्टेनोग्राफर", 88, 5),
        _word("27.08.2006)", 110, 5),
    ]
    fields = assemble([(PieceGeometry(_piece(anchors, runs), SCALE), words)])
    assert fields["stem"] == "बुद्ध किससे?"
    assert fields["o1"] == "आत्मा"
    assert fields["o2"] == "319 ई."
    assert fields["o3"] == "गुप्त"
    assert fields["o4"] == "वाराणसी"
    assert fields["src"].startswith("(BSSC स्टेनोग्राफर")
    assert fields["src"].endswith("27.08.2006)")


def test_pieces_continue_the_previous_field() -> None:
    first = _piece([Anchor("o1", 1, 60, 72), Anchor("o2", 2, 60, 72)], [])
    second = _piece([Anchor("o3", 1, 60, 72), Anchor("o4", 2, 60, 72)], [])
    fields = assemble(
        [
            (
                PieceGeometry(first, SCALE),
                [_word("प्रश्न", 60, 0), _word("क", 75, 1), _word("ख", 75, 2)],
            ),
            (
                PieceGeometry(second, SCALE),
                [_word("जारी", 60, 0), _word("ग", 75, 1), _word("घ", 75, 2)],
            ),
        ]
    )
    # "जारी" opens the second piece above the o3 marker: it still belongs to option 2
    assert fields["o2"] == "ख जारी"
    assert (fields["o3"], fields["o4"]) == ("ग", "घ")


# ── sources ──────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "name", "on", "shift"),
    [
        (
            "(BSSC अंकेक्षण (Auditor) परीक्षा, 07.10.2012)",
            "BSSC अंकेक्षण (Auditor) परीक्षा",
            date(2012, 10, 7),
            None,
        ),
        (
            "(BSSC Inter Level (पूर्व) परीक्षा, 10.12.2018 प्रथम पाली)",
            "BSSC Inter Level (पूर्व) परीक्षा",
            date(2018, 12, 10),
            1,
        ),
        (
            "(बिहार पुलिस अवर निरीक्षक (दरोगा) परीक्षा, 22.12.2019 (द्वितीय पाली)",
            "बिहार पुलिस अवर निरीक्षक (दरोगा) परीक्षा",
            date(2019, 12, 22),
            2,
        ),
        ("(CSBC Constable Exam, 09.12.2012 Shift 3)", "CSBC Constable Exam", date(2012, 12, 9), 3),
        ("(BPSC परीक्षा, 2015)", "BPSC परीक्षा, 2015)", None, None),
    ],
)
def test_parse_source(text: str, name: str, on: date | None, shift: int | None) -> None:
    parsed = parse_source(text)
    assert (parsed.on, parsed.shift) == (on, shift)
    if on:
        assert parsed.name == name


def test_aliases_prefer_the_latin_body_then_the_longest_prefix() -> None:
    aliases = ["BSSC", "CSBC", "बिहार पुलिस", "बिहार पुलिस अवर निरीक्षक"]
    assert match_alias("BSSC स्टेनोग्राफर परीक्षा", "BSSC", aliases) == "BSSC"
    assert (
        match_alias("बिहार पुलिस अवर निरीक्षक (दरोगा) परीक्षा", None, aliases)
        == "बिहार पुलिस अवर निरीक्षक"
    )
    assert match_alias("बिहार पुलिस चालक भर्ती परीक्षा", None, aliases) == "बिहार पुलिस"
    assert match_alias("DRDA परीक्षा", "DRDA", aliases) is None


def test_paper_codes_titles_and_name_similarity() -> None:
    assert paper_code("bssc", date(2012, 10, 7), None, 0) == "BSSC_2012_10_07"
    assert paper_code("bihar_police", date(2018, 12, 10), 1, 1) == "BIHAR_POLICE_2018_12_10_S1_B"
    parsed = parse_source("(BSSC अंकेक्षण परीक्षा, 07.10.2012 द्वितीय पाली)")
    assert paper_title(parsed) == "BSSC अंकेक्षण परीक्षा, 07.10.2012 (पाली 2)"
    assert same_name("BSSC कक्षपाल (जेल वार्डन) भर्ती परीक्षा", "BSSC कक्षपाल (जेन वार्डन) भर्ती परीक्षा")
    assert not same_name("BSSC अमीन (सामान्य) भर्ती परीक्षा", "BSSC आशुलिपिक-सह-टंकक परीक्षा")


# ── AI help ──────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("ocr", "candidate", "accepted"),
    [
        ("चन्द्रगुप्त मार्य", "चन्द्रगुप्त मौर्य", True),
        ("ब्राहममी", "ब्राह्मी", True),
        ("78 ई.", "79 ई.", False),  # digits never change
        ("गुप्त", "गुप्त", False),  # no change
        ("कालिकट", "पूरी तरह से नया उत्तर", False),  # too far: a rewrite, not a fix
        ("अशोक", "", False),
    ],
)
def test_fusion_guard(ocr: str, candidate: str, accepted: bool) -> None:
    assert accept_fusion(ocr, candidate) is accepted


class _FakeClient:
    def __init__(self, text: str) -> None:
        self.text = text
        self.calls: list[dict[str, Any]] = []

    def converse_text(self, **kwargs: Any) -> TextResult:
        self.calls.append(kwargs)
        return TextResult(self.text, LLMUsage(100, 20, 0, 0, 5), "end_turn", kwargs["model_id"])


def test_bedrock_assistant_parses_tags_and_rejects_unknown_values() -> None:
    client = _FakeClient(
        "<topic>buddhism</topic><difficulty>easy</difficulty><type>riddle</type><answer>4</answer>"
    )
    assistant = BedrockAssistant(client, fusion_model="pro", review_model="lite")  # type: ignore[arg-type]
    suggestion = assistant.review(
        "प्रश्न?", {"A": "a", "B": "b", "C": "c", "D": "d"}, [("buddhism", "Buddhism")]
    )
    assert (suggestion.topic_slug, suggestion.difficulty, suggestion.answer) == (
        "buddhism",
        "easy",
        "D",
    )
    assert suggestion.question_type is None  # not one of the platform's types
    unknown = BedrockAssistant(
        _FakeClient("<topic>astrology</topic><answer>7</answer>"),
        fusion_model="p",
        review_model="l",
    )  # type: ignore[arg-type]
    assert unknown.review("x", {}, [("buddhism", "Buddhism")]).topic_slug is None
    fuse = BedrockAssistant(
        _FakeClient("<stem>ठीक</stem><o1>क</o1>"), fusion_model="p", review_model="l"
    )  # type: ignore[arg-type]
    assert fuse.fuse({"stem": "ठिक"}, {"stem": "ठीक"}) == {"stem": "ठीक", "o1": "क"}
    assert fuse.usage["calls"] == 1


# ── storage and signed URLs ──────────────────────────────────────────────────────────────────


async def test_local_storage_round_trip_and_key_safety(tmp_path: Path) -> None:
    storage = LocalObjectStorage(tmp_path)
    await storage.put("questions/abc/1.png", b"png")
    assert await storage.get("questions/abc/1.png") == b"png"
    assert storage.path_for("questions/abc/1.png").read_bytes() == b"png"
    for bad in ("../secret", "/etc/passwd", "a/../../b", "Upper/Case", ""):
        with pytest.raises(InvalidKeyError):
            await storage.put(bad, b"x")
    await storage.delete("questions/abc/1.png")
    with pytest.raises(ObjectNotFoundError):
        await storage.get("questions/abc/1.png")


def test_signed_urls_expire_and_resist_tampering() -> None:
    signer = FileUrlSigner("a" * 48, ttl_seconds=60)
    token = signer.sign("questions/q/1.png", now=1000)
    assert signer.verify(token, now=1030) == "questions/q/1.png"
    with pytest.raises(InvalidFileTokenError):
        signer.verify(token, now=1100)  # expired
    payload, mac = token.split(".")
    other = FileUrlSigner("a" * 48, ttl_seconds=60).sign("questions/q/2.png", now=1000)
    with pytest.raises(InvalidFileTokenError):
        signer.verify(f"{other.split('.')[0]}.{mac}", now=1030)  # payload swapped
    with pytest.raises(InvalidFileTokenError):
        FileUrlSigner("b" * 48, ttl_seconds=60).verify(token, now=1030)  # another secret
    with pytest.raises(InvalidFileTokenError):
        signer.verify("not-a-token", now=1030)
    assert payload  # (used above)


# ── OCR adapter ──────────────────────────────────────────────────────────────────────────────


def test_parse_tsv_keeps_words_with_boxes_and_lines() -> None:
    tsv = (
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
        "4\t1\t1\t1\t1\t0\t10\t10\t100\t20\t-1\t\n"
        "5\t1\t1\t1\t1\t1\t10\t10\t40\t20\t95.1\tबुद्ध\n"
        "5\t1\t1\t1\t1\t2\t55\t11\t30\t19\t91.0\tके\n"
        "5\t1\t1\t1\t2\t1\t10\t40\t20\t20\t90.0\t \n"
    )
    words = parse_tsv(tsv)
    assert [(w.text, w.x0, w.x1, w.line) for w in words] == [
        ("बुद्ध", 10, 50, (1, 1, 1, 1)),
        ("के", 55, 85, (1, 1, 1, 1)),
    ]


def test_a_missing_tesseract_is_a_clear_error() -> None:
    from PIL import Image

    engine = TesseractOcr(binary="definitely-not-tesseract-here")
    assert not TesseractOcr.available("definitely-not-tesseract-here")
    with pytest.raises(OcrError):
        engine.read(Image.new("L", (10, 10), 255))
