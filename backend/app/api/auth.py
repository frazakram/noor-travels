"""Email/password auth with HMAC-signed tokens.

Passwords are hashed with stdlib scrypt and tokens are compact
HMAC-SHA256 signatures — no extra dependencies in the serverless bundle.
The Android app wraps the same site, so this works there unchanged.
"""

import base64
import functools
import hashlib
import hmac
import json
import os
import logging
import re
import secrets
import sqlite3
import time

import psycopg2

from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, Request, Response
from pydantic import BaseModel, Field

from app.core.config import get_settings
from app.core.limiter import client_ip, limiter
from app.db import get_cursor, use_sqlite
from app.services import chat_history, mailer

router = APIRouter()
logger = logging.getLogger(__name__)

TOKEN_TTL_SECONDS = 90 * 24 * 3600
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
SCRYPT_N, SCRYPT_R, SCRYPT_P = 16384, 8, 1

RESET_TTL_SECONDS = 30 * 60
RESET_RESEND_AFTER_SECONDS = 60  # a second request inside this window sends nothing new
# Failed sign-ins per email: LOGIN_MAX_FAILURES inside LOGIN_WINDOW_SECONDS locks that email for
# LOGIN_LOCK_SECONDS. Counted for unknown emails too, so the lock never reveals which exist.
#
# Two counters, both kept in login_attempts (its text key holds either form):
#   - per (email, client): LOGIN_MAX_FAILURES. One attacker locks only their own address out, so
#     nobody can lock a victim out of their own account by guessing wrong passwords for it.
#   - per email overall: LOGIN_MAX_FAILURES_ACCOUNT, much higher. It still stops a guessing attack
#     spread over many addresses, at the cost that such an attack could lock the account (the
#     owner can always sign in again by resetting the password, which clears it).
LOGIN_MAX_FAILURES = 8
LOGIN_MAX_FAILURES_ACCOUNT = 40
LOGIN_WINDOW_SECONDS = 15 * 60
LOGIN_LOCK_SECONDS = 15 * 60


def _secret() -> bytes:
    settings = get_settings()
    if settings.auth_secret.strip():
        return settings.auth_secret.strip().encode()
    # Stable fallback: derived from the DB URL (which contains a password),
    # so tokens stay valid across serverless cold starts without extra config.
    return hashlib.sha256(f"noor-auth:{settings.postgres_url}".encode()).digest()


# ── Password hashing ────────────────────────────────────────────────────


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.scrypt(
        password.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=32
    )
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt_hex, digest_hex = stored.split("$")
        if scheme != "scrypt":
            return False
        digest = hashlib.scrypt(
            password.encode(), salt=bytes.fromhex(salt_hex), n=int(n), r=int(r), p=int(p), dklen=32
        )
        return hmac.compare_digest(digest, bytes.fromhex(digest_hex))
    except Exception:
        return False


# ── Tokens ──────────────────────────────────────────────────────────────


@functools.lru_cache(maxsize=1)
def _dummy_hash() -> str:
    return hash_password(os.urandom(16).hex())


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def issue_token(user_id: int, version: int = 0) -> str:
    payload = _b64(json.dumps({"uid": user_id, "ver": version, "exp": int(time.time()) + TOKEN_TTL_SECONDS}).encode())
    sig = _b64(hmac.new(_secret(), payload.encode(), hashlib.sha256).digest())
    return f"{payload}.{sig}"


