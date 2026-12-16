"""End-to-end testy 3fázového workflow, bezpečnostních pojistek a FastAPI Web Studia."""

from __future__ import annotations

import re

from fastapi.testclient import TestClient

from caspv_sdeleni import __version__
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

    assert __version__ == "3.4"

    with TestClient(app) as client:
        # 1. Unauthenticated /healthz
        hz = client.get("/healthz")
        assert hz.status_code == 200
        assert hz.json() == {"status": "ok", "version": __version__}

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
        assert f"Sdělení ČASPV {__version__}" in dash.text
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
        assert "ai-quick-prompt-btn" in ed.text and "ai-chat-form" in ed.text
        assert '/vydani/2027_04/ai-uprava' not in ed.text
        assert "Zkrátit (Smart Brevity)" in ed.text and "Zkraťit" not in ed.text

        client.post("/vydani/2027_04/staging", data={"csrf_token": csrf, "decision": "accept"})
        pdf_resp = client.get("/vydani/2027_04/soubor/pdf")
        assert pdf_resp.status_code == 200
        assert pdf_resp.headers["content-type"] == "application/pdf"

        # 7. Doctor stránka
        doc_resp = client.get("/doctor")
        assert doc_resp.status_code == 200
        assert "Diagnostika kontejneru" in doc_resp.text


