"""Jednotné CLI rozhraní (`caspv`) pro správu kontejneru, diagnostiku, publikaci i zálohy."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from caspv_sdeleni import __version__
from caspv_sdeleni.backup import create_backup, restore_backup
from caspv_sdeleni.doctor import run_doctor


def main() -> None:
    parser = argparse.ArgumentParser(prog="caspv", description=f"Sdělení ČASPV {__version__} – Redakční studio")
    parser.add_argument("--version", action="version", version=f"caspv-sdeleni {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="Spustí webové redakční studio a plánovač")
    p_serve.add_argument("--host", default="0.0.0.0")
    p_serve.add_argument("--port", type=int, default=8080)

    p_doc = sub.add_parser("doctor", help="Diagnostika prostředí uvnitř kontejneru")
    p_doc.add_argument("--json", action="store_true", dest="as_json")

    p_tok = sub.add_parser("setup-token", help="Vypíše nebo vytvoří jednorázový instalační token / klikací URL pro /setup")
    p_tok.add_argument("--url", action="store_true", help="Vypíše celou klikací URL adresu s předvyplněným tokenem")

    p_pub = sub.add_parser("publish", help="Vygeneruje všechny 4 výstupy (PDF/UA, DOCX, Web HTML5, E-mail)")
    p_pub.add_argument("--issue", required=True, help="Vydání RRRR_MM")
    p_pub.add_argument("--approved", action="store_true")

    p_run = sub.add_parser("run", help="Spustí sběr zdrojů a přípravu vydání / posun workflow")
    p_run.add_argument("--issue", default=None, help="Vydání RRRR_MM (jinak aktuální měsíc)")
    p_run.add_argument("--stage", choices=["auto", "draft", "chairman", "vv_secretariat", "broadcast"], default="auto")
    p_run.add_argument("--dry-run", action="store_true")

    p_bkp = sub.add_parser("backup", help="Atomická záloha nebo obnova všech dat a konfigurace")
    bkp_sub = p_bkp.add_subparsers(dest="backup_action", required=True)
    p_bc = bkp_sub.add_parser("create", help="Vytvoří .tar.gz zálohu (VACUUM INTO)")
    p_bc.add_argument("--output", default=None)
    p_br = bkp_sub.add_parser("restore", help="Obnoví data a konfiguraci ze zálohy .tar.gz")
    p_br.add_argument("archive", help="Cesta k archivu .tar.gz")

    args = parser.parse_args()

    if args.command == "doctor":
        rep = run_doctor()
        if args.as_json:
            print(json.dumps(rep, ensure_ascii=False, indent=2))
        else:
            print(f"Celkový stav: {'OK' if rep['overall_ok'] else 'CHYBA'}")
            for k, v in rep["checks"].items():
                mark = "OK" if v.get("ok") else "FAIL"
                print(f"  [{mark}] {k}: {json.dumps(v, ensure_ascii=False)}")
        sys.exit(0 if rep["overall_ok"] else 1)

    if args.command == "setup-token":
        from caspv_sdeleni.auth import get_or_create_setup_token, get_setup_url

        if args.url:
            url = get_setup_url()
            print(url if url else "Aplikace je již inicializována (účet správce existuje).")
        else:
            tok = get_or_create_setup_token()
            print(tok if tok else "Aplikace je již inicializována (účet správce existuje).")
        sys.exit(0)

    if args.command == "serve":
        import uvicorn

        # Striktně 1 worker kvůli SQLite WAL zápisům a jednotnému APScheduler 3.x
        uvicorn.run("caspv_sdeleni.web.app:app", host=args.host, port=args.port, workers=1)
        sys.exit(0)

    if args.command == "publish":
        from caspv_sdeleni.publisher import publish_issue_from_db_or_sample

        res = publish_issue_from_db_or_sample(args.issue, approved=args.approved)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        sys.exit(0)

    if args.command == "run":
        from caspv_sdeleni.workflow import run_scheduled_or_manual

        res = run_scheduled_or_manual(issue=args.issue, stage=args.stage, dry_run=args.dry_run)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        sys.exit(0 if res.get("ok", True) else 2)

    if args.command == "backup":
        if args.backup_action == "create":
            out = Path(args.output) if args.output else None
            archive = create_backup(output_path=out)
            print(json.dumps({"status": "BACKUP_CREATED", "path": str(archive), "bytes": archive.stat().st_size}, ensure_ascii=False))
            sys.exit(0)
        if args.backup_action == "restore":
            stats = restore_backup(Path(args.archive))
            print(json.dumps({"status": "BACKUP_RESTORED", **stats}, ensure_ascii=False))
            sys.exit(0)


if __name__ == "__main__":
    main()
