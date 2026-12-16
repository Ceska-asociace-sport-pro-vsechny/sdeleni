"""FastAPI webová aplikace Sdělení ČASPV 2.0 (Redakční studio + APScheduler 3.x)."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import re
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
import yaml

from caspv_sdeleni.auth import (
    SESSION_COOKIE_NAME,
    check_login_rate_limit,
    create_session_cookie,
    create_user,
    get_current_user,
    get_or_create_setup_token,
    is_initialized,
    record_failed_login,
    require_user,
    verify_csrf,
    verify_password,
    verify_setup_token,
)
from caspv_sdeleni.backup import create_backup
from caspv_sdeleni.config import (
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
    check_global_unknown_delivery,
    create_job,
    db_session,
    ensure_issue,
    list_issues,
    log_audit,
    reconcile_unknown_deliveries,
    stage_ai_revision,
    summarize_issue_llm_usage,
    update_issue_markdown,
    update_job,
)
from caspv_sdeleni.doctor import run_doctor
from caspv_sdeleni.harvester import harvest_local_podklady, harvest_web_sources
from caspv_sdeleni.llm import LLMClient, build_word_diff_html
from caspv_sdeleni.mail import build_mail_adapter
from caspv_sdeleni.paths import ensure_runtime_dirs, get_paths
from caspv_sdeleni.publisher import publish_issue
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


def _current_issue_code() -> str:
    cfg = load_config()
    now = datetime.now(get_prague_tz(cfg.schedule.timezone))
    return f"{now.year:04d}_{now.month:02d}"


def _sample_markdown() -> str:
    p = get_paths()
    sp = p.config_dir / "vzor_sdeleni.md"
    return sp.read_text(encoding="utf-8") if sp.exists() else "### Sdělení ČASPV\n\nUkázkový text.\n"


def _scheduler_tick() -> None:
    cfg = load_config()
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
    with db_session(p.db_path):
        pass
    setup_tok = get_or_create_setup_token(p)
    if setup_tok:
        logger.warning("=== PRVNÍ SPUŠTĚNÍ: Otevřete /setup a zadejte instalační token: %s ===", setup_tok)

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


app = FastAPI(title="Sdělení ČASPV 2.0 – Redakční studio", lifespan=lifespan)
_PATHS = ensure_runtime_dirs(get_paths())
app.mount("/static", StaticFiles(directory=str(_PATHS.static_dir)), name="static")
templates = Jinja2Templates(directory=str(_PATHS.templates_dir))


def _render(request: Request, name: str, ctx: dict[str, Any], status_code: int = 200) -> HTMLResponse:
    base_ctx = {
        "request": request,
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


@app.get("/healthz")
def healthz() -> JSONResponse:
    """Minimální neautentizovaný Docker HEALTHCHECK."""
    return JSONResponse({"status": "ok"})


@app.get("/setup", response_class=HTMLResponse)
def setup_page(request: Request):
    p = get_paths()
    if is_initialized(p):
        return RedirectResponse("/login", status_code=303)
    get_or_create_setup_token(p)
    return _render(request, "setup.html", {"title": "První nastavení", "cfg": load_config(p), "user": None})


@app.post("/setup")
def setup_submit(
    request: Request,
    setup_token: str = Form(...),
    username: str = Form(...),
    display_name: str = Form(...),
    admin_email: str = Form(...),
    password: str = Form(...),
    llm_provider: str = Form("gemini"),
    llm_model: str = Form("gemini-2.5-pro"),
    llm_api_key: str = Form(""),
    mail_backend: str = Form("local_only"),
    chairman_email: str = Form(...),
    greeting: str = Form(...),
    signature_name: str = Form(...),
    signature_role: str = Form(...),
):
    p = get_paths()
    if is_initialized(p):
        return RedirectResponse("/login", status_code=303)
    if not verify_setup_token(setup_token, p):
        return _redirect("/setup", err="Neplatný jednorázový instalační token.")
    if len(password) < 8:
        return _redirect("/setup", err="Heslo musí mít alespoň 8 znaků.")

    cfg = load_config(p)
    cfg.llm.provider = llm_provider.strip().lower()
    cfg.llm.model = llm_model.strip() or cfg.llm.model
    cfg.mail.backend = mail_backend.strip().lower()
    cfg.editorial.chairman_email = chairman_email.strip().lower()
    cfg.editorial.greeting = greeting.strip()
    cfg.editorial.signature_name = signature_name.strip()
    cfg.editorial.signature_role = signature_role.strip()
    save_config(cfg, p)
    if llm_api_key.strip():
        save_secrets({"llm_api_key": llm_api_key.strip()}, p)

    user = create_user(username, display_name, admin_email, password, role="admin", paths=p)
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
def login_submit(request: Request, username: str = Form(...), password: str = Form(...)):
    p = get_paths()
    client_ip = request.client.host if request.client else "unknown"
    check_login_rate_limit(f"{client_ip}:{username.lower()}")
    with db_session(p.db_path) as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ? AND is_active = 1", (username.strip().lower(),)).fetchone()
    if not row or not verify_password(password, row["password_hash"]):
        record_failed_login(f"{client_ip}:{username.lower()}")
        return _redirect("/login", err="Neplatné uživatelské jméno nebo heslo.")
    user = dict(row)
    cookie_val = create_session_cookie(user, p)
    resp = RedirectResponse("/", status_code=303)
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
        audits = [dict(r) for r in conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT 12").fetchall()]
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
            "active_job_id": request.query_params.get("job_id"),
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
            update_job(conn, job_id, "RUNNING", 38, "Stahuji a ověřuji sledované weby…")
            harvest_web_sources(conn, issue, paths=p)

            secrets = load_secrets(p)
            if secrets.get("llm_api_key") or cfg.llm.provider == "ollama":
                update_job(conn, job_id, "RUNNING", 62, "Generuji návrh Sdělení a ověřuji fakta (CoVe)…")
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
            update_job(conn, job_id, "RUNNING", 88, "Sázím PDF/UA, DOCX, Web HTML5 a e-mail…")
            publish_issue(issue, row["current_markdown"], approved=False, cfg=cfg, paths=p)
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
        ensure_issue(conn, issue, initial_markdown=_sample_markdown())
        job_id = create_job(conn, issue, "GENERATE", "Spuštěno v pozadí…")
    background_tasks.add_task(_bg_generate_issue, job_id, issue, user["username"])
    return RedirectResponse(f"/?job_id={job_id}", status_code=303)


@app.get("/jobs/{job_id}/events")
async def job_events_sse(request: Request, job_id: str):
    require_user(request)
    p = get_paths()

    async def _stream():
        for _ in range(180):
            with db_session(p.db_path) as conn:
                row = conn.execute("SELECT job_id, status, progress_pct, message FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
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
    return _render(request, "podklady.html", {"user": auth_res, "active_nav": "podklady", "files": files})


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
    for uf in files:
        if not uf.filename:
            continue
        safe_name = Path(uf.filename).name
        if not safe_name or safe_name.startswith("."):
            continue
        dest = (p.podklady_dir / safe_name).resolve()
        if not str(dest).startswith(str(p.podklady_dir.resolve())):
            raise HTTPException(status_code=400, detail="Neplatný název souboru.")
        content = await uf.read()
        dest.write_bytes(content)
        saved += 1
    with db_session(p.db_path) as conn:
        log_audit(conn, user["username"], "PODKLADY_UPLOADED", {"count": saved})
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


@app.get("/vydani/{issue}", response_class=HTMLResponse)
def editor_page(request: Request, issue: str):
    auth_res = _auth_or_redirect(request)
    if isinstance(auth_res, RedirectResponse):
        return auth_res
    p = get_paths()
    cfg = load_config(p)
    with db_session(p.db_path) as conn:
        row = ensure_issue(conn, issue, initial_markdown=_sample_markdown())
        cits = [dict(r) for r in conn.execute("SELECT * FROM claims_provenance WHERE issue = ? ORDER BY citation_id", (issue,)).fetchall()]
        revs = [dict(r) for r in conn.execute("SELECT id, author, note, created_at_utc FROM issue_revisions WHERE issue = ? ORDER BY id DESC LIMIT 12", (issue,)).fetchall()]
    pdf_file = p.vydani_dir / issue / f"Sdeleni_CASPV_{issue}.pdf"
    if not pdf_file.exists():
        publish_issue(issue, row["current_markdown"], approved=False, cfg=cfg, paths=p)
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
        },
    )


@app.post("/vydani/{issue}/ulozit")
def editor_save(request: Request, issue: str, csrf_token: str = Form(...), markdown: str = Form(...)):
    user = require_user(request)
    verify_csrf(request, user, csrf_token)
    p = get_paths()
    cfg = load_config(p)
    with db_session(p.db_path) as conn:
        updated = update_issue_markdown(conn, issue, markdown, author=user["username"], note="Ruční uložení v editoru")
    publish_issue(issue, updated["current_markdown"], approved=False, cfg=cfg, paths=p)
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
    p = get_paths()
    cfg = load_config(p)
    try:
        with db_session(p.db_path) as conn:
            row = ensure_issue(conn, issue)
            llm = LLMClient(cfg, paths=p)
            res = llm.revise_with_action(conn, issue, row["current_markdown"], action_key, custom_note)
            if not res.corrected_bulletin_markdown.strip():
                return _redirect(f"/vydani/{issue}", ok="AI nenašlo nutnost změn.")
            stage_ai_revision(
                conn,
                issue,
                res.corrected_bulletin_markdown,
                summary="; ".join(res.findings) or f"Akce: {action_key}",
                model_label=f"{cfg.llm.provider}/{cfg.llm.model}",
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
    return FileResponse(path=str(fpath), media_type=media, headers={"Content-Disposition": f'{disp}; filename="{fpath.name}"'})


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
    user = require_user(request, roles=("admin", "chairman", "editor"))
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
    user = require_user(request, roles=("admin", "chairman"))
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
    src_yaml = (p.config_dir / "zdroje_webu.yaml").read_text(encoding="utf-8") if (p.config_dir / "zdroje_webu.yaml").exists() else ""
    return _render(
        request,
        "nastaveni.html",
        {"user": auth_res, "active_nav": "nastaveni", "cfg": cfg, "sources_yaml": src_yaml, "sources_count": len(src_cfg.sources)},
    )


@app.post("/nastaveni")
def settings_save(
    request: Request,
    csrf_token: str = Form(...),
    greeting: str = Form(...),
    signature_name: str = Form(...),
    signature_role: str = Form(...),
    chairman_email: str = Form(...),
    from_address: str = Form(...),
    llm_provider: str = Form(...),
    llm_model: str = Form(...),
    monthly_budget_usd: int = Form(15),
    llm_api_key: str = Form(""),
    mail_backend: str = Form(...),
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
    cfg.editorial.chairman_email = chairman_email.strip().lower()
    cfg.editorial.from_address = from_address.strip().lower()
    cfg.llm.provider = llm_provider.strip().lower()
    cfg.llm.model = llm_model.strip()
    cfg.llm.monthly_budget_usd = int(monthly_budget_usd)
    cfg.mail.backend = mail_backend.strip().lower()
    cfg.mail.smtp_host = smtp_host.strip()
    cfg.mail.smtp_port = int(smtp_port)
    cfg.mail.smtp_user = smtp_user.strip()
    cfg.mail.imap_host = imap_host.strip()
    cfg.mail.imap_user = imap_user.strip()
    save_config(cfg, p)

    sec_updates: dict[str, str] = {}
    if llm_api_key.strip():
        sec_updates["llm_api_key"] = llm_api_key.strip()
    if smtp_password.strip():
        sec_updates["smtp_password"] = smtp_password.strip()
    if imap_password.strip():
        sec_updates["imap_password"] = imap_password.strip()
    if sec_updates:
        save_secrets(sec_updates, p)

    return _redirect("/nastaveni", ok="Nastavení uloženo.")


@app.post("/nastaveni/zdroje")
def settings_sources_save(request: Request, csrf_token: str = Form(...), sources_yaml: str = Form(...)):
    user = require_user(request, roles=("admin", "editor"))
    verify_csrf(request, user, csrf_token)
    p = get_paths()
    try:
        loaded = yaml.safe_load(sources_yaml) or {}
        validated = WebSourcesConfig.model_validate(loaded)
        save_web_sources(validated, p)
        return _redirect("/nastaveni", ok=f"Uloženo webových zdrojů: {len(validated.sources)}.")
    except Exception as exc:
        return _redirect("/nastaveni", err=f"Neplatné YAML zdrojů: {exc}")


@app.get("/zaloha/stahnout")
def backup_download(request: Request):
    require_user(request, roles=("admin",))
    archive = create_backup(paths=get_paths())
    return FileResponse(str(archive), media_type="application/gzip", filename=archive.name)


@app.get("/doctor", response_class=HTMLResponse)
def doctor_page(request: Request):
    auth_res = _auth_or_redirect(request)
    if isinstance(auth_res, RedirectResponse):
        return auth_res
    rep = run_doctor(get_paths())
    return _render(request, "doctor.html", {"user": auth_res, "active_nav": "doctor", "report": rep})


@app.post("/doctor/test-llm")
def doctor_test_llm(request: Request, csrf_token: str = Form(...)):
    user = require_user(request)
    verify_csrf(request, user, csrf_token)
    res = LLMClient(paths=get_paths()).test_connection()
    if res.get("ok"):
        return _redirect("/doctor", ok=f"LLM spojení OK ({res.get('provider')} / {res.get('model')}).")
    return _redirect("/doctor", err=f"LLM test selhal: {res.get('error')}")


@app.post("/doctor/test-mail")
def doctor_test_mail(request: Request, csrf_token: str = Form(...)):
    user = require_user(request)
    verify_csrf(request, user, csrf_token)
    res = build_mail_adapter(paths=get_paths()).test_connection()
    if res.get("ok"):
        return _redirect("/doctor", ok=f"Poštovní adaptér OK ({res.get('backend')}).")
    return _redirect("/doctor", err=f"Test pošty selhal: {res.get('error')}")
