"""Testy 4-formátového publikačního enginu (WeasyPrint PDF/UA, DOCX, Web HTML5, MRML e-mail)."""

from __future__ import annotations

from pathlib import Path

from docx import Document

from caspv_sdeleni.config import load_config
from caspv_sdeleni.paths import get_paths
from caspv_sdeleni.publisher import _markdown_doc_to_html, parse_markdown_to_sections, publish_issue
from caspv_sdeleni.validators import EMAIL_MAX_BYTES


def test_parse_markdown_splits_sections_and_strips_citations():
    md = (get_paths().config_dir / "vzor_sdeleni.md").read_text(encoding="utf-8")
    md_with_cit = md.replace("Odevzdejte", "Odevzdejte [Zdroj #1]")
    parsed = parse_markdown_to_sections(md_with_cit)
    assert len(parsed["sections"]) >= 5
    assert len(parsed["priorities"]) >= 2
    flat_html = str(parsed)
    assert "[Zdroj #1]" not in flat_html


def test_publish_all_four_formats(isolated_env):
    p = get_paths()
    cfg = load_config(p)
    md = (p.config_dir / "vzor_sdeleni.md").read_text(encoding="utf-8")
    # Přidáme testovací desetinnou částku a citační štítek pro kontrolu vyčištění
    md = md.replace("Oddíly a cvičitelé", "Oddíly a cvičitelé [Zdroj #2] (příspěvek 148,30 Kč)")

    manifest = publish_issue("2027_01", md, approved=False, cfg=cfg, paths=p)
    assert manifest["pdf_pages"] >= 1
    assert Path(manifest["pdf_path"]).stat().st_size > 5000
    assert Path(manifest["docx_path"]).stat().st_size > 5000

    # Ověření, že e-mail HTML je pod limitem 80 KB a obsahuje správný pozdrav, podpis i odhlášení
    email_html = Path(manifest["email_html_path"]).read_text(encoding="utf-8")
    assert len(email_html.encode("utf-8")) <= EMAIL_MAX_BYTES
    assert "Pohyb je život!" in email_html
    assert "Václav Šercl" in email_html
    assert "předseda ČASPV" in email_html
    assert "{{unsubscribeUrl}}" in email_html
    assert "[Zdroj #2]" not in email_html

    # Ověření, že Web HTML5 se nerozpadl do jediné sekce (oprava dřívější chyby <!-- PAGE -->)
    web_html = Path(manifest["web_path"]).read_text(encoding="utf-8")
    assert web_html.count("<section ") >= 5
    assert "filterRole(" in web_html
    assert "148\u00A0Kč" in web_html or "148 Kč" in web_html

    # Ověření, že v DOCX zůstaly buňky tabulek nastavené na 9.5 pt (oprava dřívější chyby 10.5 pt)
    doc = Document(manifest["docx_path"])
    assert len(doc.tables) >= 1
    cell_runs = [r for r in doc.tables[0].rows[1].cells[0].paragraphs[0].runs if r.font.size]
    assert cell_runs and cell_runs[0].font.size.pt == 9.5


def test_publish_includes_compiled_by_in_all_four_footers(isolated_env):
    from pypdf import PdfReader

    p = get_paths()
    cfg = load_config(p)
    md = (p.config_dir / "vzor_sdeleni.md").read_text(encoding="utf-8")

    manifest = publish_issue("2027_07", md, approved=True, cfg=cfg, paths=p, compiled_by="Jana Redaktorka")
    assert manifest["compiled_by"] == "Jana Redaktorka"

    pdf_txt = "\n".join(page.extract_text() or "" for page in PdfReader(manifest["pdf_path"]).pages)
    assert "Jana Redaktorka" in pdf_txt
    pdf_tpl = (p.app_root / "caspv_sdeleni" / "web" / "templates" / "publish" / "pdf_bulletin.html")
    if pdf_tpl.exists():
        tpl_txt = pdf_tpl.read_text(encoding="utf-8")
        assert ".doc-header-logo-cell" in tpl_txt and "width: 36pt;" in tpl_txt and "height: 36pt;" in tpl_txt

    doc = Document(manifest["docx_path"])
    assert doc.core_properties.author == "Jana Redaktorka"
    assert "Jana Redaktorka" in doc.sections[0].footer.paragraphs[0].text

    web_html = Path(manifest["web_path"]).read_text(encoding="utf-8")
    assert "Číslo sestavil/a:" in web_html and "Jana Redaktorka" in web_html

    email_html = Path(manifest["email_html_path"]).read_text(encoding="utf-8")
    assert "Jana Redaktorka" in email_html
    assert "Číslo sestavil/a:" in (p.vydani_dir / "2027_07" / "5A_KASPV_email.txt").read_text(encoding="utf-8")
    assert "Jana Redaktorka" in (p.vydani_dir / "2027_07" / "5B_Boldem_email.txt").read_text(encoding="utf-8")



def test_markdown_doc_to_html_renders_roles_tables_and_callouts_safely():
    md = (
        "# Ignorovaný hlavní nadpis\n\n"
        "| Sloupec | Role |\n"
        "|---|---|\n"
        "| Úprava | [REDAKTOR] |\n"
        "| Odeslání <script>alert(1)</script> | [JEN SPRÁVCE] |\n\n"
        "## ČÁST A – Redaktor [REDAKTOR]\n\n"
        "> [JEN SPRÁVCE] Schválení je vyhrazeno správci.\n\n"
        "## ČÁST B – Správce [JEN SPRÁVCE]\n"
    )
    rendered = _markdown_doc_to_html(md)
    assert 'class="part-heading part-editor"' in rendered
    assert 'class="part-heading part-admin"' in rendered
    assert 'class="admin-callout"' in rendered
    assert 'class="role-badge role-badge-admin">Jen Správce</span>' in rendered
    assert 'class="role-badge role-badge-editor">Redaktor</span>' in rendered
    assert "<table>" in rendered and '<th scope="col">' in rendered
    assert "<script>" not in rendered and "&lt;script&gt;" in rendered