def verify_token_payload(token: str) -> tuple[int, int] | None:
    """(user id, token version) when the signature and expiry are valid; no database access.
    Tokens issued before versions existed carry none and count as version 0."""
    try:
        payload_b64, sig = token.split(".")
        expected = _b64(hmac.new(_secret(), payload_b64.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, expected):
            return None
        payload = json.loads(_unb64(payload_b64))
        if payload.get("exp", 0) < time.time():
            return None
        return int(payload["uid"]), int(payload.get("ver", 0))
    except Exception:
        return None


def verify_token(token: str) -> int | None:
    """User id from a correctly signed, unexpired token. Does NOT check revocation: endpoints
    must use verify_token_current / current_user_id."""
    parsed = verify_token_payload(token)
    return parsed[0] if parsed else None


def _current_token_version(user_id: int) -> int | None:
    """The account's current token_version, or None when the account no longer exists. One
    primary-key lookup. Before migration 016 is applied the column is missing: treat that as 0 so
    a deploy that lands ahead of the migration does not sign everyone out."""
    try:
        with get_cursor() as cur:
            cur.execute("SELECT token_version FROM users WHERE id = %s", (user_id,))
            row = cur.fetchone()
    except (sqlite3.OperationalError, psycopg2.errors.UndefinedColumn):
        logger.error("users.token_version is missing; apply migration 016", extra={"event": "auth_migration_missing"})
        with get_cursor() as cur:
            cur.execute("SELECT id FROM users WHERE id = %s", (user_id,))
            row = cur.fetchone()
        return 0 if row else None
    return int(row["token_version"] or 0) if row else None


def verify_token_current(token: str) -> int | None:
    """User id when the token is valid AND has not been revoked (password reset bumps the version)."""
    parsed = verify_token_payload(token)
    if parsed is None:
        return None
    user_id, version = parsed
    return user_id if _current_token_version(user_id) == version else None


def current_user_id(authorization: str | None) -> int:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Please sign in")
    user_id = verify_token_current(authorization.removeprefix("Bearer ").strip())
    if user_id is None:
        raise HTTPException(401, "Session expired — please sign in again")
    return user_id


def _public_user(row: dict) -> dict:
    return {
        "id": row["id"],
        "email": row["email"],
        "name": row["display_name"],
        "lang": row["preferred_lang"],
    }


# ── Endpoints ───────────────────────────────────────────────────────────


class SignupRequest(BaseModel):
    email: str = Field(min_length=5, max_length=254)
    password: str = Field(min_length=8, max_length=128)
    name: str = Field(default="", max_length=80)
    lang: str = Field(default="en", max_length=5)


class LoginRequest(BaseModel):
    email: str = Field(min_length=5, max_length=254)
    password: str = Field(min_length=1, max_length=128)


class ProgressRequest(BaseModel):
    progress: dict


class PreferencesRequest(BaseModel):
    prefs: dict


class DeleteAccountRequest(BaseModel):
    password: str = Field(min_length=1, max_length=128)


@router.post("/signup")
@limiter.limit("5/minute")
def signup(request: Request, body: SignupRequest):
    email = body.email.strip().lower()
    if not EMAIL_RE.match(email):
        raise HTTPException(400, "Please enter a valid email address")
    lang = body.lang if body.lang in ("en", "ur", "hi") else "en"

    try:
        with get_cursor() as cur:
            cur.execute("SELECT id FROM users WHERE email = %s", (email,))
            if cur.fetchone():
                raise HTTPException(409, "An account with this email already exists — try signing in")
            cur.execute(
                """
                INSERT INTO users (email, password_hash, display_name, preferred_lang)
                VALUES (%s, %s, %s, %s)
                """,
                (email, hash_password(body.password), body.name.strip(), lang),
            )
            cur.execute("SELECT * FROM users WHERE email = %s", (email,))
            row = cur.fetchone()
    except (sqlite3.IntegrityError, psycopg2.IntegrityError):
        # Concurrent signup can slip past the SELECT and hit the UNIQUE index.
        raise HTTPException(409, "An account with this email already exists — try signing in")
    return {"token": issue_token(row["id"], _row_version(row)), "user": _public_user(row)}


def _row_version(row: dict) -> int:
    return int(row.get("token_version") or 0)


_MISSING_TABLE = (sqlite3.OperationalError, psycopg2.errors.UndefinedTable)


def _lockout_unavailable() -> None:
    logger.error("login_attempts is missing; apply migration 016", extra={"event": "auth_migration_missing"})


def _login_keys(email: str, client: str) -> list[tuple[str, int]]:
    """The login_attempts keys one attempt counts against, with each key's failure limit. A newline
    cannot occur in an email, so the client form never collides with an email. The client is
    stored as a keyed hash, never as an address."""
    who = hmac.new(_secret(), client.encode(), hashlib.sha256).hexdigest()[:16]
    return [(f"{email}\n{who}", LOGIN_MAX_FAILURES), (email, LOGIN_MAX_FAILURES_ACCOUNT)]


def _check_not_locked(email: str, client: str) -> None:
    """429 while this client (or the whole account) is locked after too many failed sign-ins. Fails
    open (signing in still works, unthrottled) until migration 016 has created the table."""
    now = int(time.time())
    remaining = 0
    try:
        with get_cursor() as cur:
            for key, _limit in _login_keys(email, client):
                cur.execute("SELECT locked_until FROM login_attempts WHERE email = %s", (key,))
                row = cur.fetchone()
                if row:
                    remaining = max(remaining, int(row["locked_until"]) - now)
    except _MISSING_TABLE:
        _lockout_unavailable()
        return
    if remaining > 0:
        raise HTTPException(
            429,
            "Too many sign-in attempts. Please wait a few minutes and try again, or reset your password.",
            headers={"Retry-After": str(remaining)},
        )


def _record_failed_login(email: str, client: str) -> None:
    try:
        _record_failed_login_rows(email, client)
    except _MISSING_TABLE:
        _lockout_unavailable()


def _record_failed_login_rows(email: str, client: str) -> None:
    now = int(time.time())
    with get_cursor() as cur:
        for key, limit in _login_keys(email, client):
            cur.execute("SELECT failures, window_start FROM login_attempts WHERE email = %s", (key,))
            row = cur.fetchone()
            if row and now - int(row["window_start"]) < LOGIN_WINDOW_SECONDS:
                failures, window_start = int(row["failures"]) + 1, int(row["window_start"])
            else:
                failures, window_start = 1, now
            locked_until = now + LOGIN_LOCK_SECONDS if failures >= limit else 0
            cur.execute(
                """
                INSERT INTO login_attempts (email, failures, window_start, locked_until) VALUES (%s, %s, %s, %s)
                ON CONFLICT (email) DO UPDATE SET failures = EXCLUDED.failures,
                  window_start = EXCLUDED.window_start, locked_until = EXCLUDED.locked_until
                """,
                (key, failures, window_start, locked_until),
            )
            if locked_until:
                logger.warning("Sign-in locked after repeated failures", extra={"event": "login_locked"})
        # Keep the table small: rows whose window and lock are long over carry no information.
        cur.execute(
            "DELETE FROM login_attempts WHERE window_start < %s AND locked_until < %s",
            (now - LOGIN_WINDOW_SECONDS, now),
        )


def _clear_account_attempts(cur, email: str) -> None:
    """Every counter for this account: the overall one and each client's."""
    prefix = email + "\n"
    cur.execute("DELETE FROM login_attempts WHERE email = %s OR substr(email, 1, %s) = %s", (email, len(prefix), prefix))


def _clear_failed_logins(email: str, client: str) -> None:
    """A successful sign-in clears this client's counter only, so one good login from elsewhere
    cannot wipe the failures an attacker has piled up against the account."""
    try:
        with get_cursor() as cur:  # its own transaction: a missing table must not roll back last_login
            cur.execute("DELETE FROM login_attempts WHERE email = %s", (_login_keys(email, client)[0][0],))
    except _MISSING_TABLE:
        _lockout_unavailable()


@router.post("/login")
@limiter.limit("10/minute")
def login(request: Request, body: LoginRequest):
    email = body.email.strip().lower()
    client = client_ip(request)
    _check_not_locked(email, client)
    with get_cursor() as cur:
        cur.execute("SELECT * FROM users WHERE email = %s", (email,))
        row = cur.fetchone()
    # Hash even when the email is unknown so response time doesn't reveal which emails have accounts.
    stored = row["password_hash"] if row else _dummy_hash()
    if not verify_password(body.password, stored) or not row:
        _record_failed_login(email, client)
        raise HTTPException(401, "Email or password is incorrect")
    with get_cursor() as cur:
        cur.execute("UPDATE users SET last_login_at = %s WHERE id = %s", (_now(), row["id"]))
    _clear_failed_logins(email, client)
    return {"token": issue_token(row["id"], _row_version(row)), "user": _public_user(row)}


# ── Password reset ──────────────────────────────────────────────────────


class ForgotPasswordRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)


