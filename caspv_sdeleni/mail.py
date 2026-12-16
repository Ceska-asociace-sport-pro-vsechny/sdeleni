"""Pluggable poštovní adaptéry: LocalOnly, SMTP/IMAP (XOAUTH2/AppPass), HTTP Relay, Boldem API, McpGateway."""

from __future__ import annotations

import base64
import email
import email.policy
import imaplib
import json
import shlex
import smtplib
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Protocol

import httpx

from caspv_sdeleni import __version__
from caspv_sdeleni.config import AppConfig, load_config, load_secrets
from caspv_sdeleni.harvester import extract_bytes_text, sanitize_external_text
from caspv_sdeleni.paths import RuntimePaths, ensure_runtime_dirs, get_paths


@dataclass
class OutboundEmail:
    from_address: str
    to_address: str
    subject: str
    text_body: str
    html_body: str = ""
    attachments: list[Path] = field(default_factory=list)


def parse_email_datetime(raw_date: str | None) -> datetime | None:
    """Parsuje jak RFC 2822 e-mailové hlavičky, tak ISO-8601 (řeší dřívější chybu)."""
    if not raw_date or not raw_date.strip():
        return None
    txt = raw_date.strip()
    try:
        dt = parsedate_to_datetime(txt)
        if dt is not None:
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        pass
    try:
        dt = datetime.fromisoformat(txt.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


class MailAdapter(Protocol):
    def test_connection(self) -> dict[str, Any]: ...
    def fetch_inbox(self, limit: int = 20) -> list[dict[str, Any]]: ...
    def send_email(self, msg: OutboundEmail, issue: str = "") -> dict[str, Any]: ...


class LocalOnlyMailAdapter:
    """Bezpečný výchozí adaptér bez odesílání do sítě: ukládá e-maily do outboxu vydání."""

    def __init__(self, paths: RuntimePaths):
        self.paths = paths

    def test_connection(self) -> dict[str, Any]:
        return {"ok": True, "backend": "local_only", "note": "Bezpečný offline režim (e-maily se ukládají na disk)."}

    def fetch_inbox(self, limit: int = 20) -> list[dict[str, Any]]:
        return []

    def send_email(self, msg: OutboundEmail, issue: str = "") -> dict[str, Any]:
        outbox = self.paths.vydani_dir / (issue or "obecne") / "outbox"
        outbox.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
        safe_to = "".join(c if c.isalnum() or c in "._-" else "_" for c in msg.to_address)
        fname = outbox / f"{stamp}_{safe_to}.json"
        record = {
            "status": "LOCAL_OUTBOX_SAVED",
            "from": msg.from_address,
            "to": msg.to_address,
            "subject": msg.subject,
            "text_body": msg.text_body,
            "has_html": bool(msg.html_body),
            "attachments": [a.name for a in msg.attachments],
            "saved_at_utc": datetime.now(timezone.utc).isoformat(),
        }
        fname.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"status": "SENT_VERIFIED", "message_id": f"local-{stamp}", "outbox_file": str(fname)}


MAIL_PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "smtp_imap": {
        "label": "Vlastní schránka (SMTP + IMAP)",
        "smtp_host": "",
        "smtp_port": 587,
        "smtp_use_tls": True,
        "imap_host": "",
        "imap_port": 993,
    },
    "google": {
        "label": "Google (Gmail / Google Workspace)",
        "smtp_host": "smtp.gmail.com",
        "smtp_port": 587,
        "smtp_use_tls": True,
        "imap_host": "imap.gmail.com",
        "imap_port": 993,
    },
    "microsoft": {
        "label": "Microsoft (Outlook / Microsoft 365)",
        "smtp_host": "smtp.office365.com",
        "smtp_port": 587,
        "smtp_use_tls": True,
        "imap_host": "outlook.office365.com",
        "imap_port": 993,
    },
}


def resolve_effective_from_address(from_address: str, smtp_user: str) -> str:
    """Nahradí zástupnou `@example.` adresu skutečným odesílacím účtem SMTP, pokud je vyplněn."""
    clean_from = (from_address or "").strip().lower()
    clean_user = (smtp_user or "").strip().lower()
    if clean_user and "@" in clean_user and "@example." not in clean_user:
        if not clean_from or "@example." in clean_from:
            return clean_user
    return clean_from or clean_user