def test_nist_onboarding_email_login_invites_and_magic_link(isolated_env):
    p = get_paths()
    tok = get_or_create_setup_token(p)
    assert tok

    with TestClient(app) as client:
        # 1. Za veřejnou proxy (X-Forwarded-For) musí /setup vyžadovat platný token
        pub_get = client.get("/setup", headers={"X-Forwarded-For": "203.0.113.10"})
        assert pub_get.status_code == 200
        assert 'name="setup_token"' in pub_get.text

        pub_bad = client.post(
            "/setup",
            headers={"X-Forwarded-For": "203.0.113.10"},
            data={
                "setup_token": "spatny-token",
                "display_name": "Správce",
                "admin_email": "spravce@example.org",
                "password": "sokol-beh-hora-louka-42",
                "chairman_email": "predseda@example.org",
                "greeting": "Pohyb je život!",
                "signature_name": "Václav Šercl",
                "signature_role": "předseda ČASPV",
            },
            follow_redirects=False,
        )
        assert pub_bad.status_code == 303 and "err=" in pub_bad.headers["location"]

        # 2. V soukromé síti (bez proxy hlaviček) nesmí být vyžadován token a kontroluje se NIST min. 12 znaků
        priv_get = client.get("/setup")
        assert priv_get.status_code == 200
        assert "Soukromá síť ověřena" in priv_get.text

        weak_pw = client.post(
            "/setup",
            data={
                "display_name": "Správce",
                "admin_email": "spravce@example.org",
                "password": "kratke",
                "chairman_email": "predseda@example.org",
                "greeting": "Pohyb je život!",
                "signature_name": "Václav Šercl",
                "signature_role": "předseda ČASPV",
            },
            follow_redirects=False,
        )
        assert weak_pw.status_code == 303 and "12" in weak_pw.headers["location"]

        # 3. Úspěšný privátní setup bez ručního tokenu (login = e-mail, 1. vlna automaticky = e-mail správce)
        ok_setup = client.post(
            "/setup",
            data={
                "display_name": "Hlavní Správce",
                "admin_email": "spravce@example.org",
                "password": "sokol-beh-hora-louka-42",
                "mail_backend": "local_only",
                "greeting": "Pohyb je život!",
                "signature_name": "Václav Šercl",
                "signature_role": "předseda ČASPV",
            },
            follow_redirects=False,
        )
        assert ok_setup.status_code == 303 and "/?ok=" in ok_setup.headers["location"]

        from caspv_sdeleni.config import load_config
        from caspv_sdeleni.workflow import load_recipients_csv

        assert load_config(p).editorial.chairman_email == "spravce@example.org"
        assert load_recipients_csv(p)["chairman"][0]["email"] == "spravce@example.org"

        # Přihlašovací e-mail se zobrazuje v odhlašovacím tlačítku
        nast = client.get("/nastaveni")
        assert nast.status_code == 200
        assert "spravce@example.org" in nast.text
        csrf = _extract_csrf(nast.text)

        # Pozdější změna příjemce 1. vlny v Nastavení propíše i výchozí řádek v adresáři
        upd_p1 = client.post(
            "/nastaveni",
            data={
                "csrf_token": csrf,
                "greeting": "Pohyb je život!",
                "signature_name": "Václav Šercl",
                "signature_role": "předseda ČASPV",
                "chairman_email": "kontrolor@example.org",
                "from_address": "sdeleni@example.caspv.cz",
                "llm_provider": "gemini",
                "llm_model": "gemini-4-hydrogen",
                "monthly_budget_usd": "15",
                "mail_backend": "local_only",
            },
            follow_redirects=False,
        )
        assert upd_p1.status_code == 303 and "ok=" in upd_p1.headers["location"]
        assert load_config(p).editorial.chairman_email == "kontrolor@example.org"
        assert load_recipients_csv(p)["chairman"][0]["email"] == "kontrolor@example.org"

        # 4. Změna vlastního hesla a ochrana proti deaktivaci posledního správce
        ch_pw = client.post(
            "/nastaveni/heslo",
            data={
                "csrf_token": csrf,
                "new_password": "nove-tajne-heslo-les-99",
                "new_password_confirm": "nove-tajne-heslo-les-99",
            },
            follow_redirects=False,
        )
        assert ch_pw.status_code == 303 and "ok=" in ch_pw.headers["location"]

        # Odhlášení a přihlášení novým heslem přes e-mail
        client.post("/logout", data={"csrf_token": csrf})
        bad_login = client.post("/login", data={"email": "spravce@example.org", "password": "sokol-beh-hora-louka-42"}, follow_redirects=False)
        assert bad_login.status_code == 303 and "err=" in bad_login.headers["location"]
        good_login = client.post("/login", data={"email": "spravce@example.org", "password": "nove-tajne-heslo-les-99"}, follow_redirects=False)
        assert good_login.status_code == 303 and good_login.headers["location"] == "/"

        # 5. Pozvánka nového redaktora pouze přes e-mail (heslo se nikdy neposílá!)
        csrf2 = _extract_csrf(client.get("/nastaveni").text)
        inv_resp = client.post(
            "/nastaveni/uzivatele/pozvat",
            data={
                "csrf_token": csrf2,
                "email": "novy.redaktor@example.org",
                "display_name": "Nový Redaktor",
                "role": "editor",
            },
        )
        assert inv_resp.status_code == 200
        m_inv = re.search(r"(/aktivace\?token=[^\"&<>\s]+)", inv_resp.text)
        assert m_inv, "Aktivační odkaz nebyl nalezen na stránce pozvánky"
        invite_path = m_inv.group(1)

        # Ověříme v outboxu, že e-mail obsahuje odkaz, nikoli heslo
        outbox_files = list((p.vydani_dir / "system" / "outbox").glob("*.json"))
        assert outbox_files
        assert "/aktivace?token=" in outbox_files[-1].read_text(encoding="utf-8")

        # Odhlásíme správce a otestujeme aktivaci novým člověkem
        client.post("/logout", data={"csrf_token": csrf2})
        # Opakovaný GET (antivirový skener) nesmí token spotřebovat
        assert client.get(invite_path).status_code == 200
        g_inv2 = client.get(invite_path)
        assert g_inv2.status_code == 200 and "novy.redaktor@example.org" in g_inv2.text
        tok_val = invite_path.split("token=", 1)[1]

        # Slabé heslo nesmí spotřebovat aktivační token
        weak_act = client.post(
            "/aktivace",
            data={"token": tok_val, "display_name": "Nový Redaktor", "password": "slabe"},
            follow_redirects=False,
        )
        assert weak_act.status_code == 303 and "/aktivace" in weak_act.headers["location"]

        # Silné heslo aktivuje účet a přihlásí nového uživatele
        ok_act = client.post(
            "/aktivace",
            data={"token": tok_val, "display_name": "Nový Redaktor", "password": "novy-editor-slunce-55"},
            follow_redirects=False,
        )
        assert ok_act.status_code == 303 and "/?ok=" in ok_act.headers["location"]

        # Druhé použití stejného invite tokenu už musí selhat
        reused = client.post(
            "/aktivace",
            data={"token": tok_val, "display_name": "Útočník", "password": "utocnik-heslo-1234"},
            follow_redirects=False,
        )
        assert reused.status_code == 303 and "/login?err=" in reused.headers["location"]

        # 6. Magic link pro zapomenuté heslo (opět ochrana GET proti skenerům + jednorázovost POST)
        client.post("/logout", data={"csrf_token": _extract_csrf(client.get("/").text)})
        req_magic = client.post("/login/odkaz", data={"email": "novy.redaktor@example.org"}, follow_redirects=False)
        assert req_magic.status_code == 303 and "ok=" in req_magic.headers["location"]

        outbox_files = sorted((p.vydani_dir / "system" / "outbox").glob("*.json"))
        magic_mail = outbox_files[-1].read_text(encoding="utf-8")
        m_mag = re.search(r"(/prihlaseni-odkazem\?token=[A-Za-z0-9_~.%-]+)", magic_mail)
        assert m_mag, f"Magic link v e-mailu nenalezen: {magic_mail}"
        magic_path = m_mag.group(1)
        magic_tok = magic_path.split("token=", 1)[1]

        # GET stránka jen potvrdí tlačítkem (antivirový skener nesmí přihlásit ani spálit token)
        assert client.get(magic_path).status_code == 200
        assert client.get(magic_path).status_code == 200
        assert client.get("/", follow_redirects=False).status_code == 303  # ještě nepřihlášen

        # POST přihlásí a druhé použití selže
        ok_mag = client.post("/prihlaseni-odkazem", data={"token": magic_tok}, follow_redirects=False)
        assert ok_mag.status_code == 303 and "/?ok=" in ok_mag.headers["location"]
        assert client.get("/").status_code == 200

        reused_mag = client.post("/prihlaseni-odkazem", data={"token": magic_tok}, follow_redirects=False)
        assert reused_mag.status_code == 303 and "err=" in reused_mag.headers["location"]


