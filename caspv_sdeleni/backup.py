"""Atomické 1-souborové zálohování (SQLite VACUUM INTO + tar.gz) a obnova pro migraci kontejneru."""

from __future__ import annotations

import inspect
import shutil
import sqlite3
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from caspv_sdeleni.db import open_db
from caspv_sdeleni.paths import RuntimePaths, ensure_runtime_dirs, get_paths


def create_backup(output_path: Path | None = None, paths: RuntimePaths | None = None) -> Path:
    """Vytvoří konzistentní přenosnou zálohu (`/app/config` + čistá SQLite DB + `podklady/` + `vydani/`)."""
    p = ensure_runtime_dirs(paths or get_paths())
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    dest = output_path or (p.backups_dir / f"caspv-backup-{stamp}.tar.gz")
    dest.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="caspv-bkp-") as tmp_str:
        tmp = Path(tmp_str)
        # 1. Atomický snapshot SQLite WAL pomocí VACUUM INTO
        db_snapshot = tmp / "app.db"
        if p.db_path.exists():
            conn = open_db(p.db_path)
            try:
                conn.execute("VACUUM INTO ?", (str(db_snapshot),))
            finally:
                conn.close()
        else:
            sqlite3.connect(str(db_snapshot)).close()

        # 2. Zabalení do jediného tar.gz archivu
        with tarfile.open(dest, "w:gz") as tar:
            tar.add(db_snapshot, arcname="data/app.db")
            if p.config_dir.exists():
                tar.add(p.config_dir, arcname="config")
            if p.podklady_dir.exists():
                tar.add(p.podklady_dir, arcname="data/podklady")
            if p.vydani_dir.exists():
                tar.add(p.vydani_dir, arcname="data/vydani")
    return dest


def restore_backup(archive_path: Path, paths: RuntimePaths | None = None) -> dict[str, int]:
    """Bezpečně obnoví přenosnou zálohu do `/app/config` a `/app/data` (s ochranou proti path traversal)."""
    if not archive_path.exists():
        raise FileNotFoundError(f"Záložní archiv nenalezen: {archive_path}")
    p = ensure_runtime_dirs(paths or get_paths())

    restored_files = 0
    with tempfile.TemporaryDirectory(prefix="caspv-restore-") as tmp_str:
        tmp = Path(tmp_str)
        with tarfile.open(archive_path, "r:gz") as tar:
            supports_filter = "filter" in inspect.signature(tar.extract).parameters
            for member in tar.getmembers():
                # Tvrdá ochrana proti path traversal, symlinkům a speciálním souborům v archivu
                if member.issym() or member.islnk() or not (member.isreg() or member.isdir()):
                    continue
                rel = Path(member.name)
                if rel.is_absolute() or ".." in rel.parts:
                    raise ValueError(f"Nebezpečná cesta v archivu: {member.name}")
                if not (member.name.startswith("config/") or member.name == "config" or member.name.startswith("data/")):
                    continue
                if supports_filter:
                    tar.extract(member, path=tmp, filter="data")
                else:
                    tar.extract(member, path=tmp)

        # Obnova config/
        cfg_src = tmp / "config"
        if cfg_src.exists():
            for item in cfg_src.rglob("*"):
                if item.is_file():
                    rel = item.relative_to(cfg_src)
                    dst = p.config_dir / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(item, dst)
                    restored_files += 1

        # Odstranění případných starých WAL souborů před přepsáním app.db
        for suffix in ("-wal", "-shm"):
            wal_p = Path(str(p.db_path) + suffix)
            if wal_p.exists():
                wal_p.unlink()

        db_src = tmp / "data" / "app.db"
        if db_src.exists():
            shutil.copy2(db_src, p.db_path)
            restored_files += 1

        for sub in ("podklady", "vydani"):
            src_sub = tmp / "data" / sub
            dst_sub = p.data_dir / sub
            if src_sub.exists():
                for item in src_sub.rglob("*"):
                    if item.is_file():
                        rel = item.relative_to(src_sub)
                        dst = dst_sub / rel
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(item, dst)
                        restored_files += 1

    return {"restored_files": restored_files}
