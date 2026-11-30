"""aiohttp.web application exposing the W2 auth core (PR#1) + consent gate (PR#2).

Endpoints:
    POST /api/auth/register      teacher-only (invite code + email + password)
    POST /api/auth/login         session cookie on success; re-sign gate
    POST /api/auth/logout        delete session row + clear cookie
    GET  /api/auth/me            current user (401 when not logged in)
    POST /api/auth/verify-email  consume single-use verification token
    GET  /api/consent/docs       registered documents + current versions
    POST /api/consent/sign       append agreed row (version-checked)
    POST /api/consent/withdraw   append withdrawn row (media only; audit marker)
    GET  /api/consent/status     latest per-document consent status
    GET  /legal/privacy-policy   embedded legal page (public)
    GET  /legal/media-consent    embedded legal page (public)

Hard specs implemented here (per PR brief §3):
- Session cookie: HttpOnly + Secure + SameSite=Lax (all three flags).
- Session token: secrets.token_urlsafe(32) — server-side DB row, 7 days.
  No JWT, nothing in localStorage.
- Brute force: 5 failed logins/email → lock 15 min (429 + unified wording);
  IP 20 failures/hour → IP lock 1 hour (in-memory, see security.py).
- Unified wording: login/register/verify failures all return the same
  401/400 + "email 或密碼不正確 / 請求無效" style; no path reveals email
  existence (dummy Argon2 verify on unknown email to equalize timing).
- CSRF: all POST /api/auth/* require header `X-Requested-With: XMLHttpRequest`
  (custom-header scheme, chosen over double-submit for simplicity; browser
  same-origin SPA requests set it via fetch). Missing header → 403.
"""

from __future__ import annotations

import datetime
import hmac
import json
import logging
import math
import os
import sqlite3
import uuid
from typing import Any, Optional

from aiohttp import web

from . import classes as classes_mod
from . import consent
from . import curriculum as curriculum_mod
from . import db
from . import payments as payments_mod
from . import report_descriptors as report_descriptors_mod
from . import report_pdf_store as report_pdf_store_mod
from . import report_store as report_store_mod
from . import reports as reports_mod
from . import safety as safety_mod
from . import scores as scores_mod
from . import student_auth as student_auth_mod
from . import students as students_mod
from . import voice_quota
from . import voice_stt
from .email import send_reset_email, send_verification_email
from .security import (
    dummy_verify,
    forgot_email_limiter,
    forgot_ip_limiter,
    hash_password,
    hash_reset_token,
    ip_rate_limiter,
    new_session_token,
    new_verify_token,
    resend_email_limiter,
    resend_ip_limiter,
    validate_password_strength,
    verify_password,
)

logger = logging.getLogger("dreamer.auth.api")

SESSION_COOKIE = "auth_session"
SESSION_DAYS = 7
LOCK_FAILURES = 5
LOCK_MINUTES = 15
VERIFY_HOURS = 24
RESET_TOKEN_MINUTES = 60  # W4 PR-D §3.2 — password reset link lifetime
STEP_UP_MINUTES = 10

# Student ids are never echoed in full to the frontend (W2 PR#3 brief §3:
# "student_id 唔准出現喺任何公開 URL/前端 state" — pin-verify URL paths are
# the single documented exception). Responses carry a fixed-length prefix.
STUDENT_ID_MASK_LEN = 8

_ERR_AUTH = {"error": "email 或密碼不正確"}
_ERR_INVALID = {"error": "請求無效"}
_ERR_INVITE_INVALID = {"error": "連結無效或已過期"}
_ERR_LOCKED = {"error": "嘗試次數過多，請稍後再試"}
_ERR_FORBIDDEN = {"error": "無權操作"}
# Bridge-3d — student self-login. One wording for every failure (unknown
# join code / wrong PIN / malformed PIN / ambiguous): the body must never
# tell the caller which step failed.
_ERR_STUDENT_LOGIN = {"error": "班級代碼或 PIN 不正確"}
_ERR_STUDENT_AUTH = {"error": "請先登入"}
_ERR_STEP_UP = {"error": "需要重新驗證密碼"}
_ERR_NOTHING_TO_WITHDRAW = {"error": "未有可撤回嘅同意紀錄"}
_ERR_PRIVACY_REQUIRED = {"error": "必須同意私隱政策先可以繼續"}
_ERR_CHAT_CONSENT_REQUIRED = {"error": "必須同意 AI 對話服務同意書先可以繼續"}
# W6 PR-H: a document may only be signed / withdrawn by a role it binds.
_ERR_DOC_ROLE_SCOPE = {"error": "呢份文件唔適用於你嘅帳號角色，唔可以簽署或撤回"}

# Student profile enumerations (B24: no last_name / school / other PII).
AGE_BANDS = ("P1-P3", "P4-P6", "S1-S3")
LANG_CODES = ("en", "zh-hk", "zh-cn")


def _now_iso() -> str:
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _future_iso(**delta: int) -> str:
    return (
        datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(**delta)
    ).isoformat().replace("+00:00", "Z")


def _client_ip(request: web.Request) -> str:
    # Behind a reverse proxy, prefer X-Forwarded-For first entry; otherwise
    # fall back to the peer address. Never trust it for anything stronger
    # than rate limiting.
    xff = request.headers.get("X-Forwarded-For")
    if xff:
        return xff.split(",")[0].strip()
    peername = request.transport.get_extra_info("peername") if request.transport else None
    if peername:
        return str(peername[0])
    return "unknown"


def _public_user(row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "email": row["email"],
        "role": row["role"],
        "email_verified": bool(row["email_verified"]),
    }


async def _read_json(request: web.Request) -> Optional[dict[str, Any]]:
    try:
        payload = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    return payload


# ---------------------------------------------------------------------------
# CSRF middleware — custom header check on all auth POSTs
# ---------------------------------------------------------------------------

@web.middleware
async def csrf_guard(request: web.Request, handler):
    if request.method in ("POST", "PUT"):
        path = request.path
        protected = (
            path.startswith("/api/auth/")
            or path.startswith("/api/consent/")
            or path.startswith("/api/classes")
            or path.startswith("/api/students")
            # Bridge-3d kid console: login / logout are SPA POSTs and must
            # carry the custom header like every other auth POST.
            or path.startswith("/api/student/")
            # c1-13b voice: POST carries the kid session cookie, so it needs
            # the same custom-header CSRF scheme as the other kid surfaces.
            or path.startswith("/api/voice/")
            or path.startswith("/api/teacher/")
            or path == "/api/invites"
            # The parent 1-click confirm link is opened from an email, not
            # from the SPA — no custom header there. Every other invite POST
            # (create / resend) is an SPA call and must carry the header.
            or (
                path.startswith("/api/invites/")
                and not path.endswith("/confirm")
            )
        )
        if protected and request.headers.get("X-Requested-With") != "XMLHttpRequest":
            return web.json_response(_ERR_INVALID, status=403)
    return await handler(request)


def _session_user(request: web.Request) -> Optional[dict[str, Any]]:
    """Resolve the logged-in user from the session cookie, or None."""
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    return db.get_session_user(token)


def _log_security_warning(
    event: str, *, user_id: str, target_id: Optional[str] = None,
    detail: Optional[str] = None,
) -> None:
    """Best-effort security log line (WARNING, JSONL audit channel)."""
    consent.write_audit_log(
        {
            "timestamp": _now_iso(),
            "level": "WARNING",
            "event": event,
            "user_id": user_id,
            "target_id": target_id,
            "message": detail or event,
        }
    )


def _mask_student_id(student_id: str) -> str:
    """Fixed-length prefix — full student ids never leave the server."""
    return student_id[:STUDENT_ID_MASK_LEN]


def _public_student(row) -> dict[str, Any]:
    return {
        "id": _mask_student_id(row["id"]),
        "first_name": row["first_name"],
        "age_band": row["age_band"],
        "lang_code": row["lang_code"],
    }


def _consent_student_owned(user, student_id: Optional[str]) -> bool:
    """§0 ownership gate for sign/withdraw with a student_id.

    When no student_id is supplied the request is unconstrained (account
    level consent). When present, the student must exist and belong to the
    current user as parent (students.parent_id == user.id); a student with
    parent_id NULL (not yet bound) is rejected. Unknown ids and foreign
    students share the same 403 so the response never reveals whether a
    student id exists.
    """
    if not student_id:
        return True
    student = students_mod.get_student_by_id(student_id)
    if student is None:
        return False
    if student["parent_id"] is None:
        return False
    return student["parent_id"] == user["id"]


def _consent_doc_role_ok(user: Any, doc: dict[str, Any]) -> bool:
    """W6 PR-H: role scope gate for sign / withdraw.

    The registry `roles:` key is the single source of truth (see
    consent.doc_roles): parent paperwork (`roles: ["parent"]`) can never be
    signed or withdrawn by a teacher / admin session, and the staff notice
    can never be touched by a parent session. A document without the key
    still applies to every role, so this guard is a no-op for it.

    The role is read from the session user only — never from the request
    body — so a caller cannot widen its own scope.
    """
    try:
        role = str(user["role"] or "parent")
    except (KeyError, IndexError, TypeError):
        role = "parent"
    return role in consent.doc_roles(doc)


def _consent_resolve_student(
    user: dict[str, Any],
    raw: Optional[str],
) -> tuple[Optional[str], Optional[dict], int]:
    """Resolve a consent student_id (sign / withdraw / status?student).

    Accepts a full students.id (legacy exact path, gate identical to
    _consent_student_owned) or an 8-char mask prefix resolved within the
    caller's reachable set — the same resolution used by the PIN routes, so
    the parent dashboard's mask-only Student.id can drive per-student
    withdraw without leaking a full id to the client (PR-E).

    Returns (resolved_full_id_or_None, err_payload_or_None, http_status):
      - raw empty               -> (None, None, 0)  account-level scope
      - unique reachable match  -> (full_id, None, 0)
      - ambiguous mask          -> (None, _ERR_INVALID, 400)
      - no match / not owned    -> (None, _ERR_FORBIDDEN, 403)
        (unknown ids and foreign students share 403 — no existence hint)
    """
    if not raw:
        return None, None, 0
    student, ambiguous = students_mod.resolve_student_identifier(raw, user)
    if ambiguous:
        return None, _ERR_INVALID, 400
    if student is None:
        return None, _ERR_FORBIDDEN, 403
    # §0 ownership gate (legacy `_consent_student_owned` semantics): only the
    # bound parent may sign/withdraw/status a student — unknown, unbound and
    # foreign ids share a uniform 403 (no existence hint). Mask resolution
    # runs inside the caller's reachable set; the parent check still guards
    # the full-id exact path.
    if user["role"] != "parent" or student["parent_id"] != user["id"]:
        return None, _ERR_FORBIDDEN, 403
    return student["id"], None, 0


def _pin_authorized(user, student) -> bool:
    """Authorisation for PIN endpoints: parent owns the student, the
    teacher teaches a class containing the student, or the caller is an
    admin (reachable set = all students, matching the prefix-resolution
    scope)."""
    if user["role"] == "parent":
        return bool(student["parent_id"]) and student["parent_id"] == user["id"]
    if user["role"] == "teacher":
        return classes_mod.teacher_teaches_student(user["id"], student["id"])
    if user["role"] == "admin":
        return True
    return False


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------

async def handle_register(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    if not payload:
        return web.json_response(_ERR_INVALID, status=400)

    invite_code = str(payload.get("invite_code") or "").strip()
    email = str(payload.get("email") or "").strip().lower()
    password = payload.get("password")

    if not invite_code or not email or not isinstance(password, str) or not password:
        return web.json_response(_ERR_INVALID, status=400)

    if validate_password_strength(password) is not None:
        return web.json_response(_ERR_INVALID, status=400)

    # Unified timing: even when the email already exists we burn an Argon2
    # verify so the response time does not reveal registration status.
    existing = db.get_user_by_email(email)
    if existing is not None:
        dummy_verify(password)
        return web.json_response(_ERR_INVALID, status=400)

    invite = db.is_invite_valid(invite_code)
    if invite is None:
        dummy_verify(password)
        return web.json_response(_ERR_INVALID, status=400)

    user_id = str(uuid.uuid4())
    verify_token = new_verify_token()
    db.create_user(
        user_id=user_id,
        email=email,
        password_hash=hash_password(password),
        role="teacher",
        email_verified=False,
        email_verify_token=verify_token,
        email_verify_expires_at=_future_iso(hours=VERIFY_HOURS),
    )
    db.mark_invite_used(invite_code, user_id)

    consent.write_audit_log(
        {
            "timestamp": _now_iso(),
            "level": "INFO",
            "event": "user_registered",
            "user_id": user_id,
            "target_id": None,
            "message": "teacher account created via invite",
        }
    )

    # Fire-and-forget verification email — never blocks the response.
    sent = send_verification_email(to_addr=email, token=verify_token)
    if not sent:
        logger.warning(
            "verification email not sent for user=%s (SMTP unavailable)", user_id
        )

    user = db.get_user_by_id(user_id)
    return web.json_response({"user": _public_user(user)}, status=201)


async def handle_login(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    if not payload:
        return web.json_response(_ERR_INVALID, status=400)

    email = str(payload.get("email") or "").strip().lower()
    password = payload.get("password")
    ip = _client_ip(request)

    if not email or not isinstance(password, str) or not password:
        return web.json_response(_ERR_INVALID, status=400)

    # IP-level block (20 failures/hour, in-memory).
    if ip_rate_limiter.is_blocked(ip):
        return web.json_response(_ERR_LOCKED, status=429)

    user = db.get_user_by_email(email)
    if user is None:
        # Timing equalizer for unknown email.
        dummy_verify(password)
        return web.json_response(_ERR_AUTH, status=401)

    # Email-level lockout window.
    lock_until = user["lock_until"]
    if lock_until and lock_until > _now_iso():
        return web.json_response(_ERR_LOCKED, status=429)

    if not verify_password(password, user["password_hash"]):
        new_count = int(user["failed_logins"] or 0) + 1
        if new_count >= LOCK_FAILURES:
            db.set_user_lock(user["id"], _future_iso(minutes=LOCK_MINUTES))
            logger.warning(
                "login lock triggered email=%s ip=%s failures=%d",
                user["email"], ip, new_count,
            )
        else:
            db.increment_failed_logins(user["id"], new_count)
        ip_rate_limiter.record_failure(ip)
        return web.json_response(_ERR_AUTH, status=401)

    # Success — clear counters and create a server-side session.
    db.reset_failed_logins(user["id"])
    ip_rate_limiter.reset(ip)

    token = new_session_token()
    db.create_session(
        session_id=token,
        user_id=user["id"],
        expires_at=_future_iso(days=SESSION_DAYS),
        created_ip=ip,
    )

    # W2 PR#2 re-sign gate: required documents without a current-version
    # agreed row force the frontend to show the re-sign page.
    missing = consent.required_consent_gaps(user["id"], user["role"])

    resp = web.json_response(
        {
            "user": _public_user(user),
            "consent_required": bool(missing),
            "missing_consent": missing,
        }
    )
    resp.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=SESSION_DAYS * 24 * 3600,
        httponly=True,
        secure=True,
        samesite="Lax",
    )
    return resp


async def handle_logout(request: web.Request) -> web.Response:
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        db.delete_session(token)
    resp = web.json_response({"ok": True})
    resp.del_cookie(
        SESSION_COOKIE,
        httponly=True,
        secure=True,
        samesite="Lax",
    )
    return resp


async def handle_me(request: web.Request) -> web.Response:
    token = request.cookies.get(SESSION_COOKIE)
    user = db.get_session_user(token) if token else None
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)
    return web.json_response({"user": _public_user(user)})


async def handle_health(request: web.Request) -> web.Response:
    """GET /health and GET /api/health — liveness + readiness in one body.

    Unauthenticated by design: a probe has no session cookie, and this body
    says nothing about any user. Liveness is implied by answering at all;
    readiness is one ``SELECT 1`` against the auth DB — the cheapest check
    that still catches the failure mode we actually had (container up, DB
    locked or unreadable, every request 500s behind a green TCP port).

    Never echoes a path, a row, or an exception string: /health may be
    reachable from the public origin.
    """
    checks = {"db": "ok"}
    ok = True
    try:
        conn = db.connect()
        try:
            conn.execute("SELECT 1").fetchone()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — probe must never raise
        checks["db"] = "fail"
        ok = False
    return web.json_response(
        {
            "status": "ok" if ok else "degraded",
            "service": "dreamer-api",
            "checks": checks,
        },
        status=200 if ok else 503,
    )


