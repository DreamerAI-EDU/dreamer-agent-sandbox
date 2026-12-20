"""W3-A — WS chat handshake gate tests (work instruction v1.0 §3/§5).

Negative gates (each rejects at the HTTP layer BEFORE upgrade, with a
WARNING audit trail):
    1. no session cookie                -> 401 (auth)
    2. expired session cookie           -> 401 (auth)
    3. teacher-role session             -> 403 (role; Q4 teacher-refusal)
    4. parent A opening parent B's
       student (full-id cross account)  -> 403 (ownership)
    5. student pending (teacher has not
       confirmed the class binding)     -> 403 (class_confirmed)
    6. chat consent withdrawn          -> 403 (consent)
       (W6 PR-C2: consent decoupled — the gate hangs off chat_consent;
       a media_consent withdrawal no longer stops AI chat)
Positive:
    7. confirmed student -> upgrade OK, frames relay bidirectionally to
       the (mock) DeepTutor upstream and close cleanly.

The upstream is conftest's mock_deeptutor_server, wired via a
monkeypatched _upstream_ws_url so no real DeepTutor is needed here.
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid

import aiohttp
import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("PYTHONPATH", REPO_ROOT)

from auth import classes as classes_mod  # noqa: E402
from auth import consent as consent_mod  # noqa: E402
from auth import db as auth_db  # noqa: E402
from auth import relay_audit as relay_audit_mod  # noqa: E402
from auth import security as auth_security  # noqa: E402
from auth import students as students_mod  # noqa: E402
from auth import ws_chat as ws_chat_mod  # noqa: E402
from auth.api import build_app  # noqa: E402

MEDIA_VERSION = consent_mod.get_doc_config("media_consent")["current_version"]
CHAT_VERSION = consent_mod.get_doc_config("chat_consent")["current_version"]


def _now_iso() -> str:
    import datetime

    return (
        datetime.datetime.now(datetime.timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _turn_end_detail(row) -> dict:
    """GO-22 §3.9: `turn_end` detail is bounded JSON, not a bare reason word.

    The row answers what the turn actually ran as (scope / persona / language /
    rotated) plus the optional `reason` that ended it, so every assertion about
    *why* a turn ended reads `["reason"]` instead of comparing the whole field.
    """
    return json.loads(row["detail"])


def _future_iso(**delta: int) -> str:
    import datetime

    return (
        datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(**delta)
    ).isoformat().replace("+00:00", "Z")


def _db_path() -> str:
    return os.environ["DREAMER_DB_PATH"]


def _audit_events(tmp_path):
    audit_file = tmp_path / "audit_log.jsonl"
    if not audit_file.exists():
        return []
    return [
        json.loads(line)
        for line in audit_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


# ---------------------------------------------------------------------------
# Fixtures & data builders (direct DB — same pattern as test_students.py)
# ---------------------------------------------------------------------------

@pytest_asyncio.fixture
async def client(tmp_path, monkeypatch):
    """Fresh app + fresh SQLite DB + isolated audit log per test."""
    monkeypatch.setenv("DREAMER_DB_PATH", str(tmp_path / "auth_test.db"))
    monkeypatch.setattr(
        consent_mod, "AUDIT_LOG_PATH", str(tmp_path / "audit_log.jsonl")
    )
    app = build_app()
    async with TestClient(TestServer(app)) as c:
        yield c


@pytest_asyncio.fixture
async def mock_upstream(mock_deeptutor_server, monkeypatch):
    """Point ws_chat._upstream_ws_url at conftest's mock DeepTutor."""
    host, port, controller = mock_deeptutor_server
    controller.sequence = [
        {"type": "session", "session_id": "unified_test_001", "seq": 0},
        {"type": "stage", "stage": "thinking", "seq": 1,
         "session_id": "unified_test_001"},
        {"type": "content", "content": "你好！", "seq": 2,
         "session_id": "unified_test_001"},
        {"type": "result", "session_id": "unified_test_001",
         "cost_summary": {"total": 0.01}, "seq": 3},
    ]
    controller.auto_done = True
    monkeypatch.setattr(
        ws_chat_mod,
        "_upstream_ws_url",
        lambda: f"ws://{host}:{port}/api/v1/ws",
    )
    return controller


def _new_user(*, role: str = "parent") -> str:
    uid = str(uuid.uuid4())
    auth_db.create_user(
        user_id=uid,
        email=f"{uid[:12]}@test.local",
        password_hash=auth_security.hash_password("test-pass-0001"),
        role=role,
        email_verified=True,
    )
    return uid


def _new_session(user_id: str, *, expires_days: int = 1) -> str:
    sid = str(uuid.uuid4())
    auth_db.create_session(
        session_id=sid,
        user_id=user_id,
        expires_at=_future_iso(days=expires_days),
    )
    return sid


def _new_class(teacher_id: str) -> str:
    return classes_mod.create_class(teacher_id=teacher_id, name="Test Class")


def _new_student(parent_id: str, teacher_id: str) -> str:
    return students_mod.create_student(
        first_name="小明",
        age_band="P1-P3",
        lang_code="zh-hk",
        pin_hash=students_mod.hash_pin("1357"),
        parent_id=parent_id,
        teacher_id=teacher_id,
    )


def _link_student_class(class_id: str, student_id: str, status: str) -> None:
    conn = sqlite3.connect(_db_path())
    try:
        conn.execute(
            "INSERT INTO class_students (class_id, student_id, status,"
            " created_at) VALUES (?, ?, ?, ?)",
            (class_id, student_id, status, _now_iso()),
        )
        conn.commit()
    finally:
        conn.close()


def _confirmed_trio():
    """Return (parent_session, student_id) with a fully approved student."""
    parent_id = _new_user(role="parent")
    teacher_id = _new_user(role="teacher")
    class_id = _new_class(teacher_id)
    student_id = _new_student(parent_id, teacher_id)
    _link_student_class(class_id, student_id, "confirmed")
    return _new_session(parent_id), student_id

def _confirmed_trio_full():
    """Return (parent_id, parent_session, student_id) fully approved."""
    parent_id = _new_user(role="parent")
    teacher_id = _new_user(role="teacher")
    class_id = _new_class(teacher_id)
    student_id = _new_student(parent_id, teacher_id)
    _link_student_class(class_id, student_id, "confirmed")
    return parent_id, _new_session(parent_id), student_id


# ---------------------------------------------------------------------------
# Negative gates — reject before upgrade
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_no_session_rejected(client, tmp_path):
    """No auth_session cookie -> 401 (auth gate)."""
    with pytest.raises(aiohttp.WSServerHandshakeError) as ei:
        await client.ws_connect("/api/ws/chat?student=abcdef12")
    assert ei.value.status == 401


@pytest.mark.asyncio
async def test_expired_session_rejected(client, tmp_path):
    """Expired session cookie -> 401 (auth gate)."""
    parent_id = _new_user(role="parent")
    expired = _new_session(parent_id, expires_days=-1)
    with pytest.raises(aiohttp.WSServerHandshakeError) as ei:
        await client.ws_connect(
            "/api/ws/chat?student=abcdef12",
            headers={"Cookie": f"auth_session={expired}"},
        )
    assert ei.value.status == 401


@pytest.mark.asyncio
async def test_teacher_session_rejected(client, tmp_path):
    """Teacher-role session -> 403 (role gate; Q4)."""
    teacher_id = _new_user(role="teacher")
    session = _new_session(teacher_id)
    with pytest.raises(aiohttp.WSServerHandshakeError) as ei:
        await client.ws_connect(
            "/api/ws/chat?student=abcdef12",
            headers={"Cookie": f"auth_session={session}"},
        )
    assert ei.value.status == 403
    assert any(
        e["event"] == "ws_chat_rejected" for e in _audit_events(tmp_path)
    )


@pytest.mark.asyncio
async def test_cross_account_student_rejected(client, tmp_path):
    """Parent A's session opening parent B's student -> 403 (ownership)."""
    _, student_id = _confirmed_trio()
    other_parent = _new_user(role="parent")
    session = _new_session(other_parent)

    # Full id straight through resolve; ownership check must reject.
    with pytest.raises(aiohttp.WSServerHandshakeError) as ei:
        await client.ws_connect(
            f"/api/ws/chat?student={student_id}",
            headers={"Cookie": f"auth_session={session}"},
        )
    assert ei.value.status == 403

    # Masked prefix of a foreign student resolves to nothing (same 403).
    with pytest.raises(aiohttp.WSServerHandshakeError) as ei2:
        await client.ws_connect(
            f"/api/ws/chat?student={student_id[:8]}",
            headers={"Cookie": f"auth_session={session}"},
        )
    assert ei2.value.status == 403
    assert any(
        e["event"] == "ws_chat_rejected" for e in _audit_events(tmp_path)
    )


@pytest.mark.asyncio
async def test_pending_student_rejected(client, tmp_path):
    """Class binding pending (no confirmed class) -> 403 (class gate)."""
    parent_id = _new_user(role="parent")
    teacher_id = _new_user(role="teacher")
    class_id = _new_class(teacher_id)
    student_id = _new_student(parent_id, teacher_id)
    _link_student_class(class_id, student_id, "pending")
    session = _new_session(parent_id)

    with pytest.raises(aiohttp.WSServerHandshakeError) as ei:
        await client.ws_connect(
            f"/api/ws/chat?student={student_id[:8]}",
            headers={"Cookie": f"auth_session={session}"},
        )
    assert ei.value.status == 403


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_required_unsigned_chat_consent_rejected(client, tmp_path, monkeypatch):
    """Default-deny flip (required: true): unsigned student -> 403.

    PR-D: when chat_consent is required, the gate needs a current-version
    agreed row -- no row at all must refuse (not only explicit withdrawal).
    Simulated by monkeypatching get_doc_config to flip required while the
    real config yaml still says required: false (safe by default).
    """
    parent_id, session, student_id = _confirmed_trio_full()
    _orig_get_doc = consent_mod.get_doc_config

    def _flip_required(doc_type):
        cfg = _orig_get_doc(doc_type)
        return {**cfg, "required": True} if doc_type == "chat_consent" else cfg

    monkeypatch.setattr(consent_mod, "get_doc_config", _flip_required)
    with pytest.raises(aiohttp.WSServerHandshakeError) as ei:
        await client.ws_connect(
            f"/api/ws/chat?student={student_id[:8]}",
            headers={"Cookie": f"auth_session={session}"},
        )
    assert ei.value.status == 403


@pytest.mark.asyncio
async def test_required_agreed_chat_consent_allowed(
    client, mock_upstream, monkeypatch
):
    """Default-deny flip: an agreed current-version row still opens chat.

    Guards against the flip regressing students who already signed.
    """
    parent_id, session, student_id = _confirmed_trio_full()
    consent_mod.insert_consent_row(
        user_id=parent_id,
        doc_type="chat_consent",
        doc_version=CHAT_VERSION,
        action="agreed",
        student_id=student_id,
        ip=None,
        user_agent=None,
    )
    _orig_get_doc = consent_mod.get_doc_config

    def _flip_required(doc_type):
        cfg = _orig_get_doc(doc_type)
        return {**cfg, "required": True} if doc_type == "chat_consent" else cfg

    monkeypatch.setattr(consent_mod, "get_doc_config", _flip_required)
    await _assert_upgrade_ok(client, mock_upstream, session, student_id)


@pytest.mark.asyncio
async def test_withdrawn_chat_consent_rejected(client, tmp_path):
    """Latest chat_consent row withdrawn -> 403 (consent gate)."""
    parent_id = _new_user(role="parent")
    teacher_id = _new_user(role="teacher")
    class_id = _new_class(teacher_id)
    student_id = _new_student(parent_id, teacher_id)
    _link_student_class(class_id, student_id, "confirmed")
    session = _new_session(parent_id)

    consent_mod.insert_consent_row(
        user_id=parent_id,
        doc_type="chat_consent",
        doc_version=CHAT_VERSION,
        action="agreed",
        student_id=student_id,
    )
    consent_mod.insert_consent_row(
        user_id=parent_id,
        doc_type="chat_consent",
        doc_version=CHAT_VERSION,
        action="withdrawn",
        student_id=student_id,
    )

    with pytest.raises(aiohttp.WSServerHandshakeError) as ei:
        await client.ws_connect(
            f"/api/ws/chat?student={student_id[:8]}",
            headers={"Cookie": f"auth_session={session}"},
        )
    assert ei.value.status == 403
    assert any(
        e["event"] == "ws_chat_rejected" for e in _audit_events(tmp_path)
    )


