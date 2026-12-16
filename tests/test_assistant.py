"""Testy přímého chatu AI Redaktora a sand-boxovaného AI Správce kódu (s RBAC a rollbackem)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from caspv_sdeleni.assistant import (
    CodeProposalOutput,
    EditorAssistantOutput,
    FileEditItem,
    FileSelectionOutput,
    apply_code_proposal,
    propose_code_change,
    run_editor_assistant,
    validate_editable_code_path,
)
from caspv_sdeleni.auth import activate_invited_user, create_initial_admin
from caspv_sdeleni.config import load_config, save_secrets
from caspv_sdeleni.db import db_session, ensure_issue, get_code_proposal, list_assistant_messages
from caspv_sdeleni.llm import CriticResponse, LLMClient
from caspv_sdeleni.paths import get_paths
from caspv_sdeleni.web.app import app


STUDIO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def assistant_env(isolated_env: Path, monkeypatch: pytest.MonkeyPatch):
    """Doplní izolovaný /app strom o zdrojové soubory a testovací Git repozitář pro AI Správce."""
    shutil.copytree(
        STUDIO_ROOT / "caspv_sdeleni",
        isolated_env / "caspv_sdeleni",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    shutil.copy2(STUDIO_ROOT / "pyproject.toml", isolated_env / "pyproject.toml")
    monkeypatch.setenv("CASPV_DISABLE_SELF_RELOAD", "1")
    monkeypatch.setenv("CASPV_IN_SANDBOX", "1")

    if shutil.which("git"):
        subprocess.run(["git", "init"], cwd=str(isolated_env), capture_output=True)
        subprocess.run(["git", "config", "user.name", "TestBot"], cwd=str(isolated_env), capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.org"], cwd=str(isolated_env), capture_output=True)
        subprocess.run(["git", "add", "."], cwd=str(isolated_env), capture_output=True)
        subprocess.run(["git", "commit", "-m", "Initial"], cwd=str(isolated_env), capture_output=True)

    p = get_paths()
    save_secrets({"llm_api_key": "fake-test-key"}, p)
    return isolated_env


def test_editable_path_security_allowlist(assistant_env: Path):
    norm, _ = validate_editable_code_path("caspv_sdeleni/web/app.py", assistant_env)
    assert norm == "caspv_sdeleni/web/app.py"
    norm_man, _ = validate_editable_code_path("PRIRUCKA_REDAKTORA.md", assistant_env)
    assert norm_man == "PRIRUCKA_REDAKTORA.md"

    for bad in (".env", "config/secrets.enc", "config/.master.key", "config/adresy_rozesilky.csv", "data/app.db", "../secret.py", "/etc/passwd"):
        with pytest.raises(ValueError):
            validate_editable_code_path(bad, assistant_env)


def test_ai_editor_immediate_apply_without_admin_approval(assistant_env: Path, monkeypatch: pytest.MonkeyPatch):
    p = get_paths()
    with db_session(p.db_path) as conn:
        ensure_issue(conn, "2027_05", "### Sdělení ČASPV\n\nPůvodní text.\n")

    def fake_call_structured(self, conn, issue, phase, system_prefix, user_content, model_cls):
        return EditorAssistantOutput(
            reply_cs="Text bulletinu jsem doplnil o pozvánku a změnil pozdrav.",
            updated_bulletin_markdown="### Sdělení ČASPV\n\nAktualizovaný text od AI Redaktora o semináři v Praze za 250 Kč.\n",
            editorial_updates={"greeting": "Sportu zdar!"},
        )

    monkeypatch.setattr(LLMClient, "_call_structured", fake_call_structured)
    res = run_editor_assistant("2027_05", "Doplň seminář za 250 Kč a změň pozdrav", actor="redaktor@example.org", paths=p)
    assert res["ok"] is True
    assert res["meta"]["applied_bulletin"] is True
    assert "greeting" in res["meta"]["updated_fields"]

    with db_session(p.db_path) as conn:
        row = ensure_issue(conn, "2027_05")
        assert "Aktualizovaný text od AI Redaktora" in row["current_markdown"]
    assert load_config(p).editorial.greeting == "Sportu zdar!"
    assert (p.vydani_dir / "2027_05" / "Sdeleni_CASPV_2027_05.pdf").exists()


def test_ai_sysadmin_rbac_git_commit_and_rollback(assistant_env: Path, monkeypatch: pytest.MonkeyPatch):
    p = get_paths()
    create_initial_admin("admin@example.org", "Hlavní Správce", "silne-admin-heslo-2026", paths=p)
    activate_invited_user("editor@example.org", "Redaktor", "silne-editor-heslo-2026", role="editor", paths=p)

    def fake_call_structured(self, conn, issue, phase, system_prefix, user_content, model_cls):
        if model_cls is FileSelectionOutput:
            return FileSelectionOutput(files_to_read=["caspv_sdeleni/web/templates/base.html"])
        if model_cls is CodeProposalOutput:
            return CodeProposalOutput(
                title="Přidání testovací poznámky do hlavičky",
                explanation="Přidá bezpečnou značku do šablony base.html.",
                edits=[
                    FileEditItem(
                        path="caspv_sdeleni/web/templates/base.html",
                        mode="replace",
                        search="<span>Sdělení ČASPV {{ app_version }}</span>",
                        replace="<span>Sdělení ČASPV {{ app_version }}</span><!-- AI_V22_PATCH -->",
                    )
                ],
            )
        raise AssertionError(f"Nečekaný model: {model_cls}")

    monkeypatch.setattr(LLMClient, "_call_structured", fake_call_structured)

    with TestClient(app) as client:
        # Přihlásí se redaktor a přes chat zadá požadavek AI Správci
        r_ed = client.post("/login", data={"email": "editor@example.org", "password": "silne-editor-heslo-2026"}, follow_redirects=False)
        assert r_ed.status_code == 303
        asst_page = client.get("/asistent?mode=sysadmin")
        assert asst_page.status_code == 200
        csrf_ed = asst_page.text.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]

        r_prop = client.post(
            "/asistent/spravce",
            data={"csrf_token": csrf_ed, "prompt": "Přidej poznámku do base.html"},
            follow_redirects=False,
        )
        assert r_prop.status_code == 303 and "ok=" in r_prop.headers["location"]

        # Redaktor NESMÍ schválit změnu kódu (RBAC 403)
        r_forbid = client.post("/asistent/kod/1/schvalit", data={"csrf_token": csrf_ed}, follow_redirects=False)
        assert r_forbid.status_code == 403

        # Odhlásíme redaktora a přihlásíme správce
        client.post("/logout", data={"csrf_token": csrf_ed})
        client.post("/login", data={"email": "admin@example.org", "password": "silne-admin-heslo-2026"})
        admin_asst = client.get("/asistent?mode=sysadmin")
        assert "AI_V22_PATCH" in admin_asst.text
        csrf_adm = admin_asst.text.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]

        # Správce schválí změnu kódu -> zapíše soubor do assistant_env + lokální Git commit
        r_app = client.post("/asistent/kod/1/schvalit", data={"csrf_token": csrf_adm}, follow_redirects=False)
        assert r_app.status_code == 303 and "ok=" in r_app.headers["location"]

        target_file = assistant_env / "caspv_sdeleni" / "web" / "templates" / "base.html"
        assert "AI_V22_PATCH" in target_file.read_text(encoding="utf-8")
        with db_session(p.db_path) as conn:
            prop = get_code_proposal(conn, 1)
            assert prop is not None and prop["status"] == "APPLIED"
            if shutil.which("git"):
                assert prop["git_commit_after"]

        # Správce provede 1klikový Rollback -> soubor je vrácen přesně do původního stavu
        r_rb = client.post("/asistent/kod/1/rollback", data={"csrf_token": csrf_adm}, follow_redirects=False)
        assert r_rb.status_code == 303 and "ok=" in r_rb.headers["location"]
        assert "AI_V22_PATCH" not in target_file.read_text(encoding="utf-8")


def test_ai_sysadmin_auto_rollback_on_syntax_error(assistant_env: Path, monkeypatch: pytest.MonkeyPatch):
    p = get_paths()

    def fake_bad_patch(self, conn, issue, phase, system_prefix, user_content, model_cls):
        if model_cls is FileSelectionOutput:
            return FileSelectionOutput(files_to_read=["caspv_sdeleni/__init__.py"])
        return CodeProposalOutput(
            title="Rozbitá syntaxe",
            explanation="Úmyslně chybný Python kód.",
            edits=[
                FileEditItem(
                    path="caspv_sdeleni/__init__.py",
                    mode="full",
                    content="def broken_syntax(:\n    pass\n",
                )
            ],
        )

    monkeypatch.setattr(LLMClient, "_call_structured", fake_bad_patch)
    res = propose_code_change("Rozbij init", actor="admin@example.org", paths=p)
    assert res["sandbox_ok"] is False

    init_file = assistant_env / "caspv_sdeleni" / "__init__.py"
    orig = init_file.read_text(encoding="utf-8")
    app_res = apply_code_proposal(res["proposal_id"], admin_actor="admin@example.org", paths=p, trigger_reload=False)
    assert app_res["ok"] is False
    # Původní soubor zůstal po auto-rollbacku zcela neporušen
    assert init_file.read_text(encoding="utf-8") == orig


def test_ai_editor_handoff_to_sysadmin_chat_ui_and_cache_headers(assistant_env: Path, monkeypatch: pytest.MonkeyPatch):
    p = get_paths()
    create_initial_admin("admin@example.org", "Správce", "silne-admin-heslo-2026", paths=p)
    with db_session(p.db_path) as conn:
        ensure_issue(conn, "2027_06", "### Sdělení ČASPV\n\nÚvodní text.\n")

    def fake_handoff(self, conn, issue, phase, system_prefix, user_content, model_cls):
        assert "NEMÁŠ přístup k HTML/CSS šablonám PDF" in system_prefix
        return EditorAssistantOutput(
            reply_cs="Text jsem doladil a požadavek na hlavičku PDF připravil pro AI Správce.",
            updated_bulletin_markdown="### Sdělení ČASPV\n\nSváteční úvodní text.\n",
            needs_code_change=True,
            code_change_request="Uprav v pdf_bulletin.html hlavičku první stránky tak, aby nadpis nepřekrýval logo.",
        )

    monkeypatch.setattr(LLMClient, "_call_structured", fake_handoff)

    res = run_editor_assistant("2027_06", "Dej tomu nádech Vánoc a posuň logo v PDF", actor="admin@example.org", paths=p)
    assert res["ok"] is True
    assert res["meta"]["needs_code_change"] is True
    assert "pdf_bulletin.html" in res["meta"]["code_change_request"]

    with db_session(p.db_path) as conn:
        msgs = list_assistant_messages(conn, "editor", limit=10)
        assert len(msgs) == 2
        assert msgs[-1]["meta"]["needs_code_change"] is True
        assert "pdf_bulletin.html" in msgs[-1]["meta"]["code_change_request"]

    with TestClient(app) as client:
        r_login = client.post("/login", data={"email": "admin@example.org", "password": "silne-admin-heslo-2026"}, follow_redirects=False)
        assert r_login.status_code == 303

        ed_page = client.get("/vydani/2027_06?tab=chat")
        assert ed_page.status_code == 200
        assert "ai-quick-prompt-btn" in ed_page.text
        assert 'action="/asistent/spravce"' in ed_page.text
        assert 'action="/vydani/2027_06/ai-uprava"' not in ed_page.text
        csrf = ed_page.text.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]

        asst_page = client.get("/asistent?mode=editor&issue=2027_06")
        assert asst_page.status_code == 200
        assert "ai-quick-prompt-btn" in asst_page.text
        assert 'action="/asistent/spravce"' in asst_page.text

        pdf_resp = client.get("/vydani/2027_06/soubor/pdf?inline=1")
        assert pdf_resp.status_code == 200
        assert "no-store" in pdf_resp.headers.get("cache-control", "")

        chat_json = client.post(
            "/asistent/redaktor",
            data={"csrf_token": csrf, "issue": "2027_06", "prompt": "Ještě oprav logo v PDF"},
            headers={"Accept": "application/json"},
        )
        assert chat_json.status_code == 200
        payload = chat_json.json()
        assert payload["ok"] is True
        assert payload["meta"]["needs_code_change"] is True
        assert "pdf_bulletin.html" in payload["meta"]["code_change_request"]
        assert payload["preview_ver"]


def test_legacy_ai_uprava_logs_history_and_findings(assistant_env: Path, monkeypatch: pytest.MonkeyPatch):
    p = get_paths()
    create_initial_admin("admin@example.org", "Správce", "silne-admin-heslo-2026", paths=p)
    with db_session(p.db_path) as conn:
        ensure_issue(conn, "2027_07", "### Sdělení ČASPV\n\nText bez změny.\n")

    def fake_no_md_change(self, conn, issue, current_markdown, action_key, custom_note="", feedback_items=None):
        return CriticResponse(
            approved_without_changes=True,
            findings=["Vzhled loga v hlavičce vyžaduje úpravu PDF šablony u AI Správce."],
            corrected_bulletin_markdown="",
        )

    monkeypatch.setattr(LLMClient, "revise_with_action", fake_no_md_change)

    with TestClient(app) as client:
        client.post("/login", data={"email": "admin@example.org", "password": "silne-admin-heslo-2026"})
        ed_page = client.get("/vydani/2027_07")
        csrf = ed_page.text.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]

        resp = client.post(
            "/vydani/2027_07/ai-uprava",
            data={"csrf_token": csrf, "action_key": "doplnit_podklady", "custom_note": "Nadpis leze do loga"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "Vzhled" in resp.headers["location"]

    with db_session(p.db_path) as conn:
        msgs = list_assistant_messages(conn, "editor", limit=10)
        assert len(msgs) == 2
        assert "Nadpis leze do loga" in msgs[0]["content"]
        assert "AI Správce" in msgs[1]["content"]


def test_ai_editor_prioritizes_all_local_podklady_beyond_limit_6(assistant_env: Path, monkeypatch: pytest.MonkeyPatch):
    p = get_paths()
    with db_session(p.db_path) as conn:
        ensure_issue(conn, "2027_08", "### Sdělení ČASPV\n\nÚvod.\n")
        # Nejprve vložíme 10 webových zdrojů (dřív vyčerpaly LIMIT 6!), až potom 10 lokálních podkladů
        for idx in range(1, 11):
            conn.execute(
                "INSERT INTO sources(issue, source_key, kind, url_or_path, title, sha256, sanitized_text, change_status, selected, fetched_at_utc) VALUES (?, ?, ?, ?, ?, ?, ?, 'NEW', 1, '2026-12-16T00:00:00+00:00')",
                ("2027_08", f"web_{idx}", "web:kaspv_14", f"https://kaspv{idx}.example.cz", f"Web {idx}", f"w{idx}", f"Web text {idx}"),
            )
        for idx in range(1, 11):
            conn.execute(
                "INSERT INTO sources(issue, source_key, kind, url_or_path, title, sha256, sanitized_text, change_status, selected, fetched_at_utc) VALUES (?, ?, 'podklad', ?, ?, ?, ?, 'NEW', 1, '2026-12-16T00:00:00+00:00')",
                ("2027_08", f"podklad_{idx}", f"/app/data/podklady/podklad_{idx:02d}.docx", f"podklad_{idx:02d}.docx", f"p{idx}", f"Obsah lokálního souboru {idx:02d}"),
            )
        conn.commit()

    captured: dict[str, str] = {}

    def fake_call(self, conn, issue, phase, system_prefix, user_content, model_cls):
        captured["user_content"] = user_content
        return EditorAssistantOutput(reply_cs="Vidím všechny podklady.", updated_bulletin_markdown="")

    monkeypatch.setattr(LLMClient, "_call_structured", fake_call)
    res = run_editor_assistant("2027_08", "Zkontroluj všechny nahrané podklady", actor="editor@example.org", paths=p)
    assert res["ok"] is True
    uc = captured["user_content"]
    assert "POČET DOSTUPNÝCH LOKÁLNÍCH PODKLADŮ: 10" in uc
    for idx in range(1, 11):
        assert f"podklad_{idx:02d}.docx" in uc
