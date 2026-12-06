"""GO-3: band personas — English-by-default Language block, no false recall.

Pins the two halves of the tutor fix on the three band personas:

* the ``Language`` block replies in English by default and adds at most one
  Traditional Chinese support line, instead of defaulting to Hong Kong
  Cantonese for every message that carries no explicit language request;
* a new ``Earlier lessons`` section states that the tutor has no lesson
  records, so it never claims the student learned or studied something before.

The old fallback wording is pinned as *absent*, so a revert cannot land silently.
"""
from __future__ import annotations

import pathlib

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
PERSONAS_DIR = REPO_ROOT / "deeptutor" / "personas"

BANDS = ("dibi-p1-p3", "dibi-p4-p6", "dibi-s1-s3")

REQUIRED_PHRASES = (
    "Reply in English by default",
    "one short support line in Traditional Chinese",
    "You have no lesson records",
)

FORBIDDEN_PHRASES = (
    "counts as zh-hk",
    "Do not mirror the input script",
)


@pytest.mark.parametrize("band", BANDS)
def test_band_persona_replies_in_english_by_default(band):
    path = PERSONAS_DIR / band / "PERSONA.md"
    assert path.is_file(), f"missing persona file: {band}"
    text = path.read_text(encoding="utf-8")

    for phrase in REQUIRED_PHRASES:
        assert phrase in text, f"{band}: missing {phrase!r}"

    for phrase in FORBIDDEN_PHRASES:
        assert phrase not in text, f"{band}: still contains {phrase!r}"


@pytest.mark.parametrize("band", BANDS)
def test_band_persona_earlier_lessons_sits_right_after_language(band):
    path = PERSONAS_DIR / band / "PERSONA.md"
    lines = path.read_text(encoding="utf-8").replace("\r\n", "\n").split("\n")

    assert "Language" in lines, f"{band}: no Language heading"
    lang = lines.index("Language")
    assert lines[lang + 1].startswith("- Reply in English by default")
    assert "Earlier lessons" in lines, f"{band}: no Earlier lessons heading"
    assert lines.index("Earlier lessons") > lang


@pytest.mark.parametrize("band", BANDS)
def test_band_persona_never_says_when_earlier_work_happened(band):
    text = (PERSONAS_DIR / band / "PERSONA.md").read_text(encoding="utf-8")
    assert "Never say they learned, studied or should remember something" in text
    assert "no \"last week\", \"yesterday\" or \"before\"" in text


VAGUE_REQUEST_FORBIDDEN = (
    "≤20 字, in Hong Kong Cantonese]",
    "頭先嗰個部分",
)

VAGUE_REQUEST_REQUIRED = (
    "reply in English with one short question",
    "ask in English which step is stuck",
)


@pytest.mark.parametrize("band", BANDS)
def test_band_persona_vague_request_has_no_cantonese_only_shape(band):
    text = (PERSONAS_DIR / band / "PERSONA.md").read_text(encoding="utf-8")

    for phrase in VAGUE_REQUEST_FORBIDDEN:
        assert phrase not in text, f"{band}: still contains {phrase!r}"


@pytest.mark.parametrize("band", BANDS)
def test_band_persona_vague_request_clarifies_in_english_first(band):
    text = (PERSONAS_DIR / band / "PERSONA.md").read_text(encoding="utf-8")

    for phrase in VAGUE_REQUEST_REQUIRED:
        assert phrase in text, f"{band}: missing {phrase!r}"