@pytest.mark.asyncio
async def test_both_withdrawn_rejected(client, tmp_path):
    """Media withdrawn AND chat withdrawn -> 403 (chat gate decides)."""
    parent_id = _new_user(role="parent")
    teacher_id = _new_user(role="teacher")
    class_id = _new_class(teacher_id)
    student_id = _new_student(parent_id, teacher_id)
    _link_student_class(class_id, student_id, "confirmed")
    session = _new_session(parent_id)

    for doc_type, version in (
        ("media_consent", MEDIA_VERSION),
        ("chat_consent", CHAT_VERSION),
    ):
        consent_mod.insert_consent_row(
            user_id=parent_id,
            doc_type=doc_type,
            doc_version=version,
            action="agreed",
            student_id=student_id,
        )
        consent_mod.insert_consent_row(
            user_id=parent_id,
            doc_type=doc_type,
            doc_version=version,
            action="withdrawn",
            student_id=student_id,
        )

    with pytest.raises(aiohttp.WSServerHandshakeError) as ei:
        await client.ws_connect(
            f"/api/ws/chat?student={student_id[:8]}",
            headers={"Cookie": f"auth_session={session}"},
        )
    assert ei.value.status == 403


@pytest.mark.asyncio
async def test_chat_withdrawn_media_agreed_rejected(client, tmp_path):
    """Chat withdrawn while media agreed -> 403 (withdraw chat stops chat)."""
    parent_id = _new_user(role="parent")
    teacher_id = _new_user(role="teacher")
    class_id = _new_class(teacher_id)
    student_id = _new_student(parent_id, teacher_id)
    _link_student_class(class_id, student_id, "confirmed")
    session = _new_session(parent_id)

    consent_mod.insert_consent_row(
        user_id=parent_id,
        doc_type="media_consent",
        doc_version=MEDIA_VERSION,
        action="agreed",
        student_id=student_id,
    )
    consent_mod.insert_consent_row(
        user_id=parent_id,
        doc_type="chat_consent",
        doc_version=CHAT_VERSION,
        action="agreed",
        student_id=student_id,
    )
    consent_mod.insert_consent_row(
        user_id=parent_id,
        doc_type="chat_consent",
        doc_version=CHAT_VERSION,
        action="withdrawn",
        student_id=student_id,
    )

    with pytest.raises(aiohttp.WSServerHandshakeError) as ei:
        await client.ws_connect(
            f"/api/ws/chat?student={student_id[:8]}",
            headers={"Cookie": f"auth_session={session}"},
        )
    assert ei.value.status == 403


# ---------------------------------------------------------------------------
# Decoupled positive — media state must never stop chat (W6 PR-C2 core)
# ---------------------------------------------------------------------------

async def _assert_upgrade_ok(client, mock_upstream, session, student_id):
    """Handshake passes and frames relay through the mock DeepTutor."""
    ws = await client.ws_connect(
        f"/api/ws/chat?student={student_id[:8]}",
        headers={"Cookie": f"auth_session={session}"},
    )
    assert ws is not None

    await ws.send_json(
        {"type": "message", "capability": "chat", "message": "我想學數學"}
    )

    events = []
    for _ in range(5):  # 4 programmed events + auto_done
        msg = await ws.receive()
        assert msg.type == aiohttp.WSMsgType.TEXT, msg
        events.append(json.loads(msg.data))
    assert [e["type"] for e in events] == [
        "session", "stage", "content", "result", "done",
    ]
    assert events[0]["session_id"] == "unified_test_001"

    await ws.close()
    assert mock_upstream.received
    assert mock_upstream.received[0]["message"] == "我想學數學"


@pytest.mark.asyncio
async def test_media_withdrawn_chat_unsigned_denied(client, tmp_path):
    """Media withdrawn + chat unsigned -> 403 by default-deny (PR-D).

    Decoupling survives: the refusal is caused by the UNSIGNED chat
    consent (required:true now), NOT by the media withdrawal. With a chat
    agreed row the same media-withdrawn student opens (see the next test).
    """
    session, student_id = _confirmed_trio()
    parent_id = auth_db.get_session_user(session)["id"]

    consent_mod.insert_consent_row(
        user_id=parent_id,
        doc_type="media_consent",
        doc_version=MEDIA_VERSION,
        action="agreed",
        student_id=student_id,
    )
    consent_mod.insert_consent_row(
        user_id=parent_id,
        doc_type="media_consent",
        doc_version=MEDIA_VERSION,
        action="withdrawn",
        student_id=student_id,
    )

    with pytest.raises(aiohttp.WSServerHandshakeError) as ei:
        await client.ws_connect(
            f"/api/ws/chat?student={student_id[:8]}",
            headers={"Cookie": f"auth_session={session}"},
        )
    assert ei.value.status == 403
    assert any(
        e["event"] == "ws_chat_rejected" for e in _audit_events(tmp_path)
    )


@pytest.mark.asyncio
async def test_media_agreed_chat_unsigned_denied(client, tmp_path):
    """Media agreed, chat unsigned -> 403 (PR-D default-deny).

    Since the registry flip, a missing chat_consent row is NOT treated as
    'not withdrawn, proceed'; it is treated as 'not agreed, deny'. This is
    the enforcement the registration UI (required checkbox) pairs with.
    """
    session, student_id = _confirmed_trio()
    parent_id = auth_db.get_session_user(session)["id"]

    consent_mod.insert_consent_row(
        user_id=parent_id,
        doc_type="media_consent",
        doc_version=MEDIA_VERSION,
        action="agreed",
        student_id=student_id,
    )

    with pytest.raises(aiohttp.WSServerHandshakeError) as ei:
        await client.ws_connect(
            f"/api/ws/chat?student={student_id[:8]}",
            headers={"Cookie": f"auth_session={session}"},
        )
    assert ei.value.status == 403
    assert any(
        e["event"] == "ws_chat_rejected" for e in _audit_events(tmp_path)
    )


@pytest.mark.asyncio
async def test_media_withdrawn_chat_agreed_opens(client, mock_upstream):
    """Media withdrawn but chat agreed -> chat opens (flags independent)."""
    session, student_id = _confirmed_trio()
    parent_id = auth_db.get_session_user(session)["id"]

    for doc_type, version, action in (
        ("media_consent", MEDIA_VERSION, "agreed"),
        ("media_consent", MEDIA_VERSION, "withdrawn"),
        ("chat_consent", CHAT_VERSION, "agreed"),
    ):
        consent_mod.insert_consent_row(
            user_id=parent_id,
            doc_type=doc_type,
            doc_version=version,
            action=action,
            student_id=student_id,
        )

    await _assert_upgrade_ok(client, mock_upstream, session, student_id)


# ---------------------------------------------------------------------------
# Positive — confirmed student relays to (mock) DeepTutor
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_confirmed_student_upgrades_and_relays(client, mock_upstream):
    """Full happy path: gate passes, relay echoes the mock sequence.

    PR-D default-deny: a brand-new student needs a current chat_consent
    agreed row (the registration required checkbox writes it) before the
    handshake proceeds; media rows are irrelevant to this gate.
    """
    session, student_id = _confirmed_trio()
    parent_id = auth_db.get_session_user(session)["id"]
    consent_mod.insert_consent_row(
        user_id=parent_id,
        doc_type="chat_consent",
        doc_version=CHAT_VERSION,
        action="agreed",
        student_id=student_id,
    )

    await _assert_upgrade_ok(client, mock_upstream, session, student_id)


# ---------------------------------------------------------------------------
# P3 — relay resilience (pre-content retry / idle watchdog / audit)
# ---------------------------------------------------------------------------
#
# The upstream stand-in here is scripted per *message*, not per connection, so
# a test can answer the first attempt with a 429 and the re-sent attempt with a
# normal turn — and can tell a same-socket retry apart from a re-dial via
# ``conn``. Budgets/idle windows are shortened through the relay's env knobs so
# the suite stays fast; the shipped defaults are asserted separately.

import asyncio  # noqa: E402
import socket  # noqa: E402

from auth import relay_audit as relay_audit_mod  # noqa: E402

_RELAY_BACKOFF_ENV = "WS_CHAT_RETRY_BACKOFF"
_IDLE_WATCHDOG_ENV = "WS_CHAT_IDLE_WATCHDOG_SECONDS"
_MIGRATION_SQL = os.path.join(
    REPO_ROOT, "migrations", "phase8f_ws_chat_relay_audit.sql"
)


def _port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _noop_message(ws, conn: int, idx: int) -> None:  # pragma: no cover
    return None


class _ScriptedUpstream:
    """A DeepTutor WS stand-in whose reply depends on the incoming message."""

    def __init__(self) -> None:
        self.connections = 0
        self.disconnects = 0  # sockets the relay dropped (裁決 A evidence)
        self.frames: list[dict] = []  # {"conn", "raw", "frame"} in arrival order
        self.on_message = _noop_message


@pytest_asyncio.fixture
async def p3_upstream(monkeypatch):
    """Scriptable upstream wired into ws_chat._upstream_ws_url."""
    controller = _ScriptedUpstream()
    port = _port()

    async def ws_handler(request):
        ws = aiohttp.web.WebSocketResponse()
        await ws.prepare(request)
        controller.connections += 1
        conn = controller.connections
        try:
            async for msg in ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    continue
                controller.frames.append(
                    {"conn": conn, "raw": msg.data, "frame": json.loads(msg.data)}
                )
                await controller.on_message(ws, conn, len(controller.frames) - 1)
        except (aiohttp.ClientConnectionError, ConnectionResetError):
            pass
        finally:
            # the relay hung up on us (or the test tore the fixture down)
            controller.disconnects += 1
        return ws

    app = aiohttp.web.Application()
    app.router.add_get("/api/v1/ws", ws_handler)
    runner = aiohttp.web.AppRunner(app)
    await runner.setup()
    site = aiohttp.web.TCPSite(runner, "127.0.0.1", port)
    await site.start()

    monkeypatch.setattr(
        ws_chat_mod, "_upstream_ws_url", lambda: f"ws://127.0.0.1:{port}/api/v1/ws"
    )
    yield controller
    await runner.cleanup()


async def _agree_chat(session: str, student_id: str) -> None:
    consent_mod.insert_consent_row(
        user_id=auth_db.get_session_user(session)["id"],
        doc_type="chat_consent",
        doc_version=CHAT_VERSION,
        action="agreed",
        student_id=student_id,
    )


async def _open_chat(client, session: str, student_id: str):
    return await client.ws_connect(
        f"/api/ws/chat?student={student_id[:8]}",
        headers={"Cookie": f"auth_session={session}"},
    )


async def _collect(ws, count: int, *, timeout: float = 5.0) -> list[dict]:
    events = []
    for _ in range(count):
        msg = await asyncio.wait_for(ws.receive(), timeout=timeout)
        assert msg.type == aiohttp.WSMsgType.TEXT, msg
        events.append(json.loads(msg.data))
    return events


async def _assert_quiet(ws, *, timeout: float = 0.6) -> None:
    """Assert nothing arrives — i.e. no hidden retry / no stray frame."""
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(ws.receive(), timeout=timeout)


async def _assert_stopped_and_quiet(ws, *, timeout: float = 1.0) -> None:
    """After a graceful stop the relay also drops the poisoned upstream.

    裁決 A: no frame may follow the localized copy, and the child's leg must end
    — the socket closing is the structural proof that this turn's leftovers
    (late progress / late done / a second raw 429) have nowhere left to travel.
    """
    msg = await asyncio.wait_for(ws.receive(), timeout=timeout)
    assert msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED), msg