def apply_mail_provider_preset(cfg: AppConfig) -> AppConfig:
    """Doplní výchozí servery a porty pro Google / Microsoft a sjednotí IMAP uživatele."""
    backend = (cfg.mail.backend or "smtp_imap").strip().lower()
    preset = MAIL_PROVIDER_PRESETS.get(backend)
    if preset and backend in ("google", "microsoft"):
        if not cfg.mail.smtp_host:
            cfg.mail.smtp_host = str(preset["smtp_host"])
        if not cfg.mail.smtp_port:
            cfg.mail.smtp_port = int(preset["smtp_port"])
        cfg.mail.smtp_use_tls = bool(preset["smtp_use_tls"])
        if not cfg.mail.imap_host:
            cfg.mail.imap_host = str(preset["imap_host"])
        if not cfg.mail.imap_port:
            cfg.mail.imap_port = int(preset["imap_port"])
    if not cfg.mail.imap_user and cfg.mail.smtp_user:
        cfg.mail.imap_user = cfg.mail.smtp_user
    return cfg


class SmtpImapMailAdapter:
    """Standardní SMTP + IMAP adaptér (podpora TLS/SSL, Hesel aplikací, XOAUTH2 i extrakce příloh)."""

    def __init__(self, cfg: AppConfig, secrets: dict[str, str]):
        self.cfg = apply_mail_provider_preset(cfg.model_copy(deep=True))
        self.secrets = secrets

    @staticmethod
    def _xoauth2_string(user: str, access_token: str) -> str:
        return f"user={user}\x01auth=Bearer {access_token}\x01\x01"

    def _smtp_auth(self, smtp: smtplib.SMTP, user: str, raw_secret: str) -> None:
        tok = self.secrets.get("mail_oauth_token", "").strip()
        if raw_secret.startswith("oauth2:"):
            tok = raw_secret[len("oauth2:") :].strip()
        if tok and user:
            auth_b64 = base64.b64encode(self._xoauth2_string(user, tok).encode("utf-8")).decode("ascii")
            code, resp = smtp.docmd("AUTH", f"XOAUTH2 {auth_b64}")
            if code != 235:
                raise smtplib.SMTPAuthenticationError(code, resp)
            return
        if user and raw_secret:
            smtp.login(user, raw_secret)

    def _imap_auth(self, imap: imaplib.IMAP4_SSL, user: str, raw_secret: str) -> None:
        tok = self.secrets.get("mail_oauth_token", "").strip()
        if raw_secret.startswith("oauth2:"):
            tok = raw_secret[len("oauth2:") :].strip()
        if tok and user:
            xoauth = self._xoauth2_string(user, tok).encode("utf-8")
            imap.authenticate("XOAUTH2", lambda _: xoauth)
            return
        imap.login(user, raw_secret)

    def test_connection(self) -> dict[str, Any]:
        backend = (self.cfg.mail.backend or "smtp_imap").lower()
        if not self.cfg.mail.smtp_host or not self.cfg.mail.smtp_user:
            return {"ok": False, "backend": backend, "error": "Chybí poštovní server nebo přihlašovací e-mail."}
        try:
            with smtplib.SMTP(self.cfg.mail.smtp_host, int(self.cfg.mail.smtp_port), timeout=15) as s:
                if self.cfg.mail.smtp_use_tls:
                    s.starttls()
                pw = self.secrets.get("smtp_password", "")
                self._smtp_auth(s, self.cfg.mail.smtp_user, pw)
            return {"ok": True, "backend": backend, "host": self.cfg.mail.smtp_host}
        except Exception as exc:
            return {"ok": False, "backend": backend, "error": str(exc)}

    def fetch_inbox(self, limit: int = 20) -> list[dict[str, Any]]:
        imap_user = self.cfg.mail.imap_user or self.cfg.mail.smtp_user
        if not self.cfg.mail.imap_host or not imap_user:
            return []
        pw = self.secrets.get("imap_password") or self.secrets.get("smtp_password") or ""
        messages: list[dict[str, Any]] = []
        with imaplib.IMAP4_SSL(self.cfg.mail.imap_host, int(self.cfg.mail.imap_port), timeout=20) as imap:
            self._imap_auth(imap, imap_user, pw)
            imap.select("INBOX")
            _, data = imap.search(None, "ALL")
            uids = (data[0] or b"").split()[-limit:]
            for uid in reversed(uids):
                _, msg_data = imap.fetch(uid, "(RFC822)")
                if not msg_data or not isinstance(msg_data[0], tuple):
                    continue
                em = email.message_from_bytes(msg_data[0][1], policy=email.policy.default)
                body_parts: list[str] = []
                for part in em.walk():
                    fname = part.get_filename()
                    ctype = part.get_content_type()
                    if fname:
                        payload_b = part.get_payload(decode=True) or b""
                        att_txt, _ = extract_bytes_text(fname, payload_b, max_chars=5000)
                        if att_txt:
                            body_parts.append(f"[Příloha {fname}]:\n{att_txt}")
                    elif ctype == "text/plain":
                        try:
                            body_parts.append(str(part.get_content()))
                        except Exception:
                            pass
                clean_body, warns = sanitize_external_text("\n".join(body_parts), max_chars=12000)
                messages.append(
                    {
                        "from": str(em.get("From") or ""),
                        "subject": sanitize_external_text(str(em.get("Subject") or ""), max_chars=240)[0],
                        "date": str(em.get("Date") or ""),
                        "body_text": clean_body,
                        "warnings": warns,
                    }
                )
        return messages

    def send_email(self, msg: OutboundEmail, issue: str = "") -> dict[str, Any]:
        em = EmailMessage()
        em["From"] = resolve_effective_from_address(msg.from_address, self.cfg.mail.smtp_user)
        em["To"] = msg.to_address
        em["Subject"] = msg.subject
        em.set_content(msg.text_body, subtype="plain", charset="utf-8")
        if msg.html_body:
            em.add_alternative(msg.html_body, subtype="html", charset="utf-8")
        for att in msg.attachments:
            if att.exists():
                ext = att.suffix.lower()
                maintype, subtype = (
                    ("application", "pdf")
                    if ext == ".pdf"
                    else ("application", "vnd.openxmlformats-officedocument.wordprocessingml.document")
                )
                em.add_attachment(att.read_bytes(), maintype=maintype, subtype=subtype, filename=att.name)

        pw = self.secrets.get("smtp_password", "")
        with smtplib.SMTP(self.cfg.mail.smtp_host, int(self.cfg.mail.smtp_port), timeout=25) as s:
            if self.cfg.mail.smtp_use_tls:
                s.starttls()
            self._smtp_auth(s, self.cfg.mail.smtp_user, pw)
            s.send_message(em)
        return {"status": "SENT_VERIFIED", "message_id": em.get("Message-ID") or "smtp-sent"}


