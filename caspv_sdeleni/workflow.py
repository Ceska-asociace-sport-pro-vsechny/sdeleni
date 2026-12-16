"""3fázový schvalovací a rozesílací orchestrátor + APScheduler 3.x pro automatické měsíční běhy."""

from __future__ import annotations

import csv
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from caspv_sdeleni.config import AppConfig, load_config, load_secrets
from caspv_sdeleni.db import (
    check_global_unknown_delivery,
    db_session,
    ensure_issue,
    log_audit,
    now_utc_iso,
    record_stage_delivery,
    summarize_issue_llm_usage,
    update_issue_markdown,
)
from caspv_sdeleni.harvester import harvest_local_podklady, harvest_web_sources, sanitize_external_text
from caspv_sdeleni.llm import LLMClient
from caspv_sdeleni.mail import BoldemApiAdapter, OutboundEmail, build_mail_adapter, parse_email_datetime
from caspv_sdeleni.paths import RuntimePaths, ensure_runtime_dirs, get_paths
from caspv_sdeleni.publisher import publish_issue
from caspv_sdeleni.typography import format_issue_label, get_prague_tz
from caspv_sdeleni.validators import run_preflight_kill_switches


EMAIL_EXTRACT_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")


def load_recipients_csv(paths: RuntimePaths | None = None) -> dict[str, list[dict[str, str]]]:
    """Načte aktivní příjemce ze CSV rozdělené na fáze `chairman`, `vv_secretariat`, `broadcast_all`."""
    p = ensure_runtime_dirs(paths or get_paths())
    csv_path = p.config_dir / "adresy_rozesilky.csv"
    buckets: dict[str, list[dict[str, str]]] = {
        "chairman": [],
        "vv_secretariat": [],
        "broadcast_kaspv": [],
        "broadcast_pridruzene": [],
        "broadcast_all": [],
        "all_rows": [],
    }
    if not csv_path.exists():
        return buckets

    valid_stages = {"chairman", "vv_secretariat", "broadcast_kaspv", "broadcast_pridruzene"}
    seen_per_stage: dict[str, set[str]] = {k: set() for k in valid_stages}
    seen_all: set[str] = set()

    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for idx, row in enumerate(reader):
            em = (row.get("email") or "").strip().lower()
            stav = (row.get("stav") or "aktivni").strip().lower()
            faze = (row.get("faze") or "").strip().lower()
            rec = {
                "row_id": str(idx),
                "email": em,
                "jmeno": (row.get("jmeno") or "").strip(),
                "role": (row.get("role") or "").strip(),
                "faze": faze,
                "stav": stav,
                "poznamka": (row.get("poznamka") or "").strip(),
            }
            buckets["all_rows"].append(rec)
            if not em or stav != "aktivni" or faze not in valid_stages:
                continue
            if em not in seen_per_stage[faze]:
                seen_per_stage[faze].add(em)
                buckets[faze].append(rec)

    for key in ("chairman", "vv_secretariat", "broadcast_kaspv", "broadcast_pridruzene"):
        for r in buckets[key]:
            if r["email"] not in seen_all:
                seen_all.add(r["email"])
                buckets["broadcast_all"].append(r)

    return buckets


def extract_trusted_feedback(
    inbox_messages: list[dict[str, Any]],
    allowed_senders: set[str],
    cfg: AppConfig,
    since_utc: str | None = None,
) -> dict[str, Any]:
    """Vyfiltruje odpovědi od oprávněných osob vč. RFC 2822 dat a odliší souhlas od připomínek."""
    since_dt = parse_email_datetime(since_utc)
    allowed_low = {s.strip().lower() for s in allowed_senders if s.strip()}
    subj_kws = [k.lower() for k in cfg.editorial.feedback_subject_keywords]
    appr_kws = [k.lower() for k in cfg.editorial.approval_keywords]

    feedback_items: list[dict[str, Any]] = []
    explicit_approvals: list[dict[str, Any]] = []

    for idx, msg in enumerate(inbox_messages or [], 1):
        raw_from = str(msg.get("from") or "")
        m = EMAIL_EXTRACT_RE.search(raw_from)
        sender = m.group(0).lower() if m else ""
        if not sender or sender not in allowed_low:
            continue

        msg_dt = parse_email_datetime(str(msg.get("date") or ""))
        if since_dt and msg_dt and msg_dt < since_dt:
            continue

        subject = str(msg.get("subject") or "")
        body = str(msg.get("body_text") or "")
        if subj_kws and not any(kw in subject.lower() for kw in subj_kws):
            continue

        combined = f"{subject}\n{body}".lower()
        is_appr = any(kw in combined for kw in appr_kws)
        item = {
            "index": idx,
            "sender": sender,
            "subject": subject[:200],
            "date": str(msg.get("date") or ""),
            "body_excerpt": body.strip()[:4000],
            "is_explicit_approval": is_appr,
        }
        if is_appr and len(body.strip()) < 260 and not any(
            w in combined for w in ("oprav", "změň", "zmen", "doplň", "dopln", "chyba", "připomínk", "pripomink")
        ):
            explicit_approvals.append(item)
        else:
            feedback_items.append(item)

    return {
        "feedback_items": feedback_items,
        "explicit_approvals": explicit_approvals,
        "has_feedback": len(feedback_items) > 0,
        "has_explicit_approval": len(explicit_approvals) > 0,
    }