def test_ai_catalog_and_mail_presets(isolated_env):
    from caspv_sdeleni.config import AppConfig
    from caspv_sdeleni.llm import LLM_PROVIDER_CATALOG
    from caspv_sdeleni.mail import SmtpImapMailAdapter, build_mail_adapter

    assert set(LLM_PROVIDER_CATALOG.keys()) == {"gemini", "openai", "anthropic"}
    gem_ids = [m["id"] for m in LLM_PROVIDER_CATALOG["gemini"]]
    oai_ids = [m["id"] for m in LLM_PROVIDER_CATALOG["openai"]]
    ant_ids = [m["id"] for m in LLM_PROVIDER_CATALOG["anthropic"]]
    assert gem_ids[0] == "gemini-4-hydrogen" and "gemini-2.5-pro" not in gem_ids
    assert oai_ids[0] == "gpt-6.2-sol"
    assert ant_ids[0] == "claude-sonnet-5-5"

    g_cfg = AppConfig()
    g_cfg.mail.backend = "google"
    g_cfg.mail.smtp_user = "spolek@gmail.com"
    g_adapter = build_mail_adapter(cfg=g_cfg, paths=get_paths())
    assert isinstance(g_adapter, SmtpImapMailAdapter)
    assert g_adapter.cfg.mail.smtp_host == "smtp.gmail.com"
    assert g_adapter.cfg.mail.smtp_port == 587
    assert g_adapter.cfg.mail.imap_host == "imap.gmail.com"
    assert g_adapter.cfg.mail.imap_port == 993

    m_cfg = AppConfig()
    m_cfg.mail.backend = "microsoft"
    m_cfg.mail.smtp_user = "spolek@outlook.cz"
    m_adapter = build_mail_adapter(cfg=m_cfg, paths=get_paths())
    assert isinstance(m_adapter, SmtpImapMailAdapter)
    assert m_adapter.cfg.mail.smtp_host == "smtp.office365.com"
    assert m_adapter.cfg.mail.imap_host == "outlook.office365.com"

    with TestClient(app) as client:
        s_html = client.get("/setup").text
        for prov in ("gemini", "openai", "anthropic"):
            assert f'value="{prov}"' in s_html
        assert "openrouter" not in s_html and "ollama" not in s_html
        for m_opt in ("smtp_imap", "google", "microsoft"):
            assert f'value="{m_opt}"' in s_html
        assert "http_relay" not in s_html
        assert "llm-catalog-json" in s_html

        m_oai = client.post("/api/llm/models", data={"provider": "openai"})
        assert m_oai.status_code == 200
        assert any(m["id"] == "gpt-6.2-sol" for m in m_oai.json()["models"])
        m_ant = client.post("/api/llm/models", data={"provider": "anthropic"})
        assert m_ant.status_code == 200
        assert any(m["id"] == "claude-sonnet-5-5" for m in m_ant.json()["models"])


def test_watched_sources_page_and_two_roles(isolated_env):
    from caspv_sdeleni.config import load_web_sources

    p = get_paths()
    with TestClient(app) as client:
        ok_setup = client.post(
            "/setup",
            data={
                "display_name": "Hlavní Správce",
                "admin_email": "spravce@example.org",
                "password": "sokol-beh-hora-louka-42",
                "mail_backend": "local_only",
                "greeting": "Pohyb je život!",
                "signature_name": "Václav Šercl",
                "signature_role": "předseda ČASPV",
            },
            follow_redirects=False,
        )
        assert ok_setup.status_code == 303 and "/?ok=" in ok_setup.headers["location"]

        nast = client.get("/nastaveni")
        assert nast.status_code == 200
        assert 'value="editor"' in nast.text and 'value="admin"' in nast.text
        assert 'value="chairman"' not in nast.text and "Předseda (chairman)" not in nast.text
        csrf = _extract_csrf(nast.text)

        # Podvržená role "chairman" se musí bezpečně normalizovat na "editor"
        inv = client.post(
            "/nastaveni/uzivatele/pozvat",
            data={
                "csrf_token": csrf,
                "email": "novy.clen@example.org",
                "display_name": "Nový Člen",
                "role": "chairman",
            },
        )
        assert inv.status_code == 200
        with db_session(p.db_path) as conn:
            tok_row = conn.execute(
                "SELECT role FROM auth_tokens WHERE email = ? ORDER BY id DESC LIMIT 1",
                ("novy.clen@example.org",),
            ).fetchone()
            assert tok_row is not None and tok_row["role"] == "editor"

        # Samostatná stránka Sledované zdroje (/zdroje)
        z_page = client.get("/zdroje")
        assert z_page.status_code == 200
        assert "https://www.caspv.cz/" in z_page.text
        assert len(load_web_sources(p).sources) == 74
        csrf_z = _extract_csrf(z_page.text)

        # SSRF ochrana zablokuje interní loopback URL
        ssrf_add = client.post(
            "/zdroje/pridat",
            data={"csrf_token": csrf_z, "url": "http://127.0.0.1:8080/tajne", "category": "vlastni", "key": ""},
            follow_redirects=False,
        )
        assert ssrf_add.status_code == 303 and "err=" in ssrf_add.headers["location"]
        assert len(load_web_sources(p).sources) == 74

        # Přidání platného webu bez schématu -> https://, unikátní klíč a auto-doplnění allowed_domains
        ok_add = client.post(
            "/zdroje/pridat",
            data={"csrf_token": csrf_z, "url": "www.test-spolek.cz/akce", "category": "vlastni", "key": ""},
            follow_redirects=False,
        )
        assert ok_add.status_code == 303 and "ok=" in ok_add.headers["location"]
        src_cfg = load_web_sources(p)
        assert len(src_cfg.sources) == 75
        added = src_cfg.sources[-1]
        assert added.url == "https://www.test-spolek.cz/akce"
        assert added.category == "vlastni"
        assert "test-spolek.cz" in src_cfg.allowed_domains

        # Duplicitní URL se odmítne
        dup_add = client.post(
            "/zdroje/pridat",
            data={"csrf_token": csrf_z, "url": "https://www.test-spolek.cz/akce/", "category": "vlastni", "key": ""},
            follow_redirects=False,
        )
        assert dup_add.status_code == 303 and "err=" in dup_add.headers["location"]
        assert len(load_web_sources(p).sources) == 75

        # Odebrání přidaného zdroje vrátí počet zpět na 74
        ok_del = client.post(
            "/zdroje/odebrat",
            data={"csrf_token": csrf_z, "key": added.key, "url": added.url},
            follow_redirects=False,
        )
        assert ok_del.status_code == 303 and "ok=" in ok_del.headers["location"]
        assert len(load_web_sources(p).sources) == 74


