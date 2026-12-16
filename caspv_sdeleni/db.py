"""SQLite WAL databáze, revize vydání, citace zdrojů, joby a pojistky doručování."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from caspv_sdeleni.paths import ensure_runtime_dirs, get_paths


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE NOT NULL,
    display_name TEXT NOT NULL,
    email TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('admin', 'editor')),
    password_hash TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS issues (
    issue TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'DRAFT',
    current_markdown TEXT NOT NULL DEFAULT '',
    current_sha256 TEXT NOT NULL DEFAULT '',
    staging_markdown TEXT,
    staging_summary TEXT,
    staging_model TEXT,
    approved_sha256 TEXT,
    approved_by TEXT,
    approved_at_utc TEXT,
    test_sent_sha256 TEXT,
    test_sent_to TEXT,
    test_sent_at_utc TEXT,
    phase1_sent_at_utc TEXT,
    phase2_sent_at_utc TEXT,
    phase3_sent_at_utc TEXT,
    audit_markdown TEXT NOT NULL DEFAULT '',
    grants_markdown TEXT NOT NULL DEFAULT '',
    highlights_json TEXT NOT NULL DEFAULT '[]',
    discrepancies_json TEXT NOT NULL DEFAULT '[]',
    compiled_by TEXT NOT NULL DEFAULT '',
    updated_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS issue_revisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    issue TEXT NOT NULL,
    content_markdown TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    author TEXT NOT NULL,
    note TEXT NOT NULL,
    created_at_utc TEXT NOT NULL,
    FOREIGN KEY (issue) REFERENCES issues(issue) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    issue TEXT NOT NULL,
    kind TEXT NOT NULL,
    source_key TEXT NOT NULL,
    title TEXT NOT NULL,
    url_or_path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    change_status TEXT NOT NULL,
    sanitized_text TEXT NOT NULL,
    selected INTEGER NOT NULL DEFAULT 1,
    fetched_at_utc TEXT NOT NULL,
    UNIQUE (issue, kind, source_key)
);

CREATE TABLE IF NOT EXISTS claims_provenance (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    issue TEXT NOT NULL,
    citation_id INTEGER NOT NULL,
    source_label TEXT NOT NULL,
    source_url TEXT NOT NULL DEFAULT '',
    quote TEXT NOT NULL,
    verified INTEGER NOT NULL DEFAULT 0,
    UNIQUE (issue, citation_id)
);

CREATE TABLE IF NOT EXISTS stage_deliveries (
    issue TEXT NOT NULL,
    stage TEXT NOT NULL,
    recipient TEXT NOT NULL,
    status TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    message_id TEXT,
    response_json TEXT NOT NULL DEFAULT '{}',
    updated_at_utc TEXT NOT NULL,
    PRIMARY KEY (issue, stage, recipient)
);

CREATE TABLE IF NOT EXISTS llm_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    issue TEXT NOT NULL,
    phase TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_usd REAL NOT NULL DEFAULT 0.0,
    created_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    issue TEXT NOT NULL,
    job_type TEXT NOT NULL,
    status TEXT NOT NULL,
    progress_pct INTEGER NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT '',
    result_json TEXT,
    created_at_utc TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_utc TEXT NOT NULL,
    actor TEXT NOT NULL,
    issue TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS auth_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash TEXT UNIQUE NOT NULL,
    purpose TEXT NOT NULL CHECK (purpose IN ('invite', 'magic_login')),
    user_id INTEGER,
    email TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT 'editor',
    expires_at_utc TEXT NOT NULL,
    used_at_utc TEXT,
    created_by TEXT NOT NULL DEFAULT 'system',
    created_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS assistant_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mode TEXT NOT NULL CHECK (mode IN ('editor', 'sysadmin')),
    issue TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    author TEXT NOT NULL,
    content TEXT NOT NULL,
    meta_json TEXT NOT NULL DEFAULT '{}',
    created_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS code_proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    user_prompt TEXT NOT NULL,
    explanation TEXT NOT NULL DEFAULT '',
    requested_by TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING_APPROVAL' CHECK (status IN ('PENDING_APPROVAL', 'APPLIED', 'REJECTED', 'ROLLED_BACK', 'FAILED')),
    files_json TEXT NOT NULL DEFAULT '[]',
    diff_text TEXT NOT NULL DEFAULT '',
    sandbox_ok INTEGER NOT NULL DEFAULT 0,
    sandbox_output TEXT NOT NULL DEFAULT '',
    backup_json TEXT NOT NULL DEFAULT '{}',
    git_commit_before TEXT NOT NULL DEFAULT '',
    git_commit_after TEXT NOT NULL DEFAULT '',
    reviewed_by TEXT,
    reviewed_at_utc TEXT,
    created_at_utc TEXT NOT NULL
);
"""


