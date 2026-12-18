"""GO-22 — chat scope separation on `student_chat_scope_map`.

Design: GO-22 v0.3 §3.1 (the three scope shapes) / §3.2 (one week source) /
§3.3 (foreign key copied verbatim) / §3.7 (homework idle rotation) / §3.9
(turn_end detail) and amendment 5 (a greeting answers in the language of the
frame that carried it, not the language on the student's profile).

Acceptance cases A1–A4, A7–A14 and A16 (§4.1) live here. The relay is driven at
frame level — scope resolution, the engine's `session` frame and the turn end
are called directly, the same pattern as test_ws_chat_curriculum_mode — against
a throwaway SQLite database, so every assertion reads the row the code actually
wrote. The cases that need a real socket and a live mock engine (A5 exit back to
homework, A6 last-write-wins, and the four §4.2 rewrites of the old P4 cases)
live in test_ws_chat_handshake.py.
"""
from __future__ import annotations

import datetime
import json
import os
import sqlite3

import pytest

from auth import db as auth_db
from auth import relay_audit
from auth import ws_chat as ws_chat_mod

STUDENT_ID = "stu-scope-map-under-test"
STUDENT_MASK = "abcd1234"
BAND = "p4-p6"
BAND_PERSONA = "dibi-p4-p6"
HOMEWORK = "homework"
UNRESOLVED = "curriculum:unresolved"
WK03 = "curriculum:wk03"
WK04 = "curriculum:wk04"
SESSION_HOME = "unified_home_001"
SESSION_WK03 = "unified_wk03_001"
SESSION_WK04 = "unified_wk04_001"
SESSION_HOLD = "unified_holding_001"


# ---------------------------------------------------------------------------
# Fixtures & builders
# ---------------------------------------------------------------------------


@pytest.fixture()
def scope_db(tmp_path, monkeypatch):
    """Fresh auth DB per test; the map table comes from ensure_schema()."""
    path = tmp_path / "auth_scope_test.db"
    monkeypatch.setenv("DREAMER_DB_PATH", str(path))
    auth_db.ensure_schema()
    return str(path)


def _badge(state: str = "active", week_index: int | None = 3):
    return {
        "state": state,
        "week_index": week_index,
        "total_weeks": 8,
        "unit_title": "Unit",
    }


def _router(badge=None, *, raises: bool = False):
    """A persona router whose badge lookup counts its own calls."""
    calls: list[str] = []

    def badge_fn(student_id: str):
        assert student_id == STUDENT_ID
        calls.append(student_id)
        if raises:
            raise RuntimeError("badge db down")
        if callable(badge):
            return badge(len(calls))
        return _badge() if badge is None else badge

    router = ws_chat_mod._PersonaRouter(
        BAND, BAND_PERSONA, STUDENT_ID, badge_fn=badge_fn
    )
    return router, calls


class _FakeWS:
    """Collects what the relay forwards to the child (no socket, no engine)."""

    def __init__(self):
        self.json_frames: list[dict] = []
        self.str_frames: list[str] = []

    async def send_json(self, payload):
        self.json_frames.append(payload)

    async def send_str(self, data):
        self.str_frames.append(data)


def _relay(*, badge=None, raises: bool = False, language: str = "zh-hk"):
    relay = ws_chat_mod._ChatRelay(
        ws=_FakeWS(),
        session=None,
        upstream_url="ws://unused/",
        persona=BAND_PERSONA,
        band=BAND,
        student_mask=STUDENT_MASK,
        student_id=STUDENT_ID,
        language=language,
    )
    relay._router, calls = _router(badge, raises=raises)
    # no idle upstream to reclaim in a frame-level test: leave the clock disarmed
    relay._recycle_after = 0
    return relay, calls


def _turn(**extra) -> str:
    frame = {"type": "message", "content": "teach me fractions", "message_id": "m-scope"}
    frame.update(extra)
    return json.dumps(frame)


async def _run_turn(relay, raw: str, *, session: str):
    """Drive one turn exactly as the relay does.

    Scope is resolved once, before the frame leaves; the engine's `session`
    frame then saves the map under that scope (and under rotation replaces the
    row in the same transaction).
    """
    scope, rotated = relay._scope_for_frame(raw)
    await relay._start_turn(raw, scope=scope, rotated=rotated)
    relay._save_mapping(session, scope, rotate=rotated)
    return scope, rotated


