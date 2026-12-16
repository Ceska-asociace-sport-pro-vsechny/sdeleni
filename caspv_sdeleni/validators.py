"""Deterministické validátory a předrozesílkové pojistky (Kill Switches)."""

from __future__ import annotations

import concurrent.futures
import re
import urllib.parse
import urllib.request
from typing import Any

from caspv_sdeleni.harvester import SafeRedirectHandler, validate_safe_http_url


FORBIDDEN_MEMBER_PHRASES = [
    (re.compile(r"untrusted_inbound_email|untrusted_source_data|neutralizovana_znacka", re.I), "Únik interní CaMeL značky do členského textu"),
    (re.compile(r"sharepoint\.com", re.I), "Neveřejný odkaz na interní SharePoint v členském textu"),
    (re.compile(r"ucetnictvi\.uol\.cz", re.I), "Interní účetní odkaz v členském textu"),
    (re.compile(r"\bviz\s+zápis\s+VV\b", re.I), "Odkaz na interní zápis VV bez vypsání obsahu pro členy"),
    (re.compile(r"Původní informace ověřeny k", re.I), "Interní auditní hlášení o fázích sběru v členském textu"),
    (re.compile(r"v\s+(?:propozicích|letáku|pozvánce)\s+(?:je\s+)?(?:překlep|zůstal\s+starý)", re.I), "Rozbor překlepů pořadatelů v členském textu"),
    (re.compile(r"\b(?:sk-|ghp_|gho_|github_pat_|AIza|hvs\.)[A-Za-z0-9_.\-]{12,}"), "Podezřelý API klíč nebo token v textu"),
]

UNRESOLVED_PLACEHOLDER_RE = re.compile(r"(\{\{[^}]+\}\}|\[DOPLNIT[^\]]*\]|\bTODO\b|\bTBD\b)")
URL_RE = re.compile(r"https?://[^\s)\]>\"']+")
EMAIL_MAX_BYTES = 80 * 1024  # 80 KB (rezerva pod 102 KB ořezem Gmailu)


def _norm_host(url: str) -> str:
    try:
        host = (urllib.parse.urlparse(url).hostname or "").strip().lower()
        return host[4:] if host.startswith("www.") else host
    except Exception:
        return ""


def _host_allowed(host: str, allowed_domains: set[str]) -> bool:
    if not host or not allowed_domains:
        return True
    for dom in allowed_domains:
        d = dom.strip().lower()
        if host == d or host.endswith("." + d):
            return True
    return False


def validate_bulletin_markdown(
    md_text: str,
    allowed_domains: set[str] | None = None,
    require_clean_placeholders: bool = True,
) -> list[str]:
    """Ověří bezpečnost, tón a strukturální čistotu členského Markdownu."""
    errors: list[str] = []
    if not md_text or len(md_text.strip()) < 80:
        errors.append("Text Sdělení je prázdný nebo příliš krátký.")
        return errors
    if "\ufffd" in md_text:
        errors.append("Text obsahuje poškozené znaky kódování (U+FFFD).")

    for rx, msg in FORBIDDEN_MEMBER_PHRASES:
        if rx.search(md_text):
            errors.append(msg)

    if require_clean_placeholders:
        m = UNRESOLVED_PLACEHOLDER_RE.search(md_text)
        if m:
            errors.append(f"Nalezen nedoplněný zástupný text: {m.group(0)!r}")

    if allowed_domains:
        for url in set(URL_RE.findall(md_text)):
            host = _norm_host(url)
            if not _host_allowed(host, allowed_domains):
                errors.append(f"URL mimo povolené domény ({host}): {url}")

    return errors


def validate_broadcast_subject(subject: str) -> list[str]:
    """Vynucuje pravidlo prostého předmětu `Sdělení ČASPV – [měsíc] [rok]` bez slova Schválené/Návrh."""
    errors: list[str] = []
    s = (subject or "").strip()
    if not s:
        return ["Předmět e-mailu nesmí být prázdný."]
    if "schválen" in s.lower() or "schvalen" in s.lower():
        errors.append("Předmět ostré rozesílky nesmí obsahovat slovo 'Schválené' (dle pravidel ČASPV).")
    if "návrh" in s.lower() or "navrh" in s.lower():
        errors.append("Předmět ostré rozesílky nesmí obsahovat slovo 'Návrh'.")
    return errors


def validate_email_payload_size(html_content: str, max_bytes: int = EMAIL_MAX_BYTES) -> tuple[bool, int]:
    """Ověří, zda má HTML e-mail do 80 KB (bezpečná rezerva pod 102 KB limitem Gmailu)."""
    size = len((html_content or "").encode("utf-8"))
    return size <= max_bytes, size


def extract_all_urls(md_text: str) -> list[str]:
    urls = [u.rstrip(".,)") for u in URL_RE.findall(md_text or "")]
    return sorted(set(urls))


def check_urls_live(urls: list[str], timeout: float = 6.0, max_workers: int = 8) -> list[dict[str, Any]]:
    """Ověří HTTP dostupnost odkazů v bulletinu (při 405 HEAD zkusí GET)."""

    def _check_one(url: str) -> dict[str, Any]:
        try:
            validate_safe_http_url(url)
            opener = urllib.request.build_opener(SafeRedirectHandler())
            for method in ("HEAD", "GET"):
                req = urllib.request.Request(
                    url,
                    method=method,
                    headers={"User-Agent": "Mozilla/5.0 CASPV-LinkChecker/2.0"},
                )
                try:
                    with opener.open(req, timeout=timeout) as resp:
                        return {"url": url, "ok": True, "status": int(resp.status)}
                except urllib.error.HTTPError as exc:
                    if exc.code in (403, 405) and method == "HEAD":
                        continue
                    return {"url": url, "ok": exc.code < 400, "status": exc.code}
        except Exception as exc:
            return {"url": url, "ok": False, "status": 0, "error": str(exc)}
        return {"url": url, "ok": False, "status": 0}

    if not urls:
        return []
    out: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        for res in pool.map(_check_one, urls):
            out.append(res)
    return out


def run_preflight_kill_switches(
    md_text: str,
    subject: str,
    email_html: str,
    pdf_pages: int | None,
    min_pages: int = 2,
    max_pages: int = 24,
    allowed_domains: set[str] | None = None,
) -> list[str]:
    """Souhrn všech tvrdých pojistek před povolením ostrého odeslání."""
    issues = validate_bulletin_markdown(md_text, allowed_domains=allowed_domains, require_clean_placeholders=True)
    issues.extend(validate_broadcast_subject(subject))
    ok_size, b_len = validate_email_payload_size(email_html)
    if not ok_size:
        issues.append(f"Velikost HTML e-mailu ({b_len} B) překračuje bezpečný limit {EMAIL_MAX_BYTES} B pro Gmail.")
    if pdf_pages is not None and (pdf_pages < min_pages or pdf_pages > max_pages):
        issues.append(f"Neočekávaný počet stran PDF ({pdf_pages}; povoleno {min_pages}–{max_pages}).")
    return issues