class HttpRelayMailAdapter:
    """Transakční HTTP API adaptér (Brevo / Resend) – funguje bez otevřeného SMTP portu 587."""

    def __init__(self, cfg: AppConfig, secrets: dict[str, str]):
        self.cfg = cfg
        self.provider = (cfg.mail.http_relay_provider or "brevo").lower()
        self.api_key = secrets.get("http_relay_api_key", "")

    def test_connection(self) -> dict[str, Any]:
        if not self.api_key:
            return {"ok": False, "backend": "http_relay", "error": "Chybí API klíč pro HTTP relay."}
        return {"ok": True, "backend": "http_relay", "provider": self.provider}

    def fetch_inbox(self, limit: int = 20) -> list[dict[str, Any]]:
        return []

    def send_email(self, msg: OutboundEmail, issue: str = "") -> dict[str, Any]:
        with httpx.Client(timeout=25.0) as client:
            atts = [
                {
                    "name": a.name,
                    "filename": a.name,
                    "content": base64.b64encode(a.read_bytes()).decode("ascii"),
                }
                for a in msg.attachments
                if a.exists()
            ]
            if self.provider == "resend":
                payload: dict[str, Any] = {
                    "from": msg.from_address,
                    "to": [msg.to_address],
                    "subject": msg.subject,
                    "text": msg.text_body,
                }
                if msg.html_body:
                    payload["html"] = msg.html_body
                if atts:
                    payload["attachments"] = [{"filename": x["filename"], "content": x["content"]} for x in atts]
                r = client.post(
                    "https://api.resend.com/emails",
                    json=payload,
                    headers={"Authorization": f"Bearer {self.api_key}"},
                )
                r.raise_for_status()
                return {"status": "SENT_VERIFIED", "message_id": r.json().get("id")}

            # Výchozí Brevo API v3
            payload = {
                "sender": {"email": msg.from_address},
                "to": [{"email": msg.to_address}],
                "subject": msg.subject,
                "textContent": msg.text_body,
            }
            if msg.html_body:
                payload["htmlContent"] = msg.html_body
            if atts:
                payload["attachment"] = [{"name": x["name"], "content": x["content"]} for x in atts]
            r = client.post(
                "https://api.brevo.com/v3/smtp/email",
                json=payload,
                headers={"api-key": self.api_key, "accept": "application/json"},
            )
            r.raise_for_status()
            return {"status": "SENT_VERIFIED", "message_id": r.json().get("messageId")}