def _map_rows() -> dict[str, dict]:
    conn = sqlite3.connect(os.environ["DREAMER_DB_PATH"])
    conn.row_factory = sqlite3.Row
    try:
        return {
            row["scope"]: dict(row)
            for row in conn.execute("SELECT * FROM student_chat_scope_map")
        }
    finally:
        conn.close()


def _set_last_turn(scope: str, *, hours_ago: float) -> str:
    stamp = (
        datetime.datetime.now(datetime.timezone.utc)
        - datetime.timedelta(hours=hours_ago)
    ).isoformat().replace("+00:00", "Z")
    conn = sqlite3.connect(os.environ["DREAMER_DB_PATH"])
    try:
        conn.execute(
            "UPDATE student_chat_scope_map SET last_turn_at = ? "
            "WHERE student_id = ? AND scope = ?",
            (stamp, STUDENT_ID, scope),
        )
        conn.commit()
    finally:
        conn.close()
    return stamp


def _last_turn(scope: str) -> str:
    return _map_rows()[scope]["last_turn_at"]


def _schema_shape() -> tuple:
    conn = sqlite3.connect(os.environ["DREAMER_DB_PATH"])
    try:
        columns = [
            (row[1], row[2], row[3], row[5])
            for row in conn.execute("PRAGMA table_info(student_chat_scope_map)")
        ]
        indexes = sorted(
            row[1] for row in conn.execute("PRAGMA index_list(student_chat_scope_map)")
        )
        fks = [
            (row[2], row[3], row[4])
            for row in conn.execute("PRAGMA foreign_key_list(student_chat_scope_map)")
        ]
    finally:
        conn.close()
    return columns, indexes, fks


# --- A1 --------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a1_turn_without_the_flag_lands_in_homework(scope_db):
    """A1: no mode flag → homework, and the map row is written for it."""
    relay, _ = _relay()

    scope, rotated = await _run_turn(relay, _turn(), session=SESSION_HOME)

    assert scope == HOMEWORK
    assert rotated is False
    rows = _map_rows()
    assert set(rows) == {HOMEWORK}
    assert rows[HOMEWORK]["engine_session"] == SESSION_HOME


# --- A2 --------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a2_curriculum_week_gets_its_own_row(scope_db):
    """A2: an exact `curriculum` frame with an active week 3 → `curriculum:wk03`,
    and the homework conversation is left untouched."""
    homework_relay, _ = _relay()
    await _run_turn(homework_relay, _turn(), session=SESSION_HOME)

    relay, _ = _relay(badge=_badge("active", 3))
    scope, rotated = await _run_turn(
        relay, _turn(dibi_mode="curriculum"), session=SESSION_WK03
    )

    assert scope == WK03
    assert rotated is False
    rows = _map_rows()
    assert rows[HOMEWORK]["engine_session"] == SESSION_HOME
    assert rows[WK03]["engine_session"] == SESSION_WK03


# --- A3 --------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "badge",
    [
        {"state": "active", "total_weeks": 8, "unit_title": "Unit"},
        _badge("none", None),
        _badge("completed", None),
        _badge("active", None),
    ],
    ids=["no-week-key", "state-none", "completed-without-week", "active-without-week"],
)
async def test_a3_unresolved_curriculum_never_falls_back_to_homework(scope_db, badge):
    """A3: a curriculum turn whose week cannot be resolved holds
    `curriculum:unresolved` — it must never take over the homework session."""
    homework_relay, _ = _relay()
    await _run_turn(homework_relay, _turn(), session=SESSION_HOME)

    relay, _ = _relay(badge=badge)
    scope, rotated = await _run_turn(
        relay, _turn(dibi_mode="curriculum"), session=SESSION_HOLD
    )

    assert scope == UNRESOLVED
    assert rotated is False
    rows = _map_rows()
    assert rows[HOMEWORK]["engine_session"] == SESSION_HOME
    assert rows[UNRESOLVED]["engine_session"] == SESSION_HOLD


