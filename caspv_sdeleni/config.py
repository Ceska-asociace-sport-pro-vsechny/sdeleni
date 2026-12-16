"""Správa YAML konfigurace, zdrojů webů a šifrovaných tajemství uvnitř kontejneru."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
from pathlib import Path
from typing import Any

import yaml
from cryptography.fernet import Fernet, InvalidToken
from pydantic import BaseModel, Field

from caspv_sdeleni.paths import RuntimePaths, ensure_runtime_dirs, get_paths


class OrganizationConfig(BaseModel):
    name: str = "Česká asociace Sport pro všechny, z.s."
    short_name: str = "ČASPV"
    address: str = "Ohradské náměstí 1628/7, 155 00 Praha 5 – Stodůlky"
    ico: str = "00551368"
    web_url: str = "https://www.caspv.cz/"
    archiv_url: str = "https://www.caspv.cz/cz/caspv/dokumenty/sdeleni-caspv/"
    secretariat_email: str = "sekretariat@caspv.cz"


class EditorialConfig(BaseModel):
    greeting: str = "Pohyb je život!"
    signature_name: str = "Václav Šercl"
    signature_role: str = "předseda ČASPV"
    chairman_email: str = "spravce@example.caspv.cz"
    from_address: str = "sdeleni@example.caspv.cz"
    approval_keywords: list[str] = Field(
        default_factory=lambda: [
            "schvaluji",
            "bez připomínek",
            "bez pripominek",
            "souhlasím",
            "souhlasim",
            "může odejít",
            "muze odejit",
            "ok, odeslat",
            "v pořádku",
            "v poradku",
        ]
    )
    feedback_subject_keywords: list[str] = Field(
        default_factory=lambda: [
            "sdělení",
            "sdeleni",
            "připomínky",
            "pripominky",
            "návrh",
            "navrh",
            "caspv",
        ]
    )


class WorkflowConfig(BaseModel):
    phase1_review_window_hours: int = 24
    phase2_review_window_hours: int = 24
    allow_timeout_fallback: bool = True
    pacing_delay_sec: float = 1.5
    require_test_send_before_broadcast: bool = True
    podklady_retention_days: int = 366


class ScheduleConfig(BaseModel):
    enabled: bool = True
    mode: str = "1st_monday_week"
    hour: int = 6
    minute: int = 15
    timezone: str = "Europe/Prague"


class PdfConfig(BaseModel):
    variant: str = "pdf/ua-1"
    font_family: str = "Liberation Sans"
    primary_color: str = "#151E68"
    accent_color: str = "#175B87"
    min_pages: int = 2
    max_pages: int = 24


class LlmConfig(BaseModel):
    provider: str = "gemini"
    model: str = "gemini-4-hydrogen"
    base_url: str = ""
    timeout_sec: int = 180
    monthly_budget_usd: int = 15


class MailConfig(BaseModel):
    backend: str = "smtp_imap"
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_use_tls: bool = True
    smtp_user: str = ""
    imap_host: str = ""
    imap_port: int = 993
    imap_user: str = ""
    http_relay_provider: str = ""
    boldem_enabled: bool = False
    boldem_list_id: str = ""
    gateway_cmd: str = ""


class AppConfig(BaseModel):
    schema_version: str = Field(default="caspv.sdeleni.studio.v2", alias="schema")
    organization: OrganizationConfig = Field(default_factory=OrganizationConfig)
    editorial: EditorialConfig = Field(default_factory=EditorialConfig)
    workflow: WorkflowConfig = Field(default_factory=WorkflowConfig)
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)
    pdf: PdfConfig = Field(default_factory=PdfConfig)
    llm: LlmConfig = Field(default_factory=LlmConfig)
    mail: MailConfig = Field(default_factory=MailConfig)

    model_config = {"populate_by_name": True}


class WebSourceItem(BaseModel):
    category: str
    key: str
    url: str


class WebSourcesConfig(BaseModel):
    schema_version: str = Field(default="caspv.sdeleni.sources.v2", alias="schema")
    sources: list[WebSourceItem] = Field(default_factory=list)
    allowed_domains: list[str] = Field(default_factory=list)

    model_config = {"populate_by_name": True}


def seed_config_if_empty(paths: RuntimePaths | None = None) -> RuntimePaths:
    """Zkopíruje výchozí konfiguraci do prázdného `/app/config` při 1. spuštění kontejneru."""
    p = ensure_runtime_dirs(paths)
    defaults = p.defaults_config_dir
    if defaults.exists() and defaults.resolve() != p.config_dir.resolve():
        for name in ("config.yaml", "zdroje_webu.yaml", "adresy_rozesilky.example.csv", "vzor_sdeleni.md"):
            src = defaults / name
            dst = p.config_dir / name
            if src.exists() and not dst.exists():
                shutil.copy2(src, dst)
        rules_src = defaults / "pravidla"
        rules_dst = p.config_dir / "pravidla"
        if rules_src.exists():
            rules_dst.mkdir(parents=True, exist_ok=True)
            for item in rules_src.iterdir():
                if item.is_file() and not (rules_dst / item.name).exists():
                    shutil.copy2(item, rules_dst / item.name)
    # Pokud ještě neexistuje živý adresář, vytvoř kopii vzorového
    live_csv = p.config_dir / "adresy_rozesilky.csv"
    example_csv = p.config_dir / "adresy_rozesilky.example.csv"
    if not live_csv.exists() and example_csv.exists():
        shutil.copy2(example_csv, live_csv)
    return p


def _derive_fernet_key(raw_key: str) -> bytes:
    raw = raw_key.strip().encode("utf-8")
    try:
        decoded = base64.urlsafe_b64decode(raw)
        if len(decoded) == 32:
            return raw
    except Exception:
        pass
    digest = hashlib.sha256(raw).digest()
    return base64.urlsafe_b64encode(digest)


def get_or_create_master_key(paths: RuntimePaths | None = None) -> bytes:
    """Načte `APP_MASTER_KEY` z env nebo vytvoří interní `/app/config/.master.key`."""
    p = ensure_runtime_dirs(paths)
    env_key = os.environ.get("APP_MASTER_KEY", "").strip()
    if env_key:
        return _derive_fernet_key(env_key)
    key_file = p.config_dir / ".master.key"
    if key_file.exists():
        content = key_file.read_text(encoding="utf-8").strip()
        if content:
            return _derive_fernet_key(content)
    generated = Fernet.generate_key()
    fd = os.open(str(key_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(generated.decode("ascii"))
    return generated


def get_or_create_session_secret(paths: RuntimePaths | None = None) -> str:
    p = ensure_runtime_dirs(paths)
    env_sec = os.environ.get("APP_SECRET_KEY", "").strip()
    if env_sec:
        return env_sec
    secrets = load_secrets(p)
    if secrets.get("app_secret_key"):
        return str(secrets["app_secret_key"])
    token = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")
    secrets["app_secret_key"] = token
    save_secrets(secrets, p)
    return token


def load_secrets(paths: RuntimePaths | None = None) -> dict[str, str]:
    """Načte tajemství ze zašifrovaného `secrets.enc` a doplní případné env proměnné."""
    p = ensure_runtime_dirs(paths)
    enc_path = p.config_dir / "secrets.enc"
    data: dict[str, str] = {}
    if enc_path.exists():
        fernet = Fernet(get_or_create_master_key(p))
        try:
            plain = fernet.decrypt(enc_path.read_bytes())
            loaded = json.loads(plain.decode("utf-8"))
            if isinstance(loaded, dict):
                data = {str(k): str(v) for k, v in loaded.items() if v is not None}
        except InvalidToken:
            raise RuntimeError("Nelze dešifrovat config/secrets.enc – neodpovídá APP_MASTER_KEY nebo .master.key.")

    # Env override pro bezobslužnou AI instalaci přes .env
    env_map = {
        "llm_api_key": "LLM_API_KEY",
        "smtp_password": "SMTP_PASSWORD",
        "imap_password": "IMAP_PASSWORD",
        "boldem_client_id": "BOLDEM_CLIENT_ID",
        "boldem_client_secret": "BOLDEM_CLIENT_SECRET",
        "http_relay_api_key": "HTTP_RELAY_API_KEY",
    }
    for sec_key, env_name in env_map.items():
        val = os.environ.get(env_name, "").strip()
        if val and not data.get(sec_key):
            data[sec_key] = val
    return data


def save_secrets(updates: dict[str, str], paths: RuntimePaths | None = None) -> None:
    """Bezpečně uloží tajemství do `/app/config/secrets.enc` (Fernet AES-128-CBC + HMAC)."""
    p = ensure_runtime_dirs(paths)
    existing: dict[str, str] = {}
    enc_path = p.config_dir / "secrets.enc"
    fernet = Fernet(get_or_create_master_key(p))
    if enc_path.exists():
        try:
            loaded = json.loads(fernet.decrypt(enc_path.read_bytes()).decode("utf-8"))
            if isinstance(loaded, dict):
                existing = {str(k): str(v) for k, v in loaded.items() if v is not None}
        except InvalidToken:
            pass
    for k, v in updates.items():
        if v == "":
            continue
        existing[str(k)] = str(v)
    token = fernet.encrypt(json.dumps(existing, ensure_ascii=False).encode("utf-8"))
    fd = os.open(str(enc_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(token)


def delete_secret(key: str, paths: RuntimePaths | None = None) -> None:
    """Odstraní konkrétní klíč ze zašifrovaného `/app/config/secrets.enc`."""
    p = ensure_runtime_dirs(paths)
    enc_path = p.config_dir / "secrets.enc"
    if not enc_path.exists():
        return
    fernet = Fernet(get_or_create_master_key(p))
    try:
        loaded = json.loads(fernet.decrypt(enc_path.read_bytes()).decode("utf-8"))
        if not isinstance(loaded, dict):
            return
    except InvalidToken:
        return
    if key not in loaded:
        return
    loaded.pop(key, None)
    token = fernet.encrypt(json.dumps(loaded, ensure_ascii=False).encode("utf-8"))
    fd = os.open(str(enc_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(token)


def load_config(paths: RuntimePaths | None = None) -> AppConfig:
    """Načte `config.yaml` s volitelným překrytím z proměnných prostředí."""
    p = seed_config_if_empty(paths)
    cfg_path = p.config_dir / "config.yaml"
    raw: dict[str, Any] = {}
    if cfg_path.exists():
        loaded = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            raw = loaded
    cfg = AppConfig.model_validate(raw)

    # Env overrides pro rychlý bezobslužný start
    if os.environ.get("LLM_PROVIDER", "").strip():
        cfg.llm.provider = os.environ["LLM_PROVIDER"].strip().lower()
    if os.environ.get("LLM_MODEL", "").strip():
        cfg.llm.model = os.environ["LLM_MODEL"].strip()
    if os.environ.get("MAIL_BACKEND", "").strip():
        cfg.mail.backend = os.environ["MAIL_BACKEND"].strip().lower()
    if os.environ.get("SMTP_HOST", "").strip():
        cfg.mail.smtp_host = os.environ["SMTP_HOST"].strip()
    if os.environ.get("SMTP_PORT", "").strip():
        cfg.mail.smtp_port = int(os.environ["SMTP_PORT"].strip())
    if os.environ.get("SMTP_USER", "").strip():
        cfg.mail.smtp_user = os.environ["SMTP_USER"].strip()
    if os.environ.get("IMAP_HOST", "").strip():
        cfg.mail.imap_host = os.environ["IMAP_HOST"].strip()
    if os.environ.get("IMAP_PORT", "").strip():
        cfg.mail.imap_port = int(os.environ["IMAP_PORT"].strip())
    if os.environ.get("IMAP_USER", "").strip():
        cfg.mail.imap_user = os.environ["IMAP_USER"].strip()
    if os.environ.get("HTTP_RELAY_PROVIDER", "").strip():
        cfg.mail.http_relay_provider = os.environ["HTTP_RELAY_PROVIDER"].strip().lower()
    if os.environ.get("CASPV_GATEWAY_CMD", "").strip():
        cfg.mail.gateway_cmd = os.environ["CASPV_GATEWAY_CMD"].strip()
    return cfg


def save_config(cfg: AppConfig, paths: RuntimePaths | None = None) -> None:
    p = ensure_runtime_dirs(paths)
    payload = cfg.model_dump(by_alias=True)
    (p.config_dir / "config.yaml").write_text(
        yaml.safe_dump(payload, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )


def load_web_sources(paths: RuntimePaths | None = None) -> WebSourcesConfig:
    p = seed_config_if_empty(paths)
    src_path = p.config_dir / "zdroje_webu.yaml"
    if not src_path.exists():
        return WebSourcesConfig()
    loaded = yaml.safe_load(src_path.read_text(encoding="utf-8")) or {}
    return WebSourcesConfig.model_validate(loaded)


def save_web_sources(src_cfg: WebSourcesConfig, paths: RuntimePaths | None = None) -> None:
    p = ensure_runtime_dirs(paths)
    payload = src_cfg.model_dump(by_alias=True)
    (p.config_dir / "zdroje_webu.yaml").write_text(
        yaml.safe_dump(payload, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )


def load_rules_bundle(paths: RuntimePaths | None = None) -> str:
    """Načte redakční pravidla a prompty z `config/pravidla/`."""
    p = seed_config_if_empty(paths)
    rules_dir = p.config_dir / "pravidla"
    parts: list[str] = []
    for name in ("Prompt_Sdeleni_CASPV_LLM.txt", "Pravidla_tonu_a_redakce.txt", "Pravidla_krajskych_prehledu.txt"):
        fpath = rules_dir / name
        if fpath.exists():
            parts.append(fpath.read_text(encoding="utf-8"))
    return "\n\n---\n\n".join(parts)