class ResetPasswordRequest(BaseModel):
    token: str = Field(min_length=10, max_length=200)
    password: str = Field(min_length=8, max_length=128)


def _hash_reset_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _issue_reset_token(email: str) -> tuple[str, str] | None:
    """(token, preferred_lang) for an existing account, else None. Replaces any earlier unused
    token, and issues nothing if one was issued in the last RESET_RESEND_AFTER_SECONDS."""
    now = int(time.time())
    with get_cursor() as cur:
        cur.execute("SELECT id, preferred_lang FROM users WHERE email = %s", (email,))
        user = cur.fetchone()
        if not user:
            return None
        cur.execute(
            "SELECT MAX(expires_at) AS latest FROM password_resets WHERE user_id = %s AND used_at IS NULL",
            (user["id"],),
        )
        latest = cur.fetchone()
        if latest and latest["latest"] and int(latest["latest"]) - RESET_TTL_SECONDS > now - RESET_RESEND_AFTER_SECONDS:
            return None
        token = secrets.token_urlsafe(32)
        cur.execute("DELETE FROM password_resets WHERE user_id = %s", (user["id"],))
        cur.execute(
            "INSERT INTO password_resets (token_hash, user_id, expires_at) VALUES (%s, %s, %s)",
            (_hash_reset_token(token), user["id"], now + RESET_TTL_SECONDS),
        )
    return token, user["preferred_lang"]


