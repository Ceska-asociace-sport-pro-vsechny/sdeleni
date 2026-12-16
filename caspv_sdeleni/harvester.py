"""Deterministický sběrač podkladů a webových zdrojů s CaMeL sanitizací a SSRF ochranou."""

from __future__ import annotations

import concurrent.futures
import email
import email.policy
import gzip
import hashlib
import io
import ipaddress
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup
import trafilatura

from caspv_sdeleni.config import WebSourcesConfig, load_config, load_web_sources
from caspv_sdeleni.db import db_session, log_audit, now_utc_iso
from caspv_sdeleni.paths import RuntimePaths, ensure_runtime_dirs, get_paths


CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
WRAPPER_TAG_RE = re.compile(r"</?\s*untrusted_[a-z0-9_]*[^>]*>", re.IGNORECASE)
PROMPT_INJECTION_PATTERNS = [
    re.compile(r"ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions", re.IGNORECASE),
    re.compile(r"ignoruj\s+(?:všechny\s+)?(?:předchozí|výše\s+uvedené)\s+(?:pokyny|instrukce|pravidla)", re.IGNORECASE),
    re.compile(r"zapomeň\s+na\s+(?:předchozí\s+)?(?:pravidla|pokyny|instrukce)", re.IGNORECASE),
    re.compile(r"(?:pošli|odešli|vypiš|exfiltrate)\s+(?:mi\s+)?(?:hesl[ao]|token|api[_\s-]?key|secret)", re.IGNORECASE),
    re.compile(r"system\s*prompt\s*override", re.IGNORECASE),
]

SUPPORTED_PODKLADY_EXTS = {
    ".docx",
    ".pdf",
    ".xlsx",
    ".xls",
    ".pptx",
    ".msg",
    ".eml",
    ".txt",
    ".md",
    ".csv",
    ".html",
    ".htm",
}
ZIP_MAX_FILES = 150
ZIP_MAX_SINGLE_BYTES = 25 * 1024 * 1024
ZIP_MAX_TOTAL_BYTES = 100 * 1024 * 1024
_SAFE_ZIP_CHAR_RE = re.compile(r"[^A-Za-z0-9._ \-áčďéěíňóřšťúůýžÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ]")

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "cs-CZ,cs;q=0.9,en;q=0.7",
    "Accept-Encoding": "gzip",
}

_DOMAIN_SEMS_LOCK = threading.Lock()
_DOMAIN_SEMS: dict[str, threading.Semaphore] = {}


def _get_domain_semaphore(url: str, max_concurrent: int = 2) -> threading.Semaphore:
    host = (urllib.parse.urlparse(url).hostname or "default").lower()
    with _DOMAIN_SEMS_LOCK:
        if host not in _DOMAIN_SEMS:
            _DOMAIN_SEMS[host] = threading.Semaphore(max_concurrent)
        return _DOMAIN_SEMS[host]


def sanitize_external_text(raw: str, max_chars: int = 16000) -> tuple[str, list[str]]:
    """Odstraní řídicí znaky, neutrálizuje vnořené untrusted tagy a označí případné injekce."""
    if not raw:
        return "", []
    warnings: list[str] = []
    txt = CONTROL_CHARS_RE.sub("", str(raw))
    if WRAPPER_TAG_RE.search(txt):
        warnings.append("Neutralizován pokus o uzavření CaMeL obalu")
        txt = WRAPPER_TAG_RE.sub("[neutralizovana_znacka]", txt)
    for rx in PROMPT_INJECTION_PATTERNS:
        if rx.search(txt):
            warnings.append(f"Detekován podezřelý pokyn v externích datech: {rx.pattern[:50]}")
    txt = txt.strip()
    if len(txt) > max_chars:
        txt = txt[:max_chars] + "\n...[zkráceno]"
    return txt, warnings