def now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256_text(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def open_db(db_path: Path | None = None) -> sqlite3.Connection:
    if db_path is None:
        p = ensure_runtime_dirs(get_paths())
        db_path = p.db_path
    else:
        db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=30000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.executescript(SCHEMA_SQL)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(issues)").fetchall()}
    if "compiled_by" not in cols:
        conn.execute("ALTER TABLE issues ADD COLUMN compiled_by TEXT NOT NULL DEFAULT ''")
    conn.execute("UPDATE users SET role = 'editor' WHERE role = 'chairman'")
    conn.commit()
    return conn


@contextmanager
def db_session(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    conn = open_db(db_path)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def log_audit(conn: sqlite3.Connection, actor: str, action: str, detail: dict[str, Any] | None = None, issue: str = "") -> None:
    conn.execute(
        "INSERT INTO audit_log(ts_utc, actor, issue, action, detail_json) VALUES (?, ?, ?, ?, ?)",
        (now_utc_iso(), actor, issue, action, json.dumps(detail or {}, ensure_ascii=False)),
    )
    conn.commit()


def ensure_issue(conn: sqlite3.Connection, issue: str, initial_markdown: str = "") -> dict[str, Any]:
    row = conn.execute("SELECT * FROM issues WHERE issue = ?", (issue,)).fetchone()
    if row:
        return dict(row)
    digest = sha256_text(initial_markdown)
    now = now_utc_iso()
    conn.execute(
        """
        INSERT INTO issues(issue, status, current_markdown, current_sha256, updated_at_utc)
        VALUES (?, 'DRAFT', ?, ?, ?)
        """,
        (issue, initial_markdown, digest, now),
    )
    if initial_markdown.strip():
        conn.execute(
            """
            INSERT INTO issue_revisions(issue, content_markdown, content_sha256, author, note, created_at_utc)
            VALUES (?, ?, ?, 'system', 'Výchozí šablona vydání', ?)
            """,
            (issue, initial_markdown, digest, now),
        )
    conn.commit()
    return dict(conn.execute("SELECT * FROM issues WHERE issue = ?", (issue,)).fetchone())


def resolve_user_display_name(conn: sqlite3.Connection, actor: str) -> str:
    clean = (actor or "").strip()
    if not clean or clean.lower() in ("system", "scheduler", "auto"):
        return ""
    low = clean.lower()
    row = conn.execute(
        "SELECT display_name FROM users WHERE LOWER(username) = ? OR LOWER(email) = ? LIMIT 1",
        (low, low),
    ).fetchone()
    if row and (row["display_name"] or "").strip():
        return str(row["display_name"]).strip()
    return clean


def resolve_issue_compiled_by(conn: sqlite3.Connection, issue: str) -> str:
    row = conn.execute("SELECT compiled_by FROM issues WHERE issue = ?", (issue,)).fetchone()
    if row and (row["compiled_by"] or "").strip():
        return str(row["compiled_by"]).strip()
    rev = conn.execute(
        """
        SELECT author FROM issue_revisions
         WHERE issue = ?
           AND LOWER(TRIM(author)) NOT IN ('', 'system', 'scheduler', 'auto')
         ORDER BY id DESC LIMIT 1
        """,
        (issue,),
    ).fetchone()
    if rev:
        return resolve_user_display_name(conn, rev["author"])
    return ""


def update_issue_markdown(
    conn: sqlite3.Connection,
    issue: str,
    markdown: str,
    author: str,
    note: str = "Ruční úprava",
    compiled_by: str | None = None,
) -> dict[str, Any]:
    """Uloží novou revizi Markdownu a při změně automaticky zneplatní předchozí schválení."""
    existing = ensure_issue(conn, issue)
    new_sha = sha256_text(markdown)
    now = now_utc_iso()

    if compiled_by is not None:
        eff_compiled_by = compiled_by.strip()
    elif (existing.get("compiled_by") or "").strip():
        eff_compiled_by = str(existing["compiled_by"]).strip()
    else:
        eff_compiled_by = resolve_user_display_name(conn, author)

    # Tvrdá pojistka: jakákoli úprava po schválení vrací stav zpět do DRAFT a ruší schvalovací hash
    new_status = existing["status"]
    approved_sha = existing["approved_sha256"]
    approved_by = existing["approved_by"]
    approved_at = existing["approved_at_utc"]
    if existing["current_sha256"] != new_sha:
        if approved_sha or new_status in ("APPROVED", "WAITING_CHAIRMAN_REVIEW", "WAITING_VV_REVIEW"):
            new_status = "DRAFT"
            approved_sha = None
            approved_by = None
            approved_at = None

    conn.execute(
        """
        UPDATE issues
           SET current_markdown = ?,
               current_sha256 = ?,
               status = ?,
               approved_sha256 = ?,
               approved_by = ?,
               approved_at_utc = ?,
               compiled_by = ?,
               updated_at_utc = ?
         WHERE issue = ?
        """,
        (markdown, new_sha, new_status, approved_sha, approved_by, approved_at, eff_compiled_by, now, issue),
    )
    if existing["current_sha256"] != new_sha:
        conn.execute(
            """
            INSERT INTO issue_revisions(issue, content_markdown, content_sha256, author, note, created_at_utc)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (issue, markdown, new_sha, author, note, now),
        )
        log_audit(conn, author, "ISSUE_REVISION_SAVED", {"sha256": new_sha[:12], "note": note}, issue=issue)
    conn.commit()
    return dict(conn.execute("SELECT * FROM issues WHERE issue = ?", (issue,)).fetchone())


def stage_ai_revision(
    conn: sqlite3.Connection,
    issue: str,
    candidate_markdown: str,
    summary: str,
    model_label: str,
) -> None:
    """Uloží návrh AI do staging prostoru (nikdy nepřepisuje živý text bez schválení editora)."""
    ensure_issue(conn, issue)
    conn.execute(
        """
        UPDATE issues
           SET staging_markdown = ?,
               staging_summary = ?,
               staging_model = ?,
               updated_at_utc = ?
         WHERE issue = ?
        """,
        (candidate_markdown, summary, model_label, now_utc_iso(), issue),
    )
    conn.commit()


def accept_or_reject_staging(conn: sqlite3.Connection, issue: str, accept: bool, actor: str) -> dict[str, Any]:
    row = ensure_issue(conn, issue)
    staged = row.get("staging_markdown") or ""
    if accept and staged.strip():
        updated = update_issue_markdown(conn, issue, staged, author=actor, note=f"Přijat návrh AI ({row.get('staging_model') or 'AI'})")
        conn.execute("UPDATE issues SET staging_markdown = NULL, staging_summary = NULL, staging_model = NULL WHERE issue = ?", (issue,))
        conn.commit()
        return updated
    conn.execute("UPDATE issues SET staging_markdown = NULL, staging_summary = NULL, staging_model = NULL WHERE issue = ?", (issue,))
    conn.commit()
    log_audit(conn, actor, "STAGING_REJECTED", {}, issue=issue)
    return dict(conn.execute("SELECT * FROM issues WHERE issue = ?", (issue,)).fetchone())


def check_global_unknown_delivery(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """Kontroluje neuzavřený stav UNKNOWN napříč VŠEMI fázemi (řeší bug dřívějšího kódu)."""
    row = conn.execute(
        "SELECT issue, stage, recipient, updated_at_utc FROM stage_deliveries WHERE status = 'UNKNOWN' LIMIT 1"
    ).fetchone()
    return dict(row) if row else None


def record_stage_delivery(
    conn: sqlite3.Connection,
    issue: str,
    stage: str,
    recipient: str,
    status: str,
    content_sha256: str,
    response: dict[str, Any] | None = None,
) -> None:
    resp = response or {}
    conn.execute(
        """
        INSERT OR REPLACE INTO stage_deliveries(
            issue, stage, recipient, status, content_sha256, message_id, response_json, updated_at_utc
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            issue,
            stage,
            recipient.strip().lower(),
            status,
            content_sha256,
            resp.get("message_id"),
            json.dumps(resp, ensure_ascii=False),
            now_utc_iso(),
        ),
    )
    conn.commit()


def reconcile_unknown_deliveries(conn: sqlite3.Connection, issue: str, resolution: str, actor: str) -> int:
    if resolution not in ("SENT_VERIFIED", "NOT_SENT_CLEARED"):
        raise ValueError("Povolené hodnoty: SENT_VERIFIED nebo NOT_SENT_CLEARED")
    if resolution == "NOT_SENT_CLEARED":
        cur = conn.execute("DELETE FROM stage_deliveries WHERE issue = ? AND status = 'UNKNOWN'", (issue,))
    else:
        cur = conn.execute(
            "UPDATE stage_deliveries SET status = 'SENT_VERIFIED', updated_at_utc = ? WHERE issue = ? AND status = 'UNKNOWN'",
            (now_utc_iso(), issue),
        )
    count = cur.rowcount
    log_audit(conn, actor, "RECONCILE_UNKNOWN", {"resolution": resolution, "affected": count}, issue=issue)
    conn.commit()
    return count


def record_llm_usage(
    conn: sqlite3.Connection,
    issue: str,
    phase: str,
    provider: str,
    model: str,
    prompt_tokens: int,
    cached_tokens: int,
    completion_tokens: int,
    estimated_usd: float,
) -> None:
    conn.execute(
        """
        INSERT INTO llm_usage(
            issue, phase, provider, model, prompt_tokens, cached_tokens, completion_tokens, estimated_usd, created_at_utc
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (issue, phase, provider, model, prompt_tokens, cached_tokens, completion_tokens, estimated_usd, now_utc_iso()),
    )
    conn.commit()


def summarize_issue_llm_usage(conn: sqlite3.Connection, issue: str | None = None) -> dict[str, Any]:
    if issue:
        rows = conn.execute("SELECT * FROM llm_usage WHERE issue = ?", (issue,)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM llm_usage").fetchall()
    p_tok = sum(int(r["prompt_tokens"]) for r in rows)
    c_tok = sum(int(r["cached_tokens"]) for r in rows)
    o_tok = sum(int(r["completion_tokens"]) for r in rows)
    usd = sum(float(r["estimated_usd"]) for r in rows)
    return {
        "calls": len(rows),
        "prompt_tokens": p_tok,
        "cached_tokens": c_tok,
        "completion_tokens": o_tok,
        "total_tokens": p_tok + o_tok,
        "estimated_usd_exact": round(usd, 4),
        "estimated_usd_int": int(round(usd)),
    }


def create_job(conn: sqlite3.Connection, issue: str, job_type: str, message: str = "Spuštěno") -> str:
    job_id = str(uuid.uuid4())
    now = now_utc_iso()
    conn.execute(
        """
        INSERT INTO jobs(job_id, issue, job_type, status, progress_pct, message, created_at_utc, updated_at_utc)
        VALUES (?, ?, ?, 'RUNNING', 5, ?, ?, ?)
        """,
        (job_id, issue, job_type, message, now, now),
    )
    conn.commit()
    return job_id


def update_job(
    conn: sqlite3.Connection,
    job_id: str,
    status: str,
    progress_pct: int,
    message: str,
    result: dict[str, Any] | None = None,
) -> None:
    conn.execute(
        """
        UPDATE jobs
           SET status = ?, progress_pct = ?, message = ?, result_json = COALESCE(?, result_json), updated_at_utc = ?
         WHERE job_id = ?
        """,
        (
            status,
            max(0, min(100, progress_pct)),
            message,
            json.dumps(result, ensure_ascii=False) if result is not None else None,
            now_utc_iso(),
            job_id,
        ),
    )
    conn.commit()


def get_running_job(
    conn: sqlite3.Connection,
    issue: str | None = None,
    max_age_minutes: int = 15,
) -> dict[str, Any] | None:
    """Vrátí nejnovější běžící úlohu na pozadí (pokud není starší než max_age_minutes)."""
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=max_age_minutes)
    if issue:
        rows = conn.execute(
            "SELECT * FROM jobs WHERE status IN ('RUNNING', 'QUEUED') AND issue = ? ORDER BY created_at_utc DESC LIMIT 5",
            (issue,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM jobs WHERE status IN ('RUNNING', 'QUEUED') ORDER BY created_at_utc DESC LIMIT 5"
        ).fetchall()
    for r in rows:
        d = dict(r)
        raw_ts = (d.get("updated_at_utc") or d.get("created_at_utc") or "").strip()
        try:
            ts_dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
            if ts_dt.tzinfo is None:
                ts_dt = ts_dt.replace(tzinfo=timezone.utc)
            if ts_dt >= cutoff:
                return d
        except Exception:
            return d
    return None


def fail_orphaned_jobs(conn: sqlite3.Connection) -> int:
    """Při startu serveru uzavře případné nedokončené úlohy přerušené předchozím restartem."""
    cur = conn.execute(
        """
        UPDATE jobs
           SET status = 'FAILED',
               progress_pct = 100,
               message = 'Přerušeno restartem serveru',
               updated_at_utc = ?
         WHERE status IN ('RUNNING', 'QUEUED')
        """,
        (now_utc_iso(),),
    )
    conn.commit()
    return int(cur.rowcount or 0)


def list_issues(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM issues ORDER BY issue DESC").fetchall()
    return [dict(r) for r in rows]


def list_users(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, username, display_name, email, role, is_active, created_at_utc FROM users ORDER BY id ASC"
    ).fetchall()
    return [dict(r) for r in rows]


def get_user_by_login(conn: sqlite3.Connection, login_str: str) -> dict[str, Any] | None:
    norm = (login_str or "").strip().lower()
    if not norm:
        return None
    row = conn.execute(
        "SELECT * FROM users WHERE is_active = 1 AND (LOWER(email) = ? OR LOWER(username) = ?) LIMIT 1",
        (norm, norm),
    ).fetchone()
    return dict(row) if row else None


def count_active_admins(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COUNT(*) FROM users WHERE role = 'admin' AND is_active = 1").fetchone()
    return int(row[0]) if row else 0


def set_user_active(conn: sqlite3.Connection, user_id: int, is_active: bool) -> None:
    conn.execute("UPDATE users SET is_active = ? WHERE id = ?", (1 if is_active else 0, int(user_id)))
    conn.commit()


def update_user_password(conn: sqlite3.Connection, user_id: int, password_hash: str) -> None:
    conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (password_hash, int(user_id)))
    conn.commit()


def get_latest_revision_id(conn: sqlite3.Connection, issue: str) -> int | None:
    row = conn.execute("SELECT id FROM issue_revisions WHERE issue = ? ORDER BY id DESC LIMIT 1", (issue,)).fetchone()
    return int(row["id"]) if row else None


def add_assistant_message(
    conn: sqlite3.Connection,
    mode: str,
    role: str,
    author: str,
    content: str,
    issue: str = "",
    meta: dict[str, Any] | None = None,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO assistant_messages(mode, issue, role, author, content, meta_json, created_at_utc)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (mode, issue, role, author, content, json.dumps(meta or {}, ensure_ascii=False), now_utc_iso()),
    )
    conn.commit()
    return int(cur.lastrowid)


def list_assistant_messages(conn: sqlite3.Connection, mode: str, limit: int = 40) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM assistant_messages WHERE mode = ? ORDER BY id DESC LIMIT ?",
        (mode, int(limit)),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in reversed(rows):
        d = dict(r)
        try:
            d["meta"] = json.loads(d.get("meta_json") or "{}")
        except Exception:
            d["meta"] = {}
        out.append(d)
    return out


def clear_assistant_messages(conn: sqlite3.Connection, mode: str) -> None:
    conn.execute("DELETE FROM assistant_messages WHERE mode = ?", (mode,))
    conn.commit()


def create_code_proposal(
    conn: sqlite3.Connection,
    title: str,
    user_prompt: str,
    explanation: str,
    requested_by: str,
    files_payload: list[dict[str, str]],
    diff_text: str,
    sandbox_ok: bool,
    sandbox_output: str,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO code_proposals(
            title, user_prompt, explanation, requested_by, status,
            files_json, diff_text, sandbox_ok, sandbox_output, created_at_utc
        ) VALUES (?, ?, ?, ?, 'PENDING_APPROVAL', ?, ?, ?, ?, ?)
        """,
        (
            title[:200],
            user_prompt,
            explanation,
            requested_by,
            json.dumps(files_payload, ensure_ascii=False),
            diff_text,
            1 if sandbox_ok else 0,
            sandbox_output[:12000],
            now_utc_iso(),
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


def list_code_proposals(conn: sqlite3.Connection, limit: int = 25) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM code_proposals ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
    return [dict(r) for r in rows]


def get_code_proposal(conn: sqlite3.Connection, proposal_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM code_proposals WHERE id = ?", (int(proposal_id),)).fetchone()
    return dict(row) if row else None


def update_code_proposal(conn: sqlite3.Connection, proposal_id: int, **fields: Any) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k} = ?" for k in fields)
    vals = list(fields.values()) + [int(proposal_id)]
    conn.execute(f"UPDATE code_proposals SET {cols} WHERE id = ?", vals)
    conn.commit()


def count_pending_code_proposals(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COUNT(*) FROM code_proposals WHERE status = 'PENDING_APPROVAL'").fetchone()
    return int(row[0]) if row else 0
