"""Autentizace (Argon2id), podepsané session cookies, CSRF ochrana, RBAC a jednorázový /setup token."""

from __future__ import annotations

import secrets
import time
from collections import defaultdict
from typing import Any

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import HTTPException, Request
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from caspv_sdeleni.config import get_or_create_session_secret, load_secrets, save_secrets
from caspv_sdeleni.db import db_session, log_audit, now_utc_iso
from caspv_sdeleni.paths import RuntimePaths, get_paths


_PH = PasswordHasher()
SESSION_COOKIE_NAME = "caspv_session"
SESSION_MAX_AGE = 60 * 60 * 24 * 7  # 7 dní

# Jednoduchý rate limiter přihlášení v RAM (max 10 pokusů za 5 minut)
_LOGIN_ATTEMPTS: dict[str, list[float]] = defaultdict(list)


def hash_password(password: str) -> str:
    return _PH.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return _PH.verify(password_hash, password)
    except VerifyMismatchError:
        return False
    except Exception:
        return False


def is_initialized(paths: RuntimePaths | None = None) -> bool:
    p = paths or get_paths()
    with db_session(p.db_path) as conn:
        cnt = conn.execute("SELECT COUNT(*) FROM users WHERE is_active = 1").fetchone()[0]
        return int(cnt) > 0


def get_or_create_setup_token(paths: RuntimePaths | None = None) -> str | None:
    """Vrátí jednorázový instalační token pro `/setup`, pokud ještě neexistuje žádný uživatel."""
    p = paths or get_paths()
    if is_initialized(p):
        return None
    secs = load_secrets(p)
    tok = secs.get("setup_token", "").strip()
    if tok:
        return tok
    tok = secrets.token_urlsafe(24)
    save_secrets({"setup_token": tok}, p)
    return tok


def verify_setup_token(token: str, paths: RuntimePaths | None = None) -> bool:
    p = paths or get_paths()
    if is_initialized(p):
        return False
    expected = get_or_create_setup_token(p) or ""
    return bool(expected) and secrets.compare_digest(token.strip(), expected)


def _serializer(paths: RuntimePaths | None = None) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_or_create_session_secret(paths), salt="caspv-studio-session")


def create_session_cookie(user: dict[str, Any], paths: RuntimePaths | None = None) -> str:
    csrf = secrets.token_urlsafe(24)
    payload = {
        "uid": user["id"],
        "username": user["username"],
        "role": user["role"],
        "csrf": csrf,
    }
    return _serializer(paths).dumps(payload)


def parse_session_cookie(cookie_val: str | None, paths: RuntimePaths | None = None) -> dict[str, Any] | None:
    if not cookie_val:
        return None
    try:
        data = _serializer(paths).loads(cookie_val, max_age=SESSION_MAX_AGE)
        return data if isinstance(data, dict) else None
    except (BadSignature, SignatureExpired):
        return None


def get_current_user(request: Request, paths: RuntimePaths | None = None) -> dict[str, Any] | None:
    p = paths or get_paths()
    cookie_val = request.cookies.get(SESSION_COOKIE_NAME)
    sess = parse_session_cookie(cookie_val, p)
    if not sess:
        return None
    with db_session(p.db_path) as conn:
        row = conn.execute(
            "SELECT id, username, display_name, email, role, is_active FROM users WHERE id = ? AND is_active = 1",
            (sess["uid"],),
        ).fetchone()
        if not row:
            return None
        user = dict(row)
        user["csrf"] = sess.get("csrf", "")
        return user


def require_user(request: Request, roles: tuple[str, ...] | None = None, paths: RuntimePaths | None = None) -> dict[str, Any]:
    user = get_current_user(request, paths)
    if not user:
        raise HTTPException(status_code=401, detail="Vyžadováno přihlášení.")
    if roles and user["role"] not in roles:
        raise HTTPException(status_code=403, detail="Nedostatečná oprávnění pro tuto akci.")
    return user


def verify_csrf(request: Request, user: dict[str, Any], form_token: str | None = None) -> None:
    expected = user.get("csrf") or ""
    provided = form_token or request.headers.get("X-CSRF-Token") or ""
    if not expected or not provided or not secrets.compare_digest(expected, provided):
        raise HTTPException(status_code=403, detail="Neplatný CSRF token (obnovte stránku a zkuste znovu).")


def check_login_rate_limit(key: str) -> None:
    now = time.time()
    recent = [ts for ts in _LOGIN_ATTEMPTS[key] if now - ts < 300]
    _LOGIN_ATTEMPTS[key] = recent
    if len(recent) >= 10:
        raise HTTPException(status_code=429, detail="Příliš mnoho neúspěšných pokusů. Počkejte 5 minut.")


def record_failed_login(key: str) -> None:
    _LOGIN_ATTEMPTS[key].append(time.time())


def create_user(
    username: str,
    display_name: str,
    email: str,
    password: str,
    role: str = "admin",
    paths: RuntimePaths | None = None,
) -> dict[str, Any]:
    p = paths or get_paths()
    pw_hash = hash_password(password)
    with db_session(p.db_path) as conn:
        conn.execute(
            """
            INSERT INTO users(username, display_name, email, role, password_hash, is_active, created_at_utc)
            VALUES (?, ?, ?, ?, ?, 1, ?)
            """,
            (username.strip().lower(), display_name.strip(), email.strip().lower(), role, pw_hash, now_utc_iso()),
        )
        row = conn.execute("SELECT id, username, display_name, email, role FROM users WHERE username = ?", (username.strip().lower(),)).fetchone()
        log_audit(conn, username, "USER_CREATED", {"role": role})
        return dict(row)