def test_editor_compiled_by_and_setup_url_token_paste(isolated_env):
    from pathlib import Path
    from caspv_sdeleni.auth import verify_setup_token

    p = get_paths()
    tok = get_or_create_setup_token(p)
    assert tok
    assert verify_setup_token(f"https://example.org/setup?token={tok}", p) is True

    with TestClient(app) as client:
        ok_setup = client.post(
            "/setup",
            headers={"X-Forwarded-For": "203.0.113.10"},
            data={
                "setup_token": f"https://example.org/setup?token={tok}",
                "display_name": "Jan Redaktor",
                "admin_email": "jan@example.org",
                "password": "sokol-beh-hora-louka-42",
                "mail_backend": "local_only",
                "greeting": "Pohyb je život!",
                "signature_name": "Václav Šercl",
                "signature_role": "předseda ČASPV",
            },
            follow_redirects=False,
        )
        assert ok_setup.status_code == 303 and "/?ok=" in ok_setup.headers["location"]

        ed = client.get("/vydani/2027_06")
        assert ed.status_code == 200
        assert 'name="compiled_by"' in ed.text
        csrf = _extract_csrf(ed.text)

        md = (p.config_dir / "vzor_sdeleni.md").read_text(encoding="utf-8")
        save_r = client.post(
            "/vydani/2027_06/ulozit",
            data={"csrf_token": csrf, "markdown": md, "compiled_by": "Jan Redaktor"},
            follow_redirects=False,
        )
        assert save_r.status_code == 303 and "ok=" in save_r.headers["location"]
        with db_session(p.db_path) as conn:
            row = ensure_issue(conn, "2027_06")
            assert row["compiled_by"] == "Jan Redaktor"
        web_html = (p.vydani_dir / "2027_06" / "Web_Sdeleni_CASPV_2027_06.html").read_text(encoding="utf-8")
        assert "Jan Redaktor" in web_html


def test_zip_upload_unpacks_and_blocks_zip_slip(isolated_env):
    import io
    import zipfile
    from caspv_sdeleni.harvester import extract_bytes_text

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("kraj_praha/pozvanka.txt", "Pozvánka na krajskou soutěž v Praze dne 14. 5. 2027.")
        zf.writestr("__MACOSX/._pozvanka.txt", b"junk")
        zf.writestr("malware.exe", b"MZ")
        zf.writestr("../../unik.txt", "utok mimo slozku")
    zip_bytes = buf.getvalue()

    txt_from_zip, z_warns = extract_bytes_text("balicek.zip", zip_bytes)
    assert "Pozvánka na krajskou soutěž v Praze" in txt_from_zip
    assert not any("Nepodporovaná přípona souboru: .zip" in w for w in z_warns)

    p = get_paths()
    with TestClient(app) as client:
        client.post(
            "/setup",
            data={
                "display_name": "Správce",
                "admin_email": "spravce@example.org",
                "password": "sokol-beh-hora-louka-42",
                "mail_backend": "local_only",
                "greeting": "Pohyb je život!",
                "signature_name": "Václav Šercl",
                "signature_role": "předseda ČASPV",
            },
            follow_redirects=False,
        )
        pod = client.get("/podklady")
        assert pod.status_code == 200
        assert ".zip" in pod.text
        csrf = _extract_csrf(pod.text)

        up = client.post(
            "/podklady/upload",
            data={"csrf_token": csrf},
            files=[("files", ("balicek.zip", zip_bytes, "application/zip"))],
        )
        assert up.status_code == 200
        assert "kraj_praha__pozvanka.txt" in up.text
        assert (p.podklady_dir / "kraj_praha__pozvanka.txt").exists()
        assert "Pozvánka na krajskou soutěž v Praze" in (p.podklady_dir / "kraj_praha__pozvanka.txt").read_text(encoding="utf-8")
        assert not (p.podklady_dir / "malware.exe").exists()
        assert not any("._pozvanka" in f.name for f in p.podklady_dir.iterdir())
        assert not (p.app_root / "unik.txt").exists()
        assert not (p.app_root.parent / "unik.txt").exists()