# --- A4 --------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a4_badge_failure_holds_the_scope_and_does_not_cache(scope_db):
    """A4: a badge exception is fail-open for the persona, but the scope is
    `curriculum:unresolved` — and nothing about the failure is cached."""
    relay, calls = _relay(raises=True)

    scope, _ = await _run_turn(relay, _turn(dibi_mode="curriculum"), session=SESSION_HOLD)

    assert scope == UNRESOLVED
    assert relay._router.resolved_week() is None
    # a failed lookup is retried on the next question, never memoised as "no week"
    assert relay._router.resolved_week() is None
    assert len(calls) == 3
    assert set(_map_rows()) == {UNRESOLVED}


# --- A7 --------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a7_homework_reuses_until_twelve_hours_idle_then_rotates(scope_db):
    """A7: homework keeps one conversation for 12h of silence, then starts over —
    the old row is replaced in the same transaction, never duplicated."""
    relay, _ = _relay()
    await _run_turn(relay, _turn(), session=SESSION_HOME)

    _set_last_turn(HOMEWORK, hours_ago=11 + 59 / 60)
    still_here, _ = _relay()
    scope, rotated = await _run_turn(still_here, _turn(), session=SESSION_HOME)
    assert (scope, rotated) == (HOMEWORK, False)
    assert still_here._load_mapping(HOMEWORK) == SESSION_HOME

    created_before = _map_rows()[HOMEWORK]["created_at"]
    _set_last_turn(HOMEWORK, hours_ago=12 + 1 / 60)
    rotated_relay, _ = _relay()
    scope, rotated = await _run_turn(rotated_relay, _turn(), session="unified_home_002")

    assert (scope, rotated) == (HOMEWORK, True)
    rows = _map_rows()
    assert len(rows) == 1
    assert rows[HOMEWORK]["engine_session"] == "unified_home_002"
    # rotation is a delete+insert, so `created_at` belongs to the new conversation
    assert rows[HOMEWORK]["created_at"] >= created_before


@pytest.mark.asyncio
@pytest.mark.parametrize("scope_name", [WK03, UNRESOLVED])
async def test_a7_curriculum_scopes_never_rotate_on_idle(scope_db, scope_name):
    """A7: only homework rotates — a curriculum week and the holding scope keep
    their engine session however long the child has been away."""
    if scope_name == UNRESOLVED:
        relay, _ = _relay(badge=_badge("none", None))
        session = SESSION_HOLD
    else:
        relay, _ = _relay(badge=_badge("active", 3))
        session = SESSION_WK03
    await _run_turn(relay, _turn(dibi_mode="curriculum"), session=session)

    _set_last_turn(scope_name, hours_ago=40)
    later, _ = _relay(badge=_badge("none", None) if scope_name == UNRESOLVED else _badge("active", 3))
    scope, rotated = await _run_turn(
        later, _turn(dibi_mode="curriculum"), session=session
    )

    assert (scope, rotated) == (scope_name, False)
    assert later._load_mapping(scope_name) == session


@pytest.mark.asyncio
async def test_a7_rotation_strips_the_stale_session_from_the_frame(scope_db):
    """A7: a rotating turn cannot carry the old session upstream, or the engine
    would hand back the same conversation and the rotation would be a no-op."""
    relay, _ = _relay()
    relay._save_mapping(SESSION_HOME, HOMEWORK)
    raw = json.dumps(
        {"type": "message", "content": "teach me fractions", "session_id": SESSION_HOME}
    )

    reused = json.loads(relay._restamp_session(raw, HOMEWORK))
    fresh = json.loads(relay._restamp_session(raw, HOMEWORK, force_new=True))

    assert reused["session_id"] == SESSION_HOME
    assert "session_id" not in fresh


# --- A8 --------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a8_week_change_opens_a_new_scope_and_keeps_the_old_row(scope_db):
    """A8: week 03 → 04 is a new conversation; week 03's row survives so a child
    who revisits it resumes rather than restarts."""
    wk3_relay, _ = _relay(badge=_badge("active", 3))
    await _run_turn(wk3_relay, _turn(dibi_mode="curriculum"), session=SESSION_WK03)

    wk4_relay, _ = _relay(badge=_badge("active", 4))
    scope, rotated = await _run_turn(
        wk4_relay, _turn(dibi_mode="curriculum"), session=SESSION_WK04
    )

    assert (scope, rotated) == (WK04, False)
    rows = _map_rows()
    assert rows[WK03]["engine_session"] == SESSION_WK03
    assert rows[WK04]["engine_session"] == SESSION_WK04