async def handle_verify_email(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    if not payload:
        return web.json_response(_ERR_INVALID, status=400)

    token = str(payload.get("token") or "").strip()
    if not token:
        return web.json_response(_ERR_INVALID, status=400)

    user = db.consume_email_verify_token(token)
    if user is None:
        # Unknown / expired / already-used token — unified wording.
        return web.json_response(_ERR_INVALID, status=400)

    consent.write_audit_log(
        {
            "timestamp": _now_iso(),
            "level": "INFO",
            "event": "email_verified",
            "user_id": user["id"],
            "target_id": None,
            "message": "email verification link consumed",
        }
    )

    return web.json_response({"user": _public_user(user)})


async def handle_resend_verification(request: web.Request) -> web.Response:
    """POST /api/auth/resend-verification — re-send the verification email.

    Issue #59: an expired / lost verification link (VERIFY_HOURS = 24h) left
    the account with no self-service way back in. This endpoint rotates the
    token and mails a fresh link.

    Anti-enumeration: unknown emails, already-verified accounts and real
    resends all answer 200 {"ok": true}; the no-op paths burn a dummy Argon2
    verify so CPU timing does not reveal account state (same philosophy as
    login / forgot-password). Rate limited per-email and per-IP (20/hour
    each, in-memory — login-failure style), counted BEFORE the lookup so
    registered and unregistered emails behave identically.

    Rotating the token invalidates any older pending link immediately, so at
    most one verification link is ever live. The token itself is never
    logged (audit row carries the event only).
    """
    payload = await _read_json(request)
    if payload is None:
        # Malformed JSON body — `{}` is fine (email may come from session).
        return web.json_response(_ERR_INVALID, status=400)

    email = str(payload.get("email") or "").strip().lower()
    if not email:
        # No email in the body — fall back to the logged-in session's own
        # account (the teacher console may call this while signed in).
        session_user = _session_user(request)
        if session_user is not None:
            email = str(session_user["email"]).strip().lower()
    if not email:
        return web.json_response(_ERR_INVALID, status=400)

    ip = _client_ip(request)
    if not resend_email_limiter.allow(email) or not resend_ip_limiter.allow(ip):
        return web.json_response(_ERR_LOCKED, status=429)

    user = db.get_user_by_email(email)
    if user is None or bool(user["email_verified"]):
        # Nothing to resend: unknown address, or already verified. Identical
        # body; dummy hash keeps the timing comparable.
        dummy_verify("resend-dummy-password-not-a-real-one")
        return web.json_response({"ok": True})

    verify_token = new_verify_token()
    db.set_email_verify_token(
        user["id"], verify_token, _future_iso(hours=VERIFY_HOURS)
    )
    consent.write_audit_log(
        {
            "timestamp": _now_iso(),
            "level": "INFO",
            "event": "verification_resent",
            "user_id": user["id"],
            "target_id": None,
            "message": "verification email re-sent (token rotated)",
        }
    )

    sent = send_verification_email(to_addr=email, token=verify_token)
    if not sent:
        logger.warning(
            "verification email not re-sent for user=%s (SMTP unavailable)",
            user["id"],
        )
    return web.json_response({"ok": True})


# ---------------------------------------------------------------------------
# Forgot-password / reset-password (W4 PR-D, B-新2)
# ---------------------------------------------------------------------------

async def handle_forgot_password(request: web.Request) -> web.Response:
    """POST /api/auth/forgot-password — request a password-reset email.

    Anti-enumeration: the response is identical whether or not the email is
    registered (200 + {"ok": true}), and the unknown-email path burns a dummy
    Argon2 verify so CPU timing does not reveal account existence either.
    Rate limited per-email (3/hour) and per-IP (30/hour) — boss ruling
    2026-09-07. New tokens invalidate any older pending one (single valid
    link at a time).
    """
    payload = await _read_json(request)
    if not payload:
        return web.json_response(_ERR_INVALID, status=400)

    email = str(payload.get("email") or "").strip().lower()
    if not email:
        return web.json_response(_ERR_INVALID, status=400)

    ip = _client_ip(request)

    # Limit BEFORE the lookup so registered and unregistered emails behave
    # identically; every request counts (bombers repeat successes too).
    if not forgot_email_limiter.allow(email) or not forgot_ip_limiter.allow(ip):
        return web.json_response(_ERR_LOCKED, status=429)

    user = db.get_user_by_email(email)
    if user is None:
        # Timing equalizer for unknown email (same philosophy as login).
        dummy_verify("reset-dummy-password-not-a-real-one")
        return web.json_response({"ok": True})

    raw_token = new_verify_token()
    db.insert_password_reset_token(
        user_id=user["id"],
        token_hash=hash_reset_token(raw_token),
        expires_at=_future_iso(minutes=RESET_TOKEN_MINUTES),
    )

    base_url = classes_mod.get_frontend_base_url()
    link = f"{base_url.rstrip('/')}/reset?token={raw_token}"
    # users has no lang_code; account language comes from its students rows
    # (teacher_id / parent_id). None → email falls back to zh-hk (§3.3).
    lang = db.get_user_lang_code(user["id"]) or "zh-hk"
    sent = send_reset_email(to_addr=email, link=link, lang=lang)
    if not sent:
        logger.warning(
            "reset email not sent for user=%s (SMTP unavailable)", user["id"]
        )
    return web.json_response({"ok": True})


async def handle_reset_password(request: web.Request) -> web.Response:
    """POST /api/auth/reset-password — consume a reset token, set new password.

    Side effects on success: token marked used_at (single-use, no replay),
    ALL of the user's sessions revoked (old cookies immediately 401), and an
    audit-log row is written — the token itself is never logged (plaintext or
    hash).
    """
    payload = await _read_json(request)
    if not payload:
        return web.json_response(_ERR_INVALID, status=400)

    token = str(payload.get("token") or "").strip()
    password = payload.get("password")
    if not token or not isinstance(password, str) or not password:
        return web.json_response(_ERR_INVALID, status=400)
    if validate_password_strength(password) is not None:
        return web.json_response(_ERR_INVALID, status=400)

    user = db.consume_password_reset_token(hash_reset_token(token))
    if user is None:
        # Unknown / expired / already-used token — unified wording.
        return web.json_response(_ERR_INVITE_INVALID, status=400)

    db.update_user_password(user["id"], hash_password(password))
    db.revoke_all_sessions(user["id"])

    consent.write_audit_log(
        {
            "timestamp": _now_iso(),
            "level": "INFO",
            "event": "password_reset",
            "user_id": user["id"],
            "target_id": None,
            "message": "password reset via emailed link",
        }
    )
    return web.json_response({"ok": True})


# ---------------------------------------------------------------------------
# Step-up auth (W2 PR#4)
# ---------------------------------------------------------------------------

def _require_stepped_up(request: web.Request) -> Optional[web.Response]:
    """Fresh per-request step-up check (sessions.stepped_up_until > now).

    The session row is read on every protected request — the step-up state
    is never cached outside the request, and no separate cookie/JWT is used.
    Returns an error response when not stepped up, else None.
    """
    token = request.cookies.get(SESSION_COOKIE)
    session = db.get_session_row(token) if token else None
    if session is None:
        return web.json_response(_ERR_AUTH, status=401)
    until = session["stepped_up_until"]
    if not until or until <= _now_iso():
        return web.json_response(_ERR_STEP_UP, status=403)
    return None


async def handle_step_up(request: web.Request) -> web.Response:
    """POST /api/auth/step-up — re-authenticate the current session.

    Body carries the current account's login password (never a new password
    or a student PIN). On success the session row gains `stepped_up_until`
    = now + 10 minutes; the state lives in the server-side session only.
    Wrong passwords share the login unified wording and flow into the
    existing failed_logins / lockout machinery (no second counter).
    """
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)

    payload = await _read_json(request)
    if not payload:
        return web.json_response(_ERR_INVALID, status=400)

    password = payload.get("password")
    if not isinstance(password, str) or not password:
        return web.json_response(_ERR_INVALID, status=400)

    ip = _client_ip(request)
    if ip_rate_limiter.is_blocked(ip):
        return web.json_response(_ERR_LOCKED, status=429)

    lock_until = user["lock_until"]
    if lock_until and lock_until > _now_iso():
        return web.json_response(_ERR_LOCKED, status=429)

    if not verify_password(password, user["password_hash"]):
        new_count = int(user["failed_logins"] or 0) + 1
        if new_count >= LOCK_FAILURES:
            db.set_user_lock(user["id"], _future_iso(minutes=LOCK_MINUTES))
            logger.warning(
                "step-up lock triggered email=%s ip=%s failures=%d",
                user["email"], ip, new_count,
            )
        else:
            db.increment_failed_logins(user["id"], new_count)
        ip_rate_limiter.record_failure(ip)
        return web.json_response(_ERR_AUTH, status=401)

    db.reset_failed_logins(user["id"])
    ip_rate_limiter.reset(ip)

    token = request.cookies.get(SESSION_COOKIE)
    until = _future_iso(minutes=STEP_UP_MINUTES)
    db.set_session_stepped_up(token, until)
    return web.json_response({"ok": True, "expires_at": until})


# ---------------------------------------------------------------------------
# Consent gate (W2 PR#2)
# ---------------------------------------------------------------------------

async def handle_consent_docs(request: web.Request) -> web.Response:
    """GET /api/consent/docs — registry (current_version + required + titles)."""
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)

    documents = {}
    # public_documents() drops trial_only drafts. None today: c1-13b
    # voice_consent landed 2026-10-08 and is parent-visible like the rest.
    for doc_type, cfg in consent.public_documents().items():
        documents[doc_type] = {
            "doc_type": doc_type,
            "current_version": cfg["current_version"],
            "required": bool(cfg.get("required")),
            "roles": consent.doc_roles(cfg),
            "title_zh": cfg.get("title_zh", ""),
            "title_en": cfg.get("title_en", ""),
        }
    return web.json_response({"documents": documents})


async def handle_consent_sign(request: web.Request) -> web.Response:
    """POST /api/consent/sign — append agreed row; server checks scope + version.

    W6 PR-H: only a role the document binds may sign it (registry `roles:`);
    an out-of-scope caller gets 403 and no row is written.
    """
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)

    payload = await _read_json(request)
    if not payload:
        return web.json_response(_ERR_INVALID, status=400)

    doc_type = str(payload.get("doc_type") or "").strip()
    doc_version = str(payload.get("doc_version") or "").strip()
    student_id = str(payload.get("student_id") or "").strip() or None

    doc = consent.get_doc_config(doc_type)
    if doc is None:
        # Unknown doc_type — unified invalid wording, no hint of valid keys.
        return web.json_response(_ERR_INVALID, status=400)
    if consent.is_trial_only(doc):
        # Draft guard (no document uses it today): an unsigned draft is marked
        # by the operator for trial test accounts only — parents cannot
        # self-sign unsigned copy. Unified invalid wording, so a draft's
        # existence is not advertised.
        return web.json_response(_ERR_INVALID, status=400)
    if not _consent_doc_role_ok(user, doc):
        # W6 PR-H: a parent-scoped document is not a teacher's to sign (and
        # the staff notice is not a parent's). Checked before the version so
        # an out-of-scope caller never gets version feedback.
        return web.json_response(_ERR_DOC_ROLE_SCOPE, status=403)
    if doc_version != doc["current_version"]:
        # Refuse signing an old / fake / missing version.
        return web.json_response(_ERR_INVALID, status=400)

    # W2 PR#3 §0 / PR-E: a student_id must resolve to the caller's own
    # child (full id or mask prefix); otherwise 403 (unified, no
    # id-existence hint). Empty = account-level scope.
    sid, err, status_code = _consent_resolve_student(user, student_id)
    if err is not None:
        return web.json_response(err, status=status_code)
    student_id = sid

    consent.insert_consent_row(
        user_id=user["id"],
        doc_type=doc_type,
        doc_version=doc_version,
        action="agreed",
        ip=_client_ip(request),
        user_agent=request.headers.get("User-Agent"),
        student_id=student_id,
    )
    return web.json_response({"ok": True, "doc_type": doc_type}, status=201)


async def handle_consent_withdraw(request: web.Request) -> web.Response:
    """POST /api/consent/withdraw — append withdrawn row (never mutate old).

    media_consent: allowed only when a current-version agreed row covers
    the withdraw scope (P3-2 prior-agree gate); success writes an audit-log
    media_takedown_pending marker for the human 24h takedown flow. A second
    withdraw is rejected by the same gate — nothing to withdraw.
    voice_consent (c1-13b): allowed on the same prior-agree gate. The
    withdrawn row is what switches this child's microphone off — voice stops,
    every text feature stays; no takedown marker (no stored audio to remove).
    privacy_policy: rejected — withdrawing privacy consent equals an account
    deactivation request, handled manually via info@.
    staff_data_processing: rejected — it is a condition of holding a staff
    account (W6 PR-G); routed to info@ like an account-level matter.
    W6 PR-H: sign and withdraw are both role-scoped — a document the caller's
    role does not bind is rejected with 403 before any doc-specific handling.
    """
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)

    payload = await _read_json(request)
    if not payload:
        return web.json_response(_ERR_INVALID, status=400)

    doc_type = str(payload.get("doc_type") or "").strip()
    student_id = str(payload.get("student_id") or "").strip() or None

    if doc_type not in consent.DOC_TYPES:
        return web.json_response(_ERR_INVALID, status=400)

    doc = consent.get_doc_config(doc_type)
    if doc is None:
        return web.json_response(_ERR_INVALID, status=400)

    # W6 PR-H: role scope is checked before anything doc-specific, so the
    # privacy / staff refusals below only ever answer the role that document
    # actually binds (a teacher has no privacy_policy to "withdraw").
    if not _consent_doc_role_ok(user, doc):
        return web.json_response(_ERR_DOC_ROLE_SCOPE, status=403)

    if doc_type == "privacy_policy":
        return web.json_response(
            {
                "error": "私隱政策係使用服務嘅前提，唔可以喺度撤回；如要停用帳戶，請電郵 info@dreamer-aiedu.com",
                "email": "info@dreamer-aiedu.com",
            },
            status=400,
        )

    if doc_type == "staff_data_processing":
        # W6 PR-G: staff paperwork is not withdrawn through the API — it is a
        # condition of holding a staff account. Route to info@ so the staff
        # account / role can be reviewed as an account-level matter.
        return web.json_response(
            {
                "error": "職員資料處理守則唔可以喺度撤回；如對職員帳號或資料處理有疑問，請電郵 info@dreamer-aiedu.com",
                "email": "info@dreamer-aiedu.com",
            },
            status=400,
        )

    # W2 PR#3 §0 / PR-E: same ownership gate as sign — a student_id must
    # resolve to the caller's own child (full id or mask prefix); otherwise
    # 403. Empty = account-level scope.
    sid, err, status_code = _consent_resolve_student(user, student_id)
    if err is not None:
        return web.json_response(err, status=status_code)
    student_id = sid

    # P3-2 prior-agree gate: without a current-version agreed row covering
    # this scope there is nothing to withdraw — uniform 400, zero writes,
    # zero fake WARNING rows. This also collapses the double-withdraw path
    # (latest row already `withdrawn`) into the same gate.
    if not consent.has_withdrawable_agreement(
        user["id"], doc_type, student_id=student_id
    ):
        return web.json_response(_ERR_NOTHING_TO_WITHDRAW, status=400)

    consent.insert_consent_row(
        user_id=user["id"],
        doc_type=doc_type,
        doc_version=doc["current_version"],
        action="withdrawn",
        ip=_client_ip(request),
        user_agent=request.headers.get("User-Agent"),
        student_id=student_id,
    )

    if doc_type == "media_consent":
        consent.record_media_takedown_pending(
            user_id=user["id"], student_id=student_id
        )

    return web.json_response({"ok": True, "doc_type": doc_type})


async def handle_consent_status(request: web.Request) -> web.Response:
    """GET /api/consent/status — latest per-document consent state.

    Optional ?student=<full-id|mask> (PR-E): when present, resolves the
    student to the caller's own child and returns that student's per-doc
    state (student rows + account-level rows, latest row decides); the
    parent dashboard drives per-student withdraw from this.
    """
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)
    student_raw = (request.query.get("student") or "").strip() or None
    if student_raw:
        sid, err, status_code = _consent_resolve_student(user, student_raw)
        if err is not None:
            return web.json_response(err, status=status_code)
        return web.json_response(
            {"documents": consent.status_for_student(user["id"], sid, user["role"])}
        )
    return web.json_response(
        {"documents": consent.status_for_user(user["id"], user["role"])}
    )


async def handle_legal_page(request: web.Request) -> web.Response:
    """GET /legal/{slug} — embedded legal page (public, version from YAML)."""
    slug = request.match_info.get("slug", "")
    html = consent.render_legal_page(slug)
    if html is None:
        return web.json_response(_ERR_INVALID, status=404)
    return web.Response(
        text=html,
        content_type="text/html",
        charset="utf-8",
    )


# ---------------------------------------------------------------------------
# Classes + students + PIN + invites (W2 PR#3)
# ---------------------------------------------------------------------------

def _validate_student_profile(payload: dict[str, Any]) -> Optional[str]:
    """Validate first_name / age_band / lang_code; return error wording or
    None when valid. Raises nothing — callers map None to proceed."""
    first_name = str(payload.get("first_name") or "").strip()
    age_band = str(payload.get("age_band") or "").strip()
    lang_code = str(payload.get("lang_code") or "").strip()
    if not first_name:
        return "請求無效"
    if age_band not in AGE_BANDS:
        return "請求無效"
    if lang_code not in LANG_CODES:
        return "請求無效"
    return None


def _resolve_pin(payload: dict[str, Any]) -> tuple[str, str]:
    """Return (pin, pin_hash). Uses the supplied PIN when present and valid,
    otherwise generates one. Callers pre-validate with is_valid_pin."""
    raw = payload.get("pin")
    if raw is not None:
        pin = str(raw).strip()
        if students_mod.is_valid_pin(pin):
            return pin, students_mod.hash_pin(pin)
    pin = students_mod.generate_pin()
    return pin, students_mod.hash_pin(pin)


async def handle_create_class(request: web.Request) -> web.Response:
    """POST /api/classes — teacher creates a class (own classes only).

    W3-C: accepts optional class_type (monthly/workshop), grade_band
    (P1-P3/P4-P6/S1-S3) and is_one_on_one (0/1). Defaults keep old clients
    working: class_type=monthly, grade_band=NULL, is_one_on_one=0.
    """
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)
    if user["role"] != "teacher":
        return web.json_response(_ERR_FORBIDDEN, status=403)

    payload = await _read_json(request)
    if not payload:
        return web.json_response(_ERR_INVALID, status=400)

    name = str(payload.get("name") or "").strip()
    if not name or len(name) > 60:
        return web.json_response(_ERR_INVALID, status=400)

    class_type = str(payload.get("class_type") or "monthly").strip()
    if class_type not in ("monthly", "workshop"):
        return web.json_response(_ERR_INVALID, status=400)

    grade_band_raw = payload.get("grade_band")
    grade_band: Optional[str] = None
    if grade_band_raw not in (None, ""):
        grade_band = str(grade_band_raw).strip()
        if grade_band not in AGE_BANDS:
            return web.json_response(_ERR_INVALID, status=400)

    is_one_on_one = payload.get("is_one_on_one") in (True, 1, "1", "true")

    class_id = classes_mod.create_class(
        teacher_id=user["id"],
        name=name,
        class_type=class_type,
        grade_band=grade_band,
        is_one_on_one=is_one_on_one,
    )
    cls = classes_mod.get_class_by_id(class_id)

    consent.write_audit_log(
        {
            "timestamp": _now_iso(),
            "level": "INFO",
            "event": "class_created",
            "user_id": user["id"],
            "target_id": class_id,
            "message": "class created via /api/classes",
        }
    )

    return web.json_response(
        {
            "class": {
                "id": cls["id"],
                "name": cls["name"],
                "join_code": cls["join_code"],
                "class_type": cls["class_type"],
                "grade_band": cls["grade_band"],
                "is_one_on_one": int(cls["is_one_on_one"] or 0),
            }
        },
        status=201,
    )