def test_editor_inline_ai_chat_tab_redirects_back_to_editor(isolated_env, monkeypatch):
    from caspv_sdeleni.assistant import EditorAssistantOutput
    from caspv_sdeleni.config import save_secrets
    from caspv_sdeleni.llm import LLMClient

    p = get_paths()
    save_secrets({"llm_api_key": "fake-key"}, p)

    def fake_call_structured(self, conn, issue, phase, system_prefix, user_content, model_cls):
        return EditorAssistantOutput(reply_cs="Rád poradím, zatím text neměním.")

    monkeypatch.setattr(LLMClient, "_call_structured", fake_call_structured)

    with TestClient(app) as client:
        client.post(
            "/setup",
            data={
                "display_name": "Správce",
                "admin_email": "spravce@example.org",
                "password": "sokol-beh-hora-louka-42",
                "mail_backend": "local_only",
                "greeting": "Pohyb je život!",
                "signature_name": "Václav Šercl",
                "signature_role": "předseda ČASPV",
            },
            follow_redirects=False,
        )
        ed = client.get("/vydani/2027_08?tab=chat")
        assert ed.status_code == 200
        assert 'id="pane-chat"' in ed.text and "ai-chat-log" in ed.text
        csrf = _extract_csrf(ed.text)

        # JSON no-reload požadavek z inline chatu
        json_r = client.post(
            "/asistent/redaktor",
            headers={"Accept": "application/json", "X-Requested-With": "fetch"},
            data={"csrf_token": csrf, "issue": "2027_08", "prompt": "Co chybí?", "next_url": "/vydani/2027_08?tab=chat"},
        )
        assert json_r.status_code == 200
        payload = json_r.json()
        assert payload["ok"] is True
        assert payload["reply"] == "Rád poradím, zatím text neměním."

        # Běžný formulářový POST se vrátí přesně zpět na ?tab=chat
        form_r = client.post(
            "/asistent/redaktor",
            data={"csrf_token": csrf, "issue": "2027_08", "prompt": "A ještě tip?", "next_url": "/vydani/2027_08?tab=chat"},
            follow_redirects=False,
        )
        assert form_r.status_code == 303
        assert form_r.headers["location"].startswith("/vydani/2027_08?tab=chat")

        # Podvržené next_url nesmí způsobit open redirect
        evil_r = client.post(
            "/asistent/redaktor",
            data={"csrf_token": csrf, "issue": "2027_08", "prompt": "Test", "next_url": "https://evil.example/phish"},
            follow_redirects=False,
        )
        assert evil_r.status_code == 303
        assert evil_r.headers["location"].startswith("/asistent?mode=editor&issue=2027_08")


def test_settings_shows_saved_llm_key_badge_and_gemini_thought_parts(isolated_env, monkeypatch):
    import httpx
    from caspv_sdeleni.llm import LLMClient

    p = get_paths()
    secret_key = "AQ.TESTSECRET1234567890"

    with TestClient(app) as client:
        client.post(
            "/setup",
            data={
                "display_name": "Správce",
                "admin_email": "spravce@example.org",
                "password": "sokol-beh-hora-louka-42",
                "mail_backend": "local_only",
                "greeting": "Pohyb je život!",
                "signature_name": "Václav Šercl",
                "signature_role": "předseda ČASPV",
            },
            follow_redirects=False,
        )
        nast0 = client.get("/nastaveni")
        assert "Zatím není nastaven" in nast0.text
        csrf = _extract_csrf(nast0.text)

        client.post(
            "/nastaveni",
            data={
                "csrf_token": csrf,
                "greeting": "Pohyb je život!",
                "signature_name": "Václav Šercl",
                "signature_role": "předseda ČASPV",
                "chairman_email": "spravce@example.org",
                "from_address": "sdeleni@example.caspv.cz",
                "llm_provider": "gemini",
                "llm_model": "gemini-4-hydrogen",
                "monthly_budget_usd": "15",
                "llm_api_key": secret_key,
                "mail_backend": "local_only",
            },
            follow_redirects=False,
        )
        nast1 = client.get("/nastaveni")
        assert "Uložen a zašifrován" in nast1.text
        assert "AQ.T…" in nast1.text
        # Surový klíč se nikdy nesmí vypsat zpět do HTML
        assert secret_key not in nast1.text

    class FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"thought": True, "text": "Interní úvaha modelu..."},
                                {"text": '{"ok": true}'},
                            ]
                        }
                    }
                ],
                "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 3},
            }

    class FakeHttpxClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, *a, **kw):
            return FakeResp()

    monkeypatch.setattr(httpx, "Client", FakeHttpxClient)
    tc = LLMClient(paths=p).test_connection()
    assert tc["ok"] is True


