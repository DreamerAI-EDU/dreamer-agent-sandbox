"""GO-3: curriculum personas never claim past lessons.

The 24 shipped curriculum personas used to open with a welcome page that told the
student what they learned, did or enjoyed "last week". The engine keeps no lesson
records, so that claim is false. Each rule-6 welcome line now says plainly that
nothing about earlier weeks can be reported unless the student said it in this
chat, and the old wording is pinned as absent.
"""
from __future__ import annotations

import pathlib

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
PERSONAS_DIR = REPO_ROOT / "deeptutor" / "personas"

CURRICULUM_SLUGS = sorted(
    p.name for p in PERSONAS_DIR.iterdir()
    if p.is_dir() and p.name.startswith("dibi-curriculum-")
)

FORBIDDEN = ("last week", "welcome back", "last step shown in this chat")
REQUIRED = "and do not say when anything happened"

# The continue rule must point at the question still waiting for an answer, must not
# move on when the student's message does not answer it, must re-ask it in one short
# line without praise, and must not treat an earlier list of tasks as completed work.
CONTINUE_PHRASES = (
    "continue from the last question you asked that the student has not answered yet",
    "do not move on and do not praise",
    "ask that same question again in one short line",
    "Tasks you listed earlier are not tasks the student did.",
)


def test_all_24_curriculum_personas_are_covered():
    assert len(CURRICULUM_SLUGS) == 24, CURRICULUM_SLUGS


@pytest.mark.parametrize("slug", CURRICULUM_SLUGS)
def test_curriculum_persona_makes_no_past_lesson_claims(slug):
    path = PERSONAS_DIR / slug / "PERSONA.md"
    assert path.is_file(), f"missing persona file: {slug}"
    text = path.read_text(encoding="utf-8")
    lowered = text.lower()

    for phrase in FORBIDDEN:
        assert phrase not in lowered, f"{slug}: still contains {phrase!r}"

    assert REQUIRED in text, f"{slug}: missing {REQUIRED!r}"

    for phrase in CONTINUE_PHRASES:
        assert phrase in text, f"{slug}: missing {phrase!r}"


@pytest.mark.parametrize("slug", CURRICULUM_SLUGS)
def test_curriculum_persona_keeps_one_welcome_rule(slug):
    path = PERSONAS_DIR / slug / "PERSONA.md"
    lines = path.read_text(encoding="utf-8").replace("\r\n", "\n").split("\n")
    welcome = [l for l in lines if l.startswith("6. Open with a welcome page.")]
    assert len(welcome) == 1, f"{slug}: {len(welcome)} welcome rule lines"
    assert REQUIRED in welcome[0]