async def handle_list_classes(request: web.Request) -> web.Response:
    """GET /api/classes — teacher's classes with pending/confirmed counts."""
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)
    if user["role"] != "teacher":
        return web.json_response(_ERR_FORBIDDEN, status=403)
    return web.json_response(
        {"classes": classes_mod.list_classes_for_teacher(user["id"])}
    )


async def handle_create_student(request: web.Request) -> web.Response:
    """POST /api/students — parent adds a student with a PIN.

    Response carries only the masked student id (fixed-length prefix), never
    the full id (W2 PR#3 §3). A generated PIN is echoed once so the parent
    can store it; when the parent supplied the PIN it is not echoed.
    """
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)
    if user["role"] != "parent":
        return web.json_response(_ERR_FORBIDDEN, status=403)

    payload = await _read_json(request)
    if not payload:
        return web.json_response(_ERR_INVALID, status=400)

    err = _validate_student_profile(payload)
    if err is not None:
        return web.json_response(_ERR_INVALID, status=400)

    raw_pin = payload.get("pin")
    if raw_pin is not None and not students_mod.is_valid_pin(str(raw_pin).strip()):
        return web.json_response(_ERR_INVALID, status=400)
    pin, pin_hash = _resolve_pin(payload)

    student_id = students_mod.create_student(
        parent_id=user["id"],
        first_name=str(payload["first_name"]).strip(),
        age_band=str(payload["age_band"]).strip(),
        lang_code=str(payload["lang_code"]).strip(),
        pin_hash=pin_hash,
    )
    student = students_mod.get_student_by_id(student_id)

    consent.write_audit_log(
        {
            "timestamp": _now_iso(),
            "level": "INFO",
            "event": "student_created",
            "user_id": user["id"],
            "target_id": student_id,
            "message": "student profile created via /api/students",
        }
    )

    resp = {
        "student": _public_student(student),
    }
    if raw_pin is None:
        resp["pin"] = pin
    return web.json_response(resp, status=201)


async def handle_list_students(request: web.Request) -> web.Response:
    """GET /api/students — parent's own students / teacher's class students."""
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)

    if user["role"] == "parent":
        rows = students_mod.list_students_for_parent(user["id"])
    elif user["role"] == "teacher":
        rows = classes_mod.list_students_for_teacher(user["id"])
    else:
        return web.json_response(_ERR_FORBIDDEN, status=403)

    return web.json_response(
        {"students": [_public_student(row) for row in rows]}
    )


async def handle_pin_verify(request: web.Request) -> web.Response:
    """POST /api/students/{id}/pin-verify — check a PIN against a student.

    {id} accepts a full student id (legacy) or the 8-char mask prefix; the
    prefix is resolved within the current user's reachable set (parent =
    own children, teacher = own classes, admin = all). Unique match
    proceeds; no match and unknown full ids share the same 403 wording (no
    id-existence oracle); multiple prefix matches return 400. Only the
    bound parent or a teacher teaching the student may verify. A pending
    (not yet teacher-confirmed) student is rejected with 403 等待老師確認 so
    the PIN cannot be probed before the teacher approves the binding. 10
    consecutive wrong PINs lock the student for 1 minute (429).
    """
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)

    student_id = request.match_info.get("id", "")
    student, ambiguous = students_mod.resolve_student_identifier(
        student_id, user
    )
    if ambiguous:
        return web.json_response(_ERR_INVALID, status=400)
    if student is None:
        return web.json_response(_ERR_FORBIDDEN, status=403)
    if not _pin_authorized(user, student):
        _log_security_warning(
            "pin_verify_cross_access",
            user_id=user["id"],
            target_id=student_id,
            detail="unauthorised PIN verify attempt",
        )
        return web.json_response(_ERR_FORBIDDEN, status=403)

    if not classes_mod.student_class_confirmed(student["id"]):
        return web.json_response({"error": "等待老師確認"}, status=403)

    # Lockout bookkeeping is keyed by the resolved full student id — never
    # by the raw {id} path segment (which may be an 8-char mask prefix).
    lock_remaining = students_mod.pin_lock_remaining(student["id"])
    if lock_remaining is not None:
        return web.json_response(_ERR_LOCKED, status=429)

    payload = await _read_json(request)
    if not payload:
        return web.json_response(_ERR_INVALID, status=400)
    pin = str(payload.get("pin") or "").strip()
    if not students_mod.is_valid_pin(pin):
        return web.json_response(_ERR_INVALID, status=400)

    if student["pin_hash"] is None:
        # Data anomaly: a confirmed student without a PIN hash. Return the
        # uniform wrong-PIN wording (never a 500 from verify_pin(None)),
        # do NOT touch the lockout counter (not a guessing failure) and
        # leave a server-side WARNING trail for the operator.
        _log_security_warning(
            "pin_verify_null_pinhash",
            user_id=user["id"],
            target_id=student["id"],
            detail="confirmed student has NULL pin_hash",
        )
        return web.json_response({"error": "PIN 不正確"}, status=401)

    if not students_mod.verify_pin(pin, student["pin_hash"]):
        count = students_mod.record_pin_failure(student["id"])
        if count == 0 and students_mod.pin_lock_remaining(student["id"]) is not None:
            _log_security_warning(
                "pin_locked",
                user_id=user["id"],
                target_id=student["id"],
                detail="student PIN locked after 10 consecutive failures",
            )
        return web.json_response({"error": "PIN 不正確"}, status=401)

    students_mod.clear_pin_failures(student["id"])
    return web.json_response({"ok": True})


async def handle_pin_reset(request: web.Request) -> web.Response:
    """POST /api/students/{id}/pin-reset — parent/teacher resets a PIN.

    {id} accepts a full student id (legacy) or the 8-char mask prefix
    resolved within the current user's reachable set (same rules as
    pin-verify: unique match proceeds, no match 403, multiple matches 400).
    New PIN is supplied in the payload or generated server-side. The reset
    is audit-logged (INFO) with user + student ids.
    """
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)

    student_id = request.match_info.get("id", "")
    student, ambiguous = students_mod.resolve_student_identifier(
        student_id, user
    )
    if ambiguous:
        return web.json_response(_ERR_INVALID, status=400)
    if student is None:
        return web.json_response(_ERR_FORBIDDEN, status=403)
    if not _pin_authorized(user, student):
        _log_security_warning(
            "pin_reset_cross_access",
            user_id=user["id"],
            target_id=student_id,
            detail="unauthorised PIN reset attempt",
        )
        return web.json_response(_ERR_FORBIDDEN, status=403)

    payload = await _read_json(request)
    if not payload:
        return web.json_response(_ERR_INVALID, status=400)
    raw_pin = payload.get("pin")
    if raw_pin is not None and not students_mod.is_valid_pin(str(raw_pin).strip()):
        return web.json_response(_ERR_INVALID, status=400)
    pin, pin_hash = _resolve_pin(payload)

    # Write by the resolved full student id. {id} may be an 8-char mask
    # prefix, and set_pin(mask, ...) matches zero rows while still returning
    # a 200 — the PIN would silently stay unchanged.
    updated = students_mod.set_pin(student["id"], pin_hash)
    if updated == 0:
        _log_security_warning(
            "pin_reset_no_row",
            user_id=user["id"],
            target_id=student["id"],
            detail="set_pin matched no student row after a successful resolve",
        )
        return web.json_response(_ERR_INTERNAL, status=500)
    consent.write_audit_log(
        {
            "timestamp": _now_iso(),
            "level": "INFO",
            "event": "pin_reset",
            "user_id": user["id"],
            "student_id": student["id"],
        }
    )
    resp = {"ok": True}
    if raw_pin is None:
        resp["pin"] = pin
    return web.json_response(resp)


async def handle_create_invite(request: web.Request) -> web.Response:
    """POST /api/invites — teacher invites a parent to a class.

    Creates student + pending class_students + 72h invite in one shot,
    then sends the bilingual confirmation email (fire-and-forget). Rate
    limited to 20 invites+resends per teacher per day (429 when exceeded).
    """
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)
    if user["role"] != "teacher":
        return web.json_response(_ERR_FORBIDDEN, status=403)

    payload = await _read_json(request)
    if not payload:
        return web.json_response(_ERR_INVALID, status=400)

    err = _validate_student_profile(payload)
    if err is not None:
        return web.json_response(_ERR_INVALID, status=400)

    parent_email = str(payload.get("parent_email") or "").strip().lower()
    if not parent_email or "@" not in parent_email or len(parent_email) > 255:
        return web.json_response(_ERR_INVALID, status=400)

    class_id = str(payload.get("class_id") or "").strip()
    cls = classes_mod.get_class_by_id(class_id)
    if cls is None or cls["teacher_id"] != user["id"]:
        _log_security_warning(
            "invite_cross_teacher",
            user_id=user["id"],
            target_id=class_id,
            detail="attempted to invite into a class owned by another teacher",
        )
        return web.json_response(_ERR_FORBIDDEN, status=403)

    if classes_mod.daily_invite_count(user["id"]) >= classes_mod.DAILY_INVITE_LIMIT:
        return web.json_response({"error": "今日邀請名額已用完"}, status=429)

    raw_pin = payload.get("pin")
    if raw_pin is not None and not students_mod.is_valid_pin(str(raw_pin).strip()):
        return web.json_response(_ERR_INVALID, status=400)
    pin, pin_hash = _resolve_pin(payload)

    student_id, token = classes_mod.create_invite_flow(
        teacher_id=user["id"],
        class_id=class_id,
        first_name=str(payload["first_name"]).strip(),
        age_band=str(payload["age_band"]).strip(),
        lang_code=str(payload["lang_code"]).strip(),
        pin_hash=pin_hash,
        parent_email=parent_email,
    )
    base_url = classes_mod.get_frontend_base_url()
    classes_mod.send_invite_email(
        to_addr=parent_email, token=token, base_url=base_url
    )
    consent.write_audit_log(
        {
            "timestamp": _now_iso(),
            "level": "INFO",
            "event": "invite_created",
            "user_id": user["id"],
            "teacher_id": user["id"],
            "class_id": class_id,
            "student_id": student_id,
            "parent_email": parent_email,
        }
    )
    resp = {"message": "邀請已發送"}
    if raw_pin is None:
        resp["pin"] = pin
    return web.json_response(resp, status=201)


async def handle_invite_public(request: web.Request) -> web.Response:
    """GET /api/invites/{token} — public read-only invite lookup.

    The token itself is the credential (same trust level as confirm, no
    login session required). Returns only the four public fields:
    first_name / age_band / lang_code / parent_email (the invite's parent
    address, echoed back for the parent to double-check). Invalid /
    expired / used / superseded tokens all map to the same 400 wording as
    confirm (_ERR_INVITE_INVALID). GET is never CSRF-protected (the guard
    only inspects POSTs); a basic per-IP rate limit applies. The full
    student id is never returned.
    """
    token = request.match_info.get("token", "")
    ip = _client_ip(request)

    if ip_rate_limiter.is_blocked(ip):
        return web.json_response(_ERR_LOCKED, status=429)

    info = classes_mod.get_invite_public_by_token(token)
    if info is None:
        ip_rate_limiter.record_failure(ip)
        return web.json_response(_ERR_INVITE_INVALID, status=400)

    ip_rate_limiter.reset(ip)
    return web.json_response(info)


async def handle_confirm_invite(request: web.Request) -> web.Response:
    """POST /api/invites/{token}/confirm — parent 1-click confirm.

    Called from the email link (no X-Requested-With, CSRF-exempt by design).
    privacy_policy and chat_consent agreements are both mandatory (W6
    PR-D: one checkbox binds the two required consents; the API keeps
    both flags explicit so no caller can half-sign): without both the
    whole confirm is rejected and no rows are written. Creates the parent account (verified)
    + consent rows + parent binding + session in one transaction.
    """
    token = request.match_info.get("token", "")
    payload = await _read_json(request)
    if not payload:
        return web.json_response(_ERR_INVALID, status=400)

    password = payload.get("password")
    if validate_password_strength(password) is not None:
        return web.json_response(_ERR_INVALID, status=400)

    privacy_agreed = payload.get("privacy_policy")
    if not isinstance(privacy_agreed, bool) or not privacy_agreed:
        # P3-4: explicit wording — privacy_policy is the mandatory gate.
        return web.json_response(_ERR_PRIVACY_REQUIRED, status=400)
    chat_agreed = payload.get("chat_consent")
    if not isinstance(chat_agreed, bool) or not chat_agreed:
        # W6 PR-D: register binds privacy + chat to one required checkbox;
        # the API keeps both flags explicit so no caller can half-sign.
        return web.json_response(_ERR_CHAT_CONSENT_REQUIRED, status=400)
    media_agreed = bool(payload.get("media_consent"))

    privacy_doc = consent.get_doc_config("privacy_policy")
    chat_doc = consent.get_doc_config("chat_consent")
    media_doc = consent.get_doc_config("media_consent")
    if privacy_doc is None or chat_doc is None or media_doc is None:
        return web.json_response(_ERR_INVALID, status=400)

    parent_user_id = str(uuid.uuid4())
    session_id = new_session_token()
    expires_at = _future_iso(days=SESSION_DAYS)
    result = classes_mod.confirm_invite_flow(
        token=token,
        parent_user_id=parent_user_id,
        password_hash=hash_password(password),
        privacy_version=privacy_doc["current_version"],
        chat_version=chat_doc["current_version"],
        media_version=media_doc["current_version"],
        media_agreed=media_agreed,
        session_id=session_id,
        session_expires_at=expires_at,
        ip=_client_ip(request),
        user_agent=request.headers.get("User-Agent"),
    )
    if result is None:
        return web.json_response(_ERR_INVITE_INVALID, status=400)

    consent.write_audit_log(
        {
            "timestamp": _now_iso(),
            "level": "INFO",
            "event": "invite_confirmed",
            "user_id": parent_user_id,
            "parent_user_id": parent_user_id,
            "student_id": result["student_id"],
            "class_id": result["class_id"],
        }
    )
    # W3-C 通知-1 — email the class teacher (class-owner route, never
    # hardcoded). Fail-silent + audited; never blocks the confirm flow.
    _notify_teacher_pending(
        class_id=result["class_id"],
        student_id=result["student_id"],
        actor_user_id=parent_user_id,
    )
    resp = web.json_response(
        {"ok": True, "user": {"id": parent_user_id, "email": result["parent_email"]}},
        status=201,
    )
    resp.set_cookie(
        SESSION_COOKIE,
        session_id,
        max_age=SESSION_DAYS * 86400,
        httponly=True,
        secure=True,
        samesite="Lax",
    )
    return resp


async def handle_resend_invite(request: web.Request) -> web.Response:
    """POST /api/invites/{token}/resend — teacher re-sends an invite link.

    Old token is superseded (single valid link at a time). Shares the daily
    invite budget. Cross-teacher / already-used tokens are rejected.
    """
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)
    if user["role"] != "teacher":
        return web.json_response(_ERR_FORBIDDEN, status=403)

    token = request.match_info.get("token", "")
    payload = await _read_json(request)
    if not payload:
        return web.json_response(_ERR_INVALID, status=400)

    invite = classes_mod.get_invite_by_token(token)
    if invite is None:
        return web.json_response(_ERR_INVALID, status=400)
    if invite["created_by"] != user["id"]:
        _log_security_warning(
            "invite_resend_cross_teacher",
            user_id=user["id"],
            target_id=token,
            detail="attempted to resend another teacher's invite",
        )
        return web.json_response(_ERR_FORBIDDEN, status=403)
    if invite["used_at"] is not None:
        return web.json_response(_ERR_INVALID, status=400)

    if classes_mod.daily_invite_count(user["id"]) >= classes_mod.DAILY_INVITE_LIMIT:
        return web.json_response({"error": "今日邀請名額已用完"}, status=429)

    new_email = str(payload.get("parent_email") or "").strip().lower() or None
    if new_email is not None and (
        "@" not in new_email or len(new_email) > 255
    ):
        return web.json_response(_ERR_INVALID, status=400)

    new_token = classes_mod.resend_invite(
        teacher_id=user["id"], token=token, new_parent_email=new_email
    )
    base_url = classes_mod.get_frontend_base_url()
    classes_mod.send_invite_email(
        to_addr=(new_email or invite["parent_email"]),
        token=new_token,
        base_url=base_url,
    )
    consent.write_audit_log(
        {
            "timestamp": _now_iso(),
            "level": "INFO",
            "event": "invite_resent",
            "user_id": user["id"],
            "teacher_id": user["id"],
            "class_id": invite["class_id"],
            "student_id": invite["student_id"],
            "old_token": token,
            "new_token": new_token,
        }
    )
    return web.json_response({"message": "邀請已重發"})