def test_podklady_retention_deletes_after_366_days(isolated_env):
    import os
    import time
    from caspv_sdeleni.harvester import cleanup_expired_podklady

    p = get_paths()
    old_file = p.podklady_dir / "stary_podklad.txt"
    new_file = p.podklady_dir / "novy_podklad.txt"
    old_file.write_text("starý", encoding="utf-8")
    new_file.write_text("nový", encoding="utf-8")

    old_ts = time.time() - (370 * 86400)
    os.utime(old_file, (old_ts, old_ts))

    deleted = cleanup_expired_podklady(p, retention_days=366)
    assert deleted == ["stary_podklad.txt"]
    assert not old_file.exists()
    assert new_file.exists()


def test_settings_rejects_invalid_api_key_and_preserves_saved(isolated_env):
    from caspv_sdeleni.config import load_secrets

    p = get_paths()
    with TestClient(app) as client:
        client.post(
            "/setup",
            data={
                "display_name": "Správce",
                "admin_email": "spravce@example.org",
                "password": "sokol-beh-hora-louka-42",
                "mail_backend": "local_only",
                "greeting": "Pohyb je život!",
                "signature_name": "Václav Šercl",
                "signature_role": "předseda ČASPV",
            },
            follow_redirects=False,
        )
        nast = client.get("/nastaveni")
        assert 'autocomplete="new-password"' in nast.text
        csrf = _extract_csrf(nast.text)

        base_form = {
            "csrf_token": csrf,
            "greeting": "Pohyb je život!",
            "signature_name": "Václav Šercl",
            "signature_role": "předseda ČASPV",
            "chairman_email": "spravce@example.org",
            "from_address": "sdeleni@example.caspv.cz",
            "llm_provider": "gemini",
            "llm_model": "gemini-4-hydrogen",
            "monthly_budget_usd": "15",
            "mail_backend": "local_only",
        }
        r_ok = client.post("/nastaveni", data={**base_form, "llm_api_key": "AQ.TESTSECRET1234567890"}, follow_redirects=False)
        assert r_ok.status_code == 303 and "ok=" in r_ok.headers["location"]

        # Chybová zpráva nebo mezery nesmí přepsat uložený platný klíč
        r_bad = client.post(
            "/nastaveni",
            data={**base_form, "llm_api_key": "Nepodařilo se načíst živý seznam (400 Bad Request)"},
            follow_redirects=False,
        )
        assert r_bad.status_code == 303 and "err=" in r_bad.headers["location"]
        assert load_secrets(p)["llm_api_key"] == "AQ.TESTSECRET1234567890"


def test_placeholder_from_address_auto_syncs_to_smtp_user(isolated_env):
    from caspv_sdeleni.config import load_config
    from caspv_sdeleni.mail import resolve_effective_from_address

    assert resolve_effective_from_address("sdeleni@example.caspv.cz", "rozesilka@organizace.cz") == "rozesilka@organizace.cz"
    assert resolve_effective_from_address("newsletter@organizace.cz", "rozesilka@organizace.cz") == "newsletter@organizace.cz"

    p = get_paths()
    with TestClient(app) as client:
        client.post(
            "/setup",
            data={
                "display_name": "Správce",
                "admin_email": "spravce@example.org",
                "password": "sokol-beh-hora-louka-42",
                "mail_backend": "local_only",
                "greeting": "Pohyb je život!",
                "signature_name": "Václav Šercl",
                "signature_role": "předseda ČASPV",
            },
            follow_redirects=False,
        )
        csrf = _extract_csrf(client.get("/nastaveni").text)
        r = client.post(
            "/nastaveni",
            data={
                "csrf_token": csrf,
                "greeting": "Pohyb je život!",
                "signature_name": "Václav Šercl",
                "signature_role": "předseda ČASPV",
                "chairman_email": "spravce@example.org",
                "from_address": "sdeleni@example.caspv.cz",
                "llm_provider": "gemini",
                "llm_model": "gemini-4-hydrogen",
                "monthly_budget_usd": "15",
                "mail_backend": "smtp_imap",
                "smtp_host": "smtp.example-server.cz",
                "smtp_port": "587",
                "smtp_user": "rozesilka@organizace.cz",
                "imap_host": "imap.example-server.cz",
            },
            follow_redirects=False,
        )
        assert r.status_code == 303 and "ok=" in r.headers["location"]
        assert load_config(p).editorial.from_address == "rozesilka@organizace.cz"