def _send_reset_email(email: str) -> None:
    issued = _issue_reset_token(email)
    if issued:
        mailer.send_password_reset(email, issued[0], issued[1])


@router.post("/forgot-password", status_code=204)
@limiter.limit("5/minute")
def forgot_password(request: Request, body: ForgotPasswordRequest, background: BackgroundTasks):
    """Always 204, whether or not the email has an account. The work happens after the response
    so timing doesn't reveal it either."""
    background.add_task(_send_reset_email, body.email.strip().lower())
    return Response(status_code=204)


@router.post("/reset-password")
@limiter.limit("10/minute")
def reset_password(request: Request, body: ResetPasswordRequest):
    """Spends a reset token (single use, 30 minutes), sets the new password, signs out every
    other session by bumping token_version, and signs the user in."""
    now = int(time.time())
    invalid = HTTPException(400, "This reset link is invalid or has expired. Please request a new one.")
    with get_cursor() as cur:
        lock = "" if use_sqlite() else " FOR UPDATE"  # two submissions of one link must not both win
        cur.execute(
            f"SELECT user_id FROM password_resets WHERE token_hash = %s AND used_at IS NULL AND expires_at > %s{lock}",
            (_hash_reset_token(body.token), now),
        )
        found = cur.fetchone()
        if not found:
            raise invalid
        user_id = found["user_id"]
        cur.execute("UPDATE password_resets SET used_at = %s WHERE user_id = %s", (now, user_id))
        cur.execute(
            "UPDATE users SET password_hash = %s, token_version = token_version + 1 WHERE id = %s",
            (hash_password(body.password), user_id),
        )
        cur.execute("SELECT * FROM users WHERE id = %s", (user_id,))
        row = cur.fetchone()
        _clear_account_attempts(cur, row["email"])  # same migration as password_resets
    return {"token": issue_token(row["id"], _row_version(row)), "user": _public_user(row)}


@router.get("/me")
def me(authorization: str | None = Header(default=None)):
    user_id = current_user_id(authorization)
    with get_cursor() as cur:
        cur.execute("SELECT * FROM users WHERE id = %s", (user_id,))
        row = cur.fetchone()
    if not row:
        raise HTTPException(401, "Account no longer exists")
    return {"user": _public_user(row)}