async def handle_confirm_class_student(request: web.Request) -> web.Response:
    """POST /api/classes/{id}/confirm — teacher approves a pending binding.

    Four conditions enforced in the DAO: own class / student in class /
    status=pending / parent already bound. Cross-teacher attempts are
    logged as security WARNING before the unified 403.
    """
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)
    if user["role"] != "teacher":
        return web.json_response(_ERR_FORBIDDEN, status=403)

    class_id = request.match_info.get("id", "")
    payload = await _read_json(request)
    if not payload:
        return web.json_response(_ERR_INVALID, status=400)
    student_id = str(payload.get("student_id") or "").strip()
    if not student_id:
        return web.json_response(_ERR_INVALID, status=400)

    cls = classes_mod.get_class_by_id(class_id)
    if cls is not None and cls["teacher_id"] != user["id"]:
        _log_security_warning(
            "class_confirm_cross_teacher",
            user_id=user["id"],
            target_id=class_id,
            detail="attempted to confirm a class owned by another teacher",
        )

    ok, reason = classes_mod.confirm_class_student(
        teacher_id=user["id"], class_id=class_id, student_id=student_id
    )
    if not ok:
        if reason == "forbidden":
            return web.json_response(_ERR_FORBIDDEN, status=403)
        return web.json_response(_ERR_INVALID, status=400)

    consent.write_audit_log(
        {
            "timestamp": _now_iso(),
            "level": "INFO",
            "event": "class_student_confirmed",
            "user_id": user["id"],
            "teacher_id": user["id"],
            "class_id": class_id,
            "student_id": student_id,
        }
    )
    # W3-C 通知-2 — email the parent (formal, parent-facing tone) after the
    # teacher confirms. Fail-silent + audited; never blocks the response.
    _notify_parent_confirmed(
        class_id=class_id,
        student_id=student_id,
        actor_user_id=user["id"],
    )
    return web.json_response({"ok": True, "status": "confirmed"})


# ---------------------------------------------------------------------------
# W3-C lifecycle notifications (通知-1 / 通知-2) + teacher pending console
# ---------------------------------------------------------------------------

def _notify_teacher_pending(
    *, class_id: str, student_id: str, actor_user_id: str
) -> None:
    """通知-1 — email the class teacher after a parent confirms an invite.

    Recipient routing follows the class owner (classes.teacher_id), never a
    hardcoded address. Fail-silent contract: SMTP failures only downgrade
    the audit level, they never raise into the confirm flow.
    """
    info = classes_mod.teacher_notify_info(class_id=class_id, student_id=student_id)
    if info is None:
        consent.write_audit_log(
            {
                "timestamp": _now_iso(),
                "level": "WARNING",
                "event": "notify_teacher_pending_skipped",
                "user_id": actor_user_id,
                "class_id": class_id,
                "student_id": student_id,
                "detail": "teacher_notify_info returned None (no class row)",
            }
        )
        return
    ok = classes_mod.send_teacher_pending_notice(
        to_addr=info["teacher_email"],
        student_label=classes_mod.student_label(info),
        class_name=info["class_name"],
        base_url=classes_mod.get_frontend_base_url(),
    )
    consent.write_audit_log(
        {
            "timestamp": _now_iso(),
            "level": "INFO" if ok else "WARNING",
            "event": "notify_teacher_pending",
            "user_id": actor_user_id,
            "teacher_id": info["teacher_id"],
            "class_id": class_id,
            "student_id": student_id,
            "to": info["teacher_email"],
            "ok": ok,
        }
    )


def _notify_parent_confirmed(
    *, class_id: str, student_id: str, actor_user_id: str
) -> None:
    """通知-2 — email the parent after the teacher confirms the binding.

    Parent-facing, formal tone (spec §7-3). Fail-silent + audited.
    """
    info = classes_mod.parent_notify_info(class_id=class_id, student_id=student_id)
    if info is None:
        consent.write_audit_log(
            {
                "timestamp": _now_iso(),
                "level": "WARNING",
                "event": "notify_parent_confirmed_skipped",
                "user_id": actor_user_id,
                "class_id": class_id,
                "student_id": student_id,
                "detail": "parent_notify_info returned None (not confirmed)",
            }
        )
        return
    ok = classes_mod.send_parent_confirmed_notice(
        to_addr=info["parent_email"],
        student_label=classes_mod.student_label(info),
        class_name=info["class_name"],
    )
    consent.write_audit_log(
        {
            "timestamp": _now_iso(),
            "level": "INFO" if ok else "WARNING",
            "event": "notify_parent_confirmed",
            "user_id": actor_user_id,
            "parent_user_id": info["parent_id"],
            "class_id": class_id,
            "student_id": student_id,
            "to": info["parent_email"],
            "ok": ok,
        }
    )


async def handle_class_pending(request: web.Request) -> web.Response:
    """GET /api/classes/{id}/pending — teacher console pending list.

    Teacher-only; cross-teacher attempts are WARNING-logged then rejected
    with the unified 403 (DAO returns None for a foreign/unowned class).
    Returns full student ids — this is the trusted teacher surface, never
    the parent-side 8-char mask.
    """
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)
    if user["role"] != "teacher":
        return web.json_response(_ERR_FORBIDDEN, status=403)

    class_id = request.match_info.get("id", "")
    cls = classes_mod.get_class_by_id(class_id)
    if cls is not None and cls["teacher_id"] != user["id"]:
        _log_security_warning(
            "class_pending_cross_teacher",
            user_id=user["id"],
            target_id=class_id,
            detail="attempted to list pending students of another teacher's class",
        )
    pending = classes_mod.list_class_pending_students(
        teacher_id=user["id"], class_id=class_id
    )
    if pending is None:
        return web.json_response(_ERR_FORBIDDEN, status=403)
    return web.json_response({"class_id": class_id, "pending": pending})


# ---------------------------------------------------------------------------
# W3-B Parent Dashboard + Teacher progress lens (shared reports layer)
# ---------------------------------------------------------------------------


async def handle_parent_report(request: web.Request) -> web.Response:
    """GET /api/parent/report?student_id=<mask|full>&period=cycle|weekly|journey

    Parent-only. The identifier is resolved inside the parent's reachable set
    (8-char mask or full id) and the canonical Parent Report envelope is
    returned with the embedded student_id masked to the fixed-length prefix.
    """
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)
    if user["role"] != "parent":
        return web.json_response(_ERR_FORBIDDEN, status=403)

    query = request.query
    identifier = (query.get("student_id") or "").strip()
    period = (query.get("period") or "cycle").strip()
    if not identifier:
        return web.json_response(_ERR_INVALID, status=400)
    if period not in reports_mod.PARENT_PERIODS:
        return web.json_response(_ERR_INVALID, status=400)

    student, ambiguous = students_mod.resolve_student_identifier(identifier, user)
    if ambiguous:
        return web.json_response(_ERR_INVALID, status=400)
    if student is None or not students_mod.can_access_student(user, student):
        return web.json_response(_ERR_FORBIDDEN, status=403)

    report = reports_mod.parent_report_for_student(
        student, period, include_safety=True, mask_student_id=True
    )
    # PR-5a ① — the LIVE path builds its envelope straight from the agent, so
    # the forbidden slots (incl. the machine `mode`) have to be dropped here
    # too; the stored path gets them removed by _mask_report_payload. Teacher
    # surfaces call parent_report_for_student directly and keep `mode`.
    return web.json_response(_scrub_parent_keys(report))


async def handle_teacher_class_progress(request: web.Request) -> web.Response:
    """GET /api/teacher/classes/{id}/progress - teacher lens class rollups.

    Teacher-only; a foreign/unowned class returns the unified 403 (cross-
    teacher attempts are WARNING-logged, same discipline as class pending).
    Full student ids are returned - this is the trusted teacher console
    surface, never the parent-side 8-char mask.
    """
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)
    if user["role"] != "teacher":
        return web.json_response(_ERR_FORBIDDEN, status=403)

    class_id = request.match_info.get("id", "")
    cls = classes_mod.get_class_by_id(class_id)
    if cls is not None and cls["teacher_id"] != user["id"]:
        _log_security_warning(
            "class_progress_cross_teacher",
            user_id=user["id"],
            target_id=class_id,
            detail="attempted to read progress of another teacher's class",
        )
    payload = reports_mod.teacher_class_progress(
        teacher_id=user["id"], class_id=class_id
    )
    if payload is None:
        return web.json_response(_ERR_FORBIDDEN, status=403)
    return web.json_response(payload)


async def handle_teacher_student_progress(request: web.Request) -> web.Response:
    """GET /api/teacher/student/{id}/progress - teacher drill-down view.

    Teacher-only. The identifier is resolved inside the teacher's reachable
    set and the teacher must teach that student (unified 403). Response is
    the canonical Parent Report for the requested period plus a sanitised
    assessment history - internal labels / confidence / rubric ids / evidence
    never leave the server (P-series red line).
    """
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)
    if user["role"] != "teacher":
        return web.json_response(_ERR_FORBIDDEN, status=403)

    query = request.query
    identifier = (request.match_info.get("id") or "").strip()
    period = (query.get("period") or "cycle").strip()
    if not identifier:
        return web.json_response(_ERR_INVALID, status=400)
    if period not in reports_mod.PARENT_PERIODS:
        return web.json_response(_ERR_INVALID, status=400)

    student, ambiguous = students_mod.resolve_student_identifier(identifier, user)
    if ambiguous:
        return web.json_response(_ERR_INVALID, status=400)
    if student is None:
        return web.json_response(_ERR_FORBIDDEN, status=403)

    payload = reports_mod.teacher_student_progress(
        teacher_id=user["id"], student=student, period=period
    )
    if payload is None:
        return web.json_response(_ERR_FORBIDDEN, status=403)
    return web.json_response(payload)


# ---------------------------------------------------------------------------
# PR-2 teacher weekly scoring (设计书 v1.1 §4.4, boss work order 2026-10-15)
# ---------------------------------------------------------------------------


async def handle_teacher_score_put(request: web.Request) -> web.Response:
    """PUT /api/teacher/scores — weekly teacher score write (PR-2, §4.4).

    Teacher-only. Idempotent overwrite: re-scoring the same
    (student_id, week_no, skill_code) updates the existing row — the old
    value is appended to the append-only teacher_score_audit first, never
    silently discarded (revoke via score_0_3=null clears the score the same
    way). The student's age_band is read from the students table
    server-side, never trusted from the client.

    Boundary violations (week_no / skill_code / score_0_3 / evidence length)
    are rejected at the API layer with 422 and write nothing — the DB CHECK
    is the last line, not the first. Cross-class / unowned-class attempts
    are the unified 403 and WARNING-logged (same discipline as class
    pending). Responses carry only the 8-char student mask.
    """
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)
    if user["role"] != "teacher":
        return web.json_response(_ERR_FORBIDDEN, status=403)

    payload = await _read_json(request)
    if payload is None:
        return web.json_response(_ERR_INVALID, status=400)

    student_id = (payload.get("student_id") or "").strip()
    class_id = (payload.get("class_id") or "").strip()
    week_no = payload.get("week_no")
    skill_code = (payload.get("skill_code") or "").strip().upper()
    score = payload.get("score_0_3")
    evidence = payload.get("evidence_text")

    # ---- API-layer boundary gate (422; DB CHECK is the last line) ----
    if not student_id or not class_id:
        return web.json_response(_ERR_INVALID, status=422)
    if isinstance(week_no, bool) or not isinstance(week_no, (int, float)):
        return web.json_response(_ERR_INVALID, status=422)
    if isinstance(week_no, float) and not week_no.is_integer():
        return web.json_response(_ERR_INVALID, status=422)
    week_no = int(week_no)
    if week_no < scores_mod.WEEK_MIN or week_no > scores_mod.WEEK_MAX:
        return web.json_response(_ERR_INVALID, status=422)
    if skill_code not in scores_mod.SKILL_CODES:
        return web.json_response(_ERR_INVALID, status=422)
    if score is not None:
        if isinstance(score, bool) or not isinstance(score, int):
            return web.json_response(_ERR_INVALID, status=422)
        if score < scores_mod.SCORE_MIN or score > scores_mod.SCORE_MAX:
            return web.json_response(_ERR_INVALID, status=422)
    if evidence is not None:
        if not isinstance(evidence, str):
            return web.json_response(_ERR_INVALID, status=422)
        if len(evidence) > scores_mod.EVIDENCE_MAX_CHARS:
            return web.json_response(_ERR_INVALID, status=422)
    else:
        evidence = ""

    # ---- ownership: class owned by the teacher + student confirmed ----
    cls = classes_mod.get_class_by_id(class_id)
    if cls is None or cls["teacher_id"] != user["id"]:
        _log_security_warning(
            "teacher_score_cross_teacher",
            user_id=user["id"],
            target_id=class_id,
            detail="attempted to score a class owned by another teacher",
        )
        return web.json_response(_ERR_FORBIDDEN, status=403)
    if not classes_mod.student_in_class_confirmed(class_id, student_id):
        _log_security_warning(
            "teacher_score_student_not_in_class",
            user_id=user["id"],
            target_id=student_id[:STUDENT_ID_MASK_LEN],
            detail="attempted to score a student outside the confirmed roster",
        )
        return web.json_response(_ERR_FORBIDDEN, status=403)
    student = students_mod.get_student_by_id(student_id)
    if student is None:
        # unified 403 — a missing student id must not be distinguishable
        return web.json_response(_ERR_FORBIDDEN, status=403)

    result = scores_mod.upsert_teacher_score(
        student_id=student_id,
        class_id=class_id,
        week_no=week_no,
        skill_code=skill_code,
        score=score,
        evidence=evidence,
        teacher_id=user["id"],
        age_band=student["age_band"],
        lang_code=student["lang_code"],
    )
    return web.json_response(
        {
            "ok": True,
            "student_id": _mask_student_id(student_id),
            "week_no": week_no,
            "skill_code": skill_code,
            "status": result["status"],
            "assessment_log_id": result["id"],
        }
    )


# ---------------------------------------------------------------------------
# PR-3 report persistence API (design book v1.1 §4.1 / §4.4)
#
#   POST /api/teacher/reports/generate          draft  (one-pending -> 409+link)
#   GET  /api/teacher/reports                   list   (status filter)
#   PUT  /api/teacher/reports/{report_id}       edit   (pending_review only)
#   POST /api/teacher/reports/{report_id}/approve|reject   state transitions
#   GET  /api/parent/reports                    approved-only, ownership gated
#   GET  /api/{teacher|parent}/reports/{report_id}/pdf   PR-6 B5, approved only
#
# The state machine lives in auth/report_store.py; the DB is the last line
# (one-pending partial unique index + no-DELETE + append-only teacher_edits
# triggers, migrations/phase8i). This layer owns the HTTP semantics: 422 for
# shape violations, 403 for ownership, 404 for unknown ids, 409 for the
# one-pending gate and for illegal transitions (T-7).
# ---------------------------------------------------------------------------

_ERR_REPORT_NOT_FOUND = {"error": "報告唔存在"}
_ERR_REPORT_STATE = {"error": "報告狀態唔允許呢個操作"}
_ERR_REPORT_ALREADY_PENDING = {"error": "已有待審報告，請先處理"}
#: PR-6 §S2 — machine code only (documents the failure for the client); no new
#: user-facing copy is introduced by the PDF pipeline.
_ERR_REPORT_PDF = {"ok": False, "error": "report_pdf_unavailable"}


class ReportPdfError(RuntimeError):
    """PDF render / store / hash-verification failure (PR-6 §S2).

    Approval fails closed on this error — an approved row never exists
    without bytes behind it.
    """


def _report_draft_url(report_id: str) -> str:
    """Front-end draft route returned with the 409 (§4.4 409＋草稿链接)."""
    return f"/teacher/reports/{report_id}"


def _report_conflict(exc: "report_store_mod.ReportConflict") -> web.Response:
    """409 for the one-pending gate (carries the blocking draft) and for
    illegal state transitions (carries the current status only)."""
    existing = exc.existing
    if existing is None:
        return web.json_response(dict(_ERR_REPORT_STATE), status=409)
    body: dict[str, Any] = dict(_ERR_REPORT_ALREADY_PENDING)
    body["report_id"] = existing["report_id"]
    body["version"] = existing["version"]
    body["status"] = existing["status"]
    body["draft_url"] = _report_draft_url(existing["report_id"])
    return web.json_response(body, status=409)


def _report_week_window(payload: dict[str, Any]) -> Optional[tuple[int, int]]:
    """Validate week_from/week_to (audit window) or None when malformed."""
    out: list[int] = []
    for key, default in (("week_from", 1), ("week_to", 8)):
        value = payload.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        if isinstance(value, float) and not value.is_integer():
            return None
        value = int(value)
        if value < report_store_mod.WEEK_MIN or value > report_store_mod.WEEK_MAX:
            return None
        out.append(value)
    if out[0] > out[1]:
        return None
    return out[0], out[1]


def _teacher_report_view(row: dict[str, Any]) -> dict[str, Any]:
    view = dict(row)
    view["draft_url"] = _report_draft_url(row["report_id"])
    return view


# PR-5 §B4 / T-5 — slots that must not exist in ANY parent-facing payload.
# The agent envelope carries these for internal callers; the parent copy is
# scrubbed at the projection boundary so the gate is "key absent" rather than
# "key present but null" (a null still proves the internal slot leaked).
_PARENT_FORBIDDEN_KEYS = frozenset(
    {
        "kid_label",
        "citations",
        "cost",
        "cost_summary",
        "teacher_edits",
        "review",
        "internal_label",
        "last_label_internal",
        # PR-5a ① — P1 sweep (9678a37) fixed the render layer only; the stored
        # projection now drops the machine slot itself ("mode": "parent_report"
        # is a generator artifact, not parent copy). The teacher surface keeps
        # it, so this lives here and NOT in the agent envelope.
        "mode",
    }
)


def _scrub_parent_keys(node: Any) -> Any:
    """Recursively drop the banned envelope slots (§B4 / T-5)."""
    if isinstance(node, dict):
        return {
            key: _scrub_parent_keys(value)
            for key, value in node.items()
            if key not in _PARENT_FORBIDDEN_KEYS
        }
    if isinstance(node, list):
        return [_scrub_parent_keys(item) for item in node]
    return node


def _mask_report_payload(payload: Any) -> Any:
    """Parent-facing copy of a stored envelope (PR-5 §4.3 / §B4 / T-5).

    student id masked, banned internal slots removed outright (kid_label /
    citations / cost* / teacher_edits / review), and any internal label key
    stripped (belt-and-braces — the stored copy already went through
    reports.parent_report_for_student).

    ``age_band`` deliberately survives: T-3 evidence requires the stored band
    to round-trip to the parent route, and it is a machine field the parent
    console never renders (the UI maps it to the frozen §三 friendly name).
    """
    import copy

    out = _scrub_parent_keys(copy.deepcopy(payload))
    if isinstance(out, dict):
        inner = out.get("report")
        if isinstance(inner, dict) and isinstance(inner.get("student_id"), str):
            inner["student_id"] = _mask_student_id(inner["student_id"])
    reports_mod._strip_internal(out)
    return out