# --- A9 --------------------------------------------------------------------
def test_a9_migration_is_safe_to_run_twice(scope_db):
    """A9: the phase9 migration is idempotent and produces exactly the schema
    ensure_schema() builds — a second run is a no-op."""
    expected = _schema_shape()
    conn = sqlite3.connect(scope_db)
    try:
        conn.execute("DROP TABLE student_chat_scope_map")
        conn.commit()
    finally:
        conn.close()

    auth_db.apply_chat_scope_map_migration()
    first = _schema_shape()
    auth_db.apply_chat_scope_map_migration()

    assert first == expected
    assert _schema_shape() == first
    assert [name for name, _type, _null, _pk in first[0]] == [
        "student_id",
        "scope",
        "engine_session",
        "created_at",
        "updated_at",
        "last_turn_at",
    ]
    assert [pk for *_rest, pk in first[0]] == [1, 2, 0, 0, 0, 0]
    assert first[1] == [
        "idx_chat_scope_map_last_turn",
        "idx_chat_scope_map_updated",
        "sqlite_autoindex_student_chat_scope_map_1",
    ]


# --- A10 -------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "flag",
    ["Curriculum", "curriculum ", " curriculum", "curriculm", "", "homework", 7, None],
    ids=[
        "capitalised",
        "trailing-space",
        "leading-space",
        "misspelt",
        "empty",
        "other-mode",
        "non-string",
        "null",
    ],
)
async def test_a10_only_the_exact_flag_value_enters_curriculum(scope_db, flag):
    """A10: the flag is an exact enum match. Anything else is homework — never a
    guess at what the client meant."""
    relay, _ = _relay(badge=_badge("active", 3))

    scope, _ = await _run_turn(relay, _turn(dibi_mode=flag), session=SESSION_HOME)

    assert scope == HOMEWORK
    assert set(_map_rows()) == {HOMEWORK}


@pytest.mark.asyncio
async def test_a10_the_exact_flag_still_routes(scope_db):
    """A10 (control): the one accepted value does reach the curriculum scope."""
    relay, _ = _relay(badge=_badge("active", 3))

    scope, _ = await _run_turn(
        relay, _turn(dibi_mode="curriculum"), session=SESSION_WK03
    )

    assert scope == WK03


# --- A11 -------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a11_holding_scope_is_neither_reused_nor_deleted(scope_db):
    """A11: `curriculum:unresolved` holds a conversation only while the week is
    unknown. It is never promoted into a real week and never cleaned up, so a
    second failure lands on the same single row."""
    hidden_relay, _ = _relay(badge=_badge("none", None))
    assert (
        await _run_turn(hidden_relay, _turn(dibi_mode="curriculum"), session=SESSION_HOLD)
    )[0] == UNRESOLVED

    active_relay, _ = _relay(badge=_badge("active", 3))
    assert (
        await _run_turn(active_relay, _turn(dibi_mode="curriculum"), session=SESSION_WK03)
    )[0] == WK03
    rows = _map_rows()
    assert rows[UNRESOLVED]["engine_session"] == SESSION_HOLD
    assert rows[WK03]["engine_session"] == SESSION_WK03

    hidden_again, _ = _relay(badge=_badge("none", None))
    assert (
        await _run_turn(hidden_again, _turn(dibi_mode="curriculum"), session=SESSION_HOLD)
    )[0] == UNRESOLVED
    rows = _map_rows()
    assert set(rows) == {UNRESOLVED, WK03}
    assert rows[UNRESOLVED]["engine_session"] == SESSION_HOLD


# --- A12 -------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a12_persona_and_scope_share_one_week_lookup(scope_db):
    """A12: the week is read once per connection and both the persona slug and
    the scope come from that single read, so a week advance mid-turn cannot
    pair a week-02 persona with a week-03 conversation."""
    def changing(call: int):
        # the child was promoted to week 3 after this connection's first read
        return _badge("active", 2) if call == 1 else _badge("active", 3)

    relay, calls = _relay(badge=changing)
    raw = _turn(dibi_mode="curriculum")

    injected = json.loads(
        ws_chat_mod._inject_persona(raw, BAND_PERSONA, router=relay._router)
    )
    scope, _ = relay._scope_for_frame(raw)

    assert calls == [STUDENT_ID]
    assert scope == "curriculum:wk02"
    assert relay._router.last_route["slug"] == "dibi-curriculum-p4-p6-wk02"
    assert injected["language"] == "en"