def test_live_pdf_manual_download_and_dynamic_updates(isolated_env):
    import io
    from pypdf import PdfReader

    with TestClient(app) as client:
        # Nepřihlášený uživatel nesmí stáhnout interní návod s údaji instalace
        r_unauth = client.get("/navod/pdf", follow_redirects=False)
        assert r_unauth.status_code == 401

        client.post(
            "/setup",
            data={
                "display_name": "Správce",
                "admin_email": "spravce@example.org",
                "password": "sokol-beh-hora-louka-42",
                "llm_provider": "gemini",
                "llm_model": "gemini-4-hydrogen",
                "llm_api_key": "AQ.SECRETMANUALKEY12345",
                "mail_backend": "local_only",
                "greeting": "Pohyb je život!",
                "signature_name": "Václav Šercl",
                "signature_role": "předseda ČASPV",
            },
            follow_redirects=False,
        )

        nast = client.get("/nastaveni")
        assert nast.status_code == 200
        assert 'href="/navod/pdf"' in nast.text
        assert "Stáhnout aktuální návod (.pdf)" in nast.text
        csrf = _extract_csrf(nast.text)

        pdf_resp1 = client.get("/navod/pdf")
        assert pdf_resp1.status_code == 200
        assert pdf_resp1.headers["content-type"] == "application/pdf"
        assert "no-store" in pdf_resp1.headers.get("cache-control", "")
        assert f'filename="Navod_Sdeleni_CASPV_v{__version__}.pdf"' in pdf_resp1.headers.get("content-disposition", "")
        assert pdf_resp1.content.startswith(b"%PDF-")

        reader1 = PdfReader(io.BytesIO(pdf_resp1.content))
        txt1 = "\n".join(page.extract_text() or "" for page in reader1.pages)
        assert __version__ in txt1
        assert "Pohyb je život!" in txt1
        assert "gemini-4-hydrogen" in txt1
        assert "spravce@example.org" in txt1
        assert "AQ.SECRETMANUALKEY12345" not in txt1
        assert "ČÁST A" in txt1 and "ČÁST B" in txt1
        assert "JEN SPRÁVCE" in txt1 and "REDAKTOR" in txt1
        assert "sokol-beh-hora-louka-42" not in txt1

        # Po změně nastavení se další stažení návodu ihned přegeneruje s novými hodnotami
        r_upd = client.post(
            "/nastaveni",
            data={
                "csrf_token": csrf,
                "greeting": "Sportu zdar a pohybu zvlášť!",
                "signature_name": "Václav Šercl",
                "signature_role": "předseda ČASPV",
                "chairman_email": "predseda@example.org",
                "from_address": "info@organizace.cz",
                "llm_provider": "gemini",
                "llm_model": "gemini-4-neon",
                "monthly_budget_usd": "20",
                "mail_backend": "local_only",
            },
            follow_redirects=False,
        )
        assert r_upd.status_code == 303

        pdf_resp2 = client.get("/navod/pdf?inline=1")
        assert pdf_resp2.status_code == 200
        assert "inline;" in pdf_resp2.headers.get("content-disposition", "")
        reader2 = PdfReader(io.BytesIO(pdf_resp2.content))
        txt2 = "\n".join(page.extract_text() or "" for page in reader2.pages)
        assert "Sportu zdar a pohybu zvlášť!" in txt2
        assert "gemini-4-neon" in txt2
        assert "predseda@example.org" in txt2
        assert "AQ.SECRETMANUALKEY12345" not in txt2