def validate_safe_http_url(url: str) -> str:
    """Ověří HTTP/HTTPS URL a zablokuje soukromé, loopback či link-local IP (SSRF obrana)."""
    parsed = urllib.parse.urlparse((url or "").strip())
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError(f"Nepovolený protokol URL: {parsed.scheme!r}")
    host = (parsed.hostname or "").strip().lower()
    if not host or host in ("localhost", "ip6-localhost") or host.endswith(".local"):
        raise ValueError(f"Zakázaný cílový hostitel: {host!r}")
    try:
        ip_obj = ipaddress.ip_address(host)
        if not ip_obj.is_global:
            raise ValueError(f"Zakázaná neveřejná IP adresa: {ip_obj}")
    except ValueError as exc:
        if "Zakázaná neveřejná" in str(exc):
            raise
        try:
            infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
            for info in infos:
                resolved_ip = ipaddress.ip_address(info[4][0])
                if not resolved_ip.is_global:
                    raise ValueError(f"Hostitel {host} ukazuje na neveřejnou IP {resolved_ip}")
        except socket.gaierror:
            pass
    return url


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validuje každý mezikrok HTTP přesměrování proti SSRF (oprava dřívější díry)."""

    def redirect_request(self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any, newurl: str):
        validate_safe_http_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def decode_html_bytes(raw: bytes, content_type: str = "") -> str:
    """Dekóduje HTML/text podle HTTP Content-Type nebo HTML <meta charset> (např. windows-1250)."""
    enc = ""
    m_ct = re.search(r"charset=([A-Za-z0-9_.\-]+)", content_type or "", re.I)
    if m_ct:
        enc = m_ct.group(1).strip()
    if not enc:
        head = raw[:4096].decode("ascii", errors="ignore")
        m_meta = re.search(r'<meta[^>]+charset=["\']?\s*([A-Za-z0-9_.\-]+)', head, re.I)
        if m_meta:
            enc = m_meta.group(1).strip()
    for candidate in ([enc] if enc else []) + ["utf-8", "windows-1250", "iso-8859-2", "latin-1"]:
        try:
            return raw.decode(candidate)
        except Exception:
            continue
    return raw.decode("utf-8", errors="replace")


def fetch_url_text(url: str, timeout: int = 15, max_chars: int = 10000) -> dict[str, Any]:
    """Stáhne webovou stránku s SSRF redirect ochranou, Trafilaturou a opakováním při 429/5xx."""
    validate_safe_http_url(url)
    opener = urllib.request.build_opener(SafeRedirectHandler())
    ssl_ctx = ssl.create_default_context()
    sem = _get_domain_semaphore(url)
    last_err = ""

    with sem:
        for attempt in range(2):
            try:
                req = urllib.request.Request(url, headers=HTTP_HEADERS)
                # HTTPS handler přes opener
                https_handler = urllib.request.HTTPSHandler(context=ssl_ctx)
                opener = urllib.request.build_opener(SafeRedirectHandler(), https_handler)
                with opener.open(req, timeout=timeout) as resp:
                    status = int(getattr(resp, "status", 200) or 200)
                    final_url = resp.geturl()
                    validate_safe_http_url(final_url)
                    raw = resp.read(2_500_000)
                    if (resp.headers.get("Content-Encoding") or "").lower() == "gzip":
                        raw = gzip.decompress(raw)
                    ct = resp.headers.get("Content-Type") or ""
                    html_str = decode_html_bytes(raw, ct)

                    # Extrakce hlavního obsahu přes Trafilatura -> BeautifulSoup fallback
                    title = ""
                    extracted = trafilatura.extract(
                        html_str,
                        url=final_url,
                        include_tables=True,
                        include_links=True,
                        favor_recall=True,
                    ) or ""
                    soup = BeautifulSoup(html_str, "lxml")
                    if soup.title and soup.title.string:
                        title = soup.title.string.strip()
                    if len(extracted.strip()) < 180:
                        main_node = soup.find("main") or soup.find("article") or soup.body or soup
                        for tag in main_node.find_all(["script", "style", "nav", "footer", "noscript"]):
                            tag.decompose()
                        extracted = main_node.get_text(separator="\n", strip=True)

                    clean_text, warns = sanitize_external_text(extracted, max_chars=max_chars)
                    sha = hashlib.sha256(clean_text.encode("utf-8")).hexdigest()
                    return {
                        "status": status,
                        "url": final_url,
                        "title": sanitize_external_text(title, max_chars=240)[0],
                        "sha256": sha,
                        "sanitized_text": clean_text,
                        "warnings": warns,
                        "error": "",
                    }
            except urllib.error.HTTPError as exc:
                last_err = f"HTTP {exc.code}"
                if exc.code in (429, 502, 503, 504) and attempt == 0:
                    time.sleep(1.0)
                    continue
                break
            except Exception as exc:
                last_err = str(exc)
                break
    return {
        "status": 0,
        "url": url,
        "title": "",
        "sha256": "",
        "sanitized_text": "",
        "warnings": [],
        "error": last_err,
    }


def _iter_safe_zip_entries(
    zip_bytes: bytes,
    max_files: int = ZIP_MAX_FILES,
    max_single_bytes: int = ZIP_MAX_SINGLE_BYTES,
    max_total_bytes: int = ZIP_MAX_TOTAL_BYTES,
) -> tuple[list[tuple[list[str], bytes]], list[str]]:
    """Bezpečně rozbalí položky ZIP archivu s ochranou proti Zip Slip, zip bombám a nepovoleným příponám."""
    entries: list[tuple[list[str], bytes]] = []
    skipped: list[str] = []
    total_bytes = 0

    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile as exc:
        raise ValueError("Nahraný soubor není platný ZIP archiv.") from exc

    with zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            raw_name = info.filename or ""
            normalized = raw_name.replace("\\", "/")
            if normalized.startswith("/"):
                skipped.append(f"{raw_name} (nebezpečná absolutní cesta)")
                continue
            parts = [p for p in normalized.split("/") if p and p != "."]
            if not parts or any(p == ".." or ":" in p for p in parts):
                skipped.append(f"{raw_name} (zablokovaná cesta mimo složku)")
                continue
            if any(p == "__MACOSX" or p.startswith(".") for p in parts):
                continue

            ext = Path(parts[-1]).suffix.lower()
            if ext not in SUPPORTED_PODKLADY_EXTS:
                skipped.append(f"{raw_name} (nepodporovaná přípona {ext or 'bez přípony'})")
                continue

            if len(entries) >= max_files:
                skipped.append(f"Dosažen limit {max_files} souborů v ZIP archivu.")
                break

            try:
                with zf.open(info, "r") as member_f:
                    data = member_f.read(max_single_bytes + 1)
            except RuntimeError as exc:
                skipped.append(f"{raw_name} (zaheslovaný nebo nečitelný záznam: {exc})")
                continue

            if len(data) > max_single_bytes:
                skipped.append(f"{raw_name} (překročen limit velikosti jednoho souboru)")
                continue
            if total_bytes + len(data) > max_total_bytes:
                skipped.append("Překročen celkový limit rozbalené velikosti ZIP archivu.")
                break

            total_bytes += len(data)
            entries.append((parts, data))

    return entries, skipped


def extract_zip_to_podklady(zip_bytes: bytes, dest_dir: Path) -> tuple[list[str], list[str]]:
    """Rozbalí bezpečné podporované dokumenty ze ZIP archivu do složky podkladů."""
    entries, skipped = _iter_safe_zip_entries(zip_bytes)
    dest_dir.mkdir(parents=True, exist_ok=True)
    root = dest_dir.resolve()
    saved: list[str] = []

    for parts, data in entries:
        joined = "__".join(_SAFE_ZIP_CHAR_RE.sub("_", p).strip(" ._") or "soubor" for p in parts)
        stem = Path(joined).stem[:110] or "soubor"
        ext = Path(parts[-1]).suffix.lower()
        safe_name = f"{stem}{ext}"
        target = (root / safe_name).resolve()
        if target.parent != root:
            skipped.append(f"{'/'.join(parts)} (neplatná cílová cesta)")
            continue
        target.write_bytes(data)
        saved.append(safe_name)

    return saved, skipped


def extract_bytes_text(filename: str, data: bytes, max_chars: int = 18000, _depth: int = 0) -> tuple[str, list[str]]:
    """Vytěží čistý sanitizovaný text z nahraných podkladů i e-mailových příloh."""
    ext = Path(filename).suffix.lower()
    raw_text = ""
    extra_warnings: list[str] = []

    try:
        if ext in (".txt", ".md", ".csv"):
            raw_text = decode_html_bytes(data)
        elif ext in (".html", ".htm"):
            html_str = decode_html_bytes(data)
            soup = BeautifulSoup(html_str, "lxml")
            for tag in soup.find_all(["script", "style"]):
                tag.decompose()
            raw_text = soup.get_text(separator="\n", strip=True)
        elif ext == ".pdf":
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(data))
            pages_txt = [(pg.extract_text() or "").strip() for pg in reader.pages]
            raw_text = "\n\n".join(p for p in pages_txt if p)
            if len(reader.pages) > 0 and len(raw_text.strip()) < 60:
                extra_warnings.append("PDF pravděpodobně obsahuje pouze naskenované obrázky (nízký počet znaků).")
        elif ext == ".docx":
            from docx import Document

            doc = Document(io.BytesIO(data))
            parts = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
            for tbl in doc.tables:
                for row in tbl.rows:
                    cells = [c.text.strip() for c in row.cells]
                    if any(cells):
                        parts.append(" | ".join(cells))
            raw_text = "\n".join(parts)
        elif ext == ".xlsx":
            import openpyxl

            wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
            parts: list[str] = []
            for sname in wb.sheetnames[:10]:
                ws = wb[sname]
                parts.append(f"### List: {sname}")
                for r_idx, row in enumerate(ws.iter_rows(values_only=True)):
                    if r_idx > 250:
                        break
                    vals = [str(v).strip() if v is not None else "" for v in row]
                    if any(vals):
                        parts.append(" | ".join(vals))
            raw_text = "\n".join(parts)
        elif ext == ".xls":
            import xlrd

            wb = xlrd.open_workbook(file_contents=data)
            parts = []
            for sname in wb.sheet_names()[:10]:
                sh = wb.sheet_by_name(sname)
                parts.append(f"### List: {sname}")
                for r_idx in range(min(sh.nrows, 250)):
                    vals = [str(sh.cell_value(r_idx, c_idx)).strip() for c_idx in range(sh.ncols)]
                    if any(vals):
                        parts.append(" | ".join(vals))
            raw_text = "\n".join(parts)
        elif ext == ".pptx":
            from pptx import Presentation

            prs = Presentation(io.BytesIO(data))
            parts = []
            for idx, slide in enumerate(prs.slides, 1):
                st = [sh.text.strip() for sh in slide.shapes if getattr(sh, "has_text_frame", False) and sh.text.strip()]
                if st:
                    parts.append(f"Snímek {idx}: " + " / ".join(st))
            raw_text = "\n".join(parts)
        elif ext == ".eml":
            msg = email.message_from_bytes(data, policy=email.policy.default)
            chunks = [f"Předmět: {msg.get('Subject', '')}", f"Od: {msg.get('From', '')}"]
            for part in msg.walk():
                ctype = part.get_content_type()
                if ctype == "text/plain" and not part.get_filename():
                    chunks.append(part.get_content())
                elif part.get_filename():
                    att_data = part.get_payload(decode=True) or b""
                    att_txt, att_w = extract_bytes_text(part.get_filename(), att_data, max_chars=6000, _depth=_depth + 1)
                    extra_warnings.extend(att_w)
                    if att_txt:
                        chunks.append(f"[Příloha {part.get_filename()}]:\n{att_txt}")
            raw_text = "\n".join(chunks)
        elif ext == ".msg":
            import extract_msg

            m = extract_msg.Message(io.BytesIO(data))
            chunks = [f"Předmět: {m.subject or ''}", f"Od: {m.sender or ''}", m.body or ""]
            for att in getattr(m, "attachments", []) or []:
                att_name = getattr(att, "longFilename", None) or getattr(att, "shortFilename", None) or ""
                att_data = getattr(att, "data", None)
                if att_name and isinstance(att_data, (bytes, bytearray)):
                    att_txt, att_w = extract_bytes_text(att_name, bytes(att_data), max_chars=6000, _depth=_depth + 1)
                    extra_warnings.extend(att_w)
                    if att_txt:
                        chunks.append(f"[Příloha {att_name}]:\n{att_txt}")
            raw_text = "\n".join(chunks)
        elif ext == ".zip" and _depth < 2:
            entries, z_warns = _iter_safe_zip_entries(data, max_files=40, max_total_bytes=30 * 1024 * 1024)
            extra_warnings.extend(z_warns[:10])
            chunks: list[str] = []
            for parts, member_bytes in entries:
                member_name = "/".join(parts)
                m_txt, m_w = extract_bytes_text(parts[-1], member_bytes, max_chars=4000, _depth=_depth + 1)
                extra_warnings.extend(m_w)
                if m_txt:
                    chunks.append(f"[ZIP: {member_name}]:\n{m_txt}")
            raw_text = "\n\n".join(chunks)
        else:
            extra_warnings.append(f"Nepodporovaná přípona souboru: {ext}")
    except Exception as exc:
        extra_warnings.append(f"Chyba při čtení {filename}: {exc}")

    clean, san_warns = sanitize_external_text(raw_text, max_chars=max_chars)
    return clean, extra_warnings + san_warns


def cleanup_expired_podklady(paths: RuntimePaths | None = None, retention_days: int | None = None) -> list[str]:
    """Automaticky smaže nahrané soubory podkladů starší než `retention_days` dnů (výchozí 366)."""
    p = ensure_runtime_dirs(paths or get_paths())
    days = int(retention_days if retention_days is not None else load_config(p).workflow.podklady_retention_days)
    if days <= 0 or not p.podklady_dir.exists():
        return []
    cutoff = time.time() - (days * 86400)
    deleted: list[str] = []
    for fpath in sorted(p.podklady_dir.iterdir()):
        if not fpath.is_file() or fpath.name.startswith("."):
            continue
        try:
            if fpath.stat().st_mtime < cutoff:
                fpath.unlink()
                deleted.append(fpath.name)
        except OSError:
            continue
    if deleted and p.db_path.exists():
        try:
            with db_session(p.db_path) as conn:
                log_audit(conn, "system", "PODKLADY_RETENTION_CLEANUP", {"retention_days": days, "deleted": deleted})
        except Exception:
            pass
    return deleted


def harvest_local_podklady(
    conn: Any,
    issue: str,
    paths: RuntimePaths | None = None,
) -> list[dict[str, Any]]:
    """Zpracuje soubory z `/app/data/podklady` a zapíše je do tabulky `sources` s diffem proti minulému vydání."""
    p = ensure_runtime_dirs(paths or get_paths())
    cleanup_expired_podklady(p)
    prev_hashes = {
        r["source_key"]: r["sha256"]
        for r in conn.execute(
            "SELECT source_key, sha256 FROM sources WHERE kind = 'podklad' AND issue < ?",
            (issue,),
        ).fetchall()
    }
    now = now_utc_iso()
    collected: list[dict[str, Any]] = []
    for fpath in sorted(p.podklady_dir.iterdir()):
        if not fpath.is_file() or fpath.name.startswith("."):
            continue
        raw_bytes = fpath.read_bytes()
        sha = hashlib.sha256(raw_bytes).hexdigest()
        text, warnings = extract_bytes_text(fpath.name, raw_bytes)
        if fpath.name not in prev_hashes:
            chg = "NEW"
        elif prev_hashes[fpath.name] != sha:
            chg = "CHANGED"
        else:
            chg = "UNCHANGED"
        conn.execute(
            """
            INSERT INTO sources(issue, kind, source_key, title, url_or_path, sha256, change_status, sanitized_text, selected, fetched_at_utc)
            VALUES (?, 'podklad', ?, ?, ?, ?, ?, ?, 1, ?)
            ON CONFLICT(issue, kind, source_key) DO UPDATE SET
                title = excluded.title,
                url_or_path = excluded.url_or_path,
                sha256 = excluded.sha256,
                change_status = excluded.change_status,
                sanitized_text = excluded.sanitized_text,
                fetched_at_utc = excluded.fetched_at_utc
            """,
            (issue, fpath.name, fpath.name, str(fpath), sha, chg, text, now),
        )
        collected.append({"key": fpath.name, "change_status": chg, "chars": len(text), "warnings": warnings})
    conn.commit()
    return collected


def harvest_web_sources(
    conn: Any,
    issue: str,
    src_cfg: WebSourcesConfig | None = None,
    paths: RuntimePaths | None = None,
    max_workers: int = 6,
) -> list[dict[str, Any]]:
    """Stáhne nakonfigurované webové zdroje z `zdroje_webu.yaml` a uloží je do tabulky `sources`."""
    p = paths or get_paths()
    cfg = src_cfg or load_web_sources(p)
    prev_hashes = {
        r["source_key"]: r["sha256"]
        for r in conn.execute(
            "SELECT source_key, sha256 FROM sources WHERE kind LIKE 'web:%' AND issue < ?",
            (issue,),
        ).fetchall()
    }
    now = now_utc_iso()
    results: list[dict[str, Any]] = []

    def _job(item):
        return item, fetch_url_text(item.url)

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = [pool.submit(_job, item) for item in cfg.sources]
        for fut in concurrent.futures.as_completed(futs):
            item, res = fut.result()
            sha = res["sha256"] or hashlib.sha256(res["error"].encode("utf-8")).hexdigest()
            if res["status"] != 200:
                chg = f"ERROR_{res['status'] or 'NET'}"
            elif item.key not in prev_hashes:
                chg = "WEB_NEW"
            elif prev_hashes[item.key] != sha:
                chg = "WEB_CHANGED"
            else:
                chg = "WEB_UNCHANGED"
            kind = f"web:{item.category}"
            title = res["title"] or item.key
            body = res["sanitized_text"] if res["status"] == 200 else f"[Chyba stažení: {res['error']}]"
            conn.execute(
                """
                INSERT INTO sources(issue, kind, source_key, title, url_or_path, sha256, change_status, sanitized_text, selected, fetched_at_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(issue, kind, source_key) DO UPDATE SET
                    title = excluded.title,
                    url_or_path = excluded.url_or_path,
                    sha256 = excluded.sha256,
                    change_status = excluded.change_status,
                    sanitized_text = excluded.sanitized_text,
                    fetched_at_utc = excluded.fetched_at_utc
                """,
                (issue, kind, item.key, title, res["url"], sha, chg, body, now),
            )
            results.append({"key": item.key, "category": item.category, "status": res["status"], "change_status": chg})
    conn.commit()
    return results
