"""Autentizace (Argon2id + NIST SP 800-63B-4), přihlášení e-mailem, jednorázové pozvánky a magic linky."""

from __future__ import annotations

import hashlib
import ipaddress
import os
import secrets
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qs, urlparse

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import HTTPException, Request
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from caspv_sdeleni.config import delete_secret, get_or_create_session_secret, load_secrets, save_secrets
from caspv_sdeleni.db import (
    count_active_admins,
    db_session,
    get_user_by_login,
    log_audit,
    now_utc_iso,
    update_user_password,
)
from caspv_sdeleni.paths import RuntimePaths, get_paths


_PH = PasswordHasher()
SESSION_COOKIE_NAME = "caspv_session"
SESSION_MAX_AGE = 60 * 60 * 24 * 7  # 7 dní
_TAILSCALE_CGNAT = ipaddress.ip_network("100.64.0.0/10")

# Výběr nejčastějších prolomených a triviálních hesel (kontrola dle NIST SP 800-63B-4)
_WEAK_PASSWORDS = frozenset(
    {
        "123456789012",
        "1234567890123",
        "000000000000",
        "password1234",
        "password12345",
        "heslo1234567",
        "hesloheslo12",
        "qwertyuiopas",
        "qwertzuiopas",
        "admin1234567",
        "administrator",
        "caspvsdeleni",
        "sdelenicaspv",
        "letmein12345",
        "welcome12345",
        "aaaaaaaaaaaa",
    }
)

# Jednoduchý rate limiter přihlášení a žádostí o odkaz v RAM (max 10 pokusů za 5 minut)
_LOGIN_ATTEMPTS: dict[str, list[float]] = defaultdict(list)


def validate_new_password(password: str, email: str = "") -> str | None:
    """Ověří heslo dle NIST SP 800-63B-4: min. 12 znaků a ochrana proti triviálním/uniklým heslům."""
    pw = password or ""
    if len(pw) < 12:
        return "Heslo musí mít alespoň 12 znaků (např. delší větu nebo tři česká slova)."
    if len(pw) > 256:
        return "Heslo může mít nejvýše 256 znaků."
    low = pw.strip().lower()
    if low in _WEAK_PASSWORDS or len(set(low)) <= 2:
        return "Zvolené heslo je příliš slabé nebo běžné. Vyberte prosím jiné."
    if low in ("012345678901", "1234567890123456", "abcdefghijklmnop"):
        return "Zvolené heslo tvoří předvídatelnou řadu znaků."
    local_part = email.strip().lower().split("@", 1)[0]
    if local_part and len(local_part) >= 4 and low == local_part:
        return "Heslo nesmí být shodné s vaším e-mailem."
    return None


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


def setup_requires_token(request: Request) -> bool:
    """Určí, zda /setup vyžaduje jednorázový token (veřejný přístup / reverse proxy -> Ano, soukromá síť -> Ne)."""
    mode = os.environ.get("CASPV_SETUP_REQUIRE_TOKEN", "auto").strip().lower()
    if mode in ("true", "1", "yes", "always"):
        return True
    if mode in ("false", "0", "no", "never"):
        return False

    # Reverse proxy (Caddy, Nginx, Cloudflare Tunnel) vždy značí vzdálený/veřejný provoz
    for hdr in ("x-forwarded-for", "cf-connecting-ip", "forwarded", "x-real-ip"):
        if request.headers.get(hdr, "").strip():
            return True

    host = (request.client.host if request.client else "").strip()
    if not host:
        return True
    if host == "testclient":
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True
    if ip.is_loopback or ip.is_private:
        return False
    if ip.version == 4 and ip in _TAILSCALE_CGNAT:
        return False
    return True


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


def get_setup_url(paths: RuntimePaths | None = None, base_url: str | None = None) -> str | None:
    """Sestaví klikací URL adresu s předvyplněným jednorázovým tokenem pro `/setup`."""
    tok = get_or_create_setup_token(paths)
    if not tok:
        return None
    base = (base_url or os.environ.get("CASPV_BASE_URL") or "http://localhost:8080").strip().rstrip("/")
    return f"{base}/setup?token={tok}"


def verify_setup_token(token: str, paths: RuntimePaths | None = None) -> bool:
    p = paths or get_paths()
    if is_initialized(p):
        return False
    expected = get_or_create_setup_token(p) or ""
    candidate = (token or "").strip()
    if "token=" in candidate:
        parsed = urlparse(candidate)
        qs_tok = parse_qs(parsed.query).get("token", [""])[0].strip()
        if qs_tok:
            candidate = qs_tok
    return bool(expected) and bool(candidate) and secrets.compare_digest(candidate, expected)