def _parent_report_view(
    row: dict[str, Any],
    student_id: str,
    *,
    include_payload: bool = True,
    include_pairs: bool = False,
) -> dict[str, Any]:
    """Parent-visible projection: no teacher_edits / review / cost / internal
    labels, and the student is only ever the 8-char mask (§4.3 masking).

    ``include_pairs`` adds the PR-6 §A1-4 bilingual descriptor block. It is the
    ONLY extra key the web surface gained: the pairs are derived from the
    ``scores`` column frozen at generation time, so the same helper feeds both
    the B2 web render and the S2 PDF (one derivation, one wording source).
    """
    view: dict[str, Any] = {
        "report_id": row["report_id"],
        "version": row["version"],
        "student_id": _mask_student_id(student_id),
        "week_from": row["week_from"],
        "week_to": row["week_to"],
        "status": row["status"],
        "lang_code": row["lang_code"],
        "age_band": row["age_band"],
        "published_at": row["published_at"],
    }
    if include_payload:
        view["payload"] = _mask_report_payload(row.get("payload") or {})
    if include_pairs:
        view["descriptor_pairs"] = report_descriptors_mod.descriptor_pairs(
            row.get("scores") or {},
            row.get("age_band") or "",
            row.get("lang_code") or "en",
        )
    return view


def _report_pdf_view(row: dict[str, Any], published_at: str = "") -> dict[str, Any]:
    """Render input for the PR-6 PDF (parent-safe projection + B2 pairs).

    Built from the SAME parent-safe projection the web surface gets, plus the
    bilingual descriptor pairs derived from the scores stored on the row at
    generation time. Deriving from the stored ``scores`` column (not from live
    score tables) is what makes the approval-time PDF reproducible later: a
    score written after approval cannot change an approved document.

    ``published_at`` is overridden by the approve path with the timestamp the
    row is about to be given: the PDF prints the publication date, and a
    pending row has not got one yet. Rendering with the final value is what
    makes the stored bytes equal the bytes a later re-render produces.
    """
    view = _parent_report_view(row, row["student_id"], include_pairs=True)
    if published_at:
        view["published_at"] = published_at
    return view


def _write_report_pdf(row: dict[str, Any], published_at: str = "") -> tuple[str, str]:
    """Render + persist the approval-time PDF → ``(pdf_path, pdf_sha256)``.

    Raises ``ReportPdfError`` on any failure so the approval path can fail
    closed (施工令 §S2: PDF 失敗 = approve 失敗) instead of publishing a
    report whose download would 404 later.
    """
    from agents.report_pdf import pdf_sha256, render_report_pdf  # lazy: heavy import

    try:
        data = render_report_pdf(_report_pdf_view(row, published_at=published_at))
        stored_path, _ = report_pdf_store_mod.store_pdf(row["report_id"], data)
        return stored_path, pdf_sha256(data)
    except Exception as exc:  # noqa: BLE001 — any failure must fail the approval
        _log_security_warning(
            "report_pdf_render_failed",
            user_id="system",
            target_id=row.get("report_id", "")[:STUDENT_ID_MASK_LEN],
            detail=f"{type(exc).__name__}: {exc}",
        )
        raise ReportPdfError(str(exc)) from exc


def _approved_report_pdf(row: dict[str, Any]) -> bytes:
    """Bytes to serve for an approved row, hash-verified against the row.

    Prefers the stored artifact; if it is gone (fresh container / cleaned
    volume) it re-renders deterministically and refuses to serve anything
    whose hash differs from the stored ``pdf_sha256`` — a parent must never
    receive a document the teacher did not approve.
    """
    row = dict(row)
    stored = report_pdf_store_mod.read_pdf(row.get("pdf_path") or "")
    if stored is not None and report_pdf_store_mod.sha256_of(stored) == row.get("pdf_sha256"):
        return stored
    from agents.report_pdf import pdf_sha256, render_report_pdf

    regenerated = render_report_pdf(_report_pdf_view(row))
    if pdf_sha256(regenerated) != row.get("pdf_sha256"):
        _log_security_warning(
            "report_pdf_hash_mismatch",
            user_id="system",
            target_id=row.get("report_id", "")[:STUDENT_ID_MASK_LEN],
            detail="regenerated PDF does not match the hash stored at approval",
        )
        raise ReportPdfError("hash mismatch")
    report_pdf_store_mod.store_pdf(row["report_id"], regenerated)
    return regenerated


async def handle_teacher_report_generate(request: web.Request) -> web.Response:
    """POST /api/teacher/reports/generate — draft into pending_review (§4.4).

    Teacher-only, 逐生校验 class 归属 (same gate as the PR-2 score write).
    The envelope comes from the canonical agent path; ``age_band`` is read
    from the students table server-side (H-2 真值, never None and never
    trusted from the client). A second draft for the same (student, class)
    hits the one-pending gate -> 409 carrying the existing draft + link.
    """
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)
    if user["role"] != "teacher":
        return web.json_response(_ERR_FORBIDDEN, status=403)

    payload = await _read_json(request)
    if payload is None:
        return web.json_response(_ERR_INVALID, status=400)

    student_id = (payload.get("student_id") or "").strip()
    class_id = (payload.get("class_id") or "").strip()
    if not student_id or not class_id:
        return web.json_response(_ERR_INVALID, status=422)
    window = _report_week_window(payload)
    if window is None:
        return web.json_response(_ERR_INVALID, status=422)
    week_from, week_to = window

    cls = classes_mod.get_class_by_id(class_id)
    if cls is None or cls["teacher_id"] != user["id"]:
        _log_security_warning(
            "report_generate_cross_teacher",
            user_id=user["id"],
            target_id=class_id,
            detail="attempted to draft a report for another teacher's class",
        )
        return web.json_response(_ERR_FORBIDDEN, status=403)
    if not classes_mod.student_in_class_confirmed(class_id, student_id):
        _log_security_warning(
            "report_generate_student_not_in_class",
            user_id=user["id"],
            target_id=student_id[:STUDENT_ID_MASK_LEN],
            detail="attempted to draft a report outside the confirmed roster",
        )
        return web.json_response(_ERR_FORBIDDEN, status=403)
    student = students_mod.get_student_by_id(student_id)
    if student is None:
        # unified 403 — a missing student id must not be distinguishable
        return web.json_response(_ERR_FORBIDDEN, status=403)

    period = "weekly" if week_to - week_from + 1 == 1 else "cycle"
    envelope = reports_mod.parent_report_for_student(
        student, period, include_safety=True, mask_student_id=False
    )
    scores = report_store_mod.build_dimension_scores(student_id, week_from, week_to)
    # PR-4: grade -> descriptor sentence (design book v1.1 §5). Same band/lang the
    # row stores, so descriptor and band can never disagree; an ungraded dimension
    # (None) yields no sentence instead of a bogus "Not Yet". Descriptor bands are
    # the book's closed set (P1-P3 / P4-P6 / S1-S3 — auth.students.AGE_BANDS); a
    # legacy row whose band sits outside it (e.g. the seeded "P2-P3") keeps the
    # pre-PR-4 report: no sentence at all, never one written for another band (H-2).
    if student["age_band"] in report_descriptors_mod.BANDS:
        report_descriptors_mod.attach_dimension_descriptors(
            envelope,
            scores=scores,
            age_band=student["age_band"],
            lang_code=student["lang_code"],
        )
    try:
        row = report_store_mod.create_pending_report(
            student_id=student_id,
            class_id=class_id,
            lang_code=student["lang_code"],
            age_band=student["age_band"],
            week_from=week_from,
            week_to=week_to,
            scores=scores,
            payload=envelope,
            generated_by=user["id"],
        )
    except report_store_mod.ReportConflict as exc:
        return _report_conflict(exc)
    return web.json_response({"ok": True, **_teacher_report_view(row)}, status=201)


async def handle_teacher_reports_list(request: web.Request) -> web.Response:
    """GET /api/teacher/reports?status=&class_id=&student_id= — teacher list.

    Scoped to the classes this teacher owns by SQL join; an unknown or
    invalid status filter is a 422, a foreign class simply returns nothing.
    """
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)
    if user["role"] != "teacher":
        return web.json_response(_ERR_FORBIDDEN, status=403)

    query = request.query
    status = (query.get("status") or "").strip()
    if status and status not in report_store_mod.REPORT_STATUSES:
        return web.json_response(_ERR_INVALID, status=422)
    class_id = (query.get("class_id") or "").strip() or None
    student_id = (query.get("student_id") or "").strip() or None

    reports = report_store_mod.list_reports_for_teacher(
        user["id"],
        status=status or None,
        class_id=class_id,
        student_id=student_id,
    )
    return web.json_response(
        {
            "reports": [_teacher_report_view(r) for r in reports],
            "count": len(reports),
            "counts": report_store_mod.applied_status_counts(user["id"]),
        }
    )


async def handle_teacher_report_detail(request: web.Request) -> web.Response:
    """GET /api/teacher/reports/{report_id} — one full report body (review view).

    §4.2 审阅 needs the stored envelope (narrative + topics +
    ``dimension_descriptors``) to render a field-level editor, while the list
    endpoint deliberately stays payload-free. Additive read only: identical
    ownership gate to the edit/decide routes, no state transition, no write.
    """
    report_id = request.match_info.get("report_id", "")
    user, denied = _report_owner_gate(request, report_id)
    if denied is not None:
        return denied
    row = report_store_mod.get_report_for_teacher(report_id, user["id"])
    if row is None:  # pragma: no cover — the gate above already proved ownership
        return web.json_response(_ERR_REPORT_NOT_FOUND, status=404)
    return web.json_response({"ok": True, **_teacher_report_view(row)})


def _report_owner_gate(request: web.Request, report_id: str):
    """(user, None) | (None, Response) — 401/404/403 gate for id-scoped routes.

    A report owned by another teacher is the unified 403 + WARNING (same
    discipline as the class-progress surface); an unknown id is a 404.
    """
    user = _session_user(request)
    if user is None:
        return None, web.json_response(_ERR_AUTH, status=401)
    if user["role"] != "teacher":
        return None, web.json_response(_ERR_FORBIDDEN, status=403)
    if report_store_mod.get_report(report_id) is None:
        return None, web.json_response(_ERR_REPORT_NOT_FOUND, status=404)
    if report_store_mod.get_report_for_teacher(report_id, user["id"]) is None:
        _log_security_warning(
            "report_cross_teacher",
            user_id=user["id"],
            target_id=report_id,
            detail="attempted to reach a report of another teacher's class",
        )
        return None, web.json_response(_ERR_FORBIDDEN, status=403)
    return user, None


async def handle_teacher_report_update(request: web.Request) -> web.Response:
    """PUT /api/teacher/reports/{report_id} — edit a pending_review draft.

    Only ``pending_review`` rows are editable (anything else -> 409); each
    edit is appended to ``teacher_edits`` as a field-level diff (§4.2) and the
    DB trigger rejects any rewrite or shrink of that array.
    """
    report_id = request.match_info.get("report_id", "")
    user, denied = _report_owner_gate(request, report_id)
    if denied is not None:
        return denied

    payload = await _read_json(request)
    if payload is None:
        return web.json_response(_ERR_INVALID, status=400)

    edits = payload.get("edits", [])
    if not isinstance(edits, list):
        return web.json_response(_ERR_INVALID, status=422)
    if len(edits) > report_store_mod.EDIT_BATCH_MAX:
        return web.json_response(_ERR_INVALID, status=422)
    for item in edits:
        if not isinstance(item, dict):
            return web.json_response(_ERR_INVALID, status=422)
        field = item.get("field")
        if not isinstance(field, str) or not field.strip():
            return web.json_response(_ERR_INVALID, status=422)
    patch = payload.get("payload_patch")
    if patch is not None and not isinstance(patch, dict):
        return web.json_response(_ERR_INVALID, status=422)

    try:
        row = report_store_mod.record_teacher_edits(
            report_id=report_id,
            teacher_id=user["id"],
            edits=edits,
            payload_patch=patch,
        )
    except report_store_mod.ReportNotFound:
        return web.json_response(_ERR_REPORT_NOT_FOUND, status=404)
    except report_store_mod.ReportConflict as exc:
        return _report_conflict(exc)
    return web.json_response({"ok": True, **_teacher_report_view(row)})


async def _teacher_report_decide(request: web.Request, decision: str) -> web.Response:
    """Shared approve/reject body (§4.1 state machine)."""
    report_id = request.match_info.get("report_id", "")
    user, denied = _report_owner_gate(request, report_id)
    if denied is not None:
        return denied

    payload = await _read_json(request)
    note = ""
    if payload is not None:
        raw_note = payload.get("note")
        if raw_note is not None:
            if not isinstance(raw_note, str):
                return web.json_response(_ERR_INVALID, status=422)
            note = raw_note

    try:
        pdf_path = ""
        pdf_sha256 = ""
        published_at = ""
        if decision == report_store_mod.DECISION_APPROVE:
            pending = report_store_mod.pdf_row(report_id)
            # Only render when the transition is actually available; an
            # already-decided row must fall through to decide_report's 409
            # rather than produce an orphan artifact.
            if pending is not None and pending["status"] == report_store_mod.STATUS_PENDING_REVIEW:
                # The PDF prints the publication date, so the timestamp is
                # fixed BEFORE the render and handed to decide_report, keeping
                # the approved bytes and the stored row in agreement.
                published_at = report_store_mod.now_iso()
                try:
                    pdf_path, pdf_sha256 = _write_report_pdf(
                        pending, published_at=published_at
                    )
                except ReportPdfError:
                    return web.json_response(_ERR_REPORT_PDF, status=500)
        row = report_store_mod.decide_report(
            report_id=report_id,
            decision=decision,
            teacher_id=user["id"],
            note=note,
            pdf_path=pdf_path,
            pdf_sha256=pdf_sha256,
            published_at=published_at,
        )
    except report_store_mod.ReportNotFound:
        return web.json_response(_ERR_REPORT_NOT_FOUND, status=404)
    except report_store_mod.ReportConflict as exc:
        return _report_conflict(exc)
    return web.json_response({"ok": True, **_teacher_report_view(row)})


async def handle_teacher_report_approve(request: web.Request) -> web.Response:
    """POST /api/teacher/reports/{report_id}/approve — 批准即发布.

    Sets status=approved with approved_at == published_at, and flips the
    previous approved version of the same window to ``superseded``.
    """
    return await _teacher_report_decide(request, report_store_mod.DECISION_APPROVE)


async def handle_teacher_report_reject(request: web.Request) -> web.Response:
    """POST /api/teacher/reports/{report_id}/reject — 驳回 (releases the gate)."""
    return await _teacher_report_decide(request, report_store_mod.DECISION_REJECT)


async def handle_parent_reports(request: web.Request) -> web.Response:
    """GET /api/parent/reports?student_id=<mask|full>[&report_id=] — §4.3.

    Parent-only, ownership gate resolved inside the parent's reachable set
    (8-char mask or full id). Without ``report_id`` it lists the child's
    published reports (summaries); with one it returns that single published
    body. ``status='approved'`` is enforced in SQL — pending / rejected /
    superseded rows are unreachable here, and internal-label keys plus the
    full student id never leave the server.
    """
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)
    if user["role"] != "parent":
        return web.json_response(_ERR_FORBIDDEN, status=403)

    query = request.query
    identifier = (query.get("student_id") or "").strip()
    if not identifier:
        return web.json_response(_ERR_INVALID, status=400)

    student, ambiguous = students_mod.resolve_student_identifier(identifier, user)
    if ambiguous:
        return web.json_response(_ERR_INVALID, status=400)
    if student is None or not students_mod.can_access_student(user, student):
        return web.json_response(_ERR_FORBIDDEN, status=403)

    report_id = (query.get("report_id") or "").strip()
    if report_id:
        row = report_store_mod.get_approved_for_student(report_id, student["id"])
        if row is None:
            return web.json_response(_ERR_REPORT_NOT_FOUND, status=404)
        return web.json_response(
            {
                "report": _parent_report_view(
                    row, student["id"], include_pairs=True
                )
            }
        )

    rows = report_store_mod.list_approved_for_student(student["id"])
    return web.json_response(
        {
            "reports": [
                _parent_report_view(r, student["id"], include_payload=False)
                for r in rows
            ],
            "count": len(rows),
        }
    )


async def handle_parent_report_pdf(request: web.Request) -> web.Response:
    """GET /api/parent/reports/{report_id}/pdf?student_id=… — B5 download.

    Parent-only; ownership is proven through the same reachable-set gate as
    the JSON surface (``get_approved_for_student`` re-checks both the report
    and the child in one query). **Approved only** — a pending / rejected /
    superseded row is a 404, indistinguishable from a non-existent one, so the
    download surface cannot be used to probe another family's draft states.

    The bytes are hash-verified against ``pdf_sha256`` before they leave the
    server: a parent never receives a document that differs from the version
    stored at approval.
    """
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)
    if user["role"] != "parent":
        return web.json_response(_ERR_FORBIDDEN, status=403)

    report_id = (request.match_info.get("report_id") or "").strip()
    identifier = (request.query.get("student_id") or "").strip()
    if not report_id or not identifier:
        return web.json_response(_ERR_INVALID, status=400)

    student, ambiguous = students_mod.resolve_student_identifier(identifier, user)
    if ambiguous:
        return web.json_response(_ERR_INVALID, status=400)
    if student is None or not students_mod.can_access_student(user, student):
        _log_security_warning(
            "report_pdf_cross_access",
            user_id=user["id"],
            target_id=identifier[:STUDENT_ID_MASK_LEN],
            detail="attempted to download another parent's child report PDF",
        )
        return web.json_response(_ERR_FORBIDDEN, status=403)

    row = report_store_mod.get_approved_for_student(report_id, student["id"])
    if row is None:
        return web.json_response(_ERR_REPORT_NOT_FOUND, status=404)
    try:
        pdf = _approved_report_pdf(row)
    except ReportPdfError:
        return web.json_response(_ERR_REPORT_PDF, status=500)
    return _pdf_response(pdf, report_id, disposition="attachment")


