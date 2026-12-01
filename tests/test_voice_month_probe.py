"""GET /api/ops/voice-month — the read-only monthly voice meter ops probe.

Covered here (the probe is a machine-to-machine surface, so no kid session is
involved at all):

* correct token in ``X-Ops-Probe-Token`` → 200 with aggregate fields
* missing token / wrong token → 401, and nothing leaks about the meter
* ``DREAMER_OPS_PROBE_TOKEN`` unset → 404 (endpoint does not advertise itself)
* token smuggled in the query string → 400, never accepted as credentials
* current month has no row → ``used_seconds`` 0, not 404
* a real meter row → ``used_seconds`` / ``used_percent`` / ``remaining_percent``
  come from ``voice_month_meter`` while ``cap_seconds`` comes from
  ``voice_quota.limits()`` — the very value the monthly brake uses, env
  override included, not the raw YAML number
* strictly read-only: no INSERT/UPDATE/DDL on the meter table, and
  ``voice_quota.month_meter`` (which would run ``db.ensure_schema``) is never used
"""

from __future__ import annotations

import sqlite3

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from auth import db as auth_db
from auth import voice_quota
from auth.api import build_app

TOKEN = "ops-probe-token-for-tests"
HEADER = "X-Ops-Probe-Token"
ENDPOINT = "/api/ops/voice-month"


@pytest_asyncio.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DREAMER_DB_PATH", str(tmp_path / "ops_probe.db"))
    monkeypatch.setenv("DREAMER_OPS_PROBE_TOKEN", TOKEN)
    app = build_app()
    async with TestClient(TestServer(app)) as c:
        yield c


def _meter_table_ddl() -> str:
    return (
        "CREATE TABLE IF NOT EXISTS voice_month_meter ("
        "month TEXT PRIMARY KEY,"
        " seconds INTEGER NOT NULL DEFAULT 0,"
        " stopped_at TEXT,"
        " alerted_at TEXT,"
        " updated_at TEXT NOT NULL"
        ")"
    )


def _insert_meter_row(month: str, seconds: int, stopped_at=None, alerted_at=None) -> None:
    import os

    conn = sqlite3.connect(os.environ["DREAMER_DB_PATH"])
    try:
        conn.execute(_meter_table_ddl())
        conn.execute(
            "INSERT OR REPLACE INTO voice_month_meter"
            " (month, seconds, stopped_at, alerted_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (month, seconds, stopped_at, alerted_at, "2026-11-30T00:00:00Z"),
        )
        conn.commit()
    finally:
        conn.close()


def _meter_rows() -> list[tuple]:
    import os

    conn = sqlite3.connect(os.environ["DREAMER_DB_PATH"])
    try:
        try:
            return conn.execute(
                "SELECT month, seconds, stopped_at, alerted_at, updated_at"
                " FROM voice_month_meter"
            ).fetchall()
        except sqlite3.OperationalError:
            return []
    finally:
        conn.close()


def _expected_cap() -> int:
    """The brake's own effective value, i.e. YAML with the env override applied."""
    return voice_quota.limits()["monthly_global_seconds"]


# ---------------------------------------------------------------------------
# 1. Auth
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_correct_header_token_opens_the_probe(client):
    resp = await client.get(ENDPOINT, headers={HEADER: TOKEN})
    assert resp.status == 200, await resp.text()
    body = await resp.json()
    assert body["cap_seconds"] == _expected_cap()
    assert resp.headers.get("Cache-Control") == "no-store"


@pytest.mark.asyncio
async def test_missing_token_is_401(client):
    resp = await client.get(ENDPOINT)
    assert resp.status == 401
    body = await resp.json()
    assert body == {"error": "unauthorized"}


@pytest.mark.asyncio
async def test_wrong_token_is_401(client):
    resp = await client.get(ENDPOINT, headers={HEADER: "not-the-token"})
    assert resp.status == 401
    assert await resp.json() == {"error": "unauthorized"}


@pytest.mark.asyncio
async def test_env_unset_means_404_not_401(client, monkeypatch):
    """With no configured token the route must not even admit it exists."""
    monkeypatch.delenv("DREAMER_OPS_PROBE_TOKEN", raising=False)
    resp = await client.get(ENDPOINT, headers={HEADER: TOKEN})
    assert resp.status == 404
    assert await resp.json() == {"error": "not_found"}

    # ... and an anonymous caller gets the same 404, so probing is pointless.
    anon = await client.get(ENDPOINT)
    assert anon.status == 404


@pytest.mark.asyncio
async def test_token_in_query_string_is_refused(client):
    """Query strings are logged by the reverse proxy: never a credential slot."""
    resp = await client.get(f"{ENDPOINT}?token={TOKEN}")
    assert resp.status == 400
    assert await resp.json() == {"error": "token_in_query_not_accepted"}

    # Even with a valid header, a query-borne token is still rejected outright.
    resp2 = await client.get(f"{ENDPOINT}?probe_token={TOKEN}", headers={HEADER: TOKEN})
    assert resp2.status == 400


# ---------------------------------------------------------------------------
# 2. Body: no row this month, real row, cap source
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_row_this_month_reports_zero_not_404(client):
    resp = await client.get(ENDPOINT, headers={HEADER: TOKEN})
    assert resp.status == 200, await resp.text()
    body = await resp.json()
    assert body["month"] == voice_quota.month_key()
    assert body["used_seconds"] == 0
    assert body["used_percent"] == 0
    assert body["remaining_percent"] == 100
    assert body["stopped_at"] is None
    assert body["alerted_at"] is None
    assert body["as_of"].endswith("Z")