@pytest.mark.asyncio
async def test_a12_badge_is_read_once_per_connection(scope_db):
    """A12: repeated turns on one connection never re-read the badge."""
    relay, calls = _relay(badge=_badge("active", 3))

    for index in range(3):
        relay._router.reset_route()
        relay._scope_for_frame(_turn(dibi_mode="curriculum", message_id=f"m-{index}"))

    assert len(calls) == 1


# --- A13 -------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a13_last_turn_at_advances_when_a_turn_completes(scope_db):
    """A13: a finished turn is activity; an aborted one writes nothing.

    The aborted case is the G-02 red line (PR-4): the self-heal's supersede and
    a closing tab must not sweep relay state, so they leave `last_turn_at`
    alone.
    """
    relay, _ = _relay()
    await _run_turn(relay, _turn(), session=SESSION_HOME)

    stale = _set_last_turn(HOMEWORK, hours_ago=6)
    relay._finish_turn(relay_audit.STATUS_COMPLETED)
    assert _last_turn(HOMEWORK) > stale

    aborted_at = _set_last_turn(HOMEWORK, hours_ago=5)
    aborting_relay, _ = _relay()
    await aborting_relay._start_turn(_turn(), scope=HOMEWORK)
    aborting_relay._finish_turn(relay_audit.STATUS_ABORTED, "client_closed")
    assert _last_turn(HOMEWORK) == aborted_at


@pytest.mark.asyncio
async def test_a13_greeting_is_not_activity(scope_db):
    """A13: a greeting opens no turn, so it must not keep a stale conversation
    alive past the rotation cap."""
    relay, _ = _relay()
    relay._save_mapping(SESSION_HOME, HOMEWORK)
    stale = _set_last_turn(HOMEWORK, hours_ago=13)

    await relay._on_client_frame(
        json.dumps(
            {"type": "message", "content": "hello", "message_id": "m-greeting-a13"}
        )
    )

    assert _last_turn(HOMEWORK) == stale
    assert relay._turn is None


@pytest.mark.asyncio
async def test_a13_missing_row_is_a_no_op(scope_db):
    """A13: a turn in a scope with no row (already expired, or never saved)
    still ends cleanly."""
    relay, _ = _relay()
    await relay._start_turn(_turn(), scope="curriculum:wk07")

    relay._finish_turn(relay_audit.STATUS_COMPLETED)

    assert _map_rows() == {}


# --- A14 -------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a14_turn_end_detail_is_bounded_json_without_pii(scope_db):
    """A14: the audit row answers which scope / persona / language / rotation a
    turn used, and carries no id, name or address."""
    relay, _ = _relay(badge=_badge("active", 3))
    raw = _turn(dibi_mode="curriculum")
    injected = ws_chat_mod._inject_persona(raw, BAND_PERSONA, router=relay._router)
    scope, _ = relay._scope_for_frame(raw)
    await relay._start_turn(injected, scope=scope)

    relay._finish_turn(relay_audit.STATUS_COMPLETED, detail="client_closed")

    row = relay_audit.rows(event=relay_audit.EVENT_TURN_END)[0]
    detail = json.loads(row["detail"])
    assert detail == {
        "scope": WK03,
        "persona": "dibi-curriculum-p4-p6-wk03",
        "language": "en",
        "rotated": False,
        "reason": "client_closed",
    }
    assert STUDENT_ID not in row["detail"]
    assert STUDENT_MASK not in row["detail"]


def test_a14_runaway_values_are_capped_never_raised():
    """A14: the detail is capped at GO-22's 200 characters and stays parsable —
    the optional free text is the first thing dropped, never the JSON."""
    turn = ws_chat_mod._TurnInFlight(
        raw_frame="{}",
        language="en",
        student_mask=STUDENT_MASK,
        scope=HOMEWORK,
        persona="x" * 400,
        rotated=True,
    )

    capped = ws_chat_mod._turn_end_detail(turn, "y" * 400)

    assert len(capped) <= 200
    parsed = json.loads(capped)
    assert parsed["scope"] == HOMEWORK
    assert parsed["rotated"] is True
    assert len(parsed["persona"]) < 400
    assert "reason" not in parsed