async def handle_teacher_report_pdf(request: web.Request) -> web.Response:
    """GET /api/teacher/reports/{report_id}/pdf — B5 download (teacher side).

    Identical ownership gate to the edit / decide routes (a foreign report is
    the unified 403 + WARNING). Approved only: a draft has no approval-time
    artifact, so asking for one is a state error rather than a silent render
    of unreviewed content.
    """
    report_id = request.match_info.get("report_id", "")
    user, denied = _report_owner_gate(request, report_id)
    if denied is not None:
        return denied

    row = report_store_mod.pdf_row(report_id)
    if row is None:  # pragma: no cover — the gate above already proved presence
        return web.json_response(_ERR_REPORT_NOT_FOUND, status=404)
    if row["status"] != report_store_mod.STATUS_APPROVED or not row.get("pdf_sha256"):
        return web.json_response(_ERR_REPORT_STATE, status=409)
    try:
        pdf = _approved_report_pdf(row)
    except ReportPdfError:
        return web.json_response(_ERR_REPORT_PDF, status=500)
    return _pdf_response(pdf, report_id, disposition="attachment")


def _pdf_response(data: bytes, report_id: str, *, disposition: str) -> web.Response:
    """PDF body with a download disposition and no caching of a private doc.

    Filename pattern (施工令 §S2-3 要求申報): ``dreamer-report-<前8位>.pdf`` —
    the full id stays on the row, the download name only carries the short
    form so a folder of downloads is scannable and no visitor id ends up in a
    filename a third-party app might read.
    """
    return web.Response(
        body=data,
        content_type="application/pdf",
        headers={
            "Content-Disposition": (
                f'{disposition}; filename="dreamer-report-{report_id[:8]}.pdf"'
            ),
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )


# ---------------------------------------------------------------------------
# W4 Portfolio API (PR-A) — kid view + parent view + single share_card
# ---------------------------------------------------------------------------


async def handle_student_portfolio(request: web.Request) -> web.Response:
    """GET /api/student/portfolio?student=<mask|full> — kid-facing portfolio.

    The platform has no separate student login (users role = parent/teacher/
    admin; children are PIN-unlocked rows reached through the acting parent's
    session — same model as the WS chat handshake). This surface therefore
    accepts a parent session acting on behalf of the unlocked child:
      * parent + own child       -> 200 (items only, never share_cards)
      * parent + another child   -> unified 403
      * teacher / admin session  -> unified 403 (W4 teacher view is out of
        scope; cross-role attempts are WARNING-logged)
    Kid-facing output carries NO student id and NO share_card payload (R2:
    the child interface has no share affordance).
    """
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)
    if user["role"] != "parent":
        _log_security_warning(
            "portfolio_student_role_denied",
            user_id=user["id"],
            detail="non-parent session attempted the kid portfolio surface",
        )
        return web.json_response(_ERR_FORBIDDEN, status=403)

    identifier = (request.query.get("student") or "").strip()
    if not identifier:
        return web.json_response(_ERR_INVALID, status=400)
    student, ambiguous = students_mod.resolve_student_identifier(identifier, user)
    if ambiguous:
        return web.json_response(_ERR_INVALID, status=400)
    if student is None or not students_mod.can_access_student(user, student):
        _log_security_warning(
            "portfolio_student_cross_access",
            user_id=user["id"],
            target_id=identifier,
            detail="attempted to read another child's portfolio via kid surface",
        )
        return web.json_response(_ERR_FORBIDDEN, status=403)

    payload = reports_mod.portfolio_items_for_student(student)
    return web.json_response(payload)


async def handle_parent_portfolio(request: web.Request) -> web.Response:
    """GET /api/parent/portfolio/{student_id} — parent dashboard portfolio.

    Parent-only; the identifier is resolved inside the parent's reachable set
    (8-char mask or full id). Response = the same shared item view as the kid
    surface plus one share_card payload per item (whitelist-only, R3) for the
    parent-mediated share flow (R2).
    """
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)
    if user["role"] != "parent":
        return web.json_response(_ERR_FORBIDDEN, status=403)

    identifier = (request.match_info.get("student_id") or "").strip()
    if not identifier:
        return web.json_response(_ERR_INVALID, status=400)
    student, ambiguous = students_mod.resolve_student_identifier(identifier, user)
    if ambiguous:
        return web.json_response(_ERR_INVALID, status=400)
    if student is None or not students_mod.can_access_student(user, student):
        _log_security_warning(
            "portfolio_parent_cross_access",
            user_id=user["id"],
            target_id=identifier,
            detail="attempted to read another parent's child portfolio",
        )
        return web.json_response(_ERR_FORBIDDEN, status=403)

    payload = reports_mod.parent_portfolio_for_student(student)
    # PR-5a ②B (boss ruling 2026-11-05: leak) — the item view carries the
    # kid-facing `kid_label`, which belongs to the internal slot list; the
    # parent copy drops it outright (key absent, not null). The kid surface
    # (portfolio_items_for_student) keeps rendering it.
    # share_cards are deliberately NOT scrubbed: their 8-field whitelist is a
    # frozen contract (docs/phase6-schemas.md §2, R3) and any change there
    # needs a design-book revision, not this patch.
    payload["items"] = [
        _scrub_parent_keys(item) for item in payload.get("items") or []
    ]
    return web.json_response(payload)


async def handle_parent_share_card(request: web.Request) -> web.Response:
    """GET /api/parent/portfolio/{student_id}/share_card/{item_id} — one card.

    Parent-only, child must be reachable AND the item must belong to that
    child (unknown/foreign item -> unified 403, no existence oracle). The
    payload is the single share_card whitelist contract consumed by the W4
    renderers (R3 / R4).
    """
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)
    if user["role"] != "parent":
        return web.json_response(_ERR_FORBIDDEN, status=403)

    identifier = (request.match_info.get("student_id") or "").strip()
    item_id = (request.match_info.get("item_id") or "").strip()
    if not identifier or not item_id:
        return web.json_response(_ERR_INVALID, status=400)
    student, ambiguous = students_mod.resolve_student_identifier(identifier, user)
    if ambiguous:
        return web.json_response(_ERR_INVALID, status=400)
    if student is None or not students_mod.can_access_student(user, student):
        _log_security_warning(
            "portfolio_share_card_cross_access",
            user_id=user["id"],
            target_id=identifier,
            detail="attempted to read another parent's child share_card",
        )
        return web.json_response(_ERR_FORBIDDEN, status=403)

    items = reports_mod.portfolio_items_for_student(student)["items"]
    item = next((it for it in items if it["item_id"] == item_id), None)
    if item is None:
        _log_security_warning(
            "portfolio_share_card_unknown_item",
            user_id=user["id"],
            target_id=item_id,
            detail="share_card requested for unknown/foreign portfolio item",
        )
        return web.json_response(_ERR_FORBIDDEN, status=403)

    card = reports_mod.share_card_for_item(item, student)
    return web.json_response(card)


async def handle_parent_portfolio_pdf(request: web.Request) -> web.Response:
    """GET /api/parent/portfolio/{student_id}/pdf — kid-safe PDF download.

    Parent-only, same reachable-set gate as the JSON portfolio surface.
    The renderer receives ONLY share_card payloads (R3 whitelist, produced
    by the reports layer) plus display_name / generated_at — the function
    signature has no student / db handle, so a direct DB read is impossible
    from inside the render path (R4). growth_note (already kid-safe in the
    item view) is appended to each card for the growth section; every other
    internal field stays out of the PDF.

    spec §6 gates: A4 pages, five sections, PDPO text-scan clean, empty
    portfolio renders cover+summary only, pagination holds <= 6 items/page
    (P4-P6+) / <= 4 (P1-P3) — covered by tests/test_portfolio_pdf.py.
    """
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)
    if user["role"] != "parent":
        return web.json_response(_ERR_FORBIDDEN, status=403)

    identifier = (request.match_info.get("student_id") or "").strip()
    if not identifier:
        return web.json_response(_ERR_INVALID, status=400)
    student, ambiguous = students_mod.resolve_student_identifier(identifier, user)
    if ambiguous:
        return web.json_response(_ERR_INVALID, status=400)
    if student is None or not students_mod.can_access_student(user, student):
        _log_security_warning(
            "portfolio_pdf_cross_access",
            user_id=user["id"],
            target_id=identifier,
            detail="attempted to download another parent's child portfolio PDF",
        )
        return web.json_response(_ERR_FORBIDDEN, status=403)

    from agents.portfolio_pdf import render_portfolio_pdf  # renderer import stays lazy

    view = reports_mod.parent_portfolio_for_student(student)
    items_by_id = {item["item_id"]: item for item in view["items"]}
    pdf_cards: list[dict[str, Any]] = []
    for card in view["share_cards"]:
        row = dict(card)
        growth_note = items_by_id.get(card["item_id"], {}).get("growth_note")
        if growth_note:
            row["growth_note"] = growth_note
        pdf_cards.append(row)

    generated_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
    pdf = render_portfolio_pdf(
        pdf_cards,
        display_name=view["student"]["display_name"],
        generated_at=generated_at,
        lang_code=view["student"]["lang_code"],
        age_band=view["student"]["age_band"],
    )
    filename = f"portfolio-{view['student']['student_id']}.pdf"  # 8-char mask only
    return web.Response(
        body=pdf,
        content_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


# ---------------------------------------------------------------------------
# Safety review API (W2 PR#4) — teacher-only; admin bypasses class filter
# ---------------------------------------------------------------------------

def _is_teacher_or_admin(user) -> bool:
    return user["role"] in ("teacher", "admin")


async def handle_safety_events_list(request: web.Request) -> web.Response:
    """GET /api/teacher/safety-events — pointer-only inbox.

    Teacher sees only events for students in their own classes; admin sees
    all events. `?reviewed=false` filters to unreviewed events (default:
    all). The list never includes raw_input (B33a pointer-only discipline).
    """
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)
    if not _is_teacher_or_admin(user):
        return web.json_response(_ERR_FORBIDDEN, status=403)

    unreviewed_only = request.query.get("reviewed", "").lower() == "false"
    events = safety_mod.list_events_for_teacher(
        user["id"],
        admin=user["role"] == "admin",
        unreviewed_only=unreviewed_only,
    )
    return web.json_response({"events": events})


async def handle_safety_event_detail(request: web.Request) -> web.Response:
    """GET /api/teacher/safety-events/{id} — full event incl. raw_input.

    Requires a fresh step-up (re-entered login password, 10-minute window,
    checked fresh per request). Cross-teacher and unknown ids get the same
    403 so existence never leaks; cross-teacher access is additionally
    recorded as a security WARNING. student_id is masked in the response
    (PR#3 convention) — first_name is enough for the teacher to recognise
    the child.
    """
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)
    if not _is_teacher_or_admin(user):
        return web.json_response(_ERR_FORBIDDEN, status=403)

    step_err = _require_stepped_up(request)
    if step_err is not None:
        return step_err

    event_id = request.match_info.get("id", "")
    event = safety_mod.get_event_with_student(event_id)
    if event is None:
        # Unknown id — unified 403, same wording as a foreign event.
        return web.json_response(_ERR_FORBIDDEN, status=403)
    if user["role"] != "admin" and not safety_mod.event_owned_by_teacher(
        event_id, user["id"]
    ):
        _log_security_warning(
            "safety_detail_cross_access",
            user_id=user["id"],
            target_id=event_id,
            detail="teacher attempted to view another teacher's safety event",
        )
        return web.json_response(_ERR_FORBIDDEN, status=403)

    consent.write_audit_log(
        {
            "timestamp": _now_iso(),
            "level": "INFO",
            "event": "safety_detail_viewed",
            "user_id": user["id"],
            "event_id": event_id,
            "student_id": event["student_id"],
        }
    )
    return web.json_response(
        {
            "event": {
                "event_id": event["id"],
                "created_at": event["created_at"],
                "event_type": event["event_type"],
                "severity": event["severity"],
                "raw_input": event["raw_input"],
                "matched_rule": event["matched_rule"],
                "age_band": event["age_band"],
                "lang_code": event["lang_code"],
                "reviewed": bool(event["reviewed"]),
                "reviewed_by": event["reviewed_by"],
                "reviewed_at": event["reviewed_at"],
                "student_first_name": event["student_first_name"],
                "student_id": _mask_student_id(event["student_id"]),
            }
        }
    )


async def handle_safety_event_review(request: web.Request) -> web.Response:
    """POST /api/teacher/safety-events/{id}/review — mark reviewed.

    The single sanctioned UPDATE on safety_events. Unknown ids get the same
    403 as foreign events (no existence leak); cross-teacher review is
    blocked and recorded as a security WARNING. The review decision itself
    is stored in safety_events (reviewed / reviewed_by / reviewed_at).
    """
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)
    if not _is_teacher_or_admin(user):
        return web.json_response(_ERR_FORBIDDEN, status=403)

    event_id = request.match_info.get("id", "")
    event = safety_mod.get_event_with_student(event_id)
    if event is None:
        return web.json_response(_ERR_FORBIDDEN, status=403)
    if user["role"] != "admin" and not safety_mod.event_owned_by_teacher(
        event_id, user["id"]
    ):
        _log_security_warning(
            "safety_review_cross_access",
            user_id=user["id"],
            target_id=event_id,
            detail="teacher attempted to review another teacher's safety event",
        )
        return web.json_response(_ERR_FORBIDDEN, status=403)

    ok = safety_mod.review_event(
        event_id,
        reviewed_by=user["id"],
        reviewed_at=_now_iso(),
    )
    if not ok:
        return web.json_response(_ERR_FORBIDDEN, status=403)
    # P3-1: a review is a review action — every review must leave an audit
    # trail (same record shape as safety_detail_viewed, reviewed_by added).
    consent.write_audit_log(
        {
            "timestamp": _now_iso(),
            "level": "INFO",
            "event": "safety_event_reviewed",
            "user_id": user["id"],
            "event_id": event_id,
            "student_id": event["student_id"],
            "reviewed_by": user["id"],
        }
    )
    return web.json_response(
        {"ok": True, "event_id": event_id, "reviewed": True}
    )


# ---------------------------------------------------------------------------
# Bridge-2 — class ↔ curriculum mounting (catalog / mount / advance-week)
#
# The catalog reads topic_metadata (Bridge-1 SoT); mounting expands the 8
# weeks server-side and advancing moves exactly one week. All three rules
# live in auth/curriculum.py — the handlers only guard roles and map errors.
# ---------------------------------------------------------------------------

_ERR_CURRICULUM_NOT_FOUND = {"error": "課程唔存在"}
_ERR_CURRICULUM_INCOMPLETE = {"error": "課程未齊 8 週，唔可以掛載"}
_ERR_CURRICULUM_ALREADY_MOUNTED = {"error": "呢班已經掛載咗課程"}
_ERR_CURRICULUM_NOT_MOUNTED = {"error": "呢班未掛載課程"}
_ERR_CURRICULUM_NOT_LINEAR = {"error": "進度唔可以跳週"}
_ERR_CURRICULUM_COMPLETED = {"error": "課程 8 週已完成"}
_ERR_CURRICULUM_STALE_WEEK = {"error": "週次已經變咗，請重新載入進度"}

_CURRICULUM_ERRORS = {
    curriculum_mod.ERR_NOT_FOUND: (404, _ERR_CURRICULUM_NOT_FOUND),
    curriculum_mod.ERR_INCOMPLETE: (409, _ERR_CURRICULUM_INCOMPLETE),
    curriculum_mod.ERR_ALREADY_MOUNTED: (409, _ERR_CURRICULUM_ALREADY_MOUNTED),
    curriculum_mod.ERR_NOT_MOUNTED: (409, _ERR_CURRICULUM_NOT_MOUNTED),
    curriculum_mod.ERR_NOT_LINEAR: (409, _ERR_CURRICULUM_NOT_LINEAR),
    curriculum_mod.ERR_COURSE_COMPLETED: (409, _ERR_CURRICULUM_COMPLETED),
    curriculum_mod.ERR_STALE_WEEK: (409, _ERR_CURRICULUM_STALE_WEEK),
}


def _curriculum_error(code: str) -> web.Response:
    status, payload = _CURRICULUM_ERRORS.get(code, (409, _ERR_INVALID))
    return web.json_response(payload, status=status)


async def handle_curriculum_catalog(request: web.Request) -> web.Response:
    """GET /api/curriculum/catalog — mountable courses, grouped by curriculum.

    Teacher/admin only (parents and students must not enumerate the catalog).
    Source is topic_metadata; only complete 1..8-week courses are listed.
    """
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)
    if user["role"] not in ("teacher", "admin"):
        return web.json_response(_ERR_FORBIDDEN, status=403)

    return web.json_response({"curricula": curriculum_mod.list_catalog()})


async def handle_mount_curriculum(request: web.Request) -> web.Response:
    """POST /api/classes/{id}/curriculum — mount a ready-made 8-week course.

    Body carries exactly one value, ``curriculum_id``: the server expands the
    eight class_curriculum rows (week 1 active, weeks 2..8 locked). There is
    deliberately no per-topic composition — ruling #3 keeps teachers on the
    authored courses (extra body keys are refused, not ignored).
    """
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)
    if user["role"] != "teacher":
        return web.json_response(_ERR_FORBIDDEN, status=403)

    class_id = request.match_info.get("id", "")
    cls = classes_mod.get_class_by_id(class_id)
    if cls is None or cls["teacher_id"] != user["id"]:
        _log_security_warning(
            "curriculum_cross_teacher",
            user_id=user["id"],
            target_id=class_id,
            detail="attempted to mount a curriculum on another teacher's class",
        )
        return web.json_response(_ERR_FORBIDDEN, status=403)

    payload = await _read_json(request)
    if not payload:
        return web.json_response(_ERR_INVALID, status=400)
    if set(payload) - {"curriculum_id"}:
        # ruling #3: one course per mount, no free topic picking
        return web.json_response(_ERR_INVALID, status=400)

    curriculum_id = str(payload.get("curriculum_id") or "").strip()
    if not curriculum_id or len(curriculum_id) > 120:
        return web.json_response(_ERR_INVALID, status=400)

    result, err = curriculum_mod.mount_curriculum(
        class_id=class_id, curriculum_id=curriculum_id
    )
    if err is not None:
        return _curriculum_error(err)

    consent.write_audit_log(
        {
            "timestamp": _now_iso(),
            "level": "INFO",
            "event": "curriculum_mounted",
            "user_id": user["id"],
            "target_id": class_id,
            "curriculum_id": curriculum_id,
            "message": "curriculum mounted via /api/classes/{id}/curriculum",
        }
    )
    return web.json_response(result, status=201)


