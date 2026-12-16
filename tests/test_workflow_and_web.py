"""End-to-end testy 3fázového workflow, bezpečnostních pojistek a FastAPI Web Studia."""

from __future__ import annotations

import re

from fastapi.testclient import TestClient

from caspv_sdeleni.auth import get_or_create_setup_token
from caspv_sdeleni.db import (
    accept_or_reject_staging,
    check_global_unknown_delivery,
    db_session,
    ensure_issue,
    reconcile_unknown_deliveries,
    record_stage_delivery,
    stage_ai_revision,
    update_issue_markdown,
)
from caspv_sdeleni.mail import parse_email_datetime
from caspv_sdeleni.paths import get_paths
from caspv_sdeleni.web.app import app
from caspv_sdeleni.workflow import approve_issue_revision, dispatch_stage, send_test_email_to_recipient


def _extract_csrf(html_text: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html_text)
    assert m, "CSRF token nebyl v HTML formuláři nalezen"
    return m.group(1)


def test_rfc2822_email_date_and_stage_unknown_block(isolated_env):
    dt = parse_email_datetime("Mon, 07 Dec 2026 09:15:00 +0100")
    assert dt is not None and dt.year == 2026 and dt.month == 12
    dt_iso = parse_email_datetime("2026-12-07T09:15:00Z")
    assert dt_iso is not None

    p = get_paths()
    with db_session(p.db_path) as conn:
        ensure_issue(conn, "2027_02", (p.config_dir / "vzor_sdeleni.md").read_text(encoding="utf-8"))
        # Zápis UNKNOWN ve Fázi 2 musí zablokovat globální kontrolu
        record_stage_delivery(conn, "2027_02", "vv_secretariat", "vv@example.caspv.cz", "UNKNOWN", "sha1", {})
        blk = check_global_unknown_delivery(conn)
        assert blk is not None and blk["stage"] == "vv_secretariat"

    res_blocked = dispatch_stage("2027_02", "vv_secretariat", dry_run=True, paths=p)
    assert res_blocked["ok"] is False
    assert res_blocked["status"] == "BLOCKED_UNKNOWN_DELIVERY"

    with db_session(p.db_path) as conn:
        reconcile_unknown_deliveries(conn, "2027_02", "NOT_SENT_CLEARED", "admin")
        assert check_global_unknown_delivery(conn) is None


def test_approval_invalidation_and_mandatory_test_send(isolated_env):
    p = get_paths()
    md = (p.config_dir / "vzor_sdeleni.md").read_text(encoding="utf-8")
    with db_session(p.db_path) as conn:
        ensure_issue(conn, "2027_03", md)

    # 1. Bez test-sendu a schválení musí broadcast selhat
    res1 = dispatch_stage("2027_03", "broadcast", paths=p)
    assert res1["ok"] is False
    assert res1["status"] == "BLOCKED_TEST_SEND_REQUIRED"

    # 2. Odešleme test-send a schválíme revizi
    send_test_email_to_recipient("2027_03", "editor@example.caspv.cz", paths=p)
    approve_issue_revision("2027_03", actor="predseda", paths=p)

    # 3. Úprava textu po schválení musí schválení automaticky zneplatnit
    with db_session(p.db_path) as conn:
        upd = update_issue_markdown(conn, "2027_03", md + "\nPozdní úprava.", author="editor", note="Edit po schválení")
        assert upd["approved_sha256"] is None
        assert upd["status"] == "DRAFT"

    # 4. Po novém test-sendu a schválení projde local_only broadcast čistě
    send_test_email_to_recipient("2027_03", "editor@example.caspv.cz", paths=p)
    approve_issue_revision("2027_03", actor="predseda", paths=p)
    res_ok = dispatch_stage("2027_03", "broadcast", actor="predseda", paths=p)
    assert res_ok["ok"] is True
    assert res_ok["status"] == "STAGE_COMPLETED"
    assert len(res_ok["sent_now"]) >= 1


def test_web_studio_end_to_end(isolated_env):
    p = get_paths()
    tok = get_or_create_setup_token(p)
    assert tok

    with TestClient(app) as client:
        # 1. Unauthenticated /healthz
        hz = client.get("/healthz")
        assert hz.status_code == 200
        assert hz.json() == {"status": "ok"}

        # 2. Přesměrování na /setup před inicializací
        r_root = client.get("/", follow_redirects=False)
        assert r_root.status_code == 303 and "/setup" in r_root.headers["location"]

        # 3. Dokončení /setup wizardu
        r_setup = client.post(
            "/setup",
            data={
                "setup_token": tok,
                "username": "redaktor",
                "display_name": "Jan Redaktor",
                "admin_email": "redaktor@example.caspv.cz",
                "password": "TajneSilneHeslo2026!",
                "llm_provider": "gemini",
                "llm_model": "gemini-2.5-pro",
                "llm_api_key": "",
                "mail_backend": "local_only",
                "chairman_email": "predseda@example.caspv.cz",
                "greeting": "Pohyb je život!",
                "signature_name": "Václav Šercl",
                "signature_role": "předseda ČASPV",
            },
            follow_redirects=False,
        )
        assert r_setup.status_code == 303

        # 4. Dashboard s přihlášenou cookie + extrakce CSRF
        dash = client.get("/")
        assert dash.status_code == 200
        assert "Sdělení ČASPV 2.0" in dash.text
        csrf = _extract_csrf(dash.text)

        # 5. Založení vydání a nahrání podkladu
        client.post("/vydani/nove", data={"csrf_token": csrf, "issue": "2027_04"})
        up = client.post(
            "/podklady/upload",
            data={"csrf_token": csrf},
            files=[("files", ("pozvanka.txt", "Pozvánka na seminář 12. 4. 2027.".encode("utf-8"), "text/plain"))],
        )
        assert up.status_code == 200
        assert "pozvanka.txt" in up.text

        # 6. Staging diff v editoru
        with db_session(p.db_path) as conn:
            stage_ai_revision(conn, "2027_04", "### Sdělení ČASPV\n\nNový text po AI revizi pro test.\n" + ("obsah " * 20), "Test diff", "gemini")
        ed = client.get("/vydani/2027_04")
        assert ed.status_code == 200
        assert "Návrh úpravy od AI" in ed.text

        client.post("/vydani/2027_04/staging", data={"csrf_token": csrf, "decision": "accept"})
        pdf_resp = client.get("/vydani/2027_04/soubor/pdf")
        assert pdf_resp.status_code == 200
        assert pdf_resp.headers["content-type"] == "application/pdf"

        # 7. Doctor stránka
        doc_resp = client.get("/doctor")
        assert doc_resp.status_code == 200
        assert "Diagnostika kontejneru" in doc_resp.text