@router.get("/progress")
def get_progress(authorization: str | None = Header(default=None)):
    user_id = current_user_id(authorization)
    with get_cursor() as cur:
        cur.execute("SELECT progress, updated_at FROM user_learn_progress WHERE user_id = %s", (user_id,))
        row = cur.fetchone()
    if not row:
        return {"progress": None, "updated_at": None}
    try:
        progress = json.loads(row["progress"])
    except (TypeError, ValueError):
        progress = None
    return {"progress": progress, "updated_at": str(row["updated_at"])}


@router.put("/progress")
def put_progress(body: ProgressRequest, authorization: str | None = Header(default=None)):
    user_id = current_user_id(authorization)
    raw = json.dumps(body.progress, ensure_ascii=False)
    if len(raw) > 200_000:
        raise HTTPException(413, "Progress payload too large")
    with get_cursor() as cur:
        cur.execute("SELECT user_id FROM user_learn_progress WHERE user_id = %s", (user_id,))
        if cur.fetchone():
            cur.execute(
                "UPDATE user_learn_progress SET progress = %s, updated_at = %s WHERE user_id = %s",
                (raw, _now(), user_id),
            )
        else:
            cur.execute(
                "INSERT INTO user_learn_progress (user_id, progress) VALUES (%s, %s)",
                (user_id, raw),
            )
    return {"ok": True}


@router.get("/preferences")
def get_preferences(authorization: str | None = Header(default=None)):
    user_id = current_user_id(authorization)
    with get_cursor() as cur:
        cur.execute(
            "SELECT prefs, updated_at FROM user_preferences WHERE user_id = %s",
            (user_id,),
        )
        row = cur.fetchone()
    if not row:
        return {"prefs": None, "updated_at": None}
    try:
        prefs = json.loads(row["prefs"])
    except (TypeError, ValueError):
        prefs = None
    return {"prefs": prefs, "updated_at": str(row["updated_at"])}


@router.put("/preferences")
def put_preferences(body: PreferencesRequest, authorization: str | None = Header(default=None)):
    user_id = current_user_id(authorization)
    raw = json.dumps(body.prefs, ensure_ascii=False)
    if len(raw) > 100_000:
        raise HTTPException(413, "Preferences payload too large")
    with get_cursor() as cur:
        cur.execute("SELECT user_id FROM user_preferences WHERE user_id = %s", (user_id,))
        if cur.fetchone():
            cur.execute(
                "UPDATE user_preferences SET prefs = %s, updated_at = %s WHERE user_id = %s",
                (raw, _now(), user_id),
            )
        else:
            cur.execute(
                "INSERT INTO user_preferences (user_id, prefs) VALUES (%s, %s)",
                (user_id, raw),
            )
    return {"ok": True}


@router.post("/delete-account")
@limiter.limit("5/minute")
def delete_account(request: Request, body: DeleteAccountRequest, authorization: str | None = Header(default=None)):
    user_id = current_user_id(authorization)
    with get_cursor() as cur:
        cur.execute("SELECT password_hash FROM users WHERE id = %s", (user_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(401, "Account no longer exists")
        if not verify_password(body.password, row["password_hash"]):
            raise HTTPException(403, "Password is incorrect")
        # SQLite doesn't enforce ON DELETE CASCADE without PRAGMA foreign_keys, so remove child rows explicitly.
        cur.execute("DELETE FROM user_preferences WHERE user_id = %s", (user_id,))
        cur.execute("DELETE FROM user_learn_progress WHERE user_id = %s", (user_id,))
        if use_sqlite():  # Postgres removes user_sync_docs through ON DELETE CASCADE
            cur.execute("DELETE FROM user_sync_docs WHERE user_id = %s", (user_id,))
        chat_history.delete_all_for_user(cur, user_id)
        cur.execute("DELETE FROM users WHERE id = %s", (user_id,))
    return {"deleted": True}


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