def create_initial_admin(
    email: str,
    display_name: str,
    password: str,
    username: str = "",
    paths: RuntimePaths | None = None,
) -> dict[str, Any]:
    """Atomicky vytvoří prvního správce (prevence race condition) a zneplatní instalační token."""
    p = paths or get_paths()
    clean_email = email.strip().lower()
    login_name = (username.strip().lower() or clean_email)
    pw_hash = hash_password(password)
    with db_session(p.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        cnt = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        if int(cnt) > 0:
            raise ValueError("Aplikace již má založeného správce.")
        conn.execute(
            """
            INSERT INTO users(username, display_name, email, role, password_hash, is_active, created_at_utc)
            VALUES (?, ?, ?, 'admin', ?, 1, ?)
            """,
            (login_name, display_name.strip() or clean_email, clean_email, pw_hash, now_utc_iso()),
        )
        row = conn.execute(
            "SELECT id, username, display_name, email, role FROM users WHERE username = ?",
            (login_name,),
        ).fetchone()
        log_audit(conn, clean_email, "ADMIN_INITIALIZED", {"role": "admin"})
    delete_secret("setup_token", p)
    return dict(row)


def _normalize_role(role: str, default: str = "editor") -> str:
    clean = (role or "").strip().lower()
    return clean if clean in ("admin", "editor") else default


def _hash_auth_token(raw_token: str) -> str:
    return hashlib.sha256((raw_token or "").strip().encode("utf-8")).hexdigest()


def create_auth_token(
    purpose: str,
    email: str,
    display_name: str = "",
    role: str = "editor",
    user_id: int | None = None,
    created_by: str = "system",
    ttl_minutes: int | None = None,
    paths: RuntimePaths | None = None,
) -> str:
    """Vytvoří kryptograficky náhodný jednorázový token (v DB uložený jen jako SHA-256 hash)."""
    if purpose not in ("invite", "magic_login"):
        raise ValueError("Neplatný účel tokenu.")
    p = paths or get_paths()
    raw = secrets.token_urlsafe(32)
    digest = _hash_auth_token(raw)
    minutes = ttl_minutes if ttl_minutes is not None else (24 * 60 if purpose == "invite" else 15)
    now_dt = datetime.now(timezone.utc)
    exp_dt = now_dt + timedelta(minutes=minutes)
    clean_email = email.strip().lower()
    clean_role = _normalize_role(role, default="editor")
    with db_session(p.db_path) as conn:
        conn.execute(
            """
            INSERT INTO auth_tokens(token_hash, purpose, user_id, email, display_name, role, expires_at_utc, created_by, created_at_utc)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                digest,
                purpose,
                user_id,
                clean_email,
                display_name.strip(),
                clean_role,
                exp_dt.isoformat(),
                created_by,
                now_dt.isoformat(),
            ),
        )
        log_audit(conn, created_by, f"TOKEN_CREATED_{purpose.upper()}", {"target_email": clean_email, "role": clean_role})
    return raw


def peek_auth_token(raw_token: str, purpose: str, paths: RuntimePaths | None = None) -> dict[str, Any] | None:
    """Pouze ověří platnost jednorázového tokenu bez jeho spotřebování (ochrana proti mail skenerům na GET)."""
    raw = (raw_token or "").strip()
    if not raw:
        return None
    p = paths or get_paths()
    digest = _hash_auth_token(raw)
    now_dt = datetime.now(timezone.utc)
    with db_session(p.db_path) as conn:
        row = conn.execute(
            "SELECT * FROM auth_tokens WHERE token_hash = ? AND purpose = ? AND used_at_utc IS NULL",
            (digest, purpose),
        ).fetchone()
    if not row:
        return None
    try:
        exp_dt = datetime.fromisoformat(row["expires_at_utc"])
    except Exception:
        return None
    if exp_dt <= now_dt:
        return None
    return dict(row)


def consume_auth_token(raw_token: str, purpose: str, paths: RuntimePaths | None = None) -> dict[str, Any] | None:
    """Atomicky spotřebuje jednorázový token při POST akci; druhé použití selže."""
    raw = (raw_token or "").strip()
    if not raw:
        return None
    p = paths or get_paths()
    digest = _hash_auth_token(raw)
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    with db_session(p.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM auth_tokens WHERE token_hash = ? AND purpose = ? AND used_at_utc IS NULL",
            (digest, purpose),
        ).fetchone()
        if not row:
            return None
        try:
            exp_dt = datetime.fromisoformat(row["expires_at_utc"])
        except Exception:
            return None
        if exp_dt <= now_dt:
            return None
        cur = conn.execute(
            "UPDATE auth_tokens SET used_at_utc = ? WHERE id = ? AND used_at_utc IS NULL",
            (now_iso, row["id"]),
        )
        if cur.rowcount != 1:
            return None
        return dict(row)


def find_active_user_by_login(login_str: str, paths: RuntimePaths | None = None) -> dict[str, Any] | None:
    p = paths or get_paths()
    with db_session(p.db_path) as conn:
        return get_user_by_login(conn, login_str)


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
    clean_email = email.strip().lower()
    clean_role = _normalize_role(role, default="admin")
    login_name = (username.strip().lower() or clean_email)
    pw_hash = hash_password(password)
    with db_session(p.db_path) as conn:
        conn.execute(
            """
            INSERT INTO users(username, display_name, email, role, password_hash, is_active, created_at_utc)
            VALUES (?, ?, ?, ?, ?, 1, ?)
            """,
            (login_name, display_name.strip() or clean_email, clean_email, clean_role, pw_hash, now_utc_iso()),
        )
        row = conn.execute("SELECT id, username, display_name, email, role FROM users WHERE username = ?", (login_name,)).fetchone()
        log_audit(conn, clean_email or login_name, "USER_CREATED", {"role": clean_role})
        return dict(row)


def activate_invited_user(
    email: str,
    display_name: str,
    password: str,
    role: str,
    actor: str = "",
    paths: RuntimePaths | None = None,
) -> dict[str, Any]:
    """Vytvoří nebo aktivuje pozvaného uživatele (přihlašovací jméno = e-mail)."""
    p = paths or get_paths()
    clean_email = email.strip().lower()
    clean_role = _normalize_role(role, default="editor")
    pw_hash = hash_password(password)
    with db_session(p.db_path) as conn:
        existing = conn.execute(
            "SELECT id FROM users WHERE LOWER(email) = ? OR LOWER(username) = ? LIMIT 1",
            (clean_email, clean_email),
        ).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE users
                   SET display_name = ?, email = ?, role = ?, password_hash = ?, is_active = 1
                 WHERE id = ?
                """,
                (display_name.strip() or clean_email, clean_email, clean_role, pw_hash, existing["id"]),
            )
            uid = existing["id"]
        else:
            cur = conn.execute(
                """
                INSERT INTO users(username, display_name, email, role, password_hash, is_active, created_at_utc)
                VALUES (?, ?, ?, ?, ?, 1, ?)
                """,
                (clean_email, display_name.strip() or clean_email, clean_email, clean_role, pw_hash, now_utc_iso()),
            )
            uid = cur.lastrowid
        row = conn.execute("SELECT id, username, display_name, email, role FROM users WHERE id = ?", (uid,)).fetchone()
        log_audit(conn, actor or clean_email, "USER_INVITE_ACCEPTED", {"email": clean_email, "role": clean_role})
        return dict(row)


def change_user_password(user_id: int, new_password: str, actor: str, paths: RuntimePaths | None = None) -> None:
    p = paths or get_paths()
    pw_hash = hash_password(new_password)
    with db_session(p.db_path) as conn:
        update_user_password(conn, user_id, pw_hash)
        log_audit(conn, actor, "USER_PASSWORD_CHANGED", {"user_id": user_id})


def toggle_user_status(target_user_id: int, new_active: bool, current_user_id: int, actor: str, paths: RuntimePaths | None = None) -> str | None:
    """Přepne stav uživatele; vrátí chybovou zprávu, pokud by došlo k zamčení posledního správce."""
    if not new_active and int(target_user_id) == int(current_user_id):
        return "Nemůžete deaktivovat vlastní právě přihlášený účet."
    p = paths or get_paths()
    with db_session(p.db_path) as conn:
        row = conn.execute("SELECT id, email, role, is_active FROM users WHERE id = ?", (int(target_user_id),)).fetchone()
        if not row:
            return "Uživatel nebyl nalezen."
        if not new_active and row["role"] == "admin" and row["is_active"] == 1 and count_active_admins(conn) <= 1:
            return "Nelze deaktivovat posledního aktivního správce systému."
        conn.execute("UPDATE users SET is_active = ? WHERE id = ?", (1 if new_active else 0, int(target_user_id)))
        log_audit(conn, actor, "USER_STATUS_CHANGED", {"target_email": row["email"], "is_active": new_active})
    return None