async def handle_advance_week(request: web.Request) -> web.Response:
    """POST /api/classes/{id}/advance-week — close week N, open week N+1.

    The body MUST pin the week the caller is advancing FROM:
    ``{"expected_week": N}`` with N in 1..8; anything else is a 400. The pin
    is the replay guard — a retried request whose week was already closed by
    an earlier call matches nothing and writes nothing, so one click can
    never advance two weeks (F-4).

    409 when there is nothing legal to do (unmounted class, a gap in the
    week statuses, a further advance after week 8, or an ``expected_week``
    that is no longer the open week). Every successful advance leaves an
    audit row — the weekly step is the progress record.
    """
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)
    if user["role"] != "teacher":
        return web.json_response(_ERR_FORBIDDEN, status=403)

    class_id = request.match_info.get("id", "")
    cls = classes_mod.get_class_by_id(class_id)
    if cls is None or cls["teacher_id"] != user["id"]:
        _log_security_warning(
            "curriculum_cross_teacher",
            user_id=user["id"],
            target_id=class_id,
            detail="attempted to advance another teacher's class week",
        )
        return web.json_response(_ERR_FORBIDDEN, status=403)

    payload = await _read_json(request)
    if not payload:
        return web.json_response(_ERR_INVALID, status=400)
    if set(payload) - {"expected_week"}:
        # exactly one pinned week per call — extra keys are refused,
        # not ignored (same discipline as mount)
        return web.json_response(_ERR_INVALID, status=400)

    expected_week = payload.get("expected_week")
    if (
        isinstance(expected_week, bool)
        or not isinstance(expected_week, int)
        or not 1 <= expected_week <= curriculum_mod.CURRICULUM_WEEKS
    ):
        return web.json_response(_ERR_INVALID, status=400)

    result, err = curriculum_mod.advance_week(
        class_id, expected_week=expected_week
    )
    if err is not None:
        return _curriculum_error(err)

    consent.write_audit_log(
        {
            "timestamp": _now_iso(),
            "level": "INFO",
            "event": "curriculum_week_advanced",
            "user_id": user["id"],
            "target_id": class_id,
            "week_no": result["completed_week"],
            "expected_week": expected_week,
            "active_week": result["active_week"],
            "course_completed": result["course_completed"],
            "message": "week advanced via /api/classes/{id}/advance-week",
        }
    )
    return web.json_response(result)


async def handle_class_curriculum(request: web.Request) -> web.Response:
    """GET /api/classes/{id}/curriculum — the class's mounted course (Bridge-3c).

    Teacher console read surface for the 進度 card: which week the class is on
    plus the eight rows with their server-owned statuses. Teacher/admin only —
    anonymous 401, parent/student 403 (the four 3c controls share this guard);
    a teacher reaching another teacher's class gets 403 and a WARNING audit
    row (cross-teacher probe, same discipline as mount/advance-week).

    ``state="none"`` is a NORMAL 200: the class simply has no course mounted
    yet, so the console shows its empty state instead of an error. The eight
    rows, the week number and the authored titles all come from
    ``curriculum.class_curriculum_state`` — the frontend renders, it does not
    compute. ``topic_id`` is carried for teaching-side identification; the UI
    never displays it and never translates ``title``.
    """
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)
    if user["role"] not in ("teacher", "admin"):
        return web.json_response(_ERR_FORBIDDEN, status=403)

    class_id = request.match_info.get("id", "")
    cls = classes_mod.get_class_by_id(class_id)
    if cls is None or (user["role"] != "admin" and cls["teacher_id"] != user["id"]):
        _log_security_warning(
            "curriculum_cross_teacher",
            user_id=user["id"],
            target_id=class_id,
            detail="attempted to read another teacher's class course state",
        )
        return web.json_response(_ERR_FORBIDDEN, status=403)

    return web.json_response(curriculum_mod.class_curriculum_state(class_id))


async def handle_student_curriculum(request: web.Request) -> web.Response:
    """GET /api/student/curriculum?student=<mask|full> — kid "Week X / 8" badge.

    Bridge-3a read surface. Two caller kinds are allowed past auth:
      * parent session (auth_session) — the unchanged acting-parent flow:
        parent + own child -> 200 {state, week_index, total_weeks,
        unit_title}; parent + another child -> unified 403; teacher/admin
        session -> unified 403 (the kid badge is not a staff lens);
      * the student's own live kid_session (P0 student-console entry) —
        may only ever read their OWN badge (mask or full id), never a
        classmate's. The payload is the same shared badge the parent and
        ``/api/student/me`` read, so parent and child are never told two
        different weeks.
      * anonymous                -> 401
      * no class / no mounted course -> 200 {"state": "none", ...}; the child
                                    surface never 500s on a neutral state.

    The payload carries no student id, and ``unit_title`` is the authored
    kid-facing string from topic_metadata — the internal topic_id never crosses
    the wire (ruling #1).
    """
    user = _session_user(request)
    kid = _student_session_student(request)

    if user is None and kid is None:
        return web.json_response(_ERR_AUTH, status=401)

    identifier = (request.query.get("student") or "").strip()
    if not identifier:
        return web.json_response(_ERR_INVALID, status=400)

    if user is not None:
        # ---- parent flow (unchanged) ----
        if user["role"] != "parent":
            _log_security_warning(
                "curriculum_student_role_denied",
                user_id=user["id"],
                detail="non-parent session attempted the kid curriculum surface",
            )
            return web.json_response(_ERR_FORBIDDEN, status=403)
        student, ambiguous = students_mod.resolve_student_identifier(
            identifier, user
        )
        if ambiguous:
            return web.json_response(_ERR_INVALID, status=400)
        if student is None or not students_mod.can_access_student(user, student):
            _log_security_warning(
                "curriculum_student_cross_access",
                user_id=user["id"],
                target_id=identifier,
                detail="attempted to read another child's curriculum week badge",
            )
            return web.json_response(_ERR_FORBIDDEN, status=403)
    else:
        # ---- student self-serve flow (P0 student-console entry) ----
        # A kid_session may only ever read its OWN badge — mask or full id,
        # never a classmate's (same ownership shape as the WS chat gate).
        student = kid
        own_mask = student["id"][:8]
        if identifier not in (own_mask, student["id"]):
            _log_security_warning(
                "curriculum_student_cross_access",
                user_id=student["id"],
                target_id=identifier,
                detail="student attempted to read another child's curriculum badge",
            )
            return web.json_response(_ERR_FORBIDDEN, status=403)

    return web.json_response(curriculum_mod.student_week_badge(student["id"]))


async def handle_parent_curriculum(request: web.Request) -> web.Response:
    """GET /api/parent/curriculum?student_id=<mask|full> — 8-week course map.

    Bridge-3b read surface for the Parent Console (week grid + mastery
    drill-in). Guard model is the SAME acting-parent gate as the kid badge —
    one child, one parent, no staff lens:
      * parent + own child           -> 200 {course_title, current_week,
                                        total_weeks, state, weeks[]}
      * parent + another child       -> unified 403 (cross-family attempt,
                                        WARNING-logged)
      * teacher / admin session      -> unified 403
      * anonymous                    -> 401
      * no class / no mounted course -> 200 {"state": "none", "weeks": []}

    ``student_id`` carries the Parent Console's own convention (masked or full
    id, as /api/parent/report); ``student`` is accepted as an alias so the
    console can reuse the kid-badge helper verbatim. Week titles are authored
    server-side and ``mastery_pct`` is the raw 0..1 rolling snapshot, or null
    when that week has no data yet.
    """
    user = _session_user(request)
    if user is None:
        return web.json_response(_ERR_AUTH, status=401)
    if user["role"] != "parent":
        _log_security_warning(
            "curriculum_parent_role_denied",
            user_id=user["id"],
            detail="non-parent session attempted the parent curriculum map",
        )
        return web.json_response(_ERR_FORBIDDEN, status=403)

    identifier = (
        request.query.get("student_id") or request.query.get("student") or ""
    ).strip()
    if not identifier:
        return web.json_response(_ERR_INVALID, status=400)
    student, ambiguous = students_mod.resolve_student_identifier(identifier, user)
    if ambiguous:
        return web.json_response(_ERR_INVALID, status=400)
    if student is None or not students_mod.can_access_student(user, student):
        _log_security_warning(
            "curriculum_parent_cross_access",
            user_id=user["id"],
            target_id=identifier,
            detail="attempted to read another family's curriculum map",
        )
        return web.json_response(_ERR_FORBIDDEN, status=403)

    payload = curriculum_mod.parent_curriculum_map(student["id"])
    # Bridge-3e — payment badge. Machine value only ('pending' | 'paid'): the
    # three-language label is a frontend frame string (3b/3c tradition), and a
    # student with no payments row is pending, so this read never fails.
    payload["payment_status"] = payments_mod.get_payment_status(student["id"])
    return web.json_response(payload)


# ---------------------------------------------------------------------------
# Bridge-3e — payment mark-paid (admin reconciliation; boss decision ②)
# ---------------------------------------------------------------------------

_ERR_STUDENT_NOT_FOUND = {"error": "學生唔存在"}
_ERR_INTERNAL = {"error": "系統錯誤"}
_PAYMENT_NOTE_MAX = 500


def _payments_admin_gate(
    request: web.Request, *, warning: str, detail: str
) -> tuple[Optional[dict[str, Any]], Optional[web.Response]]:
    """Admin-only gate shared by the three payment endpoints.

    Anonymous -> 401; every other role (parent / teacher) -> 403 with a
    WARNING line, so the gate cannot drift between the list and the marks.
    """
    user = _session_user(request)
    if user is None:
        return None, web.json_response(_ERR_AUTH, status=401)
    if user["role"] != "admin":
        _log_security_warning(warning, user_id=user["id"], detail=detail)
        return None, web.json_response(_ERR_FORBIDDEN, status=403)
    return user, None


async def _handle_admin_payment_mark(
    request: web.Request, *, status: str, warning: str, detail: str
) -> web.Response:
    """Shared body of mark-paid / mark-pending — identical rules, one flip.

    Gate order (each step has its own negative test in CI):
      anonymous 401 -> non-admin 403 -> unknown student 404 -> bad body 400.
    The write itself is idempotent: one row per student, UPDATE on conflict,
    so re-marking an already-paid student is a normal 200, never a 500.
    """
    user, denied = _payments_admin_gate(request, warning=warning, detail=detail)
    if denied is not None:
        return denied

    identifier = (request.match_info.get("student_id") or "").strip()
    if not identifier:
        return web.json_response(_ERR_INVALID, status=400)
    # Admin's reachable set is every student, so the resolve IS the
    # authorisation (can_access_student is parent/teacher-only). Ambiguous mask
    # -> 400; unknown -> 404 (admin is the highest role and needs the real
    # answer while reconciling, unlike the parent-facing surfaces).
    student, ambiguous = students_mod.resolve_student_identifier(identifier, user)
    if ambiguous:
        return web.json_response(_ERR_INVALID, status=400)
    if student is None:
        _log_security_warning(
            "payment_mark_unknown_student",
            user_id=user["id"],
            target_id=identifier,
            detail="admin payment mark for an unknown student id",
        )
        return web.json_response(_ERR_STUDENT_NOT_FOUND, status=404)

    payload = await _read_json(request)
    note: Optional[str] = None
    if payload is not None:
        raw_note = payload.get("note")
        if raw_note is not None:
            if not isinstance(raw_note, str) or len(raw_note) > _PAYMENT_NOTE_MAX:
                return web.json_response(_ERR_INVALID, status=400)
            note = raw_note.strip() or None

    row = payments_mod.set_payment_status(
        student_id=student["id"], status=status, marked_by=user["id"], note=note
    )
    # Audit: actor + student pointer + timestamp, STATUS only. The operator's
    # free-text note deliberately stays out of the trail (it could carry an
    # amount by accident — the work order forbids amounts in the audit line).
    consent.write_audit_log(
        {
            "timestamp": _now_iso(),
            "level": "INFO",
            "event": "payment_marked",
            "user_id": user["id"],
            "target_id": _mask_student_id(student["id"]),
            "message": f"payment marked {status}",
        }
    )
    return web.json_response(
        {
            "student_id": _mask_student_id(student["id"]),
            "first_name": student["first_name"],
            "status": row.get("status", status),
            "marked_at": row.get("marked_at"),
            "note": row.get("note"),
        }
    )


async def handle_admin_mark_paid(request: web.Request) -> web.Response:
    """POST /api/admin/payments/{student_id}/mark-paid — admin only.

    Body is optional: ``{"note": "..."}``. Flips the student's single payments
    row to ``paid`` and writes one ``payment_marked`` audit event.
    """
    return await _handle_admin_payment_mark(
        request,
        status=payments_mod.STATUS_PAID,
        warning="payment_mark_paid_denied",
        detail="non-admin session attempted to mark a payment paid",
    )


async def handle_admin_mark_pending(request: web.Request) -> web.Response:
    """POST /api/admin/payments/{student_id}/mark-pending — admin only.

    The undo path for a mis-click: same row, same rules, same audit shape.
    """
    return await _handle_admin_payment_mark(
        request,
        status=payments_mod.STATUS_PENDING,
        warning="payment_mark_pending_denied",
        detail="non-admin session attempted to reset a payment to pending",
    )


async def handle_admin_payments_list(request: web.Request) -> web.Response:
    """GET /api/admin/payments?status=pending|paid — admin reconciliation list.

    Every student appears (a never-marked student reads as ``pending``), each
    with the masked id the console round-trips back into the mark endpoints.
    The optional ``status`` filter must be one of the two known values —
    anything else is a 400, never a silently-empty list.
    """
    user, denied = _payments_admin_gate(
        request,
        warning="payment_list_denied",
        detail="non-admin session attempted to read the payment list",
    )
    if denied is not None:
        return denied

    status = (request.query.get("status") or "").strip()
    if status and status not in payments_mod.VALID_STATUSES:
        return web.json_response(_ERR_INVALID, status=400)
    rows = payments_mod.list_payment_rows(status=status or None)
    return web.json_response(
        {
            "payments": [
                {
                    "student_id": _mask_student_id(row["student_id"]),
                    "first_name": row["first_name"],
                    "status": row["status"],
                    "marked_at": row["marked_at"],
                    "note": row["note"],
                }
                for row in rows
            ]
        }
    )


# ---------------------------------------------------------------------------
# Bridge-3d — student self-login (join code + PIN; no email, no users row)
# ---------------------------------------------------------------------------

def _student_session_student(request: web.Request):
    """Resolve the kid session cookie to a students row, else None."""
    token = request.cookies.get(student_auth_mod.STUDENT_SESSION_COOKIE)
    if not token:
        return None
    return student_auth_mod.get_session_student(token)


async def handle_student_login(request: web.Request) -> web.Response:
    """POST /api/student/login {join_code, pin} → kid_session cookie.

    Every rejection that is not a lockout returns the SAME 401 body and is
    logged as a WARNING with the reason kept server-side, so the response
    can never be used to probe whether a join code exists or which student
    matched. The 5-strike / 10-minute lock is scoped to the normalised
    join code (auth/student_auth.py).
    """
    payload = await _read_json(request)
    if payload is None:
        _log_security_warning(
            "student_login_failed",
            user_id="anonymous",
            detail="student login rejected: unreadable body",
        )
        return web.json_response(_ERR_STUDENT_LOGIN, status=401)

    code = student_auth_mod.normalise_join_code(payload.get("join_code"))
    result = student_auth_mod.login(payload.get("join_code"), payload.get("pin"))

    if not result["ok"]:
        if result["reason"] == "locked":
            _log_security_warning(
                "student_login_locked",
                user_id="anonymous",
                target_id=code or None,
                detail=(
                    "student login refused: join-code scope locked "
                    f"({student_auth_mod.STUDENT_LOGIN_MAX_FAILURES} strikes / "
                    f"{student_auth_mod.STUDENT_LOGIN_LOCK_MINUTES} min)"
                ),
            )
            return web.json_response(_ERR_LOCKED, status=429)
        _log_security_warning(
            "student_login_failed",
            user_id="anonymous",
            target_id=code or None,
            detail=f"student login rejected: reason={result['reason']}",
        )
        return web.json_response(_ERR_STUDENT_LOGIN, status=401)

    student = result["student"]
    token, _expires = student_auth_mod.create_session(
        student_id=student["id"], created_ip=_client_ip(request)
    )
    consent.write_audit_log(
        {
            "timestamp": _now_iso(),
            "level": "INFO",
            "event": "student_login_success",
            "user_id": f"student:{_mask_student_id(student['id'])}",
            "target_id": _mask_student_id(student["id"]),
            "message": "student self-login via join code + PIN",
        }
    )

    resp = web.json_response(
        {"ok": True, **student_auth_mod.student_home(student["id"])}
    )
    resp.set_cookie(
        student_auth_mod.STUDENT_SESSION_COOKIE,
        token,
        max_age=student_auth_mod.STUDENT_SESSION_DAYS * 24 * 3600,
        httponly=True,
        secure=True,
        samesite="Lax",
    )
    return resp