def evaluate_review_window(
    prev_sent_at_utc: str | None,
    window_hours: int,
    fb_summary: dict[str, Any],
    allow_timeout_fallback: bool = True,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    if not prev_sent_at_utc:
        return {"ready": False, "reason": "PREVIOUS_STAGE_NOT_SENT"}
    sent_dt = parse_email_datetime(prev_sent_at_utc)
    now = now_utc or datetime.now(timezone.utc)
    elapsed_h = max(0.0, (now - sent_dt).total_seconds() / 3600.0) if sent_dt else 0.0
    if fb_summary.get("has_feedback"):
        return {"ready": True, "reason": "TRUSTED_FEEDBACK_RECEIVED", "elapsed_hours": round(elapsed_h, 2)}
    if fb_summary.get("has_explicit_approval"):
        return {"ready": True, "reason": "EXPLICIT_APPROVAL_RECEIVED", "elapsed_hours": round(elapsed_h, 2)}
    if elapsed_h >= float(window_hours):
        if allow_timeout_fallback:
            return {"ready": True, "reason": "REVIEW_WINDOW_ELAPSED_FALLBACK", "elapsed_hours": round(elapsed_h, 2)}
        return {"ready": False, "reason": "WAITING_EXPLICIT_APPROVAL", "elapsed_hours": round(elapsed_h, 2)}
    return {
        "ready": False,
        "reason": "WAITING_REVIEW_WINDOW",
        "elapsed_hours": round(elapsed_h, 2),
        "remaining_hours": round(float(window_hours) - elapsed_h, 2),
    }


def send_test_email_to_recipient(
    issue: str,
    to_email: str,
    actor: str = "editor",
    paths: RuntimePaths | None = None,
) -> dict[str, Any]:
    """Odešle zkušební e-mail s aktuální revizí a zapíše `test_sent_sha256`."""
    p = ensure_runtime_dirs(paths or get_paths())
    cfg = load_config(p)
    mail = build_mail_adapter(cfg, p)

    with db_session(p.db_path) as conn:
        row = ensure_issue(conn, issue)
        manifest = publish_issue(issue, row["current_markdown"], approved=False, cfg=cfg, paths=p)
        html_preview = Path(manifest["email_preview_path"]).read_text(encoding="utf-8")
        txt_5a = (p.vydani_dir / issue / "5A_KASPV_email.txt").read_text(encoding="utf-8")
        subject = f"[TEST] {manifest['subject']}"
        resp = mail.send_email(
            OutboundEmail(
                from_address=cfg.editorial.from_address,
                to_address=to_email.strip().lower(),
                subject=subject,
                text_body=txt_5a,
                html_body=html_preview,
                attachments=[Path(manifest["pdf_path"]), Path(manifest["docx_path"])],
            ),
            issue=issue,
        )
        conn.execute(
            """
            UPDATE issues
               SET test_sent_sha256 = ?, test_sent_to = ?, test_sent_at_utc = ?, updated_at_utc = ?
             WHERE issue = ?
            """,
            (row["current_sha256"], to_email.strip().lower(), now_utc_iso(), now_utc_iso(), issue),
        )
        log_audit(conn, actor, "TEST_EMAIL_SENT", {"to": to_email, "sha256": row["current_sha256"][:12]}, issue=issue)
    return {"ok": True, "to": to_email, "sha256": row["current_sha256"], "gateway": resp}


def approve_issue_revision(issue: str, actor: str, paths: RuntimePaths | None = None) -> dict[str, Any]:
    """Uzamkne aktuální revizi ke schválení (porovnává hash při jakékoli další změně)."""
    p = ensure_runtime_dirs(paths or get_paths())
    with db_session(p.db_path) as conn:
        row = ensure_issue(conn, issue)
        conn.execute(
            """
            UPDATE issues
               SET status = 'APPROVED',
                   approved_sha256 = current_sha256,
                   approved_by = ?,
                   approved_at_utc = ?,
                   updated_at_utc = ?
             WHERE issue = ?
            """,
            (actor, now_utc_iso(), now_utc_iso(), issue),
        )
        log_audit(conn, actor, "ISSUE_APPROVED", {"sha256": row["current_sha256"][:12]}, issue=issue)
    return {"ok": True, "issue": issue, "approved_sha256": row["current_sha256"]}


def dispatch_stage(
    issue: str,
    stage: str,
    actor: str = "system",
    dry_run: bool = False,
    force_window: bool = False,
    paths: RuntimePaths | None = None,
) -> dict[str, Any]:
    """Provede odeslání zvolené fáze (`chairman`, `vv_secretariat`, `broadcast`) se všemi pojistkami."""
    p = ensure_runtime_dirs(paths or get_paths())
    cfg = load_config(p)
    mail = build_mail_adapter(cfg, p)
    recs_by_stage = load_recipients_csv(p)

    with db_session(p.db_path) as conn:
        unk = check_global_unknown_delivery(conn)
        if unk:
            return {"ok": False, "status": "BLOCKED_UNKNOWN_DELIVERY", "detail": unk}

        row = ensure_issue(conn, issue)
        current_sha = row["current_sha256"]

        # Kontrola pořadí a pojistek pro finální broadcast
        if stage == "broadcast":
            if cfg.workflow.require_test_send_before_broadcast and row.get("test_sent_sha256") != current_sha:
                return {
                    "ok": False,
                    "status": "BLOCKED_TEST_SEND_REQUIRED",
                    "error": "Před ostrou rozesílkou je nutné odeslat zkušební e-mail sobě u aktuální revize.",
                }
            if row.get("approved_sha256") != current_sha and not force_window:
                return {
                    "ok": False,
                    "status": "BLOCKED_APPROVAL_REQUIRED",
                    "error": "Aktuální revize textu nebyla schválena (nebo byla po schválení upravena).",
                }

        is_final = stage == "broadcast"
        manifest = publish_issue(issue, row["current_markdown"], approved=is_final, cfg=cfg, paths=p)
        email_html = Path(manifest["email_html_path"]).read_text(encoding="utf-8")
        email_preview_html = Path(manifest["email_preview_path"]).read_text(encoding="utf-8")
        kill_errors = run_preflight_kill_switches(
            md_text=row["current_markdown"],
            subject=manifest["subject"],
            email_html=email_html,
            pdf_pages=manifest["pdf_pages"],
            min_pages=cfg.pdf.min_pages,
            max_pages=cfg.pdf.max_pages,
        )
        if kill_errors:
            return {"ok": False, "status": "BLOCKED_KILL_SWITCHES", "errors": kill_errors}

        if stage == "chairman":
            target_recs = recs_by_stage["chairman"] or [{"email": cfg.editorial.chairman_email}]
            subject = f"Návrh Sdělení {cfg.organization.short_name} – {format_issue_label(issue)}"
            ai_sum = summarize_issue_llm_usage(conn, issue)
            highlights = json.loads(row.get("highlights_json") or "[]")
            hl_txt = "\n".join(f"• {h}" for h in highlights) if highlights else "• Připraveno k náhledu v přiloženém PDF a DOCX."
            text_body = (
                f"Dobrý den,\n\nposíláme ke kontrole návrh Sdělení {cfg.organization.short_name} – {format_issue_label(issue)}.\n\n"
                f"HLAVNÍ BODY:\n{hl_txt}\n\n"
                f"Přílohy: PDF ({manifest['pdf_pages']} stran) + DOCX.\n"
                f"Spotřeba AI: {ai_sum['total_tokens']:,} tokenů (~{ai_sum['estimated_usd_int']} USD).\n\n".replace(",", " ")
                + f"{cfg.editorial.greeting}\n\n{cfg.editorial.signature_name}\n{cfg.editorial.signature_role}\n"
            )
            html_body = ""
            attachments = [Path(manifest["pdf_path"]), Path(manifest["docx_path"])]
        elif stage == "vv_secretariat":
            target_recs = recs_by_stage["vv_secretariat"]
            subject = f"Návrh Sdělení {cfg.organization.short_name} – {format_issue_label(issue)} (k připomínkám VV)"
            text_body = (
                f"Dobrý den,\n\nposíláme k připomínkám VV a sekretariátu návrh Sdělení {cfg.organization.short_name} – {format_issue_label(issue)}.\n\n"
                f"{cfg.editorial.greeting}\n\n{cfg.editorial.signature_name}\n{cfg.editorial.signature_role}\n"
            )
            html_body = ""
            attachments = [Path(manifest["pdf_path"]), Path(manifest["docx_path"])]
        else:
            target_recs = recs_by_stage["broadcast_all"]
            subject = manifest["subject"]  # Prosté "Sdělení ČASPV – [měsíc] [rok]" bez slova Schválené
            text_body = (p.vydani_dir / issue / "5A_KASPV_email.txt").read_text(encoding="utf-8")
            html_body = email_preview_html
            attachments = [Path(manifest["pdf_path"]), Path(manifest["docx_path"])]

        existing_rows = {
            r["recipient"]: dict(r)
            for r in conn.execute("SELECT * FROM stage_deliveries WHERE issue = ? AND stage = ?", (issue, stage)).fetchall()
        }

        sent_now: list[str] = []
        skipped: list[str] = []
        for idx, rec in enumerate(target_recs):
            em = rec["email"].strip().lower()
            prev = existing_rows.get(em)
            if prev and prev["status"] in ("SENT_VERIFIED", "SENT_POLICY_AUTHORIZED"):
                skipped.append(em)
                continue
            if dry_run:
                sent_now.append(f"DRY_RUN:{em}")
                continue
            if idx > 0 and cfg.workflow.pacing_delay_sec > 0:
                time.sleep(min(cfg.workflow.pacing_delay_sec, 3.0))

            record_stage_delivery(conn, issue, stage, em, "UNKNOWN", current_sha, {})
            try:
                resp = mail.send_email(
                    OutboundEmail(
                        from_address=cfg.editorial.from_address,
                        to_address=em,
                        subject=subject,
                        text_body=text_body,
                        html_body=html_body,
                        attachments=attachments,
                    ),
                    issue=issue,
                )
                st = str(resp.get("status") or "SENT_VERIFIED")
                record_stage_delivery(conn, issue, stage, em, st, current_sha, resp)
                sent_now.append(em)
            except Exception as exc:
                record_stage_delivery(conn, issue, stage, em, "FAILED", current_sha, {"error": str(exc)})
                return {"ok": False, "status": "DELIVERY_FAILED", "recipient": em, "error": str(exc), "sent_now": sent_now}

        # Volitelný automatický push kampaně 5B do Boldem při ostrém broadcastu
        boldem_res: dict[str, Any] | None = None
        if is_final and not dry_run and cfg.mail.boldem_enabled and cfg.mail.boldem_list_id:
            secs = load_secrets(p)
            b_client = BoldemApiAdapter(secs.get("boldem_client_id", ""), secs.get("boldem_client_secret", ""))
            txt_5b = (p.vydani_dir / issue / "5B_Boldem_email.txt").read_text(encoding="utf-8")
            boldem_res = b_client.create_draft_campaign(subject, email_html, txt_5b, cfg.mail.boldem_list_id)

        if not dry_run:
            now = now_utc_iso()
            if stage == "chairman":
                conn.execute("UPDATE issues SET status='WAITING_CHAIRMAN_REVIEW', phase1_sent_at_utc=?, updated_at_utc=? WHERE issue=?", (now, now, issue))
            elif stage == "vv_secretariat":
                conn.execute("UPDATE issues SET status='WAITING_VV_REVIEW', phase2_sent_at_utc=?, updated_at_utc=? WHERE issue=?", (now, now, issue))
            elif stage == "broadcast":
                conn.execute("UPDATE issues SET status='BROADCAST_COMPLETED', phase3_sent_at_utc=?, updated_at_utc=? WHERE issue=?", (now, now, issue))
                # Závěrečný kumulativní report tokenů a ceny v USD předsedovi
                ai_total = summarize_issue_llm_usage(conn, issue)
                try:
                    mail.send_email(
                        OutboundEmail(
                            from_address=cfg.editorial.from_address,
                            to_address=cfg.editorial.chairman_email,
                            subject=f"Report rozesílky Sdělení {cfg.organization.short_name} – {format_issue_label(issue)}",
                            text_body=(
                                f"Dobrý den,\n\nrozesílka Sdělení {cfg.organization.short_name} – {format_issue_label(issue)} "
                                f"byla dokončena ({len(sent_now)} nových, {len(skipped)} dříve odeslaných).\n"
                                f"Kumulativní spotřeba AI za všechna kola: {ai_total['total_tokens']:,} tokenů "
                                f"(~{ai_total['estimated_usd_int']} USD).\n\n".replace(",", " ")
                                + f"{cfg.editorial.greeting}\n\n{cfg.editorial.signature_name}\n{cfg.editorial.signature_role}\n"
                            ),
                        ),
                        issue=issue,
                    )
                except Exception:
                    pass
            conn.commit()
            log_audit(conn, actor, f"STAGE_{stage.upper()}_SENT", {"sent": len(sent_now), "skipped": len(skipped)}, issue=issue)

        return {
            "ok": True,
            "status": "DRY_RUN_COMPLETED" if dry_run else "STAGE_COMPLETED",
            "issue": issue,
            "stage": stage,
            "sent_now": sent_now,
            "skipped": skipped,
            "boldem": boldem_res,
        }


def run_scheduled_or_manual(
    issue: str | None = None,
    stage: str = "auto",
    dry_run: bool = False,
    paths: RuntimePaths | None = None,
) -> dict[str, Any]:
    """Autonomní spouštěč pro CLI i APScheduler 3.x (1. týden v měsíci)."""
    p = ensure_runtime_dirs(paths or get_paths())
    cfg = load_config(p)
    tz = get_prague_tz(cfg.schedule.timezone)
    now_local = datetime.now(tz)
    target_issue = issue or f"{now_local.year:04d}_{now_local.month:02d}"

    sample_path = p.config_dir / "vzor_sdeleni.md"
    sample_md = sample_path.read_text(encoding="utf-8") if sample_path.exists() else ""

    with db_session(p.db_path) as conn:
        row = ensure_issue(conn, target_issue, initial_markdown=sample_md)
        if stage == "auto":
            if not row.get("phase1_sent_at_utc"):
                eff_stage = "chairman"
            elif not row.get("phase2_sent_at_utc"):
                eff_stage = "vv_secretariat"
            elif not row.get("phase3_sent_at_utc"):
                eff_stage = "broadcast"
            else:
                return {"ok": True, "status": "ALL_STAGES_COMPLETED", "issue": target_issue}
        else:
            eff_stage = stage

        # Při 1. běhu (chairman / draft) posbírá zdroje a volitelně vygeneruje AI návrh
        if eff_stage in ("draft", "chairman") and not row.get("phase1_sent_at_utc"):
            harvest_local_podklady(conn, target_issue, p)
            harvest_web_sources(conn, target_issue, paths=p)
            secrets = load_secrets(p)
            if secrets.get("llm_api_key") or cfg.llm.provider == "ollama":
                src_rows = [dict(r) for r in conn.execute("SELECT * FROM sources WHERE issue = ? ORDER BY id", (target_issue,)).fetchall()]
                llm = LLMClient(cfg, paths=p)
                auth_out = llm.generate_draft_and_cove(conn, target_issue, src_rows, sample_md)
                update_issue_markdown(conn, target_issue, auth_out.bulletin_markdown, author="ai_auto", note="Automatický návrh + CoVe")
                conn.execute("DELETE FROM claims_provenance WHERE issue = ?", (target_issue,))
                for cit in auth_out.citations:
                    conn.execute(
                        "INSERT OR REPLACE INTO claims_provenance(issue, citation_id, source_label, source_url, quote) VALUES (?, ?, ?, ?, ?)",
                        (target_issue, cit.id, cit.source_label, cit.source_url, cit.quote),
                    )
                conn.execute(
                    "UPDATE issues SET audit_markdown=?, grants_markdown=?, highlights_json=?, discrepancies_json=? WHERE issue=?",
                    (
                        auth_out.audit_markdown,
                        auth_out.grants_markdown,
                        json.dumps(auth_out.chairman_highlights, ensure_ascii=False),
                        json.dumps([d.model_dump() for d in auth_out.chairman_discrepancies], ensure_ascii=False),
                        target_issue,
                    ),
                )
                conn.commit()
            if eff_stage == "draft":
                row2 = ensure_issue(conn, target_issue)
                manifest = publish_issue(target_issue, row2["current_markdown"], approved=False, cfg=cfg, paths=p)
                return {"ok": True, "status": "DRAFT_READY", "issue": target_issue, "manifest": manifest}

    return dispatch_stage(target_issue, eff_stage, actor="scheduler", dry_run=dry_run, force_window=(eff_stage != "broadcast"), paths=p)