async def _wait_for(predicate, *, timeout: float = 3.0) -> bool:
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return predicate()


def _audit(*, event: str | None = None) -> list[sqlite3.Row]:
    rows = relay_audit_mod.rows()
    return [r for r in rows if event is None or r["event"] == event]


@pytest.mark.asyncio
async def test_p3_pre_content_429_is_retried_and_invisible(
    client, p3_upstream, monkeypatch
):
    """Condition 1 (pre-content half): a 429 before any text is re-sent.

    The child must see the recovered answer and never the 429; the retry reuses
    the open socket and re-sends the byte-identical turn frame (P2 persona
    included), and the attempt is audited with its cause.
    """
    session, student_id = _confirmed_trio()
    await _agree_chat(session, student_id)
    monkeypatch.setenv(_RELAY_BACKOFF_ENV, "0.05,0.05")

    async def script(ws, conn, idx):
        if idx == 0:
            await ws.send_json(
                {
                    "type": "error",
                    "error_code": "rate_limited",
                    "content": "429 Too Many Requests",
                }
            )
            return
        await ws.send_json({"type": "session", "session_id": "unified_p3_001"})
        await ws.send_json(
            {
                "type": "content",
                "content": "你好！",
                "session_id": "unified_p3_001",
            }
        )
        await ws.send_json(
            {
                "type": "done",
                "turn_id": "turn-p3-001",
                "session_id": "unified_p3_001",
            }
        )

    p3_upstream.on_message = script

    ws = await _open_chat(client, session, student_id)
    await ws.send_json({"type": "message", "capability": "chat", "message": "我想學數學"})

    events = await _collect(ws, 3)
    assert [e["type"] for e in events] == ["session", "content", "done"]
    assert all("429" not in json.dumps(e) for e in events)

    await ws.close()
    assert p3_upstream.connections == 1  # retry reused the open socket
    assert len(p3_upstream.frames) == 2  # one turn frame, re-sent exactly once
    assert p3_upstream.frames[0]["raw"] == p3_upstream.frames[1]["raw"]
    assert json.loads(p3_upstream.frames[0]["raw"])["persona"] == "dibi-p1-p3"

    assert len(_audit(event="turn_start")) == 1
    retries = _audit(event="turn_retry")
    assert [r["attempt"] for r in retries] == [1]
    assert retries[0]["upstream_error"] == "rate_limited"
    end = _audit(event="turn_end")[0]
    assert end["final_status"] == "completed"
    assert end["upstream_error"] is None
    assert end["session_id"] == "unified_p3_001"
    assert end["turn_id"] == "turn-p3-001"
    assert _audit(event="midstream_error") == []


@pytest.mark.asyncio
async def test_p3_midstream_429_is_not_retried_and_never_silent(
    client, p3_upstream, monkeypatch
):
    """Conditions 1 + 3: text already streamed -> no re-send, no dead end.

    The half answer stays on screen and a localized busy line closes the turn,
    so the child is never left hanging; the mid-stream failure is audited with
    the `content_already_streamed` reason instead of the success path only.
    """
    session, student_id = _confirmed_trio()
    await _agree_chat(session, student_id)
    monkeypatch.setenv(_RELAY_BACKOFF_ENV, "0.05,0.05")

    async def script(ws, conn, idx):
        await ws.send_json({"type": "session", "session_id": "unified_p3_002"})
        await ws.send_json(
            {
                "type": "content",
                "content": "你好，我",
                "session_id": "unified_p3_002",
            }
        )
        await ws.send_json(
            {
                "type": "error",
                "error_code": "upstream_error",
                "content": "429 Too Many Requests: rate limit exceeded",
                "session_id": "unified_p3_002",
            }
        )

    p3_upstream.on_message = script

    ws = await _open_chat(client, session, student_id)
    await ws.send_json({"type": "message", "capability": "chat", "message": "我想學數學"})

    events = await _collect(ws, 3)
    assert [e["type"] for e in events] == ["session", "content", "error"]
    assert events[1]["content"] == "你好，我"  # the half answer is kept
    busy = events[2]
    assert busy["error_code"] == "upstream_rate_limited"
    assert busy["content"] == ws_chat_mod._GRACEFUL_BUSY_COPY["zh-hk"]
    assert "429" not in json.dumps(busy)  # raw provider text never reaches the kid

    # no hidden retry after text is on screen — and (裁決 A) the poisoned
    # upstream is dropped, so the child's leg ends instead of waiting for it
    await _assert_stopped_and_quiet(ws)
    assert await _wait_for(lambda: p3_upstream.disconnects >= 1)
    await ws.close()
    assert len(p3_upstream.frames) == 1

    assert _audit(event="turn_retry") == []
    mid = _audit(event="midstream_error")[0]
    assert mid["upstream_error"] == "rate_limited"
    assert mid["detail"] == "content_already_streamed"
    assert mid["session_id"] == "unified_p3_002"
    assert _audit(event="turn_end")[0]["final_status"] == "failed"


@pytest.mark.asyncio
async def test_p3_non_rate_limit_error_is_not_retried_and_never_silent(
    client, p3_upstream, monkeypatch
):
    """Review Q: only `rate_limited` may spend retry budget.

    A 500-style upstream error is not a rate limit, so the turn frame is never
    re-sent and no retry delay is burned; the turn still closes with localized
    copy instead of a dead end, and no raw provider wording reaches the child.
    """
    session, student_id = _confirmed_trio()
    await _agree_chat(session, student_id)
    monkeypatch.setenv(_RELAY_BACKOFF_ENV, "0.05,0.05")

    async def script(ws, conn, idx):
        await ws.send_json(
            {
                "type": "error",
                "error_code": "Internal Server Error",
                "content": "500 Internal Server Error: upstream provider died",
                "session_id": "unified_p3_500",
            }
        )

    p3_upstream.on_message = script

    ws = await _open_chat(client, session, student_id)
    await ws.send_json({"type": "message", "capability": "chat", "message": "我想學數學"})

    events = await _collect(ws, 1)
    assert events[0]["type"] == "error"
    assert events[0]["error_code"] == "upstream_error"
    assert events[0]["content"] == ws_chat_mod._UPSTREAM_UNAVAILABLE_COPY
    assert "500" not in json.dumps(events)  # raw text never reaches the kid
    # and nothing trails the stop message: the relay drops the poisoned
    # upstream and hangs up (裁決 A)
    await _assert_stopped_and_quiet(ws)
    assert await _wait_for(lambda: p3_upstream.disconnects >= 1)
    await ws.close()

    assert len(p3_upstream.frames) == 1  # never re-sent: budget untouched
    assert _audit(event="turn_retry") == []
    mid = _audit(event="midstream_error")[0]
    assert mid["upstream_error"] == "upstream_error"
    assert mid["detail"] == "non_retryable_error_frame provider=internal_server_error"
    assert mid["attempt"] is None
    end = _audit(event="turn_end")[0]
    assert end["final_status"] == "failed"
    assert end["upstream_error"] == "upstream_error"


@pytest.mark.asyncio
async def test_p3_failed_turn_tail_never_reaches_the_child(
    client, p3_upstream, monkeypatch
):
    """Condition 1 + 裁決 A: after the graceful stop nothing of that turn lives.

    The upstream keeps talking for a turn that has already failed — a progress
    frame, a second raw 429, a late ``done``. None of it may reach the child:
    the raw provider text is never shown, and the closed turn is not re-opened
    behind the message. 裁決 A makes that structural — the stop drops the
    poisoned upstream socket, so the leftovers have nowhere left to travel and
    the child's leg ends instead of waiting for them. The child's next question
    opens a fresh stream, which dials a fresh upstream.
    """
    session, student_id = _confirmed_trio()
    await _agree_chat(session, student_id)
    monkeypatch.setenv(_RELAY_BACKOFF_ENV, "0.05,0.05")

    async def script(ws, conn, idx):
        sid = f"unified_p3_tail_{idx}"
        await ws.send_json({"type": "session", "session_id": sid})
        if idx == 0:
            await ws.send_json(
                {"type": "content", "content": "你好，我", "session_id": sid}
            )
            await ws.send_json(
                {
                    "type": "error",
                    "error_code": "upstream_error",
                    "content": "429 Too Many Requests: rate limit exceeded",
                    "session_id": sid,
                }
            )
            # the failed turn is not done with us: its tail follows. 裁決 A says
            # the relay must have dropped this socket already — so the leftovers
            # have nowhere left to travel, and our own sends start failing.
            for _ in range(40):
                await asyncio.sleep(0.05)
                try:
                    await ws.send_json(
                        {"type": "progress", "content": "階段", "session_id": sid}
                    )
                except (ConnectionResetError, aiohttp.ClientConnectionError):
                    break
            with pytest.raises(
                (ConnectionResetError, aiohttp.ClientConnectionError)
            ):
                await ws.send_json(
                    {"type": "done", "turn_id": "turn-tail", "session_id": sid}
                )
            return
        await ws.send_json(
            {"type": "content", "content": "第二答", "session_id": sid}
        )
        await ws.send_json(
            {"type": "done", "turn_id": "turn-tail-2", "session_id": sid}
        )

    p3_upstream.on_message = script

    ws = await _open_chat(client, session, student_id)
    await ws.send_json({"type": "message", "capability": "chat", "message": "我想學數學"})
    events = await _collect(ws, 3)
    assert [e["type"] for e in events] == ["session", "content", "error"]
    assert events[2]["content"] == ws_chat_mod._GRACEFUL_BUSY_COPY["zh-hk"]

    # 裁決 A: the stop also drops the poisoned upstream — the tail has nowhere
    # to travel, and the child's leg ends instead of waiting for it
    await _assert_stopped_and_quiet(ws)
    assert await _wait_for(lambda: p3_upstream.disconnects >= 1)
    await ws.close()

    # the child asks again: a fresh stream, which dials a fresh upstream socket
    again_ws = await _open_chat(client, session, student_id)
    await again_ws.send_json(
        {"type": "message", "capability": "chat", "message": "再問一次"}
    )
    again = await _collect(again_ws, 3)
    assert [e["type"] for e in again] == ["session", "content", "done"]
    assert again[1]["content"] == "第二答"
    assert "429" not in json.dumps(events + again)  # raw text never reaches the kid
    assert "階段" not in json.dumps(events + again)  # nor the failed turn's tail
    await again_ws.close()

    assert len(p3_upstream.frames) == 2  # the failed turn was never re-sent
    assert p3_upstream.connections == 2  # the next question dialled fresh
    assert _audit(event="turn_retry") == []
    assert _audit(event="midstream_error")[0]["detail"] == (
        "content_already_streamed"
    )
    # newest first: the child's second question ended normally
    assert [r["final_status"] for r in _audit(event="turn_end")] == [
        "completed",
        "failed",
    ]


@pytest.mark.asyncio
async def test_p3_exhausted_retry_budget_falls_back_to_graceful_message(
    client, p3_upstream, monkeypatch
):
    """Retry budget spent while still pre-content -> graceful stop, not silence.

    Every attempt is audited with its ordinal so the trail shows the full
    escalation (condition 3) rather than only the final outcome.
    """
    session, student_id = _confirmed_trio()
    await _agree_chat(session, student_id)
    monkeypatch.setenv(_RELAY_BACKOFF_ENV, "0.05,0.05")

    async def script(ws, conn, idx):
        await ws.send_json(
            {"type": "error", "error_code": "rate_limited", "content": "429"}
        )

    p3_upstream.on_message = script

    ws = await _open_chat(client, session, student_id)
    await ws.send_json({"type": "message", "capability": "chat", "message": "我想學數學"})

    events = await _collect(ws, 1)
    assert events[0]["type"] == "error"
    assert events[0]["content"] == ws_chat_mod._GRACEFUL_BUSY_COPY["zh-hk"]
    assert events[0]["error_code"] == "upstream_rate_limited"

    await ws.close()
    assert len(p3_upstream.frames) == 3  # original + the two configured retries
    # rows() reads newest-first, so compare the attempt set, not the order
    assert sorted(r["attempt"] for r in _audit(event="turn_retry")) == [1, 2]
    mid = _audit(event="midstream_error")[0]
    assert mid["detail"] == "retry_budget_exhausted"
    assert mid["attempt"] == 2