async def handle_student_logout(request: web.Request) -> web.Response:
    """POST /api/student/logout — drop the kid session (idempotent)."""
    token = request.cookies.get(student_auth_mod.STUDENT_SESSION_COOKIE)
    if token:
        student_auth_mod.delete_session(token)
    resp = web.json_response({"ok": True})
    resp.del_cookie(
        student_auth_mod.STUDENT_SESSION_COOKIE,
        httponly=True,
        secure=True,
        samesite="Lax",
    )
    return resp


async def handle_student_me(request: web.Request) -> web.Response:
    """GET /api/student/me — own learning space header + Week X / 8 badge."""
    student = _student_session_student(request)
    if student is None:
        return web.json_response(_ERR_STUDENT_AUTH, status=401)
    return web.json_response(student_auth_mod.student_home(student["id"]))


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# c1-13b Phase 1 — voice input (P1-P3 trial, Azure main / Deepgram dormant)
#
# Two kid-facing endpoints. Both read the gate from the student session, never
# from a query param: flag → band → consent row → both minute meters. The
# frontend draws the mic button only when /api/voice/config says enabled, so a
# closed gate means the kid sees nothing at all.
#
# Privacy: the clip is transcribed in memory and dropped; the transcript is
# returned to the browser and NEVER written to a log, the DB or the audit log.
# Only the seconds (and the provider name) reach the ledger.
# ---------------------------------------------------------------------------

#: A clip may exceed the segment cap by this much before it is refused —
#: recording stop is racy by a few hundred ms, not by whole seconds.
_VOICE_CLIP_TOLERANCE_SECONDS = 2
_VOICE_ERR_CLOSED = {"error": "語音輸入未開放"}
_VOICE_ERR_TOO_LONG = {"error": "錄音太長，請講短啲"}
_VOICE_ERR_BAD_CLIP = {"error": "錄音讀取唔到，請再試"}
_VOICE_ERR_STT = {"error": "語音辨識暫時用唔到，可以打字問我"}


def _wav_seconds(data: bytes) -> Optional[float]:
    """Exact clip length for a PCM WAV, else None (declared value is used).

    Recording in the browser normally yields webm/opus, where the length is
    the client's own figure — it only ever *shorts* the charge, because the
    byte ceiling and the per-student daily meter bound the real cost too.
    """
    if len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return None
    pos = 12
    byte_rate: Optional[int] = None
    data_size: Optional[int] = None
    try:
        while pos + 8 <= len(data):
            chunk_id = data[pos : pos + 4]
            size = int.from_bytes(data[pos + 4 : pos + 8], "little")
            if chunk_id == b"fmt " and size >= 16 and pos + 20 <= len(data):
                byte_rate = int.from_bytes(data[pos + 16 : pos + 20], "little")
            elif chunk_id == b"data":
                data_size = min(size, len(data) - pos - 8)
            pos += 8 + size + (size % 2)
    except (IndexError, ValueError):
        return None
    if not byte_rate or data_size is None:
        return None
    return data_size / byte_rate


async def handle_voice_config(request: web.Request) -> web.Response:
    """GET /api/voice/config — may this kid see a mic, and for how long.

    200 with ``enabled: false`` when the gate is closed (still 200: a kid must
    not be able to tell "no consent" from "feature off"). 401 only when there
    is no kid session at all.
    """
    student = _student_session_student(request)
    if student is None:
        return web.json_response(_ERR_AUTH, status=401)

    access = voice_quota.access_decision(student)
    if not access.enabled or access.decision is None:
        return web.json_response({"enabled": False})
    lim = voice_quota.limits()
    return web.json_response(
        {
            "enabled": True,
            "max_seconds": access.decision.max_seconds,
            "max_upload_bytes": lim["max_upload_bytes"],
            "daily_remaining_seconds": access.decision.daily_remaining_seconds,
        }
    )


#: Machine auth for the ops probe: header + env var, never a query parameter
#: (a token in the query string would land in reverse-proxy access logs).
_OPS_PROBE_TOKEN_HEADER = "X-Ops-Probe-Token"
_OPS_PROBE_TOKEN_ENV = "DREAMER_OPS_PROBE_TOKEN"
def _voice_month_cap_seconds() -> int:
    """Effective monthly brake, resolved exactly as the brake itself resolves it.

    Must not read ``config/voice_stt.yaml`` directly: the brake in
    ``voice_quota.month_stopped()`` compares the meter against
    ``voice_quota.limits()["monthly_global_seconds"]``, where the
    ``VOICE_MONTHLY_GLOBAL_SECONDS`` env override wins over the YAML value.
    Reporting the raw YAML value here would overstate the cap wherever the env
    override is tighter (e.g. prod YAML 180000 vs env 18000), so usage would look
    ten times smaller than the real brake and the alert would never fire.
    """
    return voice_quota.limits()["monthly_global_seconds"]


def _ops_probe_authorized(request: web.Request) -> bool:
    """Constant-time header comparison; unset env means "no such endpoint"."""
    expected = os.environ.get(_OPS_PROBE_TOKEN_ENV) or ""
    if not expected:
        return False
    supplied = request.headers.get(_OPS_PROBE_TOKEN_HEADER) or ""
    return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


async def handle_voice_month_probe(request: web.Request) -> web.Response:
    """GET /api/ops/voice-month — read-only monthly voice meter for ops probes.

    Auth: ``X-Ops-Probe-Token`` header matched constant-time against the
    ``DREAMER_OPS_PROBE_TOKEN`` env var. When that env var is unset the route
    answers 404 so the endpoint does not advertise itself (fail-closed); a token
    supplied in the query string is refused outright.

    Strictly read-only: a direct SELECT against ``voice_month_meter`` — never
    ``voice_quota.month_meter()``, whose ``db.ensure_schema()`` runs DDL — and
    nothing is written. The body carries aggregates only: no student_id, no
    provider, no per-day rows, no transcript.
    """
    if not os.environ.get(_OPS_PROBE_TOKEN_ENV):
        return web.json_response({"error": "not_found"}, status=404)

    for name in request.query:
        if "token" in name.lower():
            return web.json_response(
                {"error": "token_in_query_not_accepted"}, status=400
            )

    if not _ops_probe_authorized(request):
        return web.json_response({"error": "unauthorized"}, status=401)

    month = voice_quota.month_key()
    cap_seconds = _voice_month_cap_seconds()

    used_seconds = 0
    stopped_at = None
    alerted_at = None
    conn = db.connect()
    try:
        try:
            row = conn.execute(
                "SELECT month, seconds, stopped_at, alerted_at, updated_at "
                "FROM voice_month_meter WHERE month = ?",
                (month,),
            ).fetchone()
        except sqlite3.OperationalError:
            # Table absent == nothing metered this month; report zero, not 404.
            row = None
    finally:
        conn.close()

    if row is not None:
        used_seconds = int(row["seconds"] or 0)
        stopped_at = row["stopped_at"]
        alerted_at = row["alerted_at"]

    used_percent = round(used_seconds * 100.0 / cap_seconds, 2)
    remaining_percent = round(max(0.0, 100.0 - used_percent), 2)
    as_of = (
        datetime.datetime.now(datetime.timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )

    return web.json_response(
        {
            "month": month,
            "used_seconds": used_seconds,
            "cap_seconds": cap_seconds,
            "used_percent": used_percent,
            "remaining_percent": remaining_percent,
            "stopped_at": stopped_at,
            "alerted_at": alerted_at,
            "as_of": as_of,
        },
        headers={"Cache-Control": "no-store"},
    )


async def handle_voice_transcribe(request: web.Request) -> web.Response:
    """POST /api/voice/transcribe — one clip in, text out, meters moved.

    The reply carries the transcript only; it is the frontend's job to drop it
    into the composer and let the child press send (the 實施令 rule that a
    mis-heard word must never be submitted on its own).
    """
    student = _student_session_student(request)
    if student is None:
        return web.json_response(_ERR_AUTH, status=401)

    access = voice_quota.access_decision(student)
    if not access.enabled:
        return web.json_response(
            {**_VOICE_ERR_CLOSED, "reason": access.reason}, status=403
        )

    lim = voice_quota.limits()
    try:
        form = await request.post()
    except Exception:  # malformed multipart / body over client_max_size
        return web.json_response(_VOICE_ERR_BAD_CLIP, status=400)

    field = form.get("audio")
    if not isinstance(field, web.FileField):
        return web.json_response(_VOICE_ERR_BAD_CLIP, status=400)
    audio = field.file.read()
    if not audio:
        return web.json_response(_VOICE_ERR_BAD_CLIP, status=400)
    if len(audio) > lim["max_upload_bytes"]:
        return web.json_response(_VOICE_ERR_TOO_LONG, status=413)

    seconds = _wav_seconds(audio)
    if seconds is None:
        try:
            declared_ms = float(str(form.get("duration_ms") or ""))
        except ValueError:
            declared_ms = 0.0
        if declared_ms <= 0:
            # No length, no way to price the clip — refuse rather than guess.
            return web.json_response(_VOICE_ERR_BAD_CLIP, status=400)
        seconds = declared_ms / 1000.0

    if seconds <= 0 or seconds > lim["max_segment_seconds"] + _VOICE_CLIP_TOLERANCE_SECONDS:
        return web.json_response(_VOICE_ERR_TOO_LONG, status=400)

    seconds_used = max(1, math.ceil(seconds))
    decision = voice_quota.evaluate(student["id"], seconds_used)
    if not decision.allowed:
        # Both meters re-checked against the real clip length, not the cap.
        return web.json_response(
            {**_VOICE_ERR_CLOSED, "reason": decision.code}, status=403
        )

    lang_hint = str(form.get("lang") or student["lang_code"] or "en")
    try:
        result = await voice_stt.transcribe(
            audio,
            content_type=field.content_type or "audio/wav",
            lang_hint=lang_hint,
        )
    except voice_stt.SttError as exc:
        # Operator-facing code only; the kid gets one fixed sentence and the
        # clip is charged nothing (no upstream audio was billed to us).
        logger.warning("voice: stt failed (%s)", exc.code)
        return web.json_response(_VOICE_ERR_STT, status=502)

    voice_quota.record_usage(
        student_id=student["id"], seconds=seconds_used, provider=result.provider
    )
    return web.json_response(
        {
            "text": result.text,
            "seconds_used": seconds_used,
            "daily_remaining_seconds": max(
                0, decision.daily_remaining_seconds - seconds_used
            ),
        }
    )


def build_app() -> web.Application:
    app = web.Application(
        middlewares=[csrf_guard],
        # Default aiohttp cap is 1 MiB; a compressed 60 s clip fits well
        # inside VOICE max_upload_bytes, so the app ceiling follows it.
        client_max_size=voice_quota.limits()["max_upload_bytes"] + 65536,
    )
    app.router.add_post("/api/auth/register", handle_register)
    app.router.add_post("/api/auth/login", handle_login)
    app.router.add_post("/api/auth/logout", handle_logout)
    app.router.add_get("/api/auth/me", handle_me)
    # Gate-B leg ③ — probes. /api/health rides the API origin (Caddy forwards
    # /api/* to this container); /health is the in-container Docker HEALTHCHECK
    # target and the path deeptutor_config.yaml already points at.
    app.router.add_get("/health", handle_health)
    app.router.add_get("/api/health", handle_health)
    app.router.add_post("/api/auth/verify-email", handle_verify_email)
    app.router.add_post(
        "/api/auth/resend-verification", handle_resend_verification
    )
    app.router.add_post("/api/auth/forgot-password", handle_forgot_password)
    app.router.add_post("/api/auth/reset-password", handle_reset_password)
    app.router.add_get("/api/consent/docs", handle_consent_docs)
    app.router.add_post("/api/consent/sign", handle_consent_sign)
    app.router.add_post("/api/consent/withdraw", handle_consent_withdraw)
    app.router.add_get("/api/consent/status", handle_consent_status)
    # W2 PR#3 — classes / students / PIN / invites
    app.router.add_post("/api/classes", handle_create_class)
    app.router.add_get("/api/classes", handle_list_classes)
    app.router.add_get("/api/classes/{id}/pending", handle_class_pending)
    app.router.add_post("/api/classes/{id}/confirm", handle_confirm_class_student)
    # Bridge-2 — class ↔ curriculum mounting (catalog / mount / advance-week)
    app.router.add_get("/api/curriculum/catalog", handle_curriculum_catalog)
    app.router.add_post(
        "/api/classes/{id}/curriculum", handle_mount_curriculum
    )
    app.router.add_post("/api/classes/{id}/advance-week", handle_advance_week)
    app.router.add_get(
        "/api/classes/{id}/curriculum", handle_class_curriculum
    )
    app.router.add_post("/api/students", handle_create_student)
    app.router.add_get("/api/students", handle_list_students)
    app.router.add_post("/api/students/{id}/pin-verify", handle_pin_verify)
    app.router.add_post("/api/students/{id}/pin-reset", handle_pin_reset)
    app.router.add_post("/api/invites", handle_create_invite)
    app.router.add_get("/api/invites/{token}", handle_invite_public)
    app.router.add_post("/api/invites/{token}/confirm", handle_confirm_invite)
    app.router.add_post("/api/invites/{token}/resend", handle_resend_invite)
    # W2 PR#4 — safety review + step-up auth
    app.router.add_post("/api/auth/step-up", handle_step_up)
    app.router.add_get(
        "/api/teacher/safety-events", handle_safety_events_list
    )
    app.router.add_get(
        "/api/teacher/safety-events/{id}", handle_safety_event_detail
    )
    app.router.add_post(
        "/api/teacher/safety-events/{id}/review", handle_safety_event_review
    )
    # W3-B — parent dashboard + teacher progress lens (shared reports layer)
    app.router.add_get("/api/parent/report", handle_parent_report)
    app.router.add_get(
        "/api/teacher/classes/{id}/progress", handle_teacher_class_progress
    )
    app.router.add_get(
        "/api/teacher/student/{id}/progress", handle_teacher_student_progress
    )
    # PR-2 — teacher weekly scoring write (设计书 v1.1 §4.4)
    app.router.add_put("/api/teacher/scores", handle_teacher_score_put)
    # PR-3 — report persistence + state machine + parent read (设计书 §4.1/§4.4)
    app.router.add_post(
        "/api/teacher/reports/generate", handle_teacher_report_generate
    )
    app.router.add_get("/api/teacher/reports", handle_teacher_reports_list)
    # PR-5 A4 — additive read for the review view (no contract change to the
    # list / edit / decide routes above).
    app.router.add_get(
        "/api/teacher/reports/{report_id}", handle_teacher_report_detail
    )
    # PR-6 B5 — report PDF downloads (approved only, one per role)
    app.router.add_get(
        "/api/teacher/reports/{report_id}/pdf", handle_teacher_report_pdf
    )
    app.router.add_get(
        "/api/parent/reports/{report_id}/pdf", handle_parent_report_pdf
    )
    app.router.add_put(
        "/api/teacher/reports/{report_id}", handle_teacher_report_update
    )
    app.router.add_post(
        "/api/teacher/reports/{report_id}/approve", handle_teacher_report_approve
    )
    app.router.add_post(
        "/api/teacher/reports/{report_id}/reject", handle_teacher_report_reject
    )
    app.router.add_get("/api/parent/reports", handle_parent_reports)
    # W4 PR-A — portfolio surfaces (kid view + parent view + single share_card)
    app.router.add_get("/api/student/portfolio", handle_student_portfolio)
    app.router.add_get(
        "/api/parent/portfolio/{student_id}", handle_parent_portfolio
    )
    app.router.add_get(
        "/api/parent/portfolio/{student_id}/share_card/{item_id}",
        handle_parent_share_card,
    )
    app.router.add_get(
        "/api/parent/portfolio/{student_id}/pdf", handle_parent_portfolio_pdf
    )
    # Bridge-3a — kid-facing "Week X / 8" badge (read-only kid surface; the
    # acting-parent gate is the same one the kid portfolio uses).
    app.router.add_get(
        "/api/student/curriculum", handle_student_curriculum
    )
    # Bridge-3d — student self-login (join code + PIN). The kid console is a
    # third identity with no email: /api/student/login mints a separate
    # kid_session cookie; /me and /logout read it. GET /me and POST /login
    # never accept an acting-parent parameter — a kid session can only ever
    # see itself.
    app.router.add_post("/api/student/login", handle_student_login)
    app.router.add_post("/api/student/logout", handle_student_logout)
    app.router.add_get("/api/student/me", handle_student_me)
    # c1-13b Phase 1 — voice input (P1-P3 trial; flag off by default, so the
    # mic button never renders until VOICE_P1P3_ENABLED / the YAML flag flips).
    app.router.add_get("/api/voice/config", handle_voice_config)
    app.router.add_post("/api/voice/transcribe", handle_voice_transcribe)
    # Ops probe — read-only monthly voice meter for dreamer-external-health.
    # Machine auth (X-Ops-Probe-Token vs DREAMER_OPS_PROBE_TOKEN); 404 when unset.
    app.router.add_get("/api/ops/voice-month", handle_voice_month_probe)
    # Bridge-3b — parent 8-week course map (same acting-parent gate, one child
    # per parent; the family-facing reading of the same state machine).
    app.router.add_get("/api/parent/curriculum", handle_parent_curriculum)

    # Bridge-3e — payment mark-paid (admin only). Same {student_id} slot as the
    # other student-scoped routes: full id or 8-char mask.
    app.router.add_get("/api/admin/payments", handle_admin_payments_list)
    app.router.add_post(
        "/api/admin/payments/{student_id}/mark-paid", handle_admin_mark_paid
    )
    app.router.add_post(
        "/api/admin/payments/{student_id}/mark-pending", handle_admin_mark_pending
    )
    # W3-A — real WS chat (server-side handshake gate + DeepTutor relay).
    # GET (WS upgrade); csrf_guard only protects POSTs. Import is deferred
    # to keep this module's top-level dependency graph unchanged.
    from . import ws_chat as ws_chat_mod

    app.router.add_get("/api/ws/chat", ws_chat_mod.handle_ws_chat)
    app.router.add_get("/legal/{slug}", handle_legal_page)
    return app