@pytest.mark.asyncio
async def test_existing_row_is_aggregated_from_the_meter(client):
    cap = _expected_cap()
    month = voice_quota.month_key()
    _insert_meter_row(month, 9000, stopped_at=None, alerted_at=None)

    resp = await client.get(ENDPOINT, headers={HEADER: TOKEN})
    assert resp.status == 200, await resp.text()
    body = await resp.json()

    assert body["month"] == month
    assert body["used_seconds"] == 9000
    assert body["cap_seconds"] == cap
    assert body["used_percent"] == round(9000 * 100.0 / cap, 2)
    assert body["remaining_percent"] == round(100 - round(9000 * 100.0 / cap, 2), 2)
    assert body["stopped_at"] is None


@pytest.mark.asyncio
async def test_brake_fields_pass_through(client):
    cap = _expected_cap()
    month = voice_quota.month_key()
    _insert_meter_row(
        month, cap, stopped_at="2026-11-29T03:00:00Z", alerted_at="2026-11-29T02:00:00Z"
    )
    resp = await client.get(ENDPOINT, headers={HEADER: TOKEN})
    body = await resp.json()
    assert body["used_seconds"] == cap
    assert body["used_percent"] == 100
    assert body["remaining_percent"] == 0
    assert body["stopped_at"] == "2026-11-29T03:00:00Z"
    assert body["alerted_at"] == "2026-11-29T02:00:00Z"


@pytest.mark.asyncio
async def test_cap_follows_the_env_override_not_the_yaml(client, monkeypatch):
    """The reported cap must equal what the brake uses, override included.

    Regression guard: the probe used to read config/voice_stt.yaml directly and
    ignore VOICE_MONTHLY_GLOBAL_SECONDS, so at the time of the bug (YAML still
    180000, prod env 18000) it reported a 180000 s cap — usage looked 10x
    smaller than the real brake and the app-level alert could never fire.
    """
    override = 1234
    monkeypatch.setenv("VOICE_MONTHLY_GLOBAL_SECONDS", str(override))
    month = voice_quota.month_key()
    _insert_meter_row(month, 308)

    resp = await client.get(ENDPOINT, headers={HEADER: TOKEN})
    assert resp.status == 200, await resp.text()
    body = await resp.json()

    yaml_cap = int(
        (voice_quota.voice_stt.load_config().get("limits") or {})[
            "monthly_global_seconds"
        ]
    )
    assert yaml_cap != override  # the fixture must be discriminating
    assert body["cap_seconds"] == override
    assert body["used_percent"] == round(308 * 100.0 / override, 2)
    assert voice_quota.limits()["monthly_global_seconds"] == override


def test_fallback_default_is_the_f0_cap_not_the_s0_value(monkeypatch):
    """Last-resort fallback must be the F0 allowance, so a broken config fails safe.

    ``_DEFAULTS`` is only reached when the YAML value is missing or invalid.
    Pinning it to the old S0-era 180000 s meant a lost config key silently
    loosened the brake to 50 h; at 18000 s the worst case is that voice stops
    early, which costs nothing.
    """
    monkeypatch.delenv("VOICE_MONTHLY_GLOBAL_SECONDS", raising=False)
    monkeypatch.setattr(voice_quota.voice_stt, "load_config", lambda: {"limits": {}})

    limits = voice_quota.limits()
    assert limits["monthly_global_seconds"] == 18000
    assert voice_quota._DEFAULTS["monthly_global_seconds"] == 18000


@pytest.mark.asyncio
async def test_other_month_rows_are_ignored(client):
    current = voice_quota.month_key()
    _insert_meter_row("1999-01", 123456)
    resp = await client.get(ENDPOINT, headers={HEADER: TOKEN})
    body = await resp.json()
    assert body["month"] == current
    assert body["used_seconds"] == 0


# ---------------------------------------------------------------------------
# 3. Only aggregates leave the endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_body_carries_aggregates_only(client):
    month = voice_quota.month_key()
    _insert_meter_row(month, 600)
    resp = await client.get(ENDPOINT, headers={HEADER: TOKEN})
    body = await resp.json()

    assert set(body) == {
        "month",
        "used_seconds",
        "cap_seconds",
        "used_percent",
        "remaining_percent",
        "stopped_at",
        "alerted_at",
        "as_of",
    }
    blob = await resp.text()
    for forbidden in ("student", "provider", "transcript", "audio"):
        assert forbidden not in blob.lower()


# ---------------------------------------------------------------------------
# 4. Strictly read-only
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_probe_never_writes_and_never_runs_schema_setup(client, monkeypatch):
    called = {"month_meter": 0, "ensure_schema": 0}

    def _boom_month_meter(*args, **kwargs):
        called["month_meter"] += 1
        raise AssertionError("probe must not call voice_quota.month_meter()")

    def _boom_ensure_schema(*args, **kwargs):
        called["ensure_schema"] += 1
        raise AssertionError("probe must not run db.ensure_schema()")

    monkeypatch.setattr(voice_quota, "month_meter", _boom_month_meter)
    monkeypatch.setattr(auth_db, "ensure_schema", _boom_ensure_schema)

    month = voice_quota.month_key()
    _insert_meter_row(month, 60)
    before = _meter_rows()

    resp = await client.get(ENDPOINT, headers={HEADER: TOKEN})
    assert resp.status == 200, await resp.text()

    assert called == {"month_meter": 0, "ensure_schema": 0}
    assert _meter_rows() == before