def test_a14_a_short_reason_still_rides_along():
    """A14: when it fits, the end reason is kept — that is the whole point of
    the field for post-incident reading."""
    turn = ws_chat_mod._TurnInFlight(
        raw_frame="{}",
        language="zh-hk",
        student_mask=STUDENT_MASK,
        scope=HOMEWORK,
        persona=BAND_PERSONA,
    )

    parsed = json.loads(ws_chat_mod._turn_end_detail(turn, "superseded_by_new_turn"))

    assert parsed["reason"] == "superseded_by_new_turn"
    assert parsed["rotated"] is False


# --- A16 -------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "frame_language,expected",
    [("en", "en"), ("zh-hk", "zh-hk"), ("zh-cn", "zh-cn")],
)
@pytest.mark.parametrize("profile_language", ["zh-cn", "zh-hk", "en"])
async def test_a16_greeting_answers_in_the_frame_language(
    scope_db, frame_language, expected, profile_language
):
    """A16 (amendment 5): the greeting follows the conversation the child is
    actually in — `hello` is answered in English inside an English curriculum
    turn even when their profile says zh-cn."""
    relay, _ = _relay(language=profile_language)

    await relay._on_client_frame(
        json.dumps(
            {
                "type": "message",
                "content": "hello",
                "message_id": f"m-a16-{frame_language}-{profile_language}",
                "language": frame_language,
            }
        )
    )

    forwarded = [json.loads(raw) for raw in relay.ws.str_frames]
    content = [frame["content"] for frame in forwarded if frame.get("type") == "content"]
    assert content == [ws_chat_mod._GREETING_REPLIES[expected]]
    assert forwarded[-1] == {"type": "done"}
    # a greeting still opens no turn and writes no map row
    assert relay._turn is None
    assert _map_rows() == {}


@pytest.mark.asyncio
async def test_a16_greeting_falls_back_to_profile_language_without_a_frame_language(
    scope_db,
):
    """A16: with no language on the frame there is nothing better than the
    profile, so that path stays as it was."""
    relay, _ = _relay(language="zh-cn")

    await relay._on_client_frame(
        json.dumps(
            {"type": "message", "content": "hello", "message_id": "m-a16-no-lang"}
        )
    )

    forwarded = [json.loads(raw) for raw in relay.ws.str_frames]
    assert forwarded[0]["content"] == ws_chat_mod._GREETING_REPLIES["zh-cn"]

# ---------------------------------------------------------------------------
# GO-22 Part A addendum (review round 1) — two fixes, on top of 760b6fa
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content,frame_language",
    [
        ("hello", "zh-hk"),
        ("hello", "zh-cn"),
        ("hello", "en"),
        ("你好", "zh-cn"),
        ("你好", "zh-hk"),
        ("哈囉", "zh-hk"),
    ],
)
async def test_a17_course_frame_greets_in_english_whatever_the_frame_language(
    scope_db, content, frame_language
):
    """A bare greeting in a curriculum frame is answered in English.

    The frame may carry any language (and the profile another one): "My AI
    Course" is English-only, so the fixed reply is the English one. The greeting
    is still *recognised* in the language the child typed, so 你好 in the course
    chat is greeted rather than forwarded to the engine.
    """
    ws_chat_mod._STICKY_SCOPE.clear()
    relay, _calls = _relay(language="zh-cn")

    await relay._on_client_frame(
        json.dumps(
            {
                "type": "message",
                "content": content,
                "message_id": f"m-a17-course-{frame_language}-{content}",
                "language": frame_language,
                "dibi_mode": "curriculum",
            }
        )
    )

    forwarded = [json.loads(raw) for raw in relay.ws.str_frames]
    assert forwarded[0]["content"] == ws_chat_mod._GREETING_REPLIES["en"]
    # a greeting still never opens a turn and never touches the map
    assert relay._turn is None
    assert _map_rows() == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "frame_language,reply_language",
    [("zh-hk", "zh-hk"), ("zh-cn", "zh-cn"), ("en", "en")],
)
async def test_a17_homework_frame_keeps_the_frame_language(
    scope_db, frame_language, reply_language
):
    """Homework is unchanged: the fixed greeting follows the frame language."""
    ws_chat_mod._STICKY_SCOPE.clear()
    relay, _calls = _relay(language="zh-hk")

    await relay._on_client_frame(
        json.dumps(
            {
                "type": "message",
                "content": "hello",
                "message_id": f"m-a17-home-{frame_language}",
                "language": frame_language,
            }
        )
    )

    forwarded = [json.loads(raw) for raw in relay.ws.str_frames]
    assert forwarded[0]["content"] == ws_chat_mod._GREETING_REPLIES[
        reply_language
    ]