def test_editor_rbac_settings_doctor_manual_and_running_job_lock(isolated_env):
    import io
    from pypdf import PdfReader
    from caspv_sdeleni.auth import activate_invited_user, create_auth_token
    from caspv_sdeleni.config import load_config, load_secrets
    from caspv_sdeleni.db import create_job

    p = get_paths()
    with TestClient(app) as client:
        client.post(
            "/setup",
            data={
                "display_name": "Hlavní Správce",
                "admin_email": "admin@example.org",
                "password": "sokol-beh-hora-louka-42",
                "llm_provider": "gemini",
                "llm_model": "gemini-4-hydrogen",
                "llm_api_key": "AQ.ADMINSUPERKEY1234",
                "mail_backend": "smtp_imap",
                "smtp_host": "smtp.admin.cz",
                "smtp_port": "587",
                "smtp_user": "info@admin.cz",
                "from_address": "info@admin.cz",
                "chairman_email": "admin@example.org",
                "greeting": "Pohyb je život!",
                "signature_name": "Václav Šercl",
                "signature_role": "předseda ČASPV",
            },
            follow_redirects=False,
        )
        # Pozveme redaktora a aktivujeme jeho účet
        inv_tok = create_auth_token("invite", "redaktor@example.org", "Redaktor Test", "editor", "admin@example.org", paths=p)
        activate_invited_user("redaktor@example.org", "Redaktor Test", "silne-heslo-redaktor-99", role="editor", paths=p)
        assert inv_tok

        # Odhlásit správce a přihlásit se jako Redaktor
        csrf_adm = _extract_csrf(client.get("/nastaveni").text)
        client.post("/logout", data={"csrf_token": csrf_adm})
        r_ed = client.post("/login", data={"email": "redaktor@example.org", "password": "silne-heslo-redaktor-99"}, follow_redirects=False)
        assert r_ed.status_code == 303

        # 1. Na /nastaveni nesmí Redaktor vidět AI klíč, SMTP, zálohu ani /doctor
        nast_ed = client.get("/nastaveni")
        assert nast_ed.status_code == 200
        assert "Podpis a pozdrav" in nast_ed.text
        assert "Změna mého hesla" in nast_ed.text
        assert 'href="/navod/pdf"' in nast_ed.text
        assert "AI poskytovatel a rozpočet" not in nast_ed.text
        assert "LLM API klíč" not in nast_ed.text
        assert "smtp.admin.cz" not in nast_ed.text
        assert "/zaloha/stahnout" not in nast_ed.text
        assert 'href="/doctor"' not in nast_ed.text
        assert "/nastaveni/zdroje" not in nast_ed.text

        orig_from = load_config(p).editorial.from_address
        # 2. Podvržené POST /nastaveni nesmí Redaktorovi dovolit změnit AI/SMTP/From/rozpočet
        csrf_ed = _extract_csrf(nast_ed.text)
        r_forged = client.post(
            "/nastaveni",
            data={
                "csrf_token": csrf_ed,
                "greeting": "Ahoj sportovci!",
                "signature_name": "Jana Redaktorka",
                "signature_role": "redaktorka ČASPV",
                "chairman_email": "evil@evil.cz",
                "from_address": "evil@evil.cz",
                "llm_provider": "openai",
                "llm_model": "gpt-hack",
                "monthly_budget_usd": "999",
                "llm_api_key": "sk-evil-hack-123456",
                "mail_backend": "local_only",
                "smtp_host": "smtp.evil.cz",
            },
            follow_redirects=False,
        )
        assert r_forged.status_code == 303 and "ok=" in r_forged.headers["location"]
        cfg_after = load_config(p)
        assert cfg_after.editorial.greeting == "Ahoj sportovci!"
        assert cfg_after.editorial.signature_name == "Jana Redaktorka"
        assert cfg_after.llm.provider == "gemini"
        assert cfg_after.llm.model == "gemini-4-hydrogen"
        assert cfg_after.llm.monthly_budget_usd == 15
        assert cfg_after.mail.smtp_host == "smtp.admin.cz"
        assert cfg_after.editorial.from_address == orig_from and cfg_after.editorial.from_address != "evil@evil.cz"
        assert cfg_after.editorial.chairman_email == "admin@example.org"
        assert load_secrets(p)["llm_api_key"] == "AQ.ADMINSUPERKEY1234"

        # 3. Technické endpointy musí Redaktorovi vrátit 403, ale /adresy zůstává přístupné (varianta 10)
        assert client.get("/doctor").status_code == 403
        assert client.post("/doctor/test-llm", data={"csrf_token": csrf_ed}).status_code == 403
        assert client.post("/doctor/test-mail", data={"csrf_token": csrf_ed}).status_code == 403
        assert client.post("/api/llm/models", data={"csrf_token": csrf_ed, "provider": "gemini"}).status_code == 403
        assert client.post("/nastaveni/zdroje", data={"csrf_token": csrf_ed, "sources_yaml": "sources: []"}).status_code == 403
        assert client.get("/zaloha/stahnout").status_code == 403
        assert client.get("/adresy").status_code == 200

        # 4. PDF návod pro Redaktora skryje technické parametry AI/pošty, pro Správce je zobrazí
        ed_pdf = client.get("/navod/pdf")
        assert ed_pdf.status_code == 200
        ed_txt = "\n".join(pg.extract_text() or "" for pg in PdfReader(io.BytesIO(ed_pdf.content)).pages)
        assert "Ahoj sportovci!" in ed_txt
        assert "ČÁST A" in ed_txt and "ČÁST B" in ed_txt
        assert "JEN SPRÁVCE" in ed_txt and "REDAKTOR" in ed_txt
        assert "gemini-4-hydrogen" not in ed_txt
        assert "Měsíční limit AI" not in ed_txt
        assert "AQ.ADMINSUPERKEY1234" not in ed_txt

        # 5. Běžící úloha v DB se zobrazí trvale na Přehledu i v horní liště a zamkne duplicitní spuštění
        with db_session(p.db_path) as conn:
            jid = create_job(conn, "2026_12", "GENERATE", "Načteno 54 lokálních podkladů…")
        dash = client.get("/")
        assert dash.status_code == 200
        assert jid in dash.text
        assert "Probíhá generování návrhu (AI)…" in dash.text

        pod_page = client.get("/podklady")
        assert pod_page.status_code == 200
        assert f"/?job_id={jid}" in pod_page.text

        r_dup = client.post("/vydani/2026_12/vygenerovat", data={"csrf_token": csrf_ed}, follow_redirects=False)
        assert r_dup.status_code == 303 and f"job_id={jid}" in r_dup.headers["location"]
        with db_session(p.db_path) as conn:
            cnt = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
            assert cnt == 1

        # Přihlásit zpět jako Správce a ověřit plný přístup
        client.post("/logout", data={"csrf_token": csrf_ed})
        client.post("/login", data={"email": "admin@example.org", "password": "sokol-beh-hora-louka-42"})
        assert client.get("/doctor").status_code == 200
        adm_pdf = client.get("/navod/pdf")
        adm_txt = "\n".join(pg.extract_text() or "" for pg in PdfReader(io.BytesIO(adm_pdf.content)).pages)
        assert "gemini-4-hydrogen" in adm_txt
        assert "Měsíční limit AI" in adm_txt