@pytest.mark.asyncio
async def test_p3_upstream_close_before_content_reconnects_and_retries(
    client, p3_upstream, monkeypatch
):
    """A dropped socket before any text is a retry, not a lost turn."""
    session, student_id = _confirmed_trio()
    await _agree_chat(session, student_id)
    monkeypatch.setenv(_RELAY_BACKOFF_ENV, "0.05,0.05")

    async def script(ws, conn, idx):
        if conn == 1:
            await ws.close()  # upstream dies mid-turn, nothing streamed yet
            return
        await ws.send_json(
            {"type": "content", "content": "答案", "session_id": "unified_p3_003"}
        )
        await ws.send_json(
            {
                "type": "done",
                "turn_id": "turn-p3-003",
                "session_id": "unified_p3_003",
            }
        )

    p3_upstream.on_message = script

    ws = await _open_chat(client, session, student_id)
    await ws.send_json({"type": "message", "capability": "chat", "message": "我想學數學"})

    events = await _collect(ws, 2)
    assert [e["type"] for e in events] == ["content", "done"]

    await ws.close()
    assert p3_upstream.connections == 2  # re-dialled, then replayed the turn
    assert p3_upstream.frames[0]["raw"] == p3_upstream.frames[1]["raw"]
    retry = _audit(event="turn_retry")[0]
    assert retry["upstream_error"] == "upstream_closed"
    assert _audit(event="turn_end")[0]["final_status"] == "completed"


@pytest.mark.asyncio
async def test_p3_graceful_stop_drops_the_poisoned_upstream(client, p3_upstream):
    """裁決 A: a graceful stop hangs up on the poisoned upstream socket.

    `_draining` alone only covers what the socket buffer has already delivered:
    the upstream is never cancelled, so a late `done` / `content` can still
    arrive *after* the child re-asks — and the copy we show literally tells the
    child to ask again straight away. Dropping the socket removes that window
    structurally, exactly like a watchdog kill, and the next question dials a
    fresh upstream instead of inheriting the dead one.
    """
    session, student_id = _confirmed_trio()
    await _agree_chat(session, student_id)

    async def script(ws, conn, idx):
        sid = f"unified_p3_drop_{conn}"
        await ws.send_json({"type": "session", "session_id": sid})
        if conn == 1:
            # content is already on the child's screen, so this 429 cannot be
            # retried: it must end the turn gracefully (condition 1)
            await ws.send_json(
                {"type": "content", "content": "你好，我", "session_id": sid}
            )
            await ws.send_json(
                {
                    "type": "error",
                    "error_code": "upstream_error",
                    "content": "429 Too Many Requests",
                    "session_id": sid,
                }
            )
            # the relay must have hung up already: the tail of the failed turn
            # has nowhere to travel, and our own sends start failing
            with pytest.raises(
                (ConnectionResetError, aiohttp.ClientConnectionError)
            ):
                for _ in range(40):
                    await asyncio.sleep(0.05)
                    await ws.send_json(
                        {"type": "progress", "content": "階段", "session_id": sid}
                    )
            return
        await ws.send_json(
            {"type": "content", "content": "答案二", "session_id": sid}
        )
        await ws.send_json(
            {"type": "done", "turn_id": "turn-drop-2", "session_id": sid}
        )

    p3_upstream.on_message = script

    ws = await _open_chat(client, session, student_id)
    await ws.send_json({"type": "message", "capability": "chat", "message": "我想學數學"})

    events = await _collect(ws, 3)
    assert [e["type"] for e in events] == ["session", "content", "error"]
    assert events[2]["content"] == ws_chat_mod._GRACEFUL_BUSY_COPY["zh-hk"]
    assert "429" not in json.dumps(events)  # raw text never reaches the kid

    # 1) the upstream socket is really gone and 2) the child's leg ends with it
    await _assert_stopped_and_quiet(ws)
    assert await _wait_for(lambda: p3_upstream.disconnects >= 1)
    await ws.close()
    assert len(p3_upstream.frames) == 1  # never re-sent on the dead socket

    # 3) the child asks again: a fresh stream dials a fresh upstream
    again_ws = await _open_chat(client, session, student_id)
    await again_ws.send_json(
        {"type": "message", "capability": "chat", "message": "再問一次"}
    )
    again = await _collect(again_ws, 3)
    assert [e["type"] for e in again] == ["session", "content", "done"]
    assert again[1]["content"] == "答案二"
    assert "階段" not in json.dumps(events + again)  # nor the failed turn's tail
    await again_ws.close()

    assert p3_upstream.connections == 2
    assert _audit(event="turn_retry") == []  # the dead socket is not retried on
    assert _audit(event="watchdog_kill") == []  # and no watchdog was involved


@pytest.mark.asyncio
async def test_p3_watchdog_kills_a_silent_turn(
    client, p3_upstream, monkeypatch
):
    """Condition 2 (kill half): a turn with an idle upstream is reaped.

    The child gets the localized stop message and the audit row carries the
    `idle_timeout` cause instead of a silently abandoned turn.
    """
    session, student_id = _confirmed_trio()
    await _agree_chat(session, student_id)
    monkeypatch.setenv(_IDLE_WATCHDOG_ENV, "0.4")

    async def script(ws, conn, idx):
        await ws.send_json({"type": "session", "session_id": "unified_p3_wd"})
        # then silence: the turn never completes

    p3_upstream.on_message = script

    ws = await _open_chat(client, session, student_id)
    await ws.send_json({"type": "message", "capability": "chat", "message": "我想學數學"})

    events = await _collect(ws, 2)
    assert [e["type"] for e in events] == ["session", "error"]
    assert events[1]["error_code"] == "upstream_idle_timeout"
    assert events[1]["content"] == ws_chat_mod._UPSTREAM_UNAVAILABLE_COPY
    await ws.close()

    kill = await _wait_for(lambda: bool(_audit(event="watchdog_kill")))
    assert kill
    assert _audit(event="watchdog_kill")[0]["upstream_error"] == "idle_timeout"
    end = _audit(event="turn_end")[0]
    assert end["final_status"] == "failed"
    assert end["upstream_error"] == "idle_timeout"


@pytest.mark.asyncio
async def test_p3_watchdog_is_idle_based_not_absolute(
    client, p3_upstream, monkeypatch
):
    """Condition 2 (survive half): a long but *live* turn is never killed.

    Six progress frames spaced well inside the idle window keep the turn alive
    for more than twice the window; an absolute deadline would have killed it.
    """
    session, student_id = _confirmed_trio()
    await _agree_chat(session, student_id)
    monkeypatch.setenv(_IDLE_WATCHDOG_ENV, "0.4")

    async def script(ws, conn, idx):
        await ws.send_json({"type": "session", "session_id": "unified_p3_long"})
        for i in range(6):  # ~0.9s of work, i.e. > 2x the 0.4s idle window
            await asyncio.sleep(0.15)
            await ws.send_json(
                {
                    "type": "progress",
                    "content": f"階段 {i}",
                    "session_id": "unified_p3_long",
                }
            )
        await ws.send_json(
            {"type": "content", "content": "答案", "session_id": "unified_p3_long"}
        )
        await ws.send_json(
            {
                "type": "done",
                "turn_id": "turn-p3-long",
                "session_id": "unified_p3_long",
            }
        )

    p3_upstream.on_message = script

    ws = await _open_chat(client, session, student_id)
    await ws.send_json({"type": "message", "capability": "chat", "message": "我想學數學"})

    events = await _collect(ws, 9, timeout=8.0)
    assert [e["type"] for e in events] == [
        "session",
        "progress",
        "progress",
        "progress",
        "progress",
        "progress",
        "progress",
        "content",
        "done",
    ]
    await ws.close()
    assert _audit(event="watchdog_kill") == []
    assert _audit(event="turn_end")[0]["final_status"] == "completed"


@pytest.mark.asyncio
async def test_p3_client_disconnect_reaps_the_open_turn(
    client, p3_upstream
):
    """Zombie reap: closing the socket mid-turn leaves no open turn behind."""
    session, student_id = _confirmed_trio()
    await _agree_chat(session, student_id)

    async def script(ws, conn, idx):
        await ws.send_json({"type": "session", "session_id": "unified_p3_reap"})
        # never completes — the child walks away instead

    p3_upstream.on_message = script

    ws = await _open_chat(client, session, student_id)
    await ws.send_json({"type": "message", "capability": "chat", "message": "我想學數學"})
    await _collect(ws, 1)
    await ws.close()

    reaped = await _wait_for(
        lambda: bool(
            [
                r
                for r in _audit(event="turn_end")
                if r["final_status"] == "aborted"
            ]
        )
    )
    assert reaped
    end = _audit(event="turn_end")[0]
    assert _turn_end_detail(end)["reason"] == "client_closed"
    assert _turn_end_detail(end)["scope"] == "homework"
    assert end["session_id"] == "unified_p3_reap"


@pytest.mark.asyncio
async def test_p3_engine_unreachable_is_audited(client, monkeypatch):
    """Connect failure keeps its old client contract and gains an audit row."""
    session, student_id = _confirmed_trio()
    await _agree_chat(session, student_id)
    monkeypatch.setattr(
        ws_chat_mod,
        "_upstream_ws_url",
        lambda: f"ws://127.0.0.1:{_port()}/api/v1/ws",  # nobody listens here
    )

    ws = await _open_chat(client, session, student_id)
    events = await _collect(ws, 1)
    assert events[0]["type"] == "error"
    assert events[0]["error_code"] == "upstream_unavailable"
    assert events[0]["content"] == ws_chat_mod._UPSTREAM_UNAVAILABLE_COPY
    await ws.close()

    row = _audit(event="upstream_unavailable")[0]
    assert row["upstream_error"] == "connect_failed"
    assert row["student_mask"] == student_id[:8]


def test_p3_rate_limit_match_is_error_frames_only():
    """A content frame that merely mentions 429 is never a limit rejection."""
    assert ws_chat_mod._is_rate_limit_frame(
        '{"type":"error","content":"429 Too Many Requests"}'
    )
    assert ws_chat_mod._is_rate_limit_frame(
        '{"type":"error","error_code":"resource_exhausted","content":"busy"}'
    )
    assert not ws_chat_mod._is_rate_limit_frame(
        '{"type":"content","content":"答案係 429 蚊","session_id":"s1"}'
    )
    # a session id that happens to read like quota noise must not trip it either
    assert not ws_chat_mod._is_rate_limit_frame(
        '{"type":"session","session_id":"unified_quota_1"}'
    )


def test_p3_bare_429_needs_a_standalone_number():
    """Backlog #15: "429" is a status code, not a substring.

    A substring test also matches longer digit runs, so a connect error
    carrying an ephemeral port such as ``127.0.0.1:42959`` was classified as
    a rate limit (merge run of #92, 36211949372). Both directions are pinned
    here: port-like digit runs never match, every real 429 shape still does.
    """
    assert "429" not in ws_chat_mod._RATE_LIMIT_MARKERS
    for text in (
        "127.0.0.1:42959",
        "[Errno 111] Connect call failed ('127.0.0.1', 42959)",
        "ws://127.0.0.1:4290/api/v1/ws",
        "unified_42907",
        "1429",
        "4291",
    ):
        assert not ws_chat_mod._looks_rate_limited(text), text
    for text in (
        "429 Too Many Requests",
        "HTTP 429",
        "Error code: 429",
        "upstream returned 429",
        "status=429",
    ):
        assert ws_chat_mod._looks_rate_limited(text), text


