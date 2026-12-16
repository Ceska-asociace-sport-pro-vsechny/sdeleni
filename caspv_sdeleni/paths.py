"""Centrální správa cest uvnitř kontejneru i při lokálním spuštění."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_APP_ROOT = PACKAGE_DIR.parent


@dataclass(frozen=True)
class RuntimePaths:
    """Vyřešené cesty pro běh aplikace (vždy uvnitř kontejneru nebo CASPV_HOME)."""

    app_root: Path
    assets_dir: Path
    config_dir: Path
    data_dir: Path
    defaults_config_dir: Path
    podklady_dir: Path
    vydani_dir: Path
    backups_dir: Path
    db_path: Path
    static_dir: Path
    templates_dir: Path


def get_paths() -> RuntimePaths:
    """Vrátí kanonické cesty podle prostředí (env override pouze pro izolované testy)."""
    app_root = Path(os.environ.get("CASPV_APP_ROOT", str(DEFAULT_APP_ROOT))).resolve()
    config_dir = Path(os.environ.get("CASPV_CONFIG_DIR", str(app_root / "config"))).resolve()
    data_dir = Path(os.environ.get("CASPV_DATA_DIR", str(app_root / "data"))).resolve()
    assets_dir = Path(os.environ.get("CASPV_ASSETS_DIR", str(app_root / "assets"))).resolve()
    defaults_cfg = Path(
        os.environ.get("CASPV_DEFAULTS_CONFIG_DIR", str(app_root / "defaults" / "config"))
    ).resolve()
    if not defaults_cfg.exists():
        defaults_cfg = (DEFAULT_APP_ROOT / "config").resolve()

    return RuntimePaths(
        app_root=app_root,
        assets_dir=assets_dir,
        config_dir=config_dir,
        data_dir=data_dir,
        defaults_config_dir=defaults_cfg,
        podklady_dir=data_dir / "podklady",
        vydani_dir=data_dir / "vydani",
        backups_dir=data_dir / "backups",
        db_path=data_dir / "app.db",
        static_dir=PACKAGE_DIR / "web" / "static",
        templates_dir=PACKAGE_DIR / "web" / "templates",
    )


def ensure_runtime_dirs(paths: RuntimePaths | None = None) -> RuntimePaths:
    """Vytvoří povinné adresáře uvnitř config/ a data/."""
    p = paths or get_paths()
    for d in (p.config_dir, p.config_dir / "pravidla", p.data_dir, p.podklady_dir, p.vydani_dir, p.backups_dir):
        d.mkdir(parents=True, exist_ok=True)
    return p