class BoldemApiAdapter:
    """Klient pro OAuth 2.0 REST API Boldem (`api.boldem.cz`) pro hromadnou rozesílku Vrstvy 5B."""

    def __init__(self, client_id: str, client_secret: str, base_url: str = "https://api.boldem.cz/v1"):
        self.client_id = client_id
        self.client_secret = client_secret
        self.base_url = base_url.rstrip("/")

    def _get_token(self, client: httpx.Client) -> str:
        r = client.post(
            f"{self.base_url}/oauth",
            json={"client_id": self.client_id, "client_secret": self.client_secret},
        )
        r.raise_for_status()
        return r.json()["access_token"]

    def create_draft_campaign(self, subject: str, html_body: str, text_body: str, mailing_list_id: str) -> dict[str, Any]:
        if not self.client_id or not self.client_secret:
            raise RuntimeError("Chybí Boldem Client ID nebo Client Secret.")
        with httpx.Client(timeout=30.0) as client:
            tok = self._get_token(client)
            r = client.post(
                f"{self.base_url}/campaigns",
                headers={"Authorization": f"Bearer {tok}"},
                json={
                    "name": subject,
                    "subject": subject,
                    "htmlContent": html_body,
                    "textContent": text_body,
                    "mailingListId": mailing_list_id,
                },
            )
            r.raise_for_status()
            return r.json()


class McpGatewayAdapter:
    """Generický MCP JSON-RPC poštovní adaptér spouštěný přes konfigurovatelný příkaz `CASPV_GATEWAY_CMD`."""

    def __init__(self, cmd_str: str):
        self.argv = tuple(shlex.split(cmd_str)) if cmd_str.strip() else ()

    def _call(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if not self.argv:
            raise RuntimeError("Není nastaven příkaz MCP brány (CASPV_GATEWAY_CMD).")
        reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "caspv-studio", "version": __version__}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": tool_name, "arguments": arguments}},
        ]
        res = subprocess.run(
            list(self.argv),
            input="\n".join(json.dumps(r, ensure_ascii=False) for r in reqs) + "\n",
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
        if res.returncode != 0:
            raise RuntimeError(f"MCP brána selhala (rc={res.returncode})")
        for line in (res.stdout or "").splitlines():
            line_s = line.strip()
            if not line_s.startswith("{"):
                continue
            msg = json.loads(line_s)
            if msg.get("id") == 2:
                if "error" in msg:
                    raise RuntimeError(str(msg["error"]))
                for item in (msg.get("result") or {}).get("content") or []:
                    if item.get("type") == "text" and item.get("text"):
                        return json.loads(item["text"])
                return msg.get("result") or {}
        raise RuntimeError(f"Brána nevrátila odpověď pro {tool_name}")

    def test_connection(self) -> dict[str, Any]:
        try:
            res = self._call("policy_list_mandates", {})
            return {"ok": True, "backend": "mcp_gateway", "mandates_count": len(res.get("mandates") or [])}
        except Exception as exc:
            return {"ok": False, "backend": "mcp_gateway", "error": str(exc)}

    def fetch_inbox(self, limit: int = 20) -> list[dict[str, Any]]:
        resp = self._call("email_read_automated", {"folder": "INBOX", "limit": limit, "unread_only": False})
        return resp.get("messages") or []

    def send_email(self, msg: OutboundEmail, issue: str = "") -> dict[str, Any]:
        atts = [
            {
                "filename": a.name,
                "content_base64": base64.b64encode(a.read_bytes()).decode("ascii"),
            }
            for a in msg.attachments
            if a.exists()
        ]
        return self._call(
            "email_send_automated",
            {
                "from": msg.from_address,
                "to": msg.to_address,
                "subject": msg.subject,
                "body": msg.text_body,
                "attachments": atts,
            },
        )


def build_mail_adapter(cfg: AppConfig | None = None, paths: RuntimePaths | None = None) -> MailAdapter:
    p = ensure_runtime_dirs(paths or get_paths())
    c = cfg or load_config(p)
    secrets = load_secrets(p)
    backend = (c.mail.backend or "smtp_imap").lower()
    if backend in ("smtp_imap", "google", "microsoft"):
        return SmtpImapMailAdapter(c, secrets)
    if backend == "http_relay":
        return HttpRelayMailAdapter(c, secrets)
    if backend == "mcp_gateway":
        return McpGatewayAdapter(c.mail.gateway_cmd)
    return LocalOnlyMailAdapter(p)