@pytest.mark.asyncio
async def test_p3_connect_error_with_429_in_the_port_stays_unavailable(
    client, monkeypatch
):
    """Backlog #15 at the call site: the port digits must not pick the code.

    ``test_p3_engine_unreachable_is_audited`` binds a random ephemeral port,
    so the defect only surfaced when that port happened to embed 429 (the
    merge run of #92 picked 42959). This pins the same relay path with that
    exact port, deterministically, so the boundary cannot drift back.
    """
    session, student_id = _confirmed_trio()
    await _agree_chat(session, student_id)
    monkeypatch.setattr(
        ws_chat_mod,
        "_upstream_ws_url",
        lambda: "ws://127.0.0.1:42959/api/v1/ws",  # nobody listens here
    )

    ws = await _open_chat(client, session, student_id)
    events = await _collect(ws, 1)
    assert events[0]["type"] == "error"
    assert events[0]["error_code"] == "upstream_unavailable"
    assert events[0]["content"] == ws_chat_mod._UPSTREAM_UNAVAILABLE_COPY
    await ws.close()

    row = _audit(event="upstream_unavailable")[0]
    assert row["upstream_error"] == "connect_failed"
    assert row["student_mask"] == student_id[:8]


def test_p3_upstream_error_code_is_normalised_for_the_audit():
    """A provider error code is untrusted text: only a short token is stored.

    The audit table is append-only, so whatever lands in ``upstream_error``
    stays: keep a bounded, charset-limited token (or nothing), never prose.
    """
    assert ws_chat_mod._error_code_of({"error_code": "Internal Server Error"}) == (
        "internal_server_error"
    )
    assert ws_chat_mod._error_code_of({"code": "resource_exhausted"}) == (
        "resource_exhausted"
    )
    assert ws_chat_mod._error_code_of({"error_code": "x" * 200}) == "x" * 64
    assert ws_chat_mod._error_code_of({"content": "no code here"}) is None
    assert ws_chat_mod._error_code_of({"error_code": "   "}) is None
    assert ws_chat_mod._error_code_of({"error_code": 42}) is None


def _declared_columns(schema_sql: str, table: str) -> list[str]:
    """Column names declared by a CREATE TABLE in a migration file.

    Comments are stripped before the body is delimited: the DDL annotates most
    columns inline, and a stray bracket inside a comment would otherwise be
    mistaken for the end of the table body.
    """
    body = schema_sql.split(f"CREATE TABLE IF NOT EXISTS {table}", 1)[1]
    body = "\n".join(line.split("--", 1)[0] for line in body.splitlines())
    body = body.split("(", 1)[1].split(")", 1)[0]
    names = []
    for line in body.splitlines():
        line = line.strip().rstrip(",")
        if not line or line.upper().startswith(
            ("PRIMARY KEY", "FOREIGN KEY", "UNIQUE", "CHECK")
        ):
            continue
        names.append(line.split()[0])
    return names


def test_p3_audit_table_matches_migration_and_is_append_only(
    tmp_path, monkeypatch
):
    """Migration / ensure_schema pairing + append-only triggers (audit rule).

    The audit trail may only be appended to: the ledger is the evidence for
    every retry, mid-stream failure and watchdog kill, so UPDATE/DELETE are
    refused at the DB level, not merely by convention.
    """
    monkeypatch.setenv("DREAMER_DB_PATH", str(tmp_path / "p3_audit.db"))
    auth_db.ensure_schema()

    conn = sqlite3.connect(os.environ["DREAMER_DB_PATH"])
    try:
        live = [
            r[1]
            for r in conn.execute("PRAGMA table_info(ws_chat_relay_audit)")
        ]
        schema_sql = open(_MIGRATION_SQL, encoding="utf-8").read()
        assert live == _declared_columns(schema_sql, "ws_chat_relay_audit")
        triggers = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'"
                " AND name LIKE 'ws_chat_relay_audit%'"
            )
        ]
        assert sorted(triggers) == [
            "ws_chat_relay_audit_no_delete",
            "ws_chat_relay_audit_no_update",
        ]
    finally:
        conn.close()

    relay_audit_mod.record(
        relay_audit_mod.EVENT_TURN_START, student_mask="abcdef12"
    )
    target = auth_db.connect()
    try:
        with pytest.raises(sqlite3.IntegrityError):
            target.execute("UPDATE ws_chat_relay_audit SET detail='tampered'")
            target.commit()
        target.rollback()
        with pytest.raises(sqlite3.IntegrityError):
            target.execute("DELETE FROM ws_chat_relay_audit")
            target.commit()
        target.rollback()
    finally:
        target.close()
    assert len(relay_audit_mod.rows()) == 1


# ---------------------------------------------------------------------------
# 案 1 — idle upstream socket recycle (design v1.1, boss-signed)
# ---------------------------------------------------------------------------
#
# Between turns the relay<->engine socket is parked. 案 1 closes it after a
# quiet window so every turn starts from a socket the relay dialled moments
# ago. The contract is deliberately narrow — only between turns, never an
# audit row, never a frame to the child, never a session-map touch — and T1-T3
# below pin exactly that, plus the race the entry-point cancel exists for.

_RECYCLE_ENV = "WS_CHAT_IDLE_RECYCLE_SECONDS"


def _ka1_script(session_id: str):
    """Answer one turn completely, then go silent on the socket."""

    async def script(ws, conn, idx):
        await ws.send_json({"type": "session", "session_id": session_id})
        await ws.send_json(
            {"type": "content", "content": "答案", "session_id": session_id}
        )
        await ws.send_json(
            {"type": "done", "turn_id": f"turn-{session_id}", "session_id": session_id}
        )

    return script


@pytest.mark.asyncio
async def test_ka1_idle_recycle_closes_the_socket_silently(
    client, p3_upstream, monkeypatch
):
    """T1: a parked socket is recycled — zero audit rows, zero frames.

    The child must see nothing at all: not an error, not a stray frame, not
    even a close. The relay is still its live session; only the engine-side
    leg was refreshed. Audit gains no row, so 驗收② keeps its clean baseline.
    """
    session, student_id = _confirmed_trio()
    await _agree_chat(session, student_id)
    monkeypatch.setenv(_RECYCLE_ENV, "0.3")

    p3_upstream.on_message = _ka1_script("unified_ka1")

    ws = await _open_chat(client, session, student_id)
    await ws.send_json({"type": "message", "capability": "chat", "message": "我想學數學"})
    events = await _collect(ws, 3)
    assert [e["type"] for e in events] == ["session", "content", "done"]
    assert _audit(event="turn_end")[0]["final_status"] == "completed"

    before = len(_audit())
    recycled = await _wait_for(lambda: p3_upstream.disconnects >= 1, timeout=3.0)
    assert recycled, "the parked upstream socket was never recycled"

    # silent by contract: nothing to the child, nothing to the audit
    await _assert_quiet(ws)
    assert len(_audit()) == before
    assert _audit(event="midstream_error") == []
    assert _audit(event="watchdog_kill") == []
    await ws.close()


@pytest.mark.asyncio
async def test_ka1_next_turn_redials_and_keeps_the_session(
    client, p3_upstream, monkeypatch
):
    """T2: the next turn rides a fresh socket with the P4 session intact.

    Re-dialling must not cost continuity: the relay still stamps the mapped
    session id onto the frame, so the engine sees one unbroken conversation
    across two sockets. This is the §3.2 red line under test.
    """
    session, student_id = _confirmed_trio()
    await _agree_chat(session, student_id)
    monkeypatch.setenv(_RECYCLE_ENV, "0.3")

    p3_upstream.on_message = _ka1_script("unified_ka1_redial")

    ws = await _open_chat(client, session, student_id)
    await ws.send_json({"type": "message", "capability": "chat", "message": "第一問"})
    await _collect(ws, 3)
    assert p3_upstream.connections == 1

    assert await _wait_for(lambda: p3_upstream.disconnects >= 1, timeout=3.0)

    # a client that picks its own session id must still be overruled (P4)
    await ws.send_json(
        {
            "type": "message",
            "capability": "chat",
            "message": "第二問",
            "session_id": "client-tried-to-choose",
        }
    )
    events = await _collect(ws, 3, timeout=8.0)
    assert [e["type"] for e in events] == ["session", "content", "done"]

    assert p3_upstream.connections == 2, "the second turn reused the old socket"
    second = [f for f in p3_upstream.frames if f["conn"] == 2]
    assert second, "the second turn never reached a fresh upstream socket"
    assert second[0]["frame"].get("session_id") == "unified_ka1_redial"
    assert _audit(event="turn_end")[-1]["final_status"] == "completed"
    await ws.close()


@pytest.mark.asyncio
async def test_ka1_recycle_never_fires_while_a_turn_is_open(
    client, p3_upstream, monkeypatch
):
    """T3: an open turn is never recycled — silence belongs to the watchdog.

    The window is shorter than the silence, so a recycle that forgot the
    `self._turn is None` guard would kill the socket mid-turn and the child
    would never get its answer. The watchdog is parked far away so that only
    the recycle could possibly fire.
    """
    session, student_id = _confirmed_trio()
    await _agree_chat(session, student_id)
    monkeypatch.setenv(_RECYCLE_ENV, "0.3")
    monkeypatch.setenv(_IDLE_WATCHDOG_ENV, "30")

    async def script(ws, conn, idx):
        sid = "unified_ka1_open"
        await ws.send_json({"type": "session", "session_id": sid})
        await asyncio.sleep(1.0)  # > 3x the recycle window, still a live turn
        await ws.send_json({"type": "content", "content": "遲來的答案", "session_id": sid})
        await ws.send_json({"type": "done", "turn_id": "turn-ka1-open", "session_id": sid})

    p3_upstream.on_message = script

    ws = await _open_chat(client, session, student_id)
    await ws.send_json({"type": "message", "capability": "chat", "message": "我想學數學"})

    events = await _collect(ws, 3, timeout=8.0)
    assert [e["type"] for e in events] == ["session", "content", "done"]
    assert p3_upstream.disconnects == 0, "an open turn's socket was recycled"
    assert p3_upstream.connections == 1, "an open turn's socket was re-dialled"
    assert _audit(event="turn_end")[0]["final_status"] == "completed"
    assert _audit(event="watchdog_kill") == []
    await ws.close()


# ---------------------------------------------------------------------------
# P4 — scope map schema + upsert semantics (GO-22 §4.2 rewrite)
#
# Before GO-22 the map was one row per student (`ws_chat_session_map`), so a
# curriculum turn and a homework turn shared — and overwrote — one engine
# session. The map is now keyed by (student_id, scope); these four cases keep
# their P4 intent (schema parity, atomic upsert, blanket session rewrite,
# dead-session self-heal) against the new table.
# ---------------------------------------------------------------------------

_P4_MIGRATION_SQL = os.path.join(
    REPO_ROOT, "migrations", "phase9_chat_scope_map.sql"
)


def test_p4_scope_map_table_matches_migration(tmp_path, monkeypatch):
    """Live schema (ensure_schema) must equal the phase9 migration (cond 4).

    Same standard as the phase8f audit pairing test: PRAGMA column list vs
    the canonical SQL file, plus the declared indexes and the foreign key
    (GO-22 §3.3: copied verbatim from the old table, so the from/target
    columns are asserted separately — A15).
    """
    monkeypatch.setenv("DREAMER_DB_PATH", str(tmp_path / "p4_map.db"))
    auth_db.ensure_schema()

    conn = sqlite3.connect(os.environ["DREAMER_DB_PATH"])
    try:
        live = [
            r[1] for r in conn.execute("PRAGMA table_info(student_chat_scope_map)")
        ]
        schema_sql = open(_P4_MIGRATION_SQL, encoding="utf-8").read()
        assert live == _declared_columns(schema_sql, "student_chat_scope_map")

        # (student_id, scope) is the key: a student may hold one conversation
        # per scope, which a single-column PK could not express
        pk = [
            r[1]
            for r in sorted(
                conn.execute("PRAGMA table_info(student_chat_scope_map)"),
                key=lambda r: r[5],
            )
            if r[5]
        ]
        assert pk == ["student_id", "scope"]

        indexes = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
                " AND name LIKE 'idx_chat_scope_map%'"
            )
        }
        assert indexes == {
            "idx_chat_scope_map_updated",
            "idx_chat_scope_map_last_turn",
        }

        # business table: the FK to students is declared in the migration
        fks = conn.execute(
            "PRAGMA foreign_key_list(student_chat_scope_map)"
        ).fetchall()
        assert len(fks) == 1
        assert fks[0][2] == "students"          # referenced table
        assert fks[0][3] == "student_id"        # local column
        assert fks[0][4] == "id"                # referenced column
    finally:
        conn.close()


