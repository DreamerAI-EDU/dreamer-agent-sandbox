"""Shared fixtures for Phase 2 tests."""

from __future__ import annotations

import asyncio
import json
import os
import socket
from collections.abc import AsyncGenerator
from typing import Any, Callable

import aiohttp
import aiohttp.web
import pytest
import pytest_asyncio


# ── Free port helper ──────────────────────────────────

def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ── Audit-log sink isolation (hygiene: test sink) ─────

@pytest.fixture(autouse=True, scope="session")
def _isolate_audit_log_sink(tmp_path_factory: pytest.TempPathFactory):
    """Point the repo-wide audit sink at a throwaway path for the whole run.

    ``auth/consent.py`` resolves its default sink once at import time from
    ``DREAMER_AUDIT_LOG_PATH`` (falling back to ``<repo>/audit_log.jsonl``).
    Any test that drives an audited code path without monkeypatching the
    constant would otherwise append to the real trail — the pollution this
    hygiene issue exists to kill.

    Per-test ``monkeypatch.setattr(consent_mod, "AUDIT_LOG_PATH", ...)`` still
    wins while it is active and reverts back to this sink afterwards. The env
    var is set too, so anything spawning a subprocess inherits the sink.
    """
    import auth.consent as consent_mod

    sink = tmp_path_factory.mktemp("audit_sink") / "audit_log.jsonl"
    previous = consent_mod.AUDIT_LOG_PATH
    previous_env = os.environ.get("DREAMER_AUDIT_LOG_PATH")
    consent_mod.AUDIT_LOG_PATH = str(sink)
    os.environ["DREAMER_AUDIT_LOG_PATH"] = str(sink)
    yield str(sink)
    consent_mod.AUDIT_LOG_PATH = previous
    if previous_env is None:
        os.environ.pop("DREAMER_AUDIT_LOG_PATH", None)
    else:
        os.environ["DREAMER_AUDIT_LOG_PATH"] = previous_env


# ── WS chat sticky-scope isolation (GO-22 Part B) ─────

@pytest.fixture(autouse=True)
def _clear_ws_chat_sticky_scope():
    """Clear ``auth.ws_chat._STICKY_SCOPE`` before and after every test.

    The sticky last-scope map is module-level state keyed by student id, written
    whenever a turn frame is classified, so a later test that reuses the same
    student id could inherit a leftover course scope from an earlier test in the
    same process. Clearing it on both sides keeps the relay tests
    order-independent.
    """
    import auth.ws_chat as ws_chat_mod

    ws_chat_mod._STICKY_SCOPE.clear()
    yield
    ws_chat_mod._STICKY_SCOPE.clear()


# ── Mock WS handler control ───────────────────────────

class MockWSController:
    """Controls the behaviour of the mock WebSocket server."""

    def __init__(self) -> None:
        self.sequence: list[dict[str, Any]] = []          # events to send, in order
        self.received: list[dict[str, Any]] = []          # messages received from client
        self.auto_done: bool = True                        # append {"type":"done"} after sequence
        self.close_after: int = -1                         # close after N messages (-1 = never)
        self.delay_ms: float = 0                           # delay between each send

    async def handler(self, ws: aiohttp.web.WebSocketResponse) -> None:
        """WS handler: receive messages then send the programmed sequence."""
        msg_count = 0
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                try:
                    self.received.append(json.loads(msg.data))
                except json.JSONDecodeError:
                    pass
                msg_count += 1

                # Send sequence for each incoming message
                for event in self.sequence:
                    await ws.send_json(event)
                    if self.delay_ms:
                        await asyncio.sleep(self.delay_ms / 1000)

                if self.auto_done:
                    await ws.send_json({"type": "done", "turn_id": "turn-test-001", "session_id": "auto", "seq": 999})

                if 0 < self.close_after <= msg_count:
                    await ws.close()
                    return


# ── Mock aiohttp server fixture ───────────────────────

@pytest_asyncio.fixture
async def mock_deeptutor_server() -> AsyncGenerator[
    tuple[str, int, MockWSController], None
]:
    """Spin up an aiohttp server that mocks DeepTutor HTTP + WS.

    Returns (host, port, controller).
    """
    controller = MockWSController()
    port = _free_port()
    host = "127.0.0.1"

    async def health_liveness(request: aiohttp.web.Request) -> aiohttp.web.Response:
        return aiohttp.web.Response(status=200, text="OK")

    async def health_readiness(request: aiohttp.web.Request) -> aiohttp.web.Response:
        return aiohttp.web.json_response({"status": "ok"})

    async def ws_handler(request: aiohttp.web.Request) -> aiohttp.web.WebSocketResponse:
        ws = aiohttp.web.WebSocketResponse()
        await ws.prepare(request)
        await controller.handler(ws)
        return ws

    app = aiohttp.web.Application()
    app.router.add_get("/", health_liveness)
    app.router.add_get("/api/v1/knowledge/health", health_readiness)
    app.router.add_get("/api/v1/ws", ws_handler)

    runner = aiohttp.web.AppRunner(app)
    await runner.setup()
    site = aiohttp.web.TCPSite(runner, host, port)
    await site.start()

    yield host, port, controller

    await runner.cleanup()


# ── Client fixture ────────────────────────────────────

@pytest_asyncio.fixture
async def ws_client(mock_deeptutor_server) -> AsyncGenerator[Any, None]:
    """Create a DeepTutorWSClient connected to the mock server.

    Late import so sys.path is already patched by the test module.
    """
    from agents.deeptutor_ws import DeepTutorWSClient

    host, port, _ = mock_deeptutor_server
    client = DeepTutorWSClient(ws_url=f"ws://{host}:{port}/api/v1/ws")
    # Override health URLs to match mock server
    client.liveness_url = f"http://{host}:{port}/"
    client.readiness_url = f"http://{host}:{port}/api/v1/knowledge/health"

    yield client

    await client.close()
