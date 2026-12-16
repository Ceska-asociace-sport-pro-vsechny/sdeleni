"""Společné izolované prostředí testů pro Sdělení ČASPV 2.0."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest


STUDIO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Vytvoří izolovaný `/app` kořen se zkopírovaným config/ a assets/."""
    app_root = tmp_path / "app"
    cfg_dir = app_root / "config"
    data_dir = app_root / "data"
    assets_dir = app_root / "assets"
    shutil.copytree(
        STUDIO_ROOT / "config",
        cfg_dir,
        ignore=shutil.ignore_patterns(".master.key", "secrets.enc", "adresy_rozesilky.csv", "*.bak"),
    )
    # Unit testy běží bezpečně offline v local_only režimu, přestože výchozí produkční config používá smtp_imap
    cfg_yaml = cfg_dir / "config.yaml"
    if cfg_yaml.exists():
        cfg_yaml.write_text(
            cfg_yaml.read_text(encoding="utf-8").replace('backend: "smtp_imap"', 'backend: "local_only"'),
            encoding="utf-8",
        )
    shutil.copytree(STUDIO_ROOT / "assets", assets_dir)
    (data_dir / "podklady").mkdir(parents=True, exist_ok=True)
    (data_dir / "vydani").mkdir(parents=True, exist_ok=True)
    (data_dir / "backups").mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CASPV_APP_ROOT", str(app_root))
    monkeypatch.setenv("CASPV_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("CASPV_DATA_DIR", str(data_dir))
    monkeypatch.setenv("CASPV_ASSETS_DIR", str(assets_dir))
    monkeypatch.setenv("CASPV_DEFAULTS_CONFIG_DIR", str(STUDIO_ROOT / "config"))
    monkeypatch.setenv("APP_MASTER_KEY", "test-master-key-caspv-2026-very-secret")
    monkeypatch.setenv("APP_SECRET_KEY", "test-session-secret-caspv-2026")
    return app_root