def test_p4_scope_map_upsert_keeps_created_and_is_atomic(tmp_path, monkeypatch):
    """INSERT ... ON CONFLICT(student_id, scope) is a real upsert: created kept,
    updated bumped, and another scope's row untouched.

    Boss condition 1 (mapping upsert visible in the PR + race guarantee):
    the upsert is a single atomic statement — SQLite serializes writers, so
    two tabs opening fresh sessions in the same scope cannot interleave; the
    last write wins and the earlier engine session becomes an unreferenced
    orphan. GO-22 A6 adds the other half: a write in one scope must leave the
    neighbouring scope's conversation alone.
    """
    monkeypatch.setenv("DREAMER_DB_PATH", str(tmp_path / "p4_map2.db"))
    auth_db.ensure_schema()

    conn = auth_db.connect()
    try:
        conn.execute(
            "INSERT INTO students (id, first_name, age_band, lang_code, "
            "created_at) VALUES ('stu_abcdefgh12345678', 'Dibi', 'p1-p3', "
            "'zh-hk', ?)",
            (_now_iso(),),
        )
        conn.commit()
        now = _now_iso()
        conn.execute(
            "INSERT INTO student_chat_scope_map "
            "(student_id, scope, engine_session, created_at, updated_at, "
            "last_turn_at) "
            "VALUES ('stu_abcdefgh12345678', 'homework', 'unified_first', "
            "?, ?, ?)",
            (now, now, now),
        )
        conn.execute(
            "INSERT INTO student_chat_scope_map "
            "(student_id, scope, engine_session, created_at, updated_at, "
            "last_turn_at) "
            "VALUES ('stu_abcdefgh12345678', 'curriculum:wk03', "
            "'unified_wk03', ?, ?, ?)",
            (now, now, now),
        )
        conn.commit()

        later = _now_iso()
        conn.execute(
            "INSERT INTO student_chat_scope_map "
            "(student_id, scope, engine_session, created_at, updated_at, "
            "last_turn_at) "
            "VALUES ('stu_abcdefgh12345678', 'homework', 'unified_second', "
            "?, ?, ?) "
            "ON CONFLICT(student_id, scope) DO UPDATE SET "
            "engine_session = excluded.engine_session, "
            "updated_at = excluded.updated_at",
            (later, later, later),
        )
        conn.commit()

        row = conn.execute(
            "SELECT engine_session, created_at, updated_at "
            "FROM student_chat_scope_map "
            "WHERE student_id = ? AND scope = 'homework'",
            ("stu_abcdefgh12345678",),
        ).fetchone()
        assert row["engine_session"] == "unified_second"
        assert row["created_at"] == now        # first write kept
        assert row["updated_at"] == later      # second write bumped

        week = conn.execute(
            "SELECT engine_session FROM student_chat_scope_map "
            "WHERE student_id = ? AND scope = 'curriculum:wk03'",
            ("stu_abcdefgh12345678",),
        ).fetchone()
        assert week["engine_session"] == "unified_wk03"   # A6: untouched
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM student_chat_scope_map WHERE student_id = ?",
                ("stu_abcdefgh12345678",),
            ).fetchone()[0]
            == 2
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# P4 — relay behaviour: blanket rewrite, busy, dead-session self-heal
# ---------------------------------------------------------------------------


def test_p4_busy_markers_disjoint_from_rate_limit_markers():
    """Boss condition 3 foundation: busy never spends the 429 budget.

    A future edit that lets a busy wording double as a rate-limit marker
    would silently make second-tab refusals consume the retry budget and
    blur the audit trail — this test pins the disjointness both set-wise
    and substring-wise (a marker may neither equal nor contain/be contained
    by a rate-limit marker).
    """
    busy = ws_chat_mod._BUSY_MARKERS
    rate_limited = ws_chat_mod._RATE_LIMIT_MARKERS
    assert not (set(busy) & set(rate_limited))
    for b in busy:
        assert not any(b in r or r in b for r in rate_limited)


@pytest.mark.asyncio
async def test_p4_session_frame_upserts_map_and_client_session_is_rewritten(
    client, p3_upstream, monkeypatch
):
    """Boss conditions 1 + blanket rewrite: engine assigns, relay owns.

    The engine's ``session`` frame upserts the map row; afterwards any client
    frame carrying a ``session_id`` is rewritten to the mapping value — a
    client-supplied foreign id never reaches the engine (IDOR structurally
    closed, not validated).
    """
    session, student_id = _confirmed_trio()
    await _agree_chat(session, student_id)
    monkeypatch.setenv(_RELAY_BACKOFF_ENV, "0.05,0.05")

    async def script(ws, conn, idx):
        if idx == 0:
            await ws.send_json(
                {"type": "session", "session_id": "unified_p4_001"}
            )
            await ws.send_json(
                {
                    "type": "content",
                    "content": "你好！",
                    "session_id": "unified_p4_001",
                }
            )
            await ws.send_json(
                {
                    "type": "done",
                    "turn_id": "turn-p4-001",
                    "session_id": "unified_p4_001",
                }
            )
            return
        await ws.send_json(
            {
                "type": "content",
                "content": "又見面了",
                "session_id": "unified_p4_001",
            }
        )
        await ws.send_json(
            {
                "type": "done",
                "turn_id": "turn-p4-002",
                "session_id": "unified_p4_001",
            }
        )

    p3_upstream.on_message = script

    ws = await _open_chat(client, session, student_id)
    # first turn: client sends no session_id; the engine's session frame
    # upserts the map row (business table, full-id PK — red-line 8 ruling)
    await ws.send_json({"type": "message", "capability": "chat", "message": "我想學數學"})
    events = await _collect(ws, 3)
    assert [e["type"] for e in events] == ["session", "content", "done"]
    assert events[0]["session_id"] == "unified_p4_001"

    row = auth_db.connect().execute(
        "SELECT engine_session FROM student_chat_scope_map "
        "WHERE student_id = ? AND scope = 'homework'",
        (student_id,),
    ).fetchone()
    assert row is not None and row["engine_session"] == "unified_p4_001"

    # second turn: client tries to smuggle another student's session —
    # blanket rewrite replaces it with the relay-owned mapping value
    await ws.send_json(
        {
            "type": "message",
            "capability": "chat",
            "message": "再見",
            "session_id": "unified_evil",
        }
    )
    await _collect(ws, 2)  # content + done
    await ws.close()

    assert len(p3_upstream.frames) == 2
    second = json.loads(p3_upstream.frames[1]["raw"])
    assert second["session_id"] == "unified_p4_001"
    assert "unified_evil" not in p3_upstream.frames[1]["raw"]


@pytest.mark.asyncio
async def test_p4_busy_error_is_non_retryable_and_audited_separately(
    client, p3_upstream, monkeypatch
):
    """Boss condition 3: busy is NOT a 429 — no retry budget spent.

    A second-tab refusal ends the turn with the localized busy copy, its own
    client code ``session_busy`` and its own audit ``upstream_error`` — the
    audit trail keeps busy disjoint from rate_limited forever.
    """
    session, student_id = _confirmed_trio()
    await _agree_chat(session, student_id)
    monkeypatch.setenv(_RELAY_BACKOFF_ENV, "0.05,0.05")

    async def script(ws, conn, idx):
        await ws.send_json(
            {
                "type": "error",
                "error_code": "upstream_error",
                "content": "Session already has an active turn",
                "session_id": "unified_p4_busy",
            }
        )

    p3_upstream.on_message = script

    ws = await _open_chat(client, session, student_id)
    await ws.send_json({"type": "message", "capability": "chat", "message": "我想學數學"})

    events = await _collect(ws, 1)
    busy = events[0]
    assert busy["type"] == "error"
    assert busy["error_code"] == "session_busy"
    assert busy["content"] == ws_chat_mod._GRACEFUL_BUSY_COPY["zh-hk"]
    assert "active turn" not in json.dumps(busy)  # raw provider text never leaks

    await _assert_stopped_and_quiet(ws)
    await _wait_for(lambda: p3_upstream.disconnects >= 1)
    await ws.close()

    # exactly one turn frame was sent upstream — no hidden retry
    assert len(p3_upstream.frames) == 1
    assert _audit(event="turn_retry") == []
    mid = _audit(event="midstream_error")[0]
    assert mid["upstream_error"] == "session_busy"
    assert mid["detail"] == "session_busy_non_retryable"


@pytest.mark.asyncio
async def test_p4_dead_session_invalidates_map_and_audits_mask_only(
    client, p3_upstream, monkeypatch
):
    """Boss condition 2: a rejected session evicts the map row + audit.

    The audit event is mask-only (red-line 8) and is exactly what makes a
    "Dibi 唔記得昨日嘅嘢" complaint diagnosable as map failure vs engine issue.
    The next turn then opens a fresh engine session (self-healing).

    GO-22 §4.2 / A15: the eviction is scoped. A dead homework session must not
    take the child's curriculum conversation down with it, so a second scope is
    seeded and must survive.
    """
    session, student_id = _confirmed_trio()
    await _agree_chat(session, student_id)

    # seed a stale mapping, as a previous WS would have left behind
    now = _now_iso()
    conn = auth_db.connect()
    try:
        conn.execute(
            "INSERT INTO student_chat_scope_map "
            "(student_id, scope, engine_session, created_at, updated_at, "
            "last_turn_at) "
            "VALUES (?, 'homework', ?, ?, ?, ?)",
            (student_id, "unified_p4_stale", now, now, now),
        )
        conn.execute(
            "INSERT INTO student_chat_scope_map "
            "(student_id, scope, engine_session, created_at, updated_at, "
            "last_turn_at) "
            "VALUES (?, 'curriculum:wk03', 'unified_p4_wk03', ?, ?, ?)",
            (student_id, now, now, now),
        )
        conn.commit()
    finally:
        conn.close()

    async def script(ws, conn, idx):
        await ws.send_json(
            {
                "type": "error",
                "error_code": "invalid_request_error",
                "content": "Session not found: unified_p4_stale",
            }
        )

    p3_upstream.on_message = script

    ws = await _open_chat(client, session, student_id)
    await ws.send_json({"type": "message", "capability": "chat", "message": "我想學數學"})
    await _collect(ws, 1)
    await ws.close()

    # the stale row is gone: next turn carries no session_id and the engine
    # opens a fresh session instead of re-hitting the same wall
    row = auth_db.connect().execute(
        "SELECT 1 FROM student_chat_scope_map "
        "WHERE student_id = ? AND scope = 'homework'",
        (student_id,),
    ).fetchone()
    assert row is None

    # ...and only that scope: the curriculum conversation is untouched
    week = auth_db.connect().execute(
        "SELECT engine_session FROM student_chat_scope_map "
        "WHERE student_id = ? AND scope = 'curriculum:wk03'",
        (student_id,),
    ).fetchone()
    assert week is not None and week["engine_session"] == "unified_p4_wk03"

    ev = _audit(event=relay_audit_mod.EVENT_SESSION_MAP_INVALIDATED)
    assert len(ev) == 1
    assert ev[0]["student_mask"] == student_id[:8]
    assert ev[0]["detail"] == "reason=engine_rejected_session"
    assert student_id not in json.dumps(dict(ev[0]))