@pytest.mark.asyncio
async def test_a17_a_refresh_resumes_the_course_scope(scope_db):
    """The last scope is remembered per student, so a new socket resumes it."""
    ws_chat_mod._STICKY_SCOPE.clear()
    relay, _calls = _relay()
    scope, _rotated = await _run_turn(
        relay, _turn(dibi_mode="curriculum"), session=SESSION_WK03
    )
    assert scope == WK03

    # a refresh dials a brand-new connection: nothing is carried over in memory
    refreshed, _calls2 = _relay()
    assert not hasattr(refreshed, "_sticky_scope")  # state is not per-socket
    scope, rotated = refreshed._scope_for_frame(
        json.dumps({"type": "subscribe_session", "session_id": SESSION_WK03})
    )
    assert scope == WK03
    assert rotated is False


@pytest.mark.asyncio
async def test_a17_a_new_turn_never_reads_the_sticky_scope(scope_db):
    """Sticky state serves non-turn frames only — a new turn uses its own flag."""
    ws_chat_mod._STICKY_SCOPE.clear()
    relay, _calls = _relay()
    await _run_turn(
        relay, _turn(dibi_mode="curriculum"), session=SESSION_WK03
    )

    refreshed, _calls2 = _relay()
    scope, _rotated = await _run_turn(
        refreshed, _turn(message_id="m-a17-home"), session=SESSION_HOME
    )
    assert scope == HOMEWORK


@pytest.mark.asyncio
async def test_a17_sticky_scope_expires_after_ten_minutes(scope_db):
    """A stale week must not outlive the refresh window it exists for."""
    ws_chat_mod._STICKY_SCOPE.clear()
    relay, _calls = _relay()
    await _run_turn(
        relay, _turn(dibi_mode="curriculum"), session=SESSION_WK03
    )
    assert ws_chat_mod._sticky_scope_get(STUDENT_ID) == WK03

    ws_chat_mod._STICKY_SCOPE[STUDENT_ID] = (
        WK03,
        ws_chat_mod.time.monotonic() - 1.0,
    )
    assert ws_chat_mod._sticky_scope_get(STUDENT_ID) is None
    assert STUDENT_ID not in ws_chat_mod._STICKY_SCOPE

    refreshed, _calls2 = _relay()
    scope, _rotated = refreshed._scope_for_frame(
        json.dumps({"type": "subscribe_session", "session_id": SESSION_WK03})
    )
    assert scope == HOMEWORK


@pytest.mark.asyncio
async def test_a17_no_active_course_is_cached_and_re_read_by_a_new_connection(
    scope_db,
):
    """A failed route is cached for the connection; the next one sees the week.

    While no course is active the router answers "no week" for every turn of
    that connection on one badge read, and the holding scope is used. Once the
    course goes active a *new* connection must pick the week up — the cache may
    never outlive the connection that filled it.
    """
    ws_chat_mod._STICKY_SCOPE.clear()

    idle, idle_calls = _relay(badge=lambda _n: _badge("none", None))
    scope, _rotated = await _run_turn(
        idle, _turn(dibi_mode="curriculum"), session=SESSION_HOLD
    )
    assert scope == UNRESOLVED
    scope, _rotated = await _run_turn(
        idle, _turn(message_id="m-a17-idle-2", dibi_mode="curriculum"),
        session=SESSION_HOLD,
    )
    assert scope == UNRESOLVED
    assert len(idle_calls) == 1  # one badge read, cached for the connection

    active, active_calls = _relay(badge=lambda _n: _badge("active", 4))
    scope, _rotated = await _run_turn(
        active, _turn(message_id="m-a17-active", dibi_mode="curriculum"),
        session=SESSION_WK04,
    )
    assert scope == WK04
    assert len(active_calls) == 1
    assert _map_rows()[WK04]["engine_session"] == SESSION_WK04
