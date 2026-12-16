"""FastAPI webová aplikace Sdělení ČASPV – Redakční studio + APScheduler 3.x."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import os
import re
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
import yaml

from caspv_sdeleni import __version__
from caspv_sdeleni.assistant import (
    apply_code_proposal,
    list_editable_files,
    propose_code_change,
    reject_code_proposal,
    render_unified_diff_html,
    rollback_code_proposal,
    run_editor_assistant,
)
from caspv_sdeleni.auth import (
    SESSION_COOKIE_NAME,
    activate_invited_user,
    change_user_password,
    check_login_rate_limit,
    consume_auth_token,
    create_auth_token,
    create_initial_admin,
    create_session_cookie,
    find_active_user_by_login,
    get_current_user,
    get_or_create_setup_token,
    get_setup_url,
    is_initialized,
    peek_auth_token,
    record_failed_login,
    require_user,
    setup_requires_token,
    toggle_user_status,
    validate_new_password,
    verify_csrf,
    verify_password,
    verify_setup_token,
)
from caspv_sdeleni.backup import create_backup
from caspv_sdeleni.config import (
    WebSourceItem,
    WebSourcesConfig,
    load_config,
    load_secrets,
    load_web_sources,
    save_config,
    save_secrets,
    save_web_sources,
    seed_config_if_empty,
)
from caspv_sdeleni.db import (
    accept_or_reject_staging,
    add_assistant_message,
    check_global_unknown_delivery,
    clear_assistant_messages,
    count_pending_code_proposals,
    create_job,
    db_session,
    ensure_issue,
    fail_orphaned_jobs,
    get_running_job,
    list_assistant_messages,
    list_code_proposals,
    list_issues,
    list_users,
    log_audit,
    reconcile_unknown_deliveries,
    resolve_user_display_name,
    stage_ai_revision,
    summarize_issue_llm_usage,
    update_issue_markdown,
    update_job,
)
from caspv_sdeleni.doctor import run_doctor
from caspv_sdeleni.harvester import (
    cleanup_expired_podklady,
    extract_zip_to_podklady,
    harvest_local_podklady,
    harvest_web_sources,
    validate_safe_http_url,
)
from caspv_sdeleni.llm import LLM_PROVIDER_CATALOG, LLMClient, build_word_diff_html, fetch_live_provider_models
from caspv_sdeleni.mail import MAIL_PROVIDER_PRESETS, OutboundEmail, build_mail_adapter, resolve_effective_from_address
from caspv_sdeleni.paths import ensure_runtime_dirs, get_paths
from caspv_sdeleni.publisher import generate_manual_pdf_bytes, publish_issue
from caspv_sdeleni.typography import format_issue_label, get_prague_tz
from caspv_sdeleni.validators import run_preflight_kill_switches
from caspv_sdeleni.workflow import (
    approve_issue_revision,
    dispatch_stage,
    load_recipients_csv,
    run_scheduled_or_manual,
    send_test_email_to_recipient,
)


logger = logging.getLogger("caspv_studio")
_SCHEDULER: BackgroundScheduler | None = None

SOURCE_CATEGORY_LABELS: dict[str, str] = {
    "caspv_central": "ČASPV centrální",
    "kaspv_14": "Krajské asociace KASPV",
    "instituce": "Instituce a vzdělávání",
    "dotace_kraje": "Dotační portály krajů",
    "nadace": "Nadace",
    "pridruzene_svazy": "Přidružené svazy a střediska",
    "vlastni": "Vlastní zdroje",
}


def _slugify_source_key(raw: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "_", (raw or "").strip().lower()).strip("_")
    return cleaned[:48]


def _base_domain_from_url(url: str) -> str:
    host = (urlparse(url).hostname or "").strip().lower()
    if host.startswith("www.") and len(host) > 4:
        host = host[4:]
    return host


def _domain_is_allowed(domain: str, allowed_domains: list[str]) -> bool:
    clean = (domain or "").strip().lower()
    if not clean:
        return True
    for item in allowed_domains:
        d = (item or "").strip().lower()
        if d and (clean == d or clean.endswith(f".{d}")):
            return True
    return False


def _normalize_source_url(raw_url: str) -> str:
    candidate = (raw_url or "").strip()
    if not candidate:
        raise ValueError("Zadejte prosím URL adresu webu.")
    if "://" not in candidate:
        candidate = f"https://{candidate}"
    validate_safe_http_url(candidate)
    parsed = urlparse(candidate)
    if not parsed.hostname:
        raise ValueError("URL adresa neobsahuje platného hostitele.")
    return candidate


def _make_unique_source_key(raw_key: str, url: str, existing_keys: set[str]) -> str:
    base = _slugify_source_key(raw_key)
    if not base:
        parsed = urlparse(url)
        dom = _base_domain_from_url(url)
        seg = next((part for part in (parsed.path or "").split("/") if part), "")
        base = _slugify_source_key(f"{dom}_{seg}" if seg else dom) or "zdroj"
    candidate = base
    idx = 2
    while candidate in existing_keys:
        candidate = f"{base[:42]}_{idx}"
        idx += 1
    return candidate


def _current_issue_code() -> str:
    cfg = load_config()
    now = datetime.now(get_prague_tz(cfg.schedule.timezone))
    return f"{now.year:04d}_{now.month:02d}"


def _sample_markdown() -> str:
    p = get_paths()
    sp = p.config_dir / "vzor_sdeleni.md"
    return sp.read_text(encoding="utf-8") if sp.exists() else "### Sdělení ČASPV\n\nUkázkový text.\n"


def _scheduler_tick() -> None:
    p = get_paths()
    try:
        cleanup_expired_podklady(p)
    except Exception:
        logger.exception("Automatický úklid starých podkladů selhal")
    cfg = load_config(p)
    if not cfg.schedule.enabled:
        return
    now = datetime.now(get_prague_tz(cfg.schedule.timezone))
    if cfg.schedule.mode == "1st_monday_week":
        first_wd = datetime(now.year, now.month, 1).weekday()
        first_mon = 1 + ((7 - first_wd) % 7)
        if not (first_mon <= now.day <= first_mon + 4):
            return
    try:
        run_scheduled_or_manual(stage="auto", dry_run=False)
    except Exception as exc:
        logger.exception("Plánovaný běh selhal: %s", exc)


@asynccontextmanager
async def lifespan(_: FastAPI):
    global _SCHEDULER
    p = ensure_runtime_dirs(get_paths())
    seed_config_if_empty(p)
    with db_session(p.db_path) as conn:
        fail_orphaned_jobs(conn)
    try:
        cleanup_expired_podklady(p)
    except Exception:
        logger.exception("Úklid podkladů při startu selhal")
    setup_url = get_setup_url(p)
    if setup_url:
        logger.warning("=== PRVNÍ SPUŠTĚNÍ: Otevřete průvodce nastavením: %s ===", setup_url)

    cfg = load_config(p)
    _SCHEDULER = BackgroundScheduler(timezone=get_prague_tz(cfg.schedule.timezone))
    _SCHEDULER.add_job(
        _scheduler_tick,
        CronTrigger(
            day_of_week="mon-fri",
            hour=cfg.schedule.hour,
            minute=cfg.schedule.minute,
            timezone=get_prague_tz(cfg.schedule.timezone),
        ),
        id="caspv_monthly_tick",
        replace_existing=True,
    )
    _SCHEDULER.start()
    try:
        yield
    finally:
        if _SCHEDULER:
            _SCHEDULER.shutdown(wait=False)


app = FastAPI(title=f"Sdělení ČASPV {__version__} – Redakční studio", version=__version__, lifespan=lifespan)
_PATHS = ensure_runtime_dirs(get_paths())
app.mount("/static", StaticFiles(directory=str(_PATHS.static_dir)), name="static")
templates = Jinja2Templates(directory=str(_PATHS.templates_dir))


def _render(request: Request, name: str, ctx: dict[str, Any], status_code: int = 200) -> HTMLResponse:
    pending_cnt = ctx.get("pending_proposals_count")
    has_running_ctx = "running_job" in ctx
    global_running_job = ctx.get("running_job") if has_running_ctx else None
    u = ctx.get("user")
    if isinstance(u, dict):
        try:
            with db_session(get_paths().db_path) as conn:
                if pending_cnt is None and u.get("role") == "admin":
                    pending_cnt = count_pending_code_proposals(conn)
                if not has_running_ctx:
                    global_running_job = get_running_job(conn)
        except Exception:
            if pending_cnt is None:
                pending_cnt = 0
    base_ctx = {
        "request": request,
        "app_version": __version__,
        "pending_proposals_count": int(pending_cnt or 0),
        "global_running_job": global_running_job,
        "flash_ok": request.query_params.get("ok"),
        "flash_err": request.query_params.get("err"),
        "current_issue": ctx.get("issue") or _current_issue_code(),
    }
    base_ctx.update(ctx)
    return templates.TemplateResponse(request, name, base_ctx, status_code=status_code)


def _redirect(url: str, ok: str | None = None, err: str | None = None) -> RedirectResponse:
    sep = "&" if "?" in url else "?"
    if ok:
        url = f"{url}{sep}ok={quote(ok)}"
        sep = "&"
    if err:
        url = f"{url}{sep}err={quote(err)}"
    return RedirectResponse(url=url, status_code=303)


def _auth_or_redirect(request: Request) -> dict[str, Any] | RedirectResponse:
    p = get_paths()
    if not is_initialized(p):
        return RedirectResponse("/setup", status_code=303)
    user = get_current_user(request, p)
    if not user:
        return RedirectResponse("/login", status_code=303)
    return user


def _public_base_url(request: Request) -> str:
    env_url = os.environ.get("CASPV_BASE_URL", "").strip().rstrip("/")
    if env_url and "localhost" not in env_url and "127.0.0.1" not in env_url:
        return env_url
    return str(request.base_url).rstrip("/")


def _no_leak_headers(resp: HTMLResponse) -> HTMLResponse:
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/healthz")
def healthz() -> JSONResponse:
    """Minimální neautentizovaný Docker HEALTHCHECK."""
    return JSONResponse({"status": "ok", "version": __version__})


@app.get("/setup", response_class=HTMLResponse)
def setup_page(request: Request, token: str = ""):
    p = get_paths()
    if is_initialized(p):
        return RedirectResponse("/login", status_code=303)
    get_or_create_setup_token(p)
    req_tok = setup_requires_token(request)
    prefilled_ok = bool(token.strip()) and verify_setup_token(token, p)
    resp = _render(
        request,
        "setup.html",
        {
            "title": "První nastavení",
            "cfg": load_config(p),
            "user": None,
            "requires_token": req_tok,
            "prefilled_token": token.strip() if prefilled_ok else "",
            "prefilled_token_ok": prefilled_ok,
            "llm_catalog_json": json.dumps(LLM_PROVIDER_CATALOG, ensure_ascii=False),
            "mail_presets_json": json.dumps(MAIL_PROVIDER_PRESETS, ensure_ascii=False),
        },
    )
    return _no_leak_headers(resp)


def _validate_api_key_format(raw: str) -> str | None:
    clean = (raw or "").strip()
    if not clean:
        return None
    if len(clean) < 12 or len(clean) > 256 or any(ch.isspace() for ch in clean) or not clean.isascii():
        return "Zadaný API klíč obsahuje neplatné znaky, mezery nebo má chybnou délku – původní uložený klíč zůstal zachován."
    return None


@app.post("/api/llm/models")
def api_llm_models(
    request: Request,
    provider: str = Form("gemini"),
    api_key: str = Form(""),
    csrf_token: str = Form(""),
):
    """Vrátí aktuální (nebo živě stažený) seznam modelů pro vybraného AI poskytovatele."""
    p = get_paths()
    if is_initialized(p):
        user = require_user(request, roles=("admin",))
        verify_csrf(request, user, csrf_token)
    clean_prov = provider.strip().lower()
    if clean_prov not in LLM_PROVIDER_CATALOG:
        clean_prov = "gemini"

    provided = api_key.strip()
    if provided and _validate_api_key_format(provided):
        provided = ""

    stored_key = ""
    try:
        cand = load_secrets(p).get("llm_api_key", "").strip()
        if cand and _validate_api_key_format(cand) is None:
            stored_key = cand
    except Exception:
        stored_key = ""

    if provided:
        res = fetch_live_provider_models(clean_prov, provided)
        if not res.get("live") and stored_key and stored_key != provided:
            res = fetch_live_provider_models(clean_prov, stored_key)
        return JSONResponse(res)

    return JSONResponse(fetch_live_provider_models(clean_prov, stored_key))


@app.post("/setup")
def setup_submit(
    request: Request,
    setup_token: str = Form(""),
    username: str = Form(""),
    display_name: str = Form(...),
    admin_email: str = Form(...),
    password: str = Form(...),
    llm_provider: str = Form("gemini"),
    llm_model: str = Form("gemini-4-hydrogen"),
    llm_api_key: str = Form(""),
    mail_backend: str = Form("smtp_imap"),
    mail_user: str = Form(""),
    mail_password: str = Form(""),
    smtp_host: str = Form(""),
    smtp_port: int = Form(587),
    imap_host: str = Form(""),
    imap_port: int = Form(993),
    chairman_email: str = Form(""),
    greeting: str = Form(...),
    signature_name: str = Form(...),
    signature_role: str = Form(...),
):
    p = get_paths()
    if is_initialized(p):
        return RedirectResponse("/login", status_code=303)

    req_tok = setup_requires_token(request)
    token_ok = verify_setup_token(setup_token, p) if setup_token.strip() else False
    if req_tok and not token_ok:
        return _redirect("/setup", err="Neplatný jednorázový instalační token.")

    back_url = f"/setup?token={quote(setup_token.strip())}" if (req_tok and token_ok) else "/setup"
    pw_err = validate_new_password(password, admin_email)
    if pw_err:
        return _redirect(back_url, err=pw_err)

    phase1_email = chairman_email.strip().lower() or admin_email.strip().lower()
    clean_backend = mail_backend.strip().lower()
    if clean_backend not in ("smtp_imap", "google", "microsoft", "local_only"):
        clean_backend = "smtp_imap"
    preset = MAIL_PROVIDER_PRESETS.get(clean_backend, {})
    eff_smtp_host = str(preset["smtp_host"]) if clean_backend in ("google", "microsoft") else smtp_host.strip()
    eff_smtp_port = int(preset.get("smtp_port", smtp_port)) if clean_backend in ("google", "microsoft") else int(smtp_port or 587)
    eff_imap_host = str(preset["imap_host"]) if clean_backend in ("google", "microsoft") else imap_host.strip()
    eff_imap_port = int(preset.get("imap_port", imap_port)) if clean_backend in ("google", "microsoft") else int(imap_port or 993)
    eff_mail_user = mail_user.strip()

    cfg = load_config(p)
    cfg.llm.provider = llm_provider.strip().lower()
    if cfg.llm.provider not in LLM_PROVIDER_CATALOG:
        cfg.llm.provider = "gemini"
    cfg.llm.model = llm_model.strip() or LLM_PROVIDER_CATALOG[cfg.llm.provider][0]["id"]
    cfg.mail.backend = clean_backend
    cfg.mail.smtp_host = eff_smtp_host
    cfg.mail.smtp_port = eff_smtp_port
    cfg.mail.smtp_user = eff_mail_user
    cfg.mail.imap_host = eff_imap_host
    cfg.mail.imap_port = eff_imap_port
    cfg.mail.imap_user = eff_mail_user
    cfg.editorial.chairman_email = phase1_email
    if eff_mail_user and "@" in eff_mail_user:
        cfg.editorial.from_address = eff_mail_user.lower()
    cfg.editorial.greeting = greeting.strip()
    cfg.editorial.signature_name = signature_name.strip()
    cfg.editorial.signature_role = signature_role.strip()
    save_config(cfg, p)
    _sync_phase1_recipient_csv(p, phase1_email, display_name=display_name.strip())

    sec_updates: dict[str, str] = {}
    if llm_api_key.strip():
        sec_updates["llm_api_key"] = llm_api_key.strip()
    if mail_password.strip():
        sec_updates["smtp_password"] = mail_password.strip()
        sec_updates["imap_password"] = mail_password.strip()
    if sec_updates:
        save_secrets(sec_updates, p)

    try:
        user = create_initial_admin(admin_email, display_name, password, username=username, paths=p)
    except ValueError:
        return RedirectResponse("/login", status_code=303)

    with db_session(p.db_path) as conn:
        ensure_issue(conn, _current_issue_code(), initial_markdown=_sample_markdown())

    cookie_val = create_session_cookie(user, p)
    resp = _redirect("/", ok="Studio je nastaveno a připraveno k použití.")
    resp.set_cookie(SESSION_COOKIE_NAME, cookie_val, httponly=True, samesite="lax")
    return resp


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    p = get_paths()
    if not is_initialized(p):
        return RedirectResponse("/setup", status_code=303)
    return _render(request, "login.html", {"title": "Přihlášení", "user": None})


@app.post("/login")
def login_submit(
    request: Request,
    email: str = Form(""),
    username: str = Form(""),
    password: str = Form(...),
):
    p = get_paths()
    login_val = (email or username).strip().lower()
    client_ip = request.client.host if request.client else "unknown"
    check_login_rate_limit(f"{client_ip}:{login_val}")
    row = find_active_user_by_login(login_val, p)
    if not row or not verify_password(password, row["password_hash"]):
        record_failed_login(f"{client_ip}:{login_val}")
        return _redirect("/login", err="Neplatný e-mail nebo heslo.")
    cookie_val = create_session_cookie(row, p)
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie(SESSION_COOKIE_NAME, cookie_val, httponly=True, samesite="lax")
    return resp


@app.post("/login/odkaz")
def login_magic_request(request: Request, email: str = Form(...)):
    p = get_paths()
    clean_email = email.strip().lower()
    client_ip = request.client.host if request.client else "unknown"
    check_login_rate_limit(f"magic:{client_ip}:{clean_email}")
    record_failed_login(f"magic:{client_ip}:{clean_email}")

    user_row = find_active_user_by_login(clean_email, p)
    if user_row:
        raw_tok = create_auth_token(
            purpose="magic_login",
            email=user_row["email"],
            display_name=user_row["display_name"],
            role=user_row["role"],
            user_id=user_row["id"],
            created_by=user_row["email"],
            ttl_minutes=15,
            paths=p,
        )
        magic_url = f"{_public_base_url(request)}/prihlaseni-odkazem?token={quote(raw_tok)}"
        cfg = load_config(p)
        body = (
            f"Dobrý den,\n\n"
            f"požádal(a) jste o jednorázové přihlášení do Redakčního studia Sdělení ČASPV.\n"
            f"Otevřete prosím tento odkaz (platný 15 minut pro jedno přihlášení):\n\n"
            f"{magic_url}\n\n"
            f"Pokud jste o přihlášení nežádal(a), tento e-mail jednoduše smažte.\n"
        )
        try:
            build_mail_adapter(cfg, paths=p).send_email(
                OutboundEmail(
                    from_address=cfg.editorial.from_address,
                    to_address=user_row["email"],
                    subject="Sdělení ČASPV – jednorázové přihlášení do studia",
                    text_body=body,
                ),
                issue="system",
            )
        except Exception as exc:
            logger.warning("Odeslání magic linku na %s selhalo: %s", user_row["email"], exc)

    return _redirect(
        "/login",
        ok="Pokud účet s tímto e-mailem existuje, byl na něj odeslán jednorázový přihlašovací odkaz (platný 15 minut).",
    )


@app.get("/prihlaseni-odkazem", response_class=HTMLResponse)
def magic_login_confirm_page(request: Request, token: str = ""):
    p = get_paths()
    tok_info = peek_auth_token(token, "magic_login", p)
    resp = _render(
        request,
        "magic_confirm.html",
        {"title": "Jednorázové přihlášení", "user": None, "token_info": tok_info, "raw_token": token.strip()},
    )
    return _no_leak_headers(resp)


@app.post("/prihlaseni-odkazem")
def magic_login_consume(request: Request, token: str = Form(...)):
    p = get_paths()
    tok_info = consume_auth_token(token, "magic_login", p)
    if not tok_info:
        return _redirect("/login", err="Jednorázový přihlašovací odkaz je neplatný nebo již vypršel.")
    user_row = find_active_user_by_login(tok_info["email"], p)
    if not user_row:
        return _redirect("/login", err="Účet není aktivní nebo nebyl nalezen.")
    with db_session(p.db_path) as conn:
        log_audit(conn, user_row["email"], "USER_MAGIC_LOGIN", {"email": user_row["email"]})
    cookie_val = create_session_cookie(user_row, p)
    resp = _redirect("/", ok="Přihlášeno jednorázovým odkazem. Heslo si můžete kdykoli změnit v Nastavení.")
    resp.set_cookie(SESSION_COOKIE_NAME, cookie_val, httponly=True, samesite="lax")
    return resp


@app.get("/aktivace", response_class=HTMLResponse)
def activate_page(request: Request, token: str = ""):
    p = get_paths()
    tok_info = peek_auth_token(token, "invite", p)
    resp = _render(
        request,
        "activate.html",
        {"title": "Aktivace účtu", "user": None, "token_info": tok_info, "raw_token": token.strip()},
    )
    return _no_leak_headers(resp)


@app.post("/aktivace")
def activate_submit(
    request: Request,
    token: str = Form(...),
    display_name: str = Form(...),
    password: str = Form(...),
):
    p = get_paths()
    peeked = peek_auth_token(token, "invite", p)
    if not peeked:
        return _redirect("/login", err="Aktivační odkaz je neplatný nebo vypršel.")
    pw_err = validate_new_password(password, peeked["email"])
    if pw_err:
        return _redirect(f"/aktivace?token={quote(token.strip())}", err=pw_err)
    consumed = consume_auth_token(token, "invite", p)
    if not consumed:
        return _redirect("/login", err="Aktivační odkaz již byl použit nebo vypršel.")

    user = activate_invited_user(
        email=consumed["email"],
        display_name=display_name,
        password=password,
        role=consumed["role"],
        actor=consumed["email"],
        paths=p,
    )
    cookie_val = create_session_cookie(user, p)
    resp = _redirect("/", ok="Účet byl aktivován a jste přihlášen(a) do Redakčního studia.")
    resp.set_cookie(SESSION_COOKIE_NAME, cookie_val, httponly=True, samesite="lax")
    return resp


@app.post("/logout")
def logout_submit(request: Request, csrf_token: str = Form(...)):
    user = require_user(request)
    verify_csrf(request, user, csrf_token)
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(SESSION_COOKIE_NAME)
    return resp


@app.get("/", response_class=HTMLResponse)
def dashboard_page(request: Request):
    auth_res = _auth_or_redirect(request)
    if isinstance(auth_res, RedirectResponse):
        return auth_res
    p = get_paths()
    cfg = load_config(p)
    cur_issue = _current_issue_code()
    with db_session(p.db_path) as conn:
        cur_row = ensure_issue(conn, cur_issue, initial_markdown=_sample_markdown())
        all_issues = list_issues(conn)
        ai_sum = summarize_issue_llm_usage(conn, cur_issue)
        unknown_blk = check_global_unknown_delivery(conn)
        running_job = get_running_job(conn)
        audits = [dict(r) for r in conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT 12").fetchall()]
    active_job_id = request.query_params.get("job_id") or (running_job["job_id"] if running_job else None)
    return _render(
        request,
        "dashboard.html",
        {
            "user": auth_res,
            "active_nav": "dashboard",
            "cfg": cfg,
            "current_issue": cur_issue,
            "issue_label": format_issue_label(cur_issue),
            "current_row": cur_row,
            "issues": all_issues,
            "ai_summary": ai_sum,
            "unknown_block": unknown_blk,
            "audits": audits,
            "running_job": running_job,
            "active_job_id": active_job_id,
        },
    )


@app.post("/vydani/nove")
def create_or_open_issue(request: Request, csrf_token: str = Form(...), issue: str = Form(...)):
    user = require_user(request)
    verify_csrf(request, user, csrf_token)
    clean_issue = issue.strip().replace("-", "_")
    if not re.match(r"^\d{4}_\d{2}$", clean_issue):
        return _redirect("/", err="Neplatný formát vydání (použijte RRRR_MM).")
    p = get_paths()
    with db_session(p.db_path) as conn:
        ensure_issue(conn, clean_issue, initial_markdown=_sample_markdown())
    return RedirectResponse(f"/vydani/{clean_issue}", status_code=303)


def _bg_generate_issue(job_id: str, issue: str, actor: str) -> None:
    p = get_paths()
    cfg = load_config(p)
    try:
        with db_session(p.db_path) as conn:
            update_job(conn, job_id, "RUNNING", 15, "Sbírám lokální podklady a e-maily…")
            harvest_local_podklady(conn, issue, p)
            local_cnt = conn.execute(
                "SELECT COUNT(*) FROM sources WHERE issue = ? AND kind = 'podklad'",
                (issue,),
            ).fetchone()[0]
            update_job(conn, job_id, "RUNNING", 38, f"Načteno {local_cnt} lokálních podkladů. Stahuji a ověřuji sledované weby…")
            harvest_web_sources(conn, issue, paths=p)
            web_cnt = conn.execute(
                "SELECT COUNT(*) FROM sources WHERE issue = ? AND kind != 'podklad'",
                (issue,),
            ).fetchone()[0]

            secrets = load_secrets(p)
            if secrets.get("llm_api_key") or cfg.llm.provider == "ollama":
                update_job(
                    conn,
                    job_id,
                    "RUNNING",
                    62,
                    f"Načteno {local_cnt} podkladů a {web_cnt} webů. Generuji návrh Sdělení a ověřuji fakta (může trvat 2–4 minuty)…",
                )
                src_rows = [dict(r) for r in conn.execute("SELECT * FROM sources WHERE issue = ? ORDER BY id", (issue,)).fetchall()]
                llm = LLMClient(cfg, paths=p)
                auth_out = llm.generate_draft_and_cove(conn, issue, src_rows, _sample_markdown())
                update_issue_markdown(conn, issue, auth_out.bulletin_markdown, author=actor, note="AI generování + CoVe")
                conn.execute("DELETE FROM claims_provenance WHERE issue = ?", (issue,))
                for cit in auth_out.citations:
                    conn.execute(
                        "INSERT OR REPLACE INTO claims_provenance(issue, citation_id, source_label, source_url, quote) VALUES (?, ?, ?, ?, ?)",
                        (issue, cit.id, cit.source_label, cit.source_url, cit.quote),
                    )
                conn.execute(
                    "UPDATE issues SET audit_markdown=?, grants_markdown=?, highlights_json=?, discrepancies_json=? WHERE issue=?",
                    (
                        auth_out.audit_markdown,
                        auth_out.grants_markdown,
                        json.dumps(auth_out.chairman_highlights, ensure_ascii=False),
                        json.dumps([d.model_dump() for d in auth_out.chairman_discrepancies], ensure_ascii=False),
                        issue,
                    ),
                )
            else:
                update_job(conn, job_id, "RUNNING", 75, "LLM klíč není nastaven – používám šablonu a ukládám podklady…")

            row = ensure_issue(conn, issue)
            if not (row.get("compiled_by") or "").strip():
                ed_name = resolve_user_display_name(conn, actor)
                if ed_name:
                    conn.execute("UPDATE issues SET compiled_by = ? WHERE issue = ?", (ed_name, issue))
                    conn.commit()
                    row = ensure_issue(conn, issue)
            update_job(conn, job_id, "RUNNING", 88, "Sázím PDF/UA, DOCX, Web HTML5 a e-mail…")
            publish_issue(issue, row["current_markdown"], approved=False, cfg=cfg, paths=p, compiled_by=row.get("compiled_by", ""))
            update_job(conn, job_id, "COMPLETED", 100, "Hotovo – návrh i všechny formáty jsou připraveny.", {"issue": issue})
    except Exception as exc:
        with db_session(p.db_path) as conn:
            update_job(conn, job_id, "FAILED", 100, f"Chyba: {exc}")


@app.post("/vydani/{issue}/vygenerovat")
def trigger_generate_issue(request: Request, issue: str, background_tasks: BackgroundTasks, csrf_token: str = Form(...)):
    user = require_user(request)
    verify_csrf(request, user, csrf_token)
    p = get_paths()
    with db_session(p.db_path) as conn:
        running = get_running_job(conn)
        if running:
            return _redirect(f"/?job_id={running['job_id']}", ok="Generování už běží – sledujte průběh nahoře.")
        ensure_issue(conn, issue, initial_markdown=_sample_markdown())
        job_id = create_job(conn, issue, "GENERATE", "Spuštěno v pozadí…")
    background_tasks.add_task(_bg_generate_issue, job_id, issue, user["username"])
    return RedirectResponse(f"/?job_id={job_id}", status_code=303)


@app.get("/jobs/{job_id}/events")
async def job_events_sse(request: Request, job_id: str):
    require_user(request)
    p = get_paths()

    async def _stream():
        for _ in range(750):
            with db_session(p.db_path) as conn:
                row = conn.execute(
                    "SELECT job_id, issue, status, progress_pct, message, created_at_utc FROM jobs WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
            if not row:
                yield f"data: {json.dumps({'status': 'FAILED', 'message': 'Úloha nenalezena'})}\n\n"
                break
            payload = dict(row)
            yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
            if payload["status"] in ("COMPLETED", "FAILED"):
                break
            await asyncio.sleep(0.8)

    return StreamingResponse(_stream(), media_type="text/event-stream")


@app.get("/podklady", response_class=HTMLResponse)
def podklady_page(request: Request):
    auth_res = _auth_or_redirect(request)
    if isinstance(auth_res, RedirectResponse):
        return auth_res
    p = ensure_runtime_dirs(get_paths())
    cleanup_expired_podklady(p)
    cfg = load_config(p)
    files = []
    for f in sorted(p.podklady_dir.iterdir()):
        if f.is_file() and not f.name.startswith("."):
            st = f.stat()
            files.append(
                {
                    "name": f.name,
                    "size_kb": max(1, round(st.st_size / 1024)),
                    "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
                }
            )
    return _render(
        request,
        "podklady.html",
        {
            "user": auth_res,
            "active_nav": "podklady",
            "files": files,
            "retention_days": cfg.workflow.podklady_retention_days,
        },
    )


@app.post("/podklady/upload")
async def podklady_upload(
    request: Request,
    csrf_token: str = Form(...),
    files: list[UploadFile] = File(...),
):
    user = require_user(request)
    verify_csrf(request, user, csrf_token)
    p = ensure_runtime_dirs(get_paths())
    saved = 0
    zip_unpacked = 0
    zip_skipped = 0
    for uf in files:
        if not uf.filename:
            continue
        safe_name = Path(uf.filename).name
        if not safe_name or safe_name.startswith("."):
            continue
        content = await uf.read()
        if safe_name.lower().endswith(".zip"):
            try:
                extracted, skipped = extract_zip_to_podklady(content, p.podklady_dir)
            except ValueError as exc:
                return _redirect("/podklady", err=f"{safe_name}: {exc}")
            saved += len(extracted)
            zip_unpacked += len(extracted)
            zip_skipped += len(skipped)
            continue
        dest = (p.podklady_dir / safe_name).resolve()
        if not str(dest).startswith(str(p.podklady_dir.resolve())):
            raise HTTPException(status_code=400, detail="Neplatný název souboru.")
        dest.write_bytes(content)
        saved += 1
    with db_session(p.db_path) as conn:
        log_audit(
            conn,
            user["username"],
            "PODKLADY_UPLOADED",
            {"count": saved, "zip_unpacked": zip_unpacked, "zip_skipped": zip_skipped},
        )
    if zip_unpacked > 0:
        extra = f", přeskočeno položek: {zip_skipped}" if zip_skipped else ""
        return _redirect("/podklady", ok=f"Nahráno souborů: {saved} (z ZIP rozbaleno: {zip_unpacked}{extra}).")
    if zip_skipped > 0 and saved == 0:
        return _redirect("/podklady", err="ZIP archiv neobsahoval žádné podporované dokumenty.")
    return _redirect("/podklady", ok=f"Nahráno souborů: {saved}")


@app.post("/podklady/smazat")
def podklady_delete(request: Request, csrf_token: str = Form(...), filename: str = Form(...)):
    user = require_user(request)
    verify_csrf(request, user, csrf_token)
    p = get_paths()
    safe = Path(filename).name
    target = (p.podklady_dir / safe).resolve()
    if not str(target).startswith(str(p.podklady_dir.resolve())):
        raise HTTPException(status_code=400, detail="Neplatný soubor.")
    if target.exists() and target.is_file():
        target.unlink()
    return _redirect("/podklady", ok=f"Soubor {safe} odstraněn.")


@app.get("/zdroje", response_class=HTMLResponse)
def sources_page(request: Request, kategorie: str = ""):
    auth_res = _auth_or_redirect(request)
    if isinstance(auth_res, RedirectResponse):
        return auth_res
    p = ensure_runtime_dirs(get_paths())
    src_cfg = load_web_sources(p)
    yaml_path = p.config_dir / "zdroje_webu.yaml"
    src_yaml = yaml_path.read_text(encoding="utf-8") if yaml_path.exists() else ""

    counts_by_cat: dict[str, int] = {}
    for item in src_cfg.sources:
        counts_by_cat[item.category] = counts_by_cat.get(item.category, 0) + 1

    ordered_keys = [k for k in SOURCE_CATEGORY_LABELS if k in counts_by_cat]
    for k in counts_by_cat:
        if k not in ordered_keys:
            ordered_keys.append(k)
    category_stats = [
        {"key": k, "label": SOURCE_CATEGORY_LABELS.get(k, k), "count": counts_by_cat[k]}
        for k in ordered_keys
    ]

    clean_cat = kategorie.strip()
    filtered_sources = [s for s in src_cfg.sources if not clean_cat or s.category == clean_cat]
    return _render(
        request,
        "zdroje.html",
        {
            "title": "Sledované zdroje",
            "user": auth_res,
            "active_nav": "zdroje",
            "sources": filtered_sources,
            "total_count": len(src_cfg.sources),
            "selected_category": clean_cat,
            "category_stats": category_stats,
            "category_labels": SOURCE_CATEGORY_LABELS,
            "allowed_domains": src_cfg.allowed_domains,
            "sources_yaml": src_yaml,
        },
    )


@app.post("/zdroje/pridat")
def sources_add(
    request: Request,
    csrf_token: str = Form(...),
    url: str = Form(...),
    category: str = Form("vlastni"),
    custom_category: str = Form(""),
    key: str = Form(""),
):
    user = require_user(request, roles=("admin", "editor"))
    verify_csrf(request, user, csrf_token)
    p = get_paths()
    try:
        clean_url = _normalize_source_url(url)
    except ValueError as exc:
        return _redirect("/zdroje", err=str(exc))

    raw_cat = custom_category.strip() if (category.strip() == "__custom__" or custom_category.strip()) else category.strip()
    clean_cat = _slugify_source_key(raw_cat) or "vlastni"

    src_cfg = load_web_sources(p)
    norm_new = clean_url.rstrip("/").lower()
    if any(s.url.strip().rstrip("/").lower() == norm_new for s in src_cfg.sources):
        return _redirect("/zdroje", err="Tento web už v seznamu sledovaných zdrojů je.")

    unique_key = _make_unique_source_key(key, clean_url, {s.key for s in src_cfg.sources})
    src_cfg.sources.append(WebSourceItem(category=clean_cat, key=unique_key, url=clean_url))
    dom = _base_domain_from_url(clean_url)
    if dom and not _domain_is_allowed(dom, src_cfg.allowed_domains):
        src_cfg.allowed_domains.append(dom)

    save_web_sources(src_cfg, p)
    with db_session(p.db_path) as conn:
        log_audit(conn, user.get("email") or user["username"], "WEB_SOURCE_ADDED", {"key": unique_key, "category": clean_cat, "url": clean_url})
    return _redirect("/zdroje", ok=f"Sledovaný zdroj {unique_key} byl přidán.")


@app.post("/zdroje/odebrat")
def sources_remove(
    request: Request,
    csrf_token: str = Form(...),
    key: str = Form(""),
    url: str = Form(""),
):
    user = require_user(request, roles=("admin", "editor"))
    verify_csrf(request, user, csrf_token)
    p = get_paths()
    src_cfg = load_web_sources(p)
    clean_key = key.strip()
    clean_url = url.strip()

    idx_to_remove: int | None = None
    for idx, item in enumerate(src_cfg.sources):
        if item.key == clean_key and item.url == clean_url:
            idx_to_remove = idx
            break
    if idx_to_remove is None and clean_url:
        for idx, item in enumerate(src_cfg.sources):
            if item.url == clean_url:
                idx_to_remove = idx
                break
    if idx_to_remove is None:
        return _redirect("/zdroje", err="Zdroj nebyl nalezen.")

    removed = src_cfg.sources.pop(idx_to_remove)
    save_web_sources(src_cfg, p)
    with db_session(p.db_path) as conn:
        log_audit(conn, user.get("email") or user["username"], "WEB_SOURCE_REMOVED", {"key": removed.key, "url": removed.url})
    return _redirect("/zdroje", ok=f"Sledovaný zdroj {removed.key} byl odebrán.")


def _preview_version(row: dict[str, Any], pdf_file: Path) -> str:
    """Vrátí cache-busting token složený z otisku textu a mtime vygenerovaného PDF."""
    sha_part = (row.get("current_sha256") or "")[:8]
    mtime = int(pdf_file.stat().st_mtime) if pdf_file.exists() else 0
    return f"{sha_part}-{mtime}"


@app.get("/vydani/{issue}", response_class=HTMLResponse)
def editor_page(request: Request, issue: str, tab: str = ""):
    auth_res = _auth_or_redirect(request)
    if isinstance(auth_res, RedirectResponse):
        return auth_res
    p = get_paths()
    cfg = load_config(p)
    active_tab = tab if tab in ("pdf", "web", "email", "audit", "chat") else "pdf"
    with db_session(p.db_path) as conn:
        row = ensure_issue(conn, issue, initial_markdown=_sample_markdown())
        cits = [dict(r) for r in conn.execute("SELECT * FROM claims_provenance WHERE issue = ? ORDER BY citation_id", (issue,)).fetchall()]
        revs = [dict(r) for r in conn.execute("SELECT id, author, note, created_at_utc FROM issue_revisions WHERE issue = ? ORDER BY id DESC LIMIT 12", (issue,)).fetchall()]
        ed_msgs = list_assistant_messages(conn, "editor", limit=30)
    pdf_file = p.vydani_dir / issue / f"Sdeleni_CASPV_{issue}.pdf"
    if not pdf_file.exists():
        publish_issue(issue, row["current_markdown"], approved=False, cfg=cfg, paths=p, compiled_by=row.get("compiled_by", ""))
    diff_html = build_word_diff_html(row["current_markdown"], row["staging_markdown"]) if row.get("staging_markdown") else ""
    return _render(
        request,
        "editor.html",
        {
            "user": auth_res,
            "active_nav": "editor",
            "issue": issue,
            "row": row,
            "citations": cits,
            "revisions": revs,
            "diff_html": diff_html,
            "editor_messages": ed_msgs,
            "active_tab": active_tab,
            "preview_ver": _preview_version(row, pdf_file),
        },
    )


@app.post("/vydani/{issue}/ulozit")
def editor_save(
    request: Request,
    issue: str,
    csrf_token: str = Form(...),
    markdown: str = Form(...),
    compiled_by: str = Form(""),
):
    user = require_user(request)
    verify_csrf(request, user, csrf_token)
    p = get_paths()
    cfg = load_config(p)
    with db_session(p.db_path) as conn:
        updated = update_issue_markdown(
            conn,
            issue,
            markdown,
            author=user["username"],
            note="Ruční uložení v editoru",
            compiled_by=compiled_by,
        )
    publish_issue(
        issue,
        updated["current_markdown"],
        approved=False,
        cfg=cfg,
        paths=p,
        compiled_by=updated.get("compiled_by", ""),
    )
    return _redirect(f"/vydani/{issue}", ok="Text uložen a PDF/DOCX/Web/E-mail přesázeny.")


@app.post("/vydani/{issue}/obnovit-revizi")
def editor_restore_revision(request: Request, issue: str, csrf_token: str = Form(...), rev_id: int = Form(...)):
    user = require_user(request)
    verify_csrf(request, user, csrf_token)
    p = get_paths()
    cfg = load_config(p)
    with db_session(p.db_path) as conn:
        rev = conn.execute("SELECT content_markdown FROM issue_revisions WHERE id = ? AND issue = ?", (rev_id, issue)).fetchone()
        if not rev:
            return _redirect(f"/vydani/{issue}", err="Revize nenalezena.")
        updated = update_issue_markdown(conn, issue, rev["content_markdown"], author=user["username"], note=f"Obnovena revize #{rev_id}")
    publish_issue(issue, updated["current_markdown"], approved=False, cfg=cfg, paths=p)
    return _redirect(f"/vydani/{issue}", ok=f"Obnovena revize #{rev_id} a přesázeno.")


@app.post("/vydani/{issue}/ai-uprava")
def editor_ai_revise(
    request: Request,
    issue: str,
    csrf_token: str = Form(...),
    action_key: str = Form(...),
    custom_note: str = Form(""),
):
    user = require_user(request)
    verify_csrf(request, user, csrf_token)
    actor = user.get("email") or user["username"]
    p = get_paths()
    cfg = load_config(p)
    try:
        with db_session(p.db_path) as conn:
            row = ensure_issue(conn, issue)
            prompt_parts = [f"[Řízená úprava: {action_key}]"]
            if custom_note.strip():
                prompt_parts.append(custom_note.strip())
            add_assistant_message(conn, "editor", "user", actor, "\n".join(prompt_parts), issue=issue)
            llm = LLMClient(cfg, paths=p)
            res = llm.revise_with_action(conn, issue, row["current_markdown"], action_key, custom_note)
            findings_txt = "; ".join(str(f).strip() for f in res.findings if str(f).strip())
            if not res.corrected_bulletin_markdown.strip():
                reply_txt = findings_txt or "AI nenašlo nutnost změn v textu."
                add_assistant_message(
                    conn,
                    "editor",
                    "assistant",
                    "AI Redaktor (řízená úprava)",
                    reply_txt,
                    issue=issue,
                    meta={"issue": issue, "action_key": action_key, "applied_bulletin": False},
                )
                return _redirect(f"/vydani/{issue}", ok=reply_txt[:220])
            stage_ai_revision(
                conn,
                issue,
                res.corrected_bulletin_markdown,
                summary=findings_txt or f"Akce: {action_key}",
                model_label=f"{cfg.llm.provider}/{cfg.llm.model}",
            )
            add_assistant_message(
                conn,
                "editor",
                "assistant",
                "AI Redaktor (řízená úprava)",
                findings_txt or f"Připraven návrh úpravy do srovnání ({action_key}).",
                issue=issue,
                meta={"issue": issue, "action_key": action_key, "staged": True},
            )
        return _redirect(f"/vydani/{issue}", ok="Návrh AI je připraven v porovnání nahoře.")
    except Exception as exc:
        return _redirect(f"/vydani/{issue}", err=f"AI úprava selhala: {exc}")


@app.post("/vydani/{issue}/staging")
def editor_staging_decision(request: Request, issue: str, csrf_token: str = Form(...), decision: str = Form(...)):
    user = require_user(request)
    verify_csrf(request, user, csrf_token)
    p = get_paths()
    cfg = load_config(p)
    accept = decision == "accept"
    with db_session(p.db_path) as conn:
        row = accept_or_reject_staging(conn, issue, accept=accept, actor=user["username"])
    if accept:
        publish_issue(issue, row["current_markdown"], approved=False, cfg=cfg, paths=p)
        return _redirect(f"/vydani/{issue}", ok="Návrh AI byl přijat a PDF přesázeno.")
    return _redirect(f"/vydani/{issue}", ok="Návrh AI zahozen, původní text zůstal beze změny.")


@app.get("/vydani/{issue}/soubor/{kind}")
def download_issue_artifact(request: Request, issue: str, kind: str, inline: int = 0):
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Vyžadováno přihlášení.")
    p = get_paths()
    d = p.vydani_dir / issue
    mapping = {
        "pdf": (d / f"Sdeleni_CASPV_{issue}.pdf", "application/pdf"),
        "docx": (d / f"Sdeleni_CASPV_{issue}.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
        "web": (d / f"Web_Sdeleni_CASPV_{issue}.html", "text/html; charset=utf-8"),
        "boldem_html": (d / "5B_Boldem_email.html", "text/html; charset=utf-8"),
        "email_preview": (d / "email_preview.html", "text/html; charset=utf-8"),
    }
    if kind not in mapping:
        raise HTTPException(status_code=404)
    fpath, media = mapping[kind]
    if not fpath.exists():
        raise HTTPException(status_code=404, detail="Soubor ještě nebyl vygenerován.")
    disp = "inline" if inline else "attachment"
    return FileResponse(
        path=str(fpath),
        media_type=media,
        headers={
            "Content-Disposition": f'{disp}; filename="{fpath.name}"',
            "Cache-Control": "no-store, no-cache, must-revalidate",
        },
    )


@app.get("/vydani/{issue}/rozesilka", response_class=HTMLResponse)
def rozesilka_page(request: Request, issue: str):
    auth_res = _auth_or_redirect(request)
    if isinstance(auth_res, RedirectResponse):
        return auth_res
    p = get_paths()
    cfg = load_config(p)
    with db_session(p.db_path) as conn:
        row = ensure_issue(conn, issue, initial_markdown=_sample_markdown())
    manifest = publish_issue(issue, row["current_markdown"], approved=(row.get("approved_sha256") == row["current_sha256"]), cfg=cfg, paths=p)
    email_html = Path(manifest["email_html_path"]).read_text(encoding="utf-8")
    kill_errors = run_preflight_kill_switches(
        row["current_markdown"], manifest["subject"], email_html, manifest["pdf_pages"], cfg.pdf.min_pages, cfg.pdf.max_pages
    )
    recs = load_recipients_csv(p)
    counts = {k: len(v) for k, v in recs.items() if k != "all_rows"}
    sample = [r["email"] for r in recs["broadcast_all"][:4]]
    phase1_recipients = [r["email"] for r in recs["chairman"]] or [cfg.editorial.chairman_email]
    return _render(
        request,
        "rozesilka.html",
        {
            "user": auth_res,
            "active_nav": "rozesilka",
            "issue": issue,
            "issue_label": format_issue_label(issue),
            "row": row,
            "manifest": manifest,
            "kill_errors": kill_errors,
            "counts": counts,
            "phase1_recipients": phase1_recipients,
            "sample_recipients": sample,
            "approved_ok": bool(row.get("approved_sha256") and row.get("approved_sha256") == row["current_sha256"]),
            "test_sent_ok": bool(row.get("test_sent_sha256") and row.get("test_sent_sha256") == row["current_sha256"]),
        },
    )


@app.post("/vydani/{issue}/test-send")
def rozesilka_test_send(request: Request, issue: str, csrf_token: str = Form(...), to_email: str = Form(...)):
    user = require_user(request)
    verify_csrf(request, user, csrf_token)
    try:
        res = send_test_email_to_recipient(issue, to_email, actor=user["username"])
        return _redirect(f"/vydani/{issue}/rozesilka", ok=f"Zkušební e-mail odeslán na {res['to']}.")
    except Exception as exc:
        return _redirect(f"/vydani/{issue}/rozesilka", err=f"Testovací e-mail selhal: {exc}")


@app.post("/vydani/{issue}/schvalit")
def rozesilka_approve(request: Request, issue: str, csrf_token: str = Form(...)):
    user = require_user(request, roles=("admin", "editor"))
    verify_csrf(request, user, csrf_token)
    approve_issue_revision(issue, actor=user["username"])
    return _redirect(f"/vydani/{issue}/rozesilka", ok="Revize schválena k rozesílce.")


@app.post("/vydani/{issue}/rozeslat")
def rozesilka_dispatch(
    request: Request,
    issue: str,
    csrf_token: str = Form(...),
    stage: str = Form(...),
    confirm_code: str = Form(""),
):
    user = require_user(request, roles=("admin",))
    verify_csrf(request, user, csrf_token)
    if stage == "broadcast" and confirm_code.strip() != issue:
        return _redirect(f"/vydani/{issue}/rozesilka", err="Potvrzovací kód vydání neodpovídá.")
    res = dispatch_stage(issue, stage, actor=user["username"], dry_run=False, force_window=(stage != "broadcast"))
    if not res.get("ok"):
        msg = res.get("error") or "; ".join(res.get("errors") or []) or res.get("status", "Chyba")
        return _redirect(f"/vydani/{issue}/rozesilka", err=msg)
    return _redirect(f"/vydani/{issue}/rozesilka", ok=f"Fáze {stage} dokončena (odesláno: {len(res.get('sent_now', []))}).")


@app.post("/vydani/{issue}/reconcile")
def reconcile_unknown_route(request: Request, issue: str, csrf_token: str = Form(...), resolution: str = Form(...)):
    user = require_user(request, roles=("admin",))
    verify_csrf(request, user, csrf_token)
    p = get_paths()
    with db_session(p.db_path) as conn:
        cnt = reconcile_unknown_deliveries(conn, issue, resolution, actor=user["username"])
    return _redirect("/", ok=f"Stav UNKNOWN pro {issue} vyřešen ({resolution}, položek: {cnt}).")


def _write_recipients_csv(rows: list[dict[str, str]], csv_path: Path) -> None:
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["email", "jmeno", "role", "faze", "stav", "poznamka"])
        writer.writeheader()
        for r in rows:
            writer.writerow({k: r.get(k, "") for k in ("email", "jmeno", "role", "faze", "stav", "poznamka")})


def _sync_phase1_recipient_csv(
    paths: Any,
    new_email: str,
    display_name: str = "",
    old_email: str | None = None,
) -> None:
    """Udržuje výchozího příjemce 1. vlny (`chairman` v CSV) sladěného s e-mailem ze setupu / nastavení."""
    clean_new = new_email.strip().lower()
    if not clean_new:
        return
    recs = load_recipients_csv(paths)
    rows = recs["all_rows"]
    active_p1 = [r for r in rows if r.get("faze") == "chairman" and r.get("stav") == "aktivni"]
    placeholders = {"spravce@example.caspv.cz", "predseda@example.caspv.cz"}
    if old_email:
        placeholders.add(old_email.strip().lower())

    if len(active_p1) == 1 and (old_email is None or active_p1[0].get("email", "").lower() in placeholders):
        idx = int(active_p1[0]["row_id"])
        rows[idx]["email"] = clean_new
        if old_email is None:
            rows[idx]["jmeno"] = display_name or clean_new
            rows[idx]["role"] = "Správce / 1. vlna"
            rows[idx]["poznamka"] = "Fáze 1 - první kontrola návrhu"
    elif not active_p1 and old_email is None:
        rows.insert(
            0,
            {
                "email": clean_new,
                "jmeno": display_name or clean_new,
                "role": "Správce / 1. vlna",
                "faze": "chairman",
                "stav": "aktivni",
                "poznamka": "Fáze 1 - první kontrola návrhu",
            },
        )
    else:
        return
    _write_recipients_csv(rows, paths.config_dir / "adresy_rozesilky.csv")


@app.get("/adresy", response_class=HTMLResponse)
def adresy_page(request: Request):
    auth_res = _auth_or_redirect(request)
    if isinstance(auth_res, RedirectResponse):
        return auth_res
    recs = load_recipients_csv(get_paths())
    counts = {k: len(v) for k, v in recs.items() if k != "all_rows"}
    return _render(request, "adresy.html", {"user": auth_res, "active_nav": "adresy", "rows": recs["all_rows"], "counts": counts})


@app.post("/adresy/pridat")
def adresy_add(
    request: Request,
    csrf_token: str = Form(...),
    email: str = Form(...),
    jmeno: str = Form(...),
    role: str = Form(""),
    faze: str = Form(...),
):
    user = require_user(request)
    verify_csrf(request, user, csrf_token)
    p = get_paths()
    recs = load_recipients_csv(p)["all_rows"]
    recs.append({"email": email.strip().lower(), "jmeno": jmeno.strip(), "role": role.strip(), "faze": faze.strip(), "stav": "aktivni", "poznamka": ""})
    _write_recipients_csv(recs, p.config_dir / "adresy_rozesilky.csv")
    return _redirect("/adresy", ok=f"Adresa {email} přidána.")


@app.post("/adresy/akce")
def adresy_action(request: Request, csrf_token: str = Form(...), row_id: int = Form(...), op: str = Form(...)):
    user = require_user(request)
    verify_csrf(request, user, csrf_token)
    p = get_paths()
    recs = load_recipients_csv(p)["all_rows"]
    if 0 <= row_id < len(recs):
        if op == "toggle":
            recs[row_id]["stav"] = "neaktivni" if recs[row_id]["stav"] == "aktivni" else "aktivni"
        elif op == "delete":
            recs.pop(row_id)
        _write_recipients_csv(recs, p.config_dir / "adresy_rozesilky.csv")
    return _redirect("/adresy", ok="Adresář upraven.")


@app.get("/adresy/export")
def adresy_export(request: Request):
    require_user(request)
    csv_path = get_paths().config_dir / "adresy_rozesilky.csv"
    return FileResponse(str(csv_path), media_type="text/csv; charset=utf-8", filename="adresy_rozesilky.csv")


@app.post("/adresy/import")
async def adresy_import(request: Request, csrf_token: str = Form(...), csv_file: UploadFile = File(...)):
    user = require_user(request)
    verify_csrf(request, user, csrf_token)
    raw = (await csv_file.read()).decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(raw))
    rows = [dict(r) for r in reader if (r.get("email") or "").strip()]
    if not rows:
        return _redirect("/adresy", err="CSV neobsahuje žádné platné řádky.")
    _write_recipients_csv(rows, get_paths().config_dir / "adresy_rozesilky.csv")
    return _redirect("/adresy", ok=f"Naimportováno adres: {len(rows)}.")


@app.get("/nastaveni", response_class=HTMLResponse)
def settings_page(request: Request):
    auth_res = _auth_or_redirect(request)
    if isinstance(auth_res, RedirectResponse):
        return auth_res
    p = get_paths()
    cfg = load_config(p)
    src_cfg = load_web_sources(p)
    is_admin = auth_res.get("role") == "admin"
    src_yaml = ""
    llm_key_configured = False
    llm_key_hint = ""
    smtp_password_configured = False
    imap_password_configured = False
    users_list: list[dict[str, Any]] = []
    llm_catalog_json = "{}"
    mail_presets_json = "{}"
    if is_admin:
        src_yaml = (p.config_dir / "zdroje_webu.yaml").read_text(encoding="utf-8") if (p.config_dir / "zdroje_webu.yaml").exists() else ""
        try:
            secs = load_secrets(p)
        except Exception:
            secs = {}
        llm_key_val = (secs.get("llm_api_key") or "").strip()
        llm_key_configured = bool(llm_key_val)
        llm_key_hint = (
            f"{llm_key_val[:4]}… ({len(llm_key_val)} znaků)"
            if len(llm_key_val) >= 8
            else (f"({len(llm_key_val)} znaků)" if llm_key_val else "")
        )
        smtp_password_configured = bool((secs.get("smtp_password") or "").strip())
        imap_password_configured = bool((secs.get("imap_password") or "").strip())
        llm_catalog_json = json.dumps(LLM_PROVIDER_CATALOG, ensure_ascii=False)
        mail_presets_json = json.dumps(MAIL_PROVIDER_PRESETS, ensure_ascii=False)
        with db_session(p.db_path) as conn:
            users_list = list_users(conn)
    return _render(
        request,
        "nastaveni.html",
        {
            "user": auth_res,
            "active_nav": "nastaveni",
            "cfg": cfg,
            "sources_yaml": src_yaml,
            "sources_count": len(src_cfg.sources),
            "users_list": users_list,
            "llm_key_configured": llm_key_configured,
            "llm_key_hint": llm_key_hint,
            "smtp_password_configured": smtp_password_configured,
            "imap_password_configured": imap_password_configured,
            "llm_catalog_json": llm_catalog_json,
            "mail_presets_json": mail_presets_json,
        },
    )


@app.post("/nastaveni/heslo")
def settings_change_password(
    request: Request,
    csrf_token: str = Form(...),
    new_password: str = Form(...),
    new_password_confirm: str = Form(...),
):
    user = require_user(request)
    verify_csrf(request, user, csrf_token)
    if new_password != new_password_confirm:
        return _redirect("/nastaveni", err="Zadaná hesla se neshodují.")
    pw_err = validate_new_password(new_password, user.get("email") or user.get("username") or "")
    if pw_err:
        return _redirect("/nastaveni", err=pw_err)
    change_user_password(user["id"], new_password, actor=user.get("email") or user["username"], paths=get_paths())
    return _redirect("/nastaveni", ok="Vaše heslo bylo změněno.")


@app.post("/nastaveni/uzivatele/pozvat", response_class=HTMLResponse)
def settings_invite_user(
    request: Request,
    csrf_token: str = Form(...),
    email: str = Form(...),
    display_name: str = Form(""),
    role: str = Form("editor"),
):
    user = require_user(request, roles=("admin",))
    verify_csrf(request, user, csrf_token)
    clean_email = email.strip().lower()
    if "@" not in clean_email or "." not in clean_email.split("@", 1)[-1]:
        return _redirect("/nastaveni", err="Zadejte prosím platnou e-mailovou adresu.")
    clean_role = role.strip().lower()
    if clean_role not in ("admin", "editor"):
        clean_role = "editor"
    role_label = "Správce" if clean_role == "admin" else "Redaktor"

    p = get_paths()
    cfg = load_config(p)
    raw_tok = create_auth_token(
        purpose="invite",
        email=clean_email,
        display_name=display_name.strip() or clean_email,
        role=clean_role,
        created_by=user.get("email") or user["username"],
        ttl_minutes=24 * 60,
        paths=p,
    )
    invite_url = f"{_public_base_url(request)}/aktivace?token={quote(raw_tok)}"
    mail_sent = False
    mail_note = ""
    if cfg.mail.backend == "local_only":
        mail_note = "zkušební režim na disk – nic se neposlalo přes internet"
    try:
        build_mail_adapter(cfg, paths=p).send_email(
            OutboundEmail(
                from_address=cfg.editorial.from_address,
                to_address=clean_email,
                subject="Pozvánka do Redakčního studia Sdělení ČASPV",
                text_body=(
                    f"Dobrý den,\n\n"
                    f"správce vám vytvořil přístup do Redakčního studia Sdělení ČASPV (role: {role_label}).\n"
                    f"Přihlašovacím jménem je tento váš e-mail ({clean_email}).\n\n"
                    f"Klikněte prosím na následující jednorázový aktivační odkaz (platný 24 hodin) "
                    f"a zvolte si vlastní heslo:\n\n{invite_url}\n"
                ),
            ),
            issue="system",
        )
        if cfg.mail.backend != "local_only":
            mail_sent = True
    except Exception as exc:
        mail_note = f"odeslání e-mailu selhalo: {exc}"

    resp = _render(
        request,
        "invite_created.html",
        {
            "title": "Pozvánka vytvořena",
            "user": user,
            "active_nav": "nastaveni",
            "invited_email": clean_email,
            "invite_url": invite_url,
            "mail_sent": mail_sent,
            "mail_backend": cfg.mail.backend,
            "mail_note": mail_note,
        },
    )
    return _no_leak_headers(resp)


@app.post("/nastaveni/uzivatele/stav")
def settings_toggle_user_status(
    request: Request,
    csrf_token: str = Form(...),
    target_user_id: int = Form(...),
    active: int = Form(...),
):
    user = require_user(request, roles=("admin",))
    verify_csrf(request, user, csrf_token)
    err = toggle_user_status(
        target_user_id=target_user_id,
        new_active=bool(active),
        current_user_id=user["id"],
        actor=user.get("email") or user["username"],
        paths=get_paths(),
    )
    if err:
        return _redirect("/nastaveni", err=err)
    return _redirect("/nastaveni", ok="Stav uživatelského účtu byl upraven.")


@app.post("/nastaveni")
def settings_save(
    request: Request,
    csrf_token: str = Form(...),
    greeting: str = Form(...),
    signature_name: str = Form(...),
    signature_role: str = Form(...),
    chairman_email: str = Form(""),
    from_address: str = Form(""),
    llm_provider: str = Form(""),
    llm_model: str = Form(""),
    monthly_budget_usd: int | None = Form(None),
    llm_api_key: str = Form(""),
    mail_backend: str = Form(""),
    smtp_host: str = Form(""),
    smtp_port: int = Form(587),
    smtp_user: str = Form(""),
    smtp_password: str = Form(""),
    imap_host: str = Form(""),
    imap_user: str = Form(""),
    imap_password: str = Form(""),
):
    user = require_user(request, roles=("admin", "editor"))
    verify_csrf(request, user, csrf_token)
    p = get_paths()
    cfg = load_config(p)
    cfg.editorial.greeting = greeting.strip()
    cfg.editorial.signature_name = signature_name.strip()
    cfg.editorial.signature_role = signature_role.strip()

    if user.get("role") != "admin":
        save_config(cfg, p)
        return _redirect("/nastaveni", ok="Redakční podpis a pozdrav uloženy.")

    old_phase1 = cfg.editorial.chairman_email
    if chairman_email.strip():
        cfg.editorial.chairman_email = chairman_email.strip().lower()
    cfg.editorial.from_address = resolve_effective_from_address(from_address or cfg.editorial.from_address, smtp_user or cfg.mail.smtp_user)
    cfg.llm.provider = (llm_provider or cfg.llm.provider).strip().lower()
    if cfg.llm.provider not in LLM_PROVIDER_CATALOG:
        cfg.llm.provider = "gemini"
    cfg.llm.model = llm_model.strip() or LLM_PROVIDER_CATALOG[cfg.llm.provider][0]["id"]
    if monthly_budget_usd is not None:
        cfg.llm.monthly_budget_usd = int(monthly_budget_usd)
    clean_backend = (mail_backend or cfg.mail.backend).strip().lower()
    if clean_backend not in ("smtp_imap", "google", "microsoft", "local_only"):
        clean_backend = "smtp_imap"
    cfg.mail.backend = clean_backend
    if clean_backend in ("google", "microsoft"):
        preset = MAIL_PROVIDER_PRESETS[clean_backend]
        cfg.mail.smtp_host = str(preset["smtp_host"])
        cfg.mail.smtp_port = int(preset["smtp_port"])
        cfg.mail.imap_host = str(preset["imap_host"])
        cfg.mail.imap_port = int(preset["imap_port"])
    else:
        cfg.mail.smtp_host = smtp_host.strip()
        cfg.mail.smtp_port = int(smtp_port or 587)
        cfg.mail.imap_host = imap_host.strip()
    cfg.mail.smtp_user = smtp_user.strip()
    cfg.mail.imap_user = imap_user.strip() or smtp_user.strip()
    save_config(cfg, p)
    if cfg.editorial.chairman_email != (old_phase1 or "").strip().lower():
        _sync_phase1_recipient_csv(p, cfg.editorial.chairman_email, old_email=old_phase1)

    sec_updates: dict[str, str] = {}
    if smtp_password.strip():
        sec_updates["smtp_password"] = smtp_password.strip()
    if imap_password.strip():
        sec_updates["imap_password"] = imap_password.strip()

    key_err = _validate_api_key_format(llm_api_key)
    if key_err:
        if sec_updates:
            save_secrets(sec_updates, p)
        return _redirect("/nastaveni", err=key_err)

    if llm_api_key.strip():
        sec_updates["llm_api_key"] = llm_api_key.strip()
    if sec_updates:
        save_secrets(sec_updates, p)

    return _redirect("/nastaveni", ok="Nastavení uloženo.")


@app.post("/nastaveni/zdroje")
def settings_sources_save(
    request: Request,
    csrf_token: str = Form(...),
    sources_yaml: str = Form(...),
    next_url: str = Form("/nastaveni"),
):
    user = require_user(request, roles=("admin",))
    verify_csrf(request, user, csrf_token)
    p = get_paths()
    target = next_url if next_url in ("/nastaveni", "/zdroje") else "/nastaveni"
    try:
        loaded = yaml.safe_load(sources_yaml) or {}
        validated = WebSourcesConfig.model_validate(loaded)
        save_web_sources(validated, p)
        return _redirect(target, ok=f"Uloženo webových zdrojů: {len(validated.sources)}.")
    except Exception as exc:
        return _redirect(target, err=f"Neplatné YAML zdrojů: {exc}")


@app.get("/zaloha/stahnout")
def backup_download(request: Request):
    require_user(request, roles=("admin",))
    archive = create_backup(paths=get_paths())
    return FileResponse(str(archive), media_type="application/gzip", filename=archive.name)


@app.get("/navod/pdf")
def manual_pdf_download(request: Request, inline: int = 0):
    user = require_user(request)
    base_url = str(request.base_url).rstrip("/")
    pdf_bytes = generate_manual_pdf_bytes(
        paths=get_paths(),
        base_url=base_url,
        include_admin_details=(user.get("role") == "admin"),
    )
    disp = "inline" if inline else "attachment"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'{disp}; filename="Navod_Sdeleni_CASPV_v{__version__}.pdf"',
            "Cache-Control": "no-store, no-cache, must-revalidate",
        },
    )


@app.get("/doctor", response_class=HTMLResponse)
def doctor_page(request: Request):
    auth_res = _auth_or_redirect(request)
    if isinstance(auth_res, RedirectResponse):
        return auth_res
    if auth_res.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Diagnostika je dostupná pouze správci systému.")
    rep = run_doctor(get_paths())
    return _render(request, "doctor.html", {"user": auth_res, "active_nav": "doctor", "report": rep})


@app.post("/doctor/test-llm")
def doctor_test_llm(
    request: Request,
    csrf_token: str = Form(...),
    next_url: str = Form("/doctor"),
):
    user = require_user(request, roles=("admin",))
    verify_csrf(request, user, csrf_token)
    target = next_url if next_url in ("/doctor", "/nastaveni") else "/doctor"
    res = LLMClient(paths=get_paths()).test_connection()
    if res.get("ok"):
        return _redirect(target, ok=f"LLM spojení OK ({res.get('provider')} / {res.get('model')}).")
    return _redirect(target, err=f"LLM test selhal: {res.get('error')}")


@app.post("/doctor/test-mail")
def doctor_test_mail(request: Request, csrf_token: str = Form(...)):
    user = require_user(request, roles=("admin",))
    verify_csrf(request, user, csrf_token)
    res = build_mail_adapter(paths=get_paths()).test_connection()
    if res.get("ok"):
        return _redirect("/doctor", ok=f"Poštovní adaptér OK ({res.get('backend')}).")
    return _redirect("/doctor", err=f"Test pošty selhal: {res.get('error')}")


@app.get("/asistent", response_class=HTMLResponse)
def assistant_page(request: Request, mode: str = "editor", issue: str = ""):
    auth_res = _auth_or_redirect(request)
    if isinstance(auth_res, RedirectResponse):
        return auth_res
    p = get_paths()
    eff_mode = mode if mode in ("editor", "sysadmin") else "editor"
    eff_issue = issue.strip() or _current_issue_code()
    with db_session(p.db_path) as conn:
        ensure_issue(conn, eff_issue, initial_markdown=_sample_markdown())
        all_issues = list_issues(conn)
        ed_msgs = list_assistant_messages(conn, "editor", limit=40)
        sys_msgs = list_assistant_messages(conn, "sysadmin", limit=40)
        raw_props = list_code_proposals(conn, limit=20)
        pending_cnt = count_pending_code_proposals(conn)

    proposals: list[dict[str, Any]] = []
    for pr in raw_props:
        d = dict(pr)
        d["diff_html"] = render_unified_diff_html(d.get("diff_text") or "")
        try:
            d["files_count"] = len(json.loads(d.get("files_json") or "[]"))
        except Exception:
            d["files_count"] = 0
        proposals.append(d)

    return _render(
        request,
        "asistent.html",
        {
            "title": "AI Asistent",
            "user": auth_res,
            "active_nav": "asistent",
            "mode": eff_mode,
            "issue": eff_issue,
            "issues": all_issues,
            "editor_messages": ed_msgs,
            "sysadmin_messages": sys_msgs,
            "proposals": proposals,
            "pending_proposals_count": pending_cnt,
            "editable_files_count": len(list_editable_files(p.app_root)),
        },
    )


@app.post("/asistent/redaktor")
def assistant_editor_chat(
    request: Request,
    csrf_token: str = Form(...),
    issue: str = Form(...),
    prompt: str = Form(...),
    next_url: str = Form(""),
):
    user = require_user(request)
    verify_csrf(request, user, csrf_token)
    actor = user.get("email") or user["username"]
    clean_issue = issue.strip()
    inline_target = f"/vydani/{clean_issue}?tab=chat"
    target = inline_target if next_url.strip() == inline_target else f"/asistent?mode=editor&issue={quote(clean_issue)}"
    accept_hdr = (request.headers.get("accept") or "").lower()
    wants_json = "application/json" in accept_hdr or (request.headers.get("x-requested-with") or "").lower() == "fetch"
    p = get_paths()
    try:
        res = run_editor_assistant(issue=clean_issue, user_prompt=prompt, actor=actor, paths=p)
        meta = res.get("meta") or {}
        if wants_json:
            updated_markdown = ""
            with db_session(p.db_path) as conn:
                row = ensure_issue(conn, clean_issue)
                new_sha = (row.get("current_sha256") or "")[:8]
                if meta.get("applied_bulletin"):
                    updated_markdown = row.get("current_markdown") or ""
                pdf_file = p.vydani_dir / clean_issue / f"Sdeleni_CASPV_{clean_issue}.pdf"
                preview_ver = _preview_version(row, pdf_file)
            return JSONResponse(
                {
                    "ok": True,
                    "reply": res.get("reply", ""),
                    "meta": meta,
                    "updated_markdown": updated_markdown,
                    "new_sha": new_sha,
                    "preview_ver": preview_ver,
                }
            )
        if meta.get("applied_bulletin"):
            return _redirect(target, ok="AI Redaktor text upravil, uložil revizi a přesázel PDF/DOCX/Web.")
        return _redirect(target, ok="AI Redaktor odpověděl.")
    except Exception as exc:
        if wants_json:
            return JSONResponse({"ok": False, "error": f"AI Redaktor selhal: {exc}"}, status_code=400)
        return _redirect(target, err=f"AI Redaktor selhal: {exc}")


@app.post("/asistent/spravce")
def assistant_sysadmin_chat(
    request: Request,
    csrf_token: str = Form(...),
    prompt: str = Form(...),
):
    user = require_user(request)
    verify_csrf(request, user, csrf_token)
    actor = user.get("email") or user["username"]
    try:
        res = propose_code_change(user_prompt=prompt, actor=actor, paths=get_paths())
        pid = res["proposal_id"]
        if res.get("sandbox_ok"):
            return _redirect("/asistent?mode=sysadmin", ok=f"Návrh #{pid} připraven a prošel testy v pískovišti. Čeká na schválení správce.")
        return _redirect("/asistent?mode=sysadmin", err=f"Návrh #{pid} byl připraven, ale testy v pískovišti hlásí problém – zkontrolujte detail níže.")
    except Exception as exc:
        return _redirect("/asistent?mode=sysadmin", err=f"AI Správce selhal: {exc}")


@app.post("/asistent/kod/{proposal_id}/schvalit")
def assistant_approve_code(request: Request, proposal_id: int, csrf_token: str = Form(...)):
    user = require_user(request, roles=("admin",))
    verify_csrf(request, user, csrf_token)
    actor = user.get("email") or user["username"]
    try:
        res = apply_code_proposal(proposal_id, admin_actor=actor, paths=get_paths(), trigger_reload=True)
        if not res.get("ok"):
            return _redirect("/asistent?mode=sysadmin", err=str(res.get("error") or "Nasazení selhalo."))
        return _redirect("/asistent?mode=sysadmin", ok=f"Změna kódu #{proposal_id} byla schválena, uložena do Gitu a aplikace se krátce restartuje.")
    except Exception as exc:
        return _redirect("/asistent?mode=sysadmin", err=f"Schválení selhalo: {exc}")


@app.post("/asistent/kod/{proposal_id}/zamitnout")
def assistant_reject_code(request: Request, proposal_id: int, csrf_token: str = Form(...)):
    user = require_user(request, roles=("admin",))
    verify_csrf(request, user, csrf_token)
    actor = user.get("email") or user["username"]
    try:
        reject_code_proposal(proposal_id, admin_actor=actor, paths=get_paths())
        return _redirect("/asistent?mode=sysadmin", ok=f"Návrh #{proposal_id} byl zamítnut.")
    except Exception as exc:
        return _redirect("/asistent?mode=sysadmin", err=str(exc))


@app.post("/asistent/kod/{proposal_id}/rollback")
def assistant_rollback_code(request: Request, proposal_id: int, csrf_token: str = Form(...)):
    user = require_user(request, roles=("admin",))
    verify_csrf(request, user, csrf_token)
    actor = user.get("email") or user["username"]
    try:
        rollback_code_proposal(proposal_id, admin_actor=actor, paths=get_paths(), trigger_reload=True)
        return _redirect("/asistent?mode=sysadmin", ok=f"Změna #{proposal_id} vrácena zpět (Rollback) a uložena do Gitu.")
    except Exception as exc:
        return _redirect("/asistent?mode=sysadmin", err=f"Rollback selhal: {exc}")


@app.post("/asistent/vycistit")
def assistant_clear_history(request: Request, csrf_token: str = Form(...), mode: str = Form("editor")):
    user = require_user(request)
    verify_csrf(request, user, csrf_token)
    eff_mode = mode if mode in ("editor", "sysadmin") else "editor"
    with db_session(get_paths().db_path) as conn:
        clear_assistant_messages(conn, eff_mode)
    return _redirect(f"/asistent?mode={eff_mode}", ok="Historie chatu vymazána.")