# GO-22 A5 — leaving the curriculum must hand the original conversation back
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a5_curriculum_turn_does_not_steal_the_homework_session(
    client, p3_upstream, monkeypatch
):
    """A5: homework → curriculum → homework keeps two live conversations.

    The curriculum turn gets its own engine session under ``curriculum:wkNN``.
    Coming back to homework must resume the session the child started with —
    not the week's session, and not a fresh one — so a week of course chat can
    never delete the ordinary chat the child was in the middle of. Before GO-22
    one row per student meant the curriculum turn overwrote the homework row and
    the homework conversation was lost.
    """
    session, student_id = _confirmed_trio()
    await _agree_chat(session, student_id)
    monkeypatch.setattr(
        ws_chat_mod.curriculum_mod,
        "student_week_badge",
        lambda _sid: {
            "state": "active",
            "week_index": 3,
            "total_weeks": 8,
            "unit_title": "Unit",
        },
    )
    monkeypatch.setenv(_RELAY_BACKOFF_ENV, "0.05,0.05")

    issued = ["unified_a5_home", "unified_a5_wk03"]
    state = {"n": 0}

    async def script(ws, conn, idx):
        frame = p3_upstream.frames[idx]["frame"]
        # a resumed turn arrives carrying the relay's session_id; a fresh one
        # arrives without any, and gets the next session the engine issues
        sid = frame.get("session_id")
        if not sid:
            sid = issued[state["n"]]
            state["n"] += 1
        await ws.send_json({"type": "session", "session_id": sid})
        await ws.send_json({"type": "content", "content": "好", "session_id": sid})
        await ws.send_json(
            {"type": "done", "turn_id": f"turn-a5-{state['n']}", "session_id": sid}
        )

    p3_upstream.on_message = script

    ws = await _open_chat(client, session, student_id)

    # the browser keeps exactly one session id in localStorage (GO-22 section 1),
    # so every client frame carries the same value and the relay must re-scope it
    client_sid = {"session_id": "unified_a5_home"}

    # 1) ordinary homework turn opens (and maps) the child's own session
    await ws.send_json(
        {"type": "message", "capability": "chat", "message": "我想學數學", **client_sid}
    )
    await _collect(ws, 3)

    # 2) a curriculum turn routes to its own scope
    await ws.send_json(
        {
            "type": "message",
            "capability": "chat",
            "message": "今日课程",
            "dibi_mode": "curriculum",
            **client_sid,
        }
    )
    await _collect(ws, 3)

    # 3) back to ordinary chat
    await ws.send_json(
        {"type": "message", "capability": "chat", "message": "繼續傾", **client_sid}
    )
    await _collect(ws, 3)
    await ws.close()

    conn = auth_db.connect()
    try:
        rows = {
            r["scope"]: r["engine_session"]
            for r in conn.execute(
                "SELECT scope, engine_session FROM student_chat_scope_map "
                "WHERE student_id = ?",
                (student_id,),
            )
        }
    finally:
        conn.close()
    assert rows == {
        "homework": "unified_a5_home",
        "curriculum:wk03": "unified_a5_wk03",
    }

    assert len(p3_upstream.frames) == 3

    # the curriculum turn was never handed the homework session (the incident)
    assert "session_id" not in p3_upstream.frames[1]["frame"]

    # the third upstream frame carries the homework session back, untouched
    third = json.loads(p3_upstream.frames[2]["raw"])
    assert third["session_id"] == "unified_a5_home"


# P0 — student self-serve flow: kid_session opens ONLY their own chat
# ---------------------------------------------------------------------------

def _new_kid_session(student_id: str, *, expires_days: int = 1) -> str:
    """Mint a kid_session row directly (as student login would)."""
    sid = str(uuid.uuid4())
    conn = sqlite3.connect(_db_path())
    try:
        conn.execute(
            "INSERT INTO student_sessions (id, student_id, expires_at,"
            " created_ip, created_at) VALUES (?, ?, ?, NULL, ?)",
            (sid, student_id, _future_iso(days=expires_days), _now_iso()),
        )
        conn.commit()
    finally:
        conn.close()
    return sid


def _confirmed_kid():
    """Return (kid_session, student_id, parent_id) approved + signed in kid."""
    parent_id, _, student_id = _confirmed_trio_full()
    return _new_kid_session(student_id), student_id, parent_id


async def _assert_kid_upgrade_ok(client, mock_upstream, kid_session, student_id):
    """Kid handshake passes and frames relay (student self-serve path)."""
    ws = await client.ws_connect(
        f"/api/ws/chat?student={student_id[:8]}",
        headers={"Cookie": f"kid_session={kid_session}"},
    )
    assert ws is not None

    await ws.send_json(
        {"type": "message", "capability": "chat", "message": "我想學數學"}
    )

    events = []
    for _ in range(5):  # 4 programmed events + auto_done
        msg = await ws.receive()
        assert msg.type == aiohttp.WSMsgType.TEXT, msg
        events.append(json.loads(msg.data))
    assert [e["type"] for e in events] == [
        "session", "stage", "content", "result", "done",
    ]
    assert events[0]["session_id"] == "unified_test_001"

    await ws.close()
    assert mock_upstream.received
    assert mock_upstream.received[0]["message"] == "我想學數學"


@pytest.mark.asyncio
async def test_student_kid_session_opens_own_chat(client, mock_upstream):
    """Kid's own live kid_session opens their own /chat (P0 entry).

    PR-D default-deny mirrors the parent flow: the student needs a current
    chat_consent agreed row (written by the parent at registration) before
    the handshake proceeds.
    """
    kid_session, student_id, parent_id = _confirmed_kid()
    consent_mod.insert_consent_row(
        user_id=parent_id,
        doc_type="chat_consent",
        doc_version=CHAT_VERSION,
        action="agreed",
        student_id=student_id,
    )
    await _assert_kid_upgrade_ok(client, mock_upstream, kid_session, student_id)


@pytest.mark.asyncio
async def test_student_kid_session_foreign_student_rejected(client, tmp_path):
    """Kid session can never open another student (or an unknown mask)."""
    kid_session, _, _ = _confirmed_kid()
    other_parent = _new_user(role="parent")
    other_teacher = _new_user(role="teacher")
    other_class = _new_class(other_teacher)
    other_student = _new_student(other_parent, other_teacher)
    _link_student_class(other_class, other_student, "confirmed")

    with pytest.raises(aiohttp.WSServerHandshakeError) as ei:
        await client.ws_connect(
            f"/api/ws/chat?student={other_student[:8]}",
            headers={"Cookie": f"kid_session={kid_session}"},
        )
    assert ei.value.status == 403

    with pytest.raises(aiohttp.WSServerHandshakeError) as ei2:
        await client.ws_connect(
            "/api/ws/chat?student=ffffffff",
            headers={"Cookie": f"kid_session={kid_session}"},
        )
    assert ei2.value.status == 403
    assert any(
        e["event"] == "ws_chat_rejected" for e in _audit_events(tmp_path)
    )


@pytest.mark.asyncio
async def test_student_kid_session_expired_rejected(client, tmp_path):
    """Expired kid_session -> 401 (auth gate), same as the parent flow."""
    _, student_id, _ = _confirmed_kid()
    expired = _new_kid_session(student_id, expires_days=-1)
    with pytest.raises(aiohttp.WSServerHandshakeError) as ei:
        await client.ws_connect(
            f"/api/ws/chat?student={student_id[:8]}",
            headers={"Cookie": f"kid_session={expired}"},
        )
    assert ei.value.status == 401
    assert any(
        e["event"] == "ws_chat_rejected" for e in _audit_events(tmp_path)
    )


@pytest.mark.asyncio
async def test_student_kid_session_required_unsigned_consent_rejected(
    client, tmp_path, monkeypatch
):
    """Required chat_consent unsigned -> kid flow refuses (default-deny)."""
    kid_session, student_id, _ = _confirmed_kid()
    _orig_get_doc = consent_mod.get_doc_config

    def _flip_required(doc_type):
        cfg = _orig_get_doc(doc_type)
        return {**cfg, "required": True} if doc_type == "chat_consent" else cfg

    monkeypatch.setattr(consent_mod, "get_doc_config", _flip_required)
    with pytest.raises(aiohttp.WSServerHandshakeError) as ei:
        await client.ws_connect(
            f"/api/ws/chat?student={student_id[:8]}",
            headers={"Cookie": f"kid_session={kid_session}"},
        )
    assert ei.value.status == 403
    assert any(
        e["event"] == "ws_chat_rejected" for e in _audit_events(tmp_path)
    )


@pytest.mark.asyncio
async def test_student_kid_session_required_agreed_consent_opens(
    client, mock_upstream, monkeypatch
):
    """Required chat_consent agreed by the parent -> kid flow opens."""
    kid_session, student_id, parent_id = _confirmed_kid()
    consent_mod.insert_consent_row(
        user_id=parent_id,
        doc_type="chat_consent",
        doc_version=CHAT_VERSION,
        action="agreed",
        student_id=student_id,
    )
    _orig_get_doc = consent_mod.get_doc_config

    def _flip_required(doc_type):
        cfg = _orig_get_doc(doc_type)
        return {**cfg, "required": True} if doc_type == "chat_consent" else cfg

    monkeypatch.setattr(consent_mod, "get_doc_config", _flip_required)
    await _assert_kid_upgrade_ok(client, mock_upstream, kid_session, student_id)


@pytest.mark.asyncio
async def test_student_kid_session_withdrawn_consent_rejected(client, tmp_path):
    """Parent withdrew chat consent -> kid flow refuses too (consent gate)."""
    kid_session, student_id, parent_id = _confirmed_kid()
    consent_mod.insert_consent_row(
        user_id=parent_id,
        doc_type="chat_consent",
        doc_version=CHAT_VERSION,
        action="agreed",
        student_id=student_id,
    )
    consent_mod.insert_consent_row(
        user_id=parent_id,
        doc_type="chat_consent",
        doc_version=CHAT_VERSION,
        action="withdrawn",
        student_id=student_id,
    )
    with pytest.raises(aiohttp.WSServerHandshakeError) as ei:
        await client.ws_connect(
            f"/api/ws/chat?student={student_id[:8]}",
            headers={"Cookie": f"kid_session={kid_session}"},
        )
    assert ei.value.status == 403
    assert any(
        e["event"] == "ws_chat_rejected" for e in _audit_events(tmp_path)
    )


# ---------------------------------------------------------------------------
# PR-A — pure-greeting short circuit (relay layer)
# ---------------------------------------------------------------------------

async def _open_kid_chat(client, kid_session, student_id):
    """Open a kid self-serve /chat socket (handshake already consented)."""
    return await client.ws_connect(
        f"/api/ws/chat?student={student_id[:8]}",
        headers={"Cookie": f"kid_session={kid_session}"},
    )


def _confirmed_kid_lang(lang_code: str):
    """Like _confirmed_kid but with an explicit student lang_code."""
    parent_id = _new_user(role="parent")
    teacher_id = _new_user(role="teacher")
    class_id = _new_class(teacher_id)
    student_id = students_mod.create_student(
        first_name="小明",
        age_band="P1-P3",
        lang_code=lang_code,
        pin_hash=students_mod.hash_pin("1357"),
        parent_id=parent_id,
        teacher_id=teacher_id,
    )
    _link_student_class(class_id, student_id, "confirmed")
    consent_mod.insert_consent_row(
        user_id=parent_id,
        doc_type="chat_consent",
        doc_version=CHAT_VERSION,
        action="agreed",
        student_id=student_id,
    )
    return _new_kid_session(student_id), student_id


@pytest.mark.asyncio
async def test_pr_a_pure_greeting_zh_hk_short_circuits(client, mock_upstream):
    """A bare zh-hk greeting never dials the engine (PR-A)."""
    kid_session, student_id = _confirmed_kid_lang("zh-hk")
    ws = await _open_kid_chat(client, kid_session, student_id)

    await ws.send_json(
        {"type": "message", "capability": "chat", "message": "你好"}
    )

    events = []
    for _ in range(2):
        msg = await ws.receive()
        assert msg.type == aiohttp.WSMsgType.TEXT, msg
        events.append(json.loads(msg.data))
    assert [e["type"] for e in events] == ["content", "done"]
    assert "哈囉" in events[0]["content"]

    await ws.close()
    # zero pollution: nothing was forwarded upstream, no turn/session state
    assert mock_upstream.received == []


