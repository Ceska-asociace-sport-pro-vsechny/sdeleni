"""Diagnostika prostředí (`caspv doctor`) – vše v kontejneru před ostrým spuštěním."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
from typing import Any

from caspv_sdeleni.config import load_config, load_secrets, load_web_sources
from caspv_sdeleni.db import check_global_unknown_delivery, open_db
from caspv_sdeleni.paths import RuntimePaths, ensure_runtime_dirs, get_paths
from caspv_sdeleni.typography import get_prague_tz


def _check_weasyprint() -> dict[str, Any]:
    try:
        import weasyprint  # type: ignore

        ver = getattr(weasyprint, "__version__", "unknown")
        # Rychlý test renderu jednoho prázdného odstavce do paměti
        pdf_bytes = weasyprint.HTML(string="<html><body lang='cs'><p>Test</p></body></html>").write_pdf()
        return {"ok": len(pdf_bytes) > 100, "version": ver, "sample_bytes": len(pdf_bytes)}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _check_mrml() -> dict[str, Any]:
    try:
        import mrml  # type: ignore

        out = mrml.to_html("<mjml><mj-body><mj-section><mj-column><mj-text>OK</mj-text></mj-column></mj-section></mj-body></mjml>")
        html = out.content if hasattr(out, "content") else str(out)
        return {"ok": "<html" in html.lower(), "version": getattr(mrml, "__version__", "installed")}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _check_fonts(font_family: str) -> dict[str, Any]:
    fc_list = shutil.which("fc-list")
    if not fc_list:
        return {"ok": True, "note": "fc-list není v systému (Windows/test prostředí)", "family": font_family}
    try:
        res = subprocess.run([fc_list, ":", "family"], capture_output=True, text=True, timeout=5)
        families = {line.strip().lower() for line in res.stdout.splitlines() if line.strip()}
        found = any(font_family.lower() in fam for fam in families)
        fallback = any("liberation sans" in fam or "dejavu sans" in fam for fam in families)
        return {"ok": found or fallback, "requested": font_family, "requested_found": found, "fallback_sans_found": fallback}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def run_doctor(paths: RuntimePaths | None = None) -> dict[str, Any]:
    """Provede kompletní kontrolu kontejneru, konfigurace, PDF, e-mailů a DB."""
    p = ensure_runtime_dirs(paths or get_paths())
    cfg = load_config(p)
    secrets = load_secrets(p)
    sources = load_web_sources(p)

    checks: dict[str, dict[str, Any]] = {}
    checks["python"] = {"ok": True, "version": platform.python_version(), "platform": platform.system()}
    checks["timezone"] = {"ok": True, "tz": str(get_prague_tz(cfg.schedule.timezone))}

    # Zapisovatelnost interních svazků
    writable_ok = True
    for d in (p.config_dir, p.data_dir, p.podklady_dir, p.vydani_dir, p.backups_dir):
        if not (d.exists() and os.access(d, os.W_OK)):
            writable_ok = False
    checks["storage"] = {
        "ok": writable_ok,
        "config_dir": str(p.config_dir),
        "data_dir": str(p.data_dir),
        "inside_app_root": str(p.data_dir).startswith(str(p.app_root)),
    }

    # SQLite WAL + integrita + UNKNOWN check
    try:
        conn = open_db(p.db_path)
        try:
            integ = conn.execute("PRAGMA integrity_check;").fetchone()[0]
            jmode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
            unk = check_global_unknown_delivery(conn)
            user_cnt = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            checks["database"] = {
                "ok": integ == "ok" and unk is None,
                "integrity": integ,
                "journal_mode": jmode,
                "users_count": user_cnt,
                "unknown_delivery_block": unk,
            }
        finally:
            conn.close()
    except Exception as exc:
        checks["database"] = {"ok": False, "error": str(exc)}

    # Sazba & šablony
    checks["weasyprint"] = _check_weasyprint()
    checks["mrml"] = _check_mrml()
    checks["fonts"] = _check_fonts(cfg.pdf.font_family)
    try:
        import pyphen  # type: ignore

        dic = pyphen.Pyphen(lang="cs_CZ")
        checks["pyphen_cs"] = {"ok": bool(dic.inserted("tělocvična"))}
    except Exception as exc:
        checks["pyphen_cs"] = {"ok": False, "error": str(exc)}

    # Assets
    checks["assets"] = {
        "ok": (p.assets_dir / "logo_caspv.png").exists() and (p.assets_dir / "qr_archiv.png").exists(),
        "logo": (p.assets_dir / "logo_caspv.png").exists(),
        "qr": (p.assets_dir / "qr_archiv.png").exists(),
    }

    # Konfigurace LLM a Pošty
    has_llm_key = bool(secrets.get("llm_api_key")) or cfg.llm.provider == "ollama"
    checks["llm"] = {
        "ok": True,
        "configured": has_llm_key,
        "provider": cfg.llm.provider,
        "model": cfg.llm.model,
        "warning": None if has_llm_key else "LLM API klíč zatím není nastaven (doplňte v /setup nebo /nastaveni).",
    }
    checks["mail"] = {
        "ok": True,
        "backend": cfg.mail.backend,
        "from_address": cfg.editorial.from_address,
        "chairman_email": cfg.editorial.chairman_email,
        "boldem_enabled": cfg.mail.boldem_enabled,
    }
    checks["sources"] = {
        "ok": len(sources.sources) > 0,
        "web_sources_count": len(sources.sources),
        "allowed_domains_count": len(sources.allowed_domains),
    }

    hard_ok = all(
        checks[k].get("ok", False)
        for k in ("python", "storage", "database", "weasyprint", "mrml", "fonts", "pyphen_cs", "assets", "sources")
    )
    return {"overall_ok": hard_ok, "checks": checks}
