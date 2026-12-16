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
from caspv_sdeleni.db import db_session, ensure_issue, get_code_proposal
from caspv_sdeleni.llm import LLMClient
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