@pytest.mark.asyncio
async def test_pr_a_pure_greeting_en_short_circuits(client, mock_upstream):
    """An English greeting gets the English kid-friendly reply (PR-A locale)."""
    kid_session, student_id = _confirmed_kid_lang("en")
    ws = await _open_kid_chat(client, kid_session, student_id)

    await ws.send_json(
        {"type": "message", "capability": "chat", "message": "Hi!"}
    )

    events = []
    for _ in range(2):
        msg = await ws.receive()
        assert msg.type == aiohttp.WSMsgType.TEXT, msg
        events.append(json.loads(msg.data))
    assert [e["type"] for e in events] == ["content", "done"]
    assert "Hi there" in events[0]["content"]

    await ws.close()
    assert mock_upstream.received == []


@pytest.mark.asyncio
async def test_pr_a_non_greeting_still_relays(client, mock_upstream):
    """Anything beyond a bare greeting still reaches the engine (PR-A)."""
    kid_session, student_id = _confirmed_kid_lang("zh-hk")
    ws = await _open_kid_chat(client, kid_session, student_id)

    await ws.send_json(
        {"type": "message", "capability": "chat", "message": "你好，我想學數學"}
    )

    events = []
    for _ in range(5):  # 4 programmed events + auto_done
        msg = await ws.receive()
        assert msg.type == aiohttp.WSMsgType.TEXT, msg
        events.append(json.loads(msg.data))
    assert [e["type"] for e in events] == [
        "session", "stage", "content", "result", "done",
    ]

    await ws.close()
    assert mock_upstream.received
    assert mock_upstream.received[0]["message"] == "你好，我想學數學"


@pytest.mark.asyncio
async def test_pr_a_greeting_short_circuit_audited(client, mock_upstream, tmp_path):
    """PR-A short circuit is visible in the relay audit log."""
    kid_session, student_id = _confirmed_kid_lang("zh-cn")
    ws = await _open_kid_chat(client, kid_session, student_id)

    await ws.send_json(
        {"type": "message", "capability": "chat", "message": "嗨"}
    )

    for _ in range(2):
        msg = await ws.receive()
        assert msg.type == aiohttp.WSMsgType.TEXT, msg

    await ws.close()
    rows = relay_audit_mod.rows(
        event=relay_audit_mod.EVENT_GREETING_SHORT_CIRCUIT
    )
    assert rows
    assert rows[0]["student_mask"] == student_id[:8]


# ---------------------------------------------------------------------------
# PR-C — heartbeat, immediate-receipt ack, dedup, delivery audit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pr_c_ping_gets_pong_without_turn_or_audit(
    client, mock_upstream
):
    """PR-C item 1: an app-level ping is answered locally — no engine dial,
    no turn, no audit pollution (heartbeat stays invisible to monitoring)."""
    kid_session, student_id = _confirmed_kid_lang("zh-hk")
    rows_before = len(_audit())
    ws = await _open_kid_chat(client, kid_session, student_id)

    await ws.send_json({"type": "ping"})

    events = await _collect(ws, 1)
    assert events[0] == {"type": "pong"}

    await _assert_quiet(ws)
    await ws.close()
    assert mock_upstream.received == []
    assert len(_audit()) == rows_before


@pytest.mark.asyncio
async def test_pr_c_turn_frame_gets_immediate_ack_before_engine(
    client, mock_upstream
):
    """PR-C item 4: the relay acks a turn frame the instant it arrives, so a
    slow engine can never trip the client's 10s resend — the ack is the very
    first frame the child sees."""
    kid_session, student_id = _confirmed_kid_lang("zh-hk")
    ws = await _open_kid_chat(client, kid_session, student_id)

    mid = "prc-ack-0001"
    await ws.send_json(
        {
            "type": "message",
            "capability": "chat",
            "message": "我想學數學",
            "message_id": mid,
        }
    )

    events = await _collect(ws, 6)
    assert events[0] == {
        "type": "ack",
        "message_id": mid,
        "status": "received",
    }
    assert [e["type"] for e in events[1:]] == [
        "session", "stage", "content", "result", "done",
    ]

    await ws.close()
    assert mock_upstream.received
    assert mock_upstream.received[0]["message_id"] == mid


@pytest.mark.asyncio
async def test_pr_c_duplicate_message_id_dup_acks_and_never_reopens(
    client, mock_upstream
):
    """PR-C item 4/5: a re-sent message_id is answered dup-ack + completed and
    is never forwarded upstream again — one turn, one engine dial."""
    kid_session, student_id = _confirmed_kid_lang("zh-hk")
    mid = "prc-dup-0002"

    ws1 = await _open_kid_chat(client, kid_session, student_id)
    await ws1.send_json(
        {
            "type": "message",
            "capability": "chat",
            "message": "我想學數學",
            "message_id": mid,
        }
    )
    events = await _collect(ws1, 6)  # ack + session/stage/content/result/done
    assert events[0]["status"] == "received"
    assert events[-1]["type"] == "done"
    await ws1.close()
    assert len(mock_upstream.received) == 1

    # same message_id on a brand-new socket → dup-ack + completed, no replay
    ws2 = await _open_kid_chat(client, kid_session, student_id)
    await ws2.send_json(
        {
            "type": "message",
            "capability": "chat",
            "message": "我想學數學",
            "message_id": mid,
        }
    )
    events2 = await _collect(ws2, 1)
    assert events2[0] == {
        "type": "ack",
        "message_id": mid,
        "status": "dup",
        "turn_state": "completed",
    }
    await _assert_quiet(ws2)
    await ws2.close()
    assert len(mock_upstream.received) == 1
    assert len(_audit(event="turn_start")) == 1


@pytest.mark.asyncio
async def test_pr_c_dup_while_in_progress_reports_in_progress(
    client, p3_upstream
):
    """PR-C item 4: while the first copy of a message_id is still running the
    relay answers dup-ack + in_progress and never starts a second turn."""
    session, student_id = _confirmed_trio()
    await _agree_chat(session, student_id)
    mid = "prc-dup-0003"
    turn_open = asyncio.Event()
    release = asyncio.Event()

    async def script(ws, conn, idx):
        if idx == 0:
            turn_open.set()
            # hold the turn open until the test has sent the duplicate
            await release.wait()
            await ws.send_json(
                {"type": "session", "session_id": "prc_slow_001"}
            )
            await ws.send_json(
                {"type": "content", "content": "慢慢答", "session_id": "prc_slow_001"}
            )
            await ws.send_json(
                {"type": "done", "turn_id": "turn-prc-0003", "session_id": "prc_slow_001"}
            )

    p3_upstream.on_message = script

    ws = await _open_chat(client, session, student_id)
    await ws.send_json(
        {
            "type": "message",
            "capability": "chat",
            "message": "我想學數學",
            "message_id": mid,
        }
    )
    # the first frame's received-ack arrives before the engine even dials
    ack1 = await _collect(ws, 1)
    assert ack1[0]["status"] == "received"
    await asyncio.wait_for(turn_open.wait(), timeout=3.0)

    await ws.send_json(
        {
            "type": "message",
            "capability": "chat",
            "message": "我想學數學",
            "message_id": mid,
        }
    )
    dup = await _collect(ws, 1)
    assert dup[0] == {
        "type": "ack",
        "message_id": mid,
        "status": "dup",
        "turn_state": "in_progress",
    }

    release.set()
    rest = await _collect(ws, 3)  # session/content/done exactly once
    assert [e["type"] for e in rest] == ["session", "content", "done"]
    await ws.close()

    assert len(p3_upstream.frames) == 1  # never forwarded twice
    assert len(_audit(event="turn_start")) == 1


@pytest.mark.asyncio
async def test_pr_c_delivery_fail_is_audited():
    """PR-C item 5: a frame that could not reach the child is an audit row,
    not a warning-only log line (the turn40 gap)."""
    class _DeadLeg:
        def __init__(self) -> None:
            self.fails = 0

        async def send_str(self, data: str) -> None:
            self.fails += 1
            raise ConnectionResetError("leg gone")

    dead = _DeadLeg()
    relay = ws_chat_mod._ChatRelay(
        ws=dead,
        session="sess",
        upstream_url="ws://unused/",
        persona=None,
        student_mask="abcd1234",
        student_id="full-student-id",
        language="zh-hk",
    )
    relay._turn = ws_chat_mod._TurnInFlight(
        raw_frame='{"type":"message"}',
        language="zh-hk",
        student_mask="abcd1234",
    )
    relay._turn.session_id = "upstream-sess-001"
    relay._turn.turn_id = "turn-prc-fail"

    await relay._forward('{"type":"content","content":"x"}')

    assert dead.fails == 1
    rows = _audit(event="delivery_fail")
    assert rows
    assert rows[0]["student_mask"] == "abcd1234"
    assert rows[0]["session_id"] == "upstream-sess-001"
    assert rows[0]["turn_id"] == "turn-prc-fail"


@pytest.mark.asyncio
async def test_pr_c_delivery_success_has_turn_end_audit(
    client, mock_upstream
):
    """PR-C item 5: a cleanly delivered turn keeps its success evidence — a
    completed turn_end row and no delivery_fail rows."""
    kid_session, student_id = _confirmed_kid_lang("zh-hk")
    ws = await _open_kid_chat(client, kid_session, student_id)

    await ws.send_json(
        {"type": "message", "capability": "chat", "message": "我想學數學"}
    )
    events = await _collect(ws, 5)
    assert events[-1]["type"] == "done"
    await ws.close()

    end = _audit(event="turn_end")
    assert end
    assert end[-1]["final_status"] == "completed"
    assert _audit(event="delivery_fail") == []


@pytest.mark.asyncio
async def test_pr_c_subscribe_completed_replay_reaches_child(
    client, p3_upstream
):
    """PR-C item 6 resume path: subscribe_session on a completed turn is
    replayed from relay memory (content + done) — the F5-mid-turn contract,
    without re-dialing the engine."""
    session, student_id = _confirmed_trio()
    await _agree_chat(session, student_id)

    # 引擎正常完成一個 turn：session + content + done
    async def script(ws, conn, idx):
        await ws.send_json(
            {"type": "session", "session_id": "engine-sess-001"}
        )
        await ws.send_json(
            {"type": "content", "content": "之前嘅答案尾", "session_id": "engine-sess-001"}
        )
        await ws.send_json(
            {"type": "done", "turn_id": "turn-replay-001", "session_id": "engine-sess-001"}
        )

    p3_upstream.on_message = script

    ws = await _open_chat(client, session, student_id)
    await ws.send_json(
        {"type": "message", "capability": "chat", "message": "我想學數學", "message_id": "prc-replay-0001"}
    )

    # ack + session + content + done = 4 幀
    events = await _collect(ws, 4)
    assert events[0]["type"] == "ack"
    assert [e["type"] for e in events[1:]] == ["session", "content", "done"]

    # 之後嘅 subscribe_session 由 relay 本地 replay，唔 forward 引擎
    await ws.send_json(
        {"type": "subscribe_session", "session_id": "engine-sess-001"}
    )
    replay = await _collect(ws, 2)
    assert [e["type"] for e in replay] == ["content", "done"]
    assert replay[0]["content"] == "之前嘅答案尾"

    await ws.close()
    # 引擎只收過 message 幀——subscribe 唔 forward
    assert len(p3_upstream.frames) == 1
    assert p3_upstream.frames[0]["frame"]["type"] == "message"
    # subscribe 唔開新 turn：只有 message 嗰個 turn_start
    starts = _audit(event="turn_start")
    assert len(starts) == 1


@pytest.mark.asyncio
async def test_pr_c_subscribe_session_closed_surfaces_error(
    client, p3_upstream
):
    """PR-C item 6 resume path: subscribe_session with no relay-held tail is
    answered session-closed locally — no engine dial, no turn-lost scare."""
    session, student_id = _confirmed_trio()
    await _agree_chat(session, student_id)

    # 唔設 script：subscribe 唔應該 dial 引擎
    ws = await _open_chat(client, session, student_id)
    await ws.send_json(
        {"type": "subscribe_session", "session_id": "ghost-sess-999"}
    )

    events = await _collect(ws, 1)
    assert events[0]["type"] == "error"
    assert events[0]["error_code"] == "session_closed"

    await ws.close()
    # 引擎完全冇收到 subscribe 幀
    assert p3_upstream.frames == []
    # a subscribe never opens a turn
    assert _audit(event="turn_start") == []
