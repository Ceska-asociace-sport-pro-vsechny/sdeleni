"""Testy 4-formátového publikačního enginu (WeasyPrint PDF/UA, DOCX, Web HTML5, MRML e-mail)."""

from __future__ import annotations

from pathlib import Path

from docx import Document

from caspv_sdeleni.config import load_config
from caspv_sdeleni.paths import get_paths
from caspv_sdeleni.publisher import parse_markdown_to_sections, publish_issue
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
