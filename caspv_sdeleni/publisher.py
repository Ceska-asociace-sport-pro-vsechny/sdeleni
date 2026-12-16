"""4-formátový publikační engine z jednoho zdroje: PDF/UA (WeasyPrint), DOCX, Web HTML5 a MRML e-mail."""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote
from zoneinfo import ZoneInfo

from jinja2 import Environment, FileSystemLoader, select_autoescape
import mrml
import weasyprint
from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import Cm, Pt, RGBColor
from pypdf import PdfReader

from caspv_sdeleni import __version__
from caspv_sdeleni.config import AppConfig, load_config, load_web_sources
from caspv_sdeleni.db import db_session, ensure_issue, list_users, resolve_issue_compiled_by
from caspv_sdeleni.paths import RuntimePaths, ensure_runtime_dirs, get_paths
from caspv_sdeleni.typography import (
    ROLE_TAG_RE,
    apply_czech_nbsp,
    clean_bulletin_markdown,
    format_issue_label,
    parse_issue_parts,
    round_money_to_integers,
    strip_internal_citations,
)


LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")


def _css_string_escape(text: str) -> str:
    return (text or "").replace("\\", "\\\\").replace('"', '\\"').replace("\r", " ").replace("\n", " ").strip()


def _extract_first_url(text: str) -> tuple[str, str]:
    m = re.search(r"\[([^\]]+)\]\((https?://[^)]+)\)", text or "")
    if m:
        return m.group(1).strip(), m.group(2).strip()
    m_raw = re.search(r"(https?://[^\s)\]>\"']+)", text or "")
    if m_raw:
        return "Otevřít", m_raw.group(1).rstrip(".,)")
    return "", ""


def _strip_md_plain(text: str) -> str:
    s = strip_internal_citations(text or "")
    s = round_money_to_integers(s)
    s = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1 (\2)", s)
    s = re.sub(r"\[([^\]]+)\]\(mailto:([^)]+)\)", r"\1", s)
    s = s.replace("**", "").replace("*", "").replace("`", "")
    s = s.replace("<br/>", " • ").replace("<br>", " • ")
    return re.sub(r"\s+", " ", s).strip()


def inline_md_to_html(md_line: str) -> str:
    """Bezpečně převede inline Markdown do HTML s ochranou proti XSS a aplikací české vlny."""
    placeholders: dict[str, str] = {}
    counter = 0

    def store(frag: str) -> str:
        nonlocal counter
        counter += 1
        k = f"@@PH{counter}@@"
        placeholders[k] = frag
        return k

    s = strip_internal_citations(md_line or "")
    s = s.replace("<br/>", store("<br/>")).replace("<br>", store("<br/>"))

    def repl_link(m: re.Match[str]) -> str:
        raw_lbl = m.group(1)
        is_bold = raw_lbl.startswith("**") and raw_lbl.endswith("**") and len(raw_lbl) > 4
        if is_bold:
            raw_lbl = raw_lbl[2:-2]
        lbl_html = html.escape(apply_czech_nbsp(raw_lbl))
        if is_bold:
            lbl_html = f"<strong>{lbl_html}</strong>"
        raw_url = m.group(2).strip()
        if not re.match(r"^(https?://|mailto:|#)", raw_url, re.IGNORECASE):
            return lbl_html
        return store(f'<a href="{html.escape(raw_url, quote=True)}">{lbl_html}</a>')

    s = LINK_RE.sub(repl_link, s)
    s = apply_czech_nbsp(s)
    escaped = html.escape(s)
    escaped = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<em>\1</em>", escaped)
    for k, frag in placeholders.items():
        escaped = escaped.replace(k, frag)
    return escaped


def _parse_table_row(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def parse_markdown_to_sections(md_text: str) -> dict[str, Any]:
    """Rozparsuje Markdown do sekcí `###`, podsekcí `####` (s role tagy), tabulek a priorit."""
    clean_md = clean_bulletin_markdown(md_text, strip_citations=True)
    raw_chunks = [c.strip() for c in re.split(r"(?m)^(?=###\s+)", clean_md.strip()) if c.strip()]

    sections: list[dict[str, Any]] = []
    priorities: list[dict[str, str]] = []
    personalie: list[str] = []
    tip_mesice: dict[str, str] | None = None
    doc_title = ""

    # Prvotní extrakce tabulky priorit („Co vyřídit a do kdy“)
    in_prio_table = False
    for line in clean_md.splitlines():
        st = line.strip()
        if st.startswith("|") and ("Do kdy" in st or "Termín" in st):
            in_prio_table = True
            continue
        if in_prio_table:
            if not st.startswith("|"):
                break
            if re.match(r"^\|\s*[-:]+\s*\|", st):
                continue
            cols = _parse_table_row(st)
            if len(cols) >= 4:
                lbl, url = _extract_first_url(cols[3])
                dl = cols[0].replace("**", "").strip()
                dl_lbl = f"{dl}:" if ("–" in dl or "-" in dl or dl.lower().startswith("do ")) else f"Do {dl}:"
                priorities.append(
                    {
                        "deadline": dl,
                        "deadline_label": dl_lbl,
                        "action_plain": _strip_md_plain(cols[1]),
                        "primary_link_label": lbl,
                        "primary_link_url": url,
                    }
                )

    for sec_idx, chunk in enumerate(raw_chunks, 1):
        lines = chunk.splitlines()
        sec_title = ""
        blocks: list[dict[str, Any]] = []
        sub_groups: list[dict[str, Any]] = []
        cur_sub: dict[str, Any] = {"title": "", "tags": [], "blocks": []}

        def push_sub():
            nonlocal cur_sub
            if cur_sub["title"] or cur_sub["blocks"]:
                sub_groups.append(cur_sub)
            cur_sub = {"title": "", "tags": [], "blocks": []}

        i = 0
        small_mode = False
        while i < len(lines):
            raw = lines[i]
            s = raw.strip()
            if not s:
                i += 1
                continue
            if s == "<!-- SMALL -->":
                small_mode = True
                i += 1
                continue
            if s == "<!-- QR_ARCHIV -->":
                b = {"type": "qr"}
                blocks.append(b)
                cur_sub["blocks"].append(b)
                i += 1
                continue
            if s.startswith("### "):
                heading = apply_czech_nbsp(s[4:].strip())
                if sec_idx == 1 and heading.lower().startswith("sdělení"):
                    doc_title = heading
                    sec_title = ""
                else:
                    sec_title = heading
                i += 1
                continue
            if s.startswith("#### "):
                push_sub()
                raw_h4 = s[5:].strip()
                tags = ROLE_TAG_RE.findall(raw_h4)
                clean_h4 = apply_czech_nbsp(ROLE_TAG_RE.sub("", raw_h4).strip())
                b = {"type": "h3", "text": clean_h4, "tags": tags}
                blocks.append(b)
                cur_sub["title"] = clean_h4
                cur_sub["tags"] = tags
                i += 1
                continue
            if s.startswith("|"):
                tbl_lines: list[str] = []
                while i < len(lines) and lines[i].strip().startswith("|"):
                    tbl_lines.append(lines[i].strip())
                    i += 1
                if len(tbl_lines) >= 2:
                    headers = [inline_md_to_html(c) for c in _parse_table_row(tbl_lines[0])]
                    rows: list[list[str]] = []
                    for rline in tbl_lines[1:]:
                        if re.match(r"^\|\s*[-:| ]+\|$", rline):
                            continue
                        row_cells = _parse_table_row(rline)
                        while len(row_cells) < len(headers):
                            row_cells.append("")
                        rows.append([inline_md_to_html(c) for c in row_cells[: len(headers)]])
                    b = {"type": "table", "headers": headers, "rows": rows, "raw_headers": _parse_table_row(tbl_lines[0]), "raw_rows": tbl_lines[1:]}
                    blocks.append(b)
                    cur_sub["blocks"].append(b)
                continue
            if s.startswith("* ") or s.startswith("- "):
                items: list[str] = []
                raw_items: list[str] = []
                while i < len(lines) and (lines[i].strip().startswith("* ") or lines[i].strip().startswith("- ")):
                    txt_li = lines[i].strip()[2:].strip()
                    items.append(inline_md_to_html(txt_li))
                    raw_items.append(txt_li)
                    i += 1
                b = {"type": "ul", "bullets": items, "raw_items": raw_items}
                blocks.append(b)
                cur_sub["blocks"].append(b)
                continue

            # Odstavec
            para_lines = [s]
            i += 1
            while i < len(lines):
                nxt = lines[i].strip()
                if not nxt or nxt.startswith(("#", "|", "* ", "- ", "<!--")):
                    break
                para_lines.append(nxt)
                i += 1
            joined = " ".join(para_lines)
            b = {"type": "p", "html": inline_md_to_html(joined), "raw": joined, "small": small_mode}
            small_mode = False
            blocks.append(b)
            cur_sub["blocks"].append(b)

        push_sub()
        # Detekce personálií a tipu měsíce pro e-mail
        for sg in sub_groups:
            low_t = (sg["title"] or "").lower()
            if any(k in low_t for k in ("jubile", "uctění památky", "vyznamenan", "ocenění člen", "vzpomínka")) and "evidence vyznamenaných" not in low_t:
                plain_sg = " ".join(_strip_md_plain(blk.get("raw", "")) for blk in sg["blocks"] if blk["type"] == "p")
                personalie.append(f"{sg['title']}: {plain_sg[:220]}".strip())
            if tip_mesice is None and sg["title"]:
                for blk in sg["blocks"]:
                    if blk["type"] == "p":
                        lbl, url = _extract_first_url(blk.get("raw", ""))
                        if url and any(d in url for d in ("caspv.inrs.cz", "forms.gle", "caspv.cz/cz/kalendar-akci/", "sportujou.cz")):
                            plain_s = _strip_md_plain(blk.get("raw", ""))
                            tip_mesice = {
                                "title": sg["title"],
                                "summary": plain_s[:260] + ("…" if len(plain_s) > 260 else ""),
                                "cta_label": lbl or "Podrobnosti",
                                "cta_url": url,
                            }
                            break

        sections.append({"index": sec_idx, "title": sec_title, "blocks": blocks, "sub_groups": sub_groups})

    return {
        "doc_title": doc_title,
        "sections": sections,
        "priorities": priorities[:5],
        "personalie": personalie,
        "tip_mesice": tip_mesice,
    }


def _safe_local_url_fetcher_factory(allowed_dirs: list[Path]):
    """WeasyPrint url_fetcher blokující veškeré vzdálené síťové dotazy (SSRF prevence)."""
    resolved_dirs = [d.resolve() for d in allowed_dirs if d.exists()]

    def _fetcher(url: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        if url.startswith("data:"):
            return weasyprint.default_url_fetcher(url, *args, **kwargs)
        if url.startswith("file://"):
            raw_path = unquote(url[7:])
            if os.name == "nt" and raw_path.startswith("/") and len(raw_path) > 2 and raw_path[2] == ":":
                raw_path = raw_path[1:]
            fpath = Path(raw_path).resolve()
            if any(str(fpath).startswith(str(ad)) for ad in resolved_dirs) and fpath.is_file():
                return weasyprint.default_url_fetcher(fpath.as_uri(), *args, **kwargs)
        raise ValueError(f"Externí nebo nepovolený zdroj zablokován ve WeasyPrint SSRF filtru: {url}")

    return _fetcher


def _set_cell_shading(cell: Any, fill_hex: str) -> None:
    tcPr = cell._tc.get_or_add_tcPr()
    shd = parse_xml(f'<w:shd {nsdecls("w")} w:fill="{fill_hex}"/>')
    tcPr.append(shd)


def _set_table_header_row(row: Any) -> None:
    trPr = row._tr.get_or_add_trPr()
    trPr.append(OxmlElement("w:tblHeader"))
    trPr.append(OxmlElement("w:cantSplit"))


def _add_formatted_runs(paragraph: Any, md_text: str, font_size_pt: float = 10.0, bold_default: bool = False) -> None:
    """Převede inline Markdown (`**bold**`, `*italic*`, `[txt](url)`) do docx runů bez rozbití velikosti."""
    clean = apply_czech_nbsp(strip_internal_citations(md_text or ""))
    # Nejprve rozdělíme podle odkazů, pak podle **tučného**
    pos = 0
    for m in LINK_RE.finditer(clean):
        if m.start() > pos:
            _append_bold_runs(paragraph, clean[pos : m.start()], font_size_pt, bold_default)
        lbl = m.group(1).replace("**", "")
        url = m.group(2).strip()
        if re.match(r"^(https?://|mailto:)", url, re.I):
            r = paragraph.add_run(lbl)
            r.font.size = Pt(font_size_pt)
            r.font.color.rgb = RGBColor(0x17, 0x5B, 0x87)
            r.underline = True
        else:
            _append_bold_runs(paragraph, lbl, font_size_pt, bold_default)
        pos = m.end()
    if pos < len(clean):
        _append_bold_runs(paragraph, clean[pos:], font_size_pt, bold_default)


def _append_bold_runs(paragraph: Any, text: str, font_size_pt: float, bold_default: bool) -> None:
    parts = re.split(r"(\*\*[^*]+\*\*)", text)
    for part in parts:
        if not part:
            continue
        is_bold = part.startswith("**") and part.endswith("**") and len(part) > 4
        txt = part[2:-2] if is_bold else part
        r = paragraph.add_run(txt)
        r.bold = bold_default or is_bold
        r.font.size = Pt(font_size_pt)


def _build_docx(
    issue: str,
    md_text: str,
    out_docx: Path,
    cfg: AppConfig,
    paths: RuntimePaths,
    compiled_by: str = "",
) -> None:
    """Vytvoří čistý editovatelný DOCX pro kraje KASPV (s opraveným 9,5pt písmem tabulek)."""
    doc = Document()
    section = doc.sections[0]
    section.top_margin = Cm(1.8)
    section.bottom_margin = Cm(1.8)
    section.left_margin = Cm(1.8)
    section.right_margin = Cm(1.8)

    normal = doc.styles["Normal"]
    normal.font.name = cfg.pdf.font_family
    normal.font.size = Pt(10.0)
    normal.font.color.rgb = RGBColor(0x17, 0x23, 0x33)

    # Nastavení cs-CZ jazyka v docDefaults
    rPrDefault = doc.styles.element.xpath("./w:docDefaults/w:rPrDefault/w:rPr")
    if rPrDefault:
        lang_el = OxmlElement("w:lang")
        lang_el.set(qn("w:val"), "cs-CZ")
        rPrDefault[0].append(lang_el)

    doc.core_properties.author = compiled_by or cfg.organization.name
    doc.core_properties.title = f"Sdělení {cfg.organization.short_name} – {format_issue_label(issue)}"

    footer_p = section.footer.paragraphs[0]
    footer_p.alignment = WD_ALIGN_PARAGRAPH.LEFT
    footer_txt = (
        f"{cfg.organization.name} • Číslo sestavil/a: {compiled_by}"
        if compiled_by
        else f"{cfg.organization.name} • {cfg.organization.address}"
    )
    fr = footer_p.add_run(footer_txt)
    fr.font.name = cfg.pdf.font_family
    fr.font.size = Pt(8.5)
    fr.font.color.rgb = RGBColor(0x55, 0x65, 0x75)

    # Hlavička s logem
    logo_path = paths.assets_dir / "logo_caspv.png"
    if logo_path.exists():
        p_logo = doc.add_paragraph()
        p_logo.add_run().add_picture(str(logo_path), height=Cm(1.2))

    clean_md = clean_bulletin_markdown(md_text, strip_citations=True)
    lines = clean_md.splitlines()
    i = 0
    while i < len(lines):
        s = lines[i].strip()
        if not s or s.startswith("<!--"):
            if s == "<!-- QR_ARCHIV -->":
                qr_p = doc.add_paragraph()
                qr_path = paths.assets_dir / "qr_archiv.png"
                if qr_path.exists():
                    qr_p.add_run().add_picture(str(qr_path), width=Cm(2.0))
                qr_p.add_run(f"  Archiv vydání: {cfg.organization.archiv_url}").font.size = Pt(9.0)
            i += 1
            continue
        if s.startswith("### "):
            txt = apply_czech_nbsp(s[4:].strip())
            h = doc.add_heading(txt, level=1 if i == 0 else 2)
            for run in h.runs:
                run.font.name = cfg.pdf.font_family
                run.font.color.rgb = RGBColor(0x15, 0x1E, 0x68)
            i += 1
            continue
        if s.startswith("#### "):
            txt = apply_czech_nbsp(ROLE_TAG_RE.sub("", s[5:].strip()).strip())
            h = doc.add_heading(txt, level=3)
            for run in h.runs:
                run.font.name = cfg.pdf.font_family
                run.font.color.rgb = RGBColor(0x17, 0x5B, 0x87)
            i += 1
            continue
        if s.startswith("|"):
            tbl_lines: list[str] = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                tbl_lines.append(lines[i].strip())
                i += 1
            if len(tbl_lines) >= 2:
                headers = _parse_table_row(tbl_lines[0])
                data_rows = [_parse_table_row(r) for r in tbl_lines[1:] if not re.match(r"^\|\s*[-:| ]+\|$", r)]
                tbl = doc.add_table(rows=1 + len(data_rows), cols=len(headers))
                tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
                tbl.style = "Table Grid"
                _set_table_header_row(tbl.rows[0])
                for c_idx, htxt in enumerate(headers):
                    cell = tbl.rows[0].cells[c_idx]
                    _set_cell_shading(cell, "DCE8F5")
                    p_cell = cell.paragraphs[0]
                    p_cell.paragraph_format.space_before = Pt(2)
                    p_cell.paragraph_format.space_after = Pt(2)
                    _add_formatted_runs(p_cell, htxt, font_size_pt=9.5, bold_default=True)
                for r_idx, rvals in enumerate(data_rows, start=1):
                    trPr = tbl.rows[r_idx]._tr.get_or_add_trPr()
                    trPr.append(OxmlElement("w:cantSplit"))
                    for c_idx in range(len(headers)):
                        val = rvals[c_idx] if c_idx < len(rvals) else ""
                        cell = tbl.rows[r_idx].cells[c_idx]
                        if r_idx % 2 == 0:
                            _set_cell_shading(cell, "F7FAFD")
                        p_cell = cell.paragraphs[0]
                        p_cell.paragraph_format.space_before = Pt(2)
                        p_cell.paragraph_format.space_after = Pt(2)
                        # Opraveno natvrdo na 9.5 pt (bez dodatečné přepisovací smyčky)
                        _add_formatted_runs(p_cell, val, font_size_pt=9.5, bold_default=False)
            continue
        if s.startswith("* ") or s.startswith("- "):
            p_li = doc.add_paragraph(style="List Bullet")
            p_li.paragraph_format.space_after = Pt(3)
            _add_formatted_runs(p_li, s[2:].strip(), font_size_pt=10.0)
            i += 1
            continue
        p = doc.add_paragraph()
        p.paragraph_format.space_after = Pt(5)
        p.alignment = WD_ALIGN_PARAGRAPH.LEFT
        _add_formatted_runs(p, s, font_size_pt=10.0)
        i += 1

    out_docx.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(out_docx))


def _build_plain_email(
    issue: str,
    parsed: dict[str, Any],
    cfg: AppConfig,
    include_unsubscribe: bool,
    compiled_by: str = "",
) -> str:
    _, _, issue_label, _, issue_gen, _ = parse_issue_parts(issue)
    adj_nom = issue_gen[:-3] + "é" if issue_gen.endswith("ého") else "aktuální"
    lines = [
        "Milé kolegyně, milí kolegové," if not include_unsubscribe else "Milé cvičitelky, milí cvičitelé a funkcionáři oddílů,",
        "",
        f"posíláme vám {adj_nom} Sdělení {cfg.organization.short_name} ({issue_label}).",
        "",
    ]
    if parsed["personalie"]:
        lines.append("LIDÉ A SPOLKOVÝ ŽIVOT:")
        lines.extend(f"• {item}" for item in parsed["personalie"])
        lines.append("")
    if parsed["priorities"]:
        lines.append("CO VYŘÍDIT A DO KDY (rychlý přehled):")
        for prio in parsed["priorities"]:
            u = f" – {prio['primary_link_url']}" if prio["primary_link_url"] else ""
            lines.append(f"• {prio['deadline_label']} {prio['action_plain']}{u}")
        lines.append("")
    if parsed.get("tip_mesice"):
        t = parsed["tip_mesice"]
        lines.extend([f"TIP MĚSÍCE – {t['title']}:", t["summary"], f"Podrobnosti: {t['cta_url']}", ""])
    lines.extend(
        [
            f"CELÉ VYDÁNÍ ONLINE: {cfg.organization.archiv_url}",
            "",
            cfg.editorial.greeting,
            "",
            cfg.editorial.signature_name,
            cfg.editorial.signature_role,
            *(
                [f"Číslo sestavil/a: {compiled_by}"]
                if compiled_by
                else []
            ),
            f"{cfg.organization.name} | {cfg.organization.address} | {cfg.organization.web_url}",
        ]
    )
    if include_unsubscribe:
        lines.extend(["", "Odhlášení jedním kliknutím: {{unsubscribeUrl}}"])
    return round_money_to_integers("\n".join(lines))


def publish_issue(
    issue: str,
    md_text: str,
    approved: bool = False,
    cfg: AppConfig | None = None,
    paths: RuntimePaths | None = None,
    compiled_by: str | None = None,
) -> dict[str, Any]:
    """Vygeneruje z Markdownu všechny 4 paralelní výstupy (PDF/UA, DOCX, Web HTML5, E-mail HTML+TXT)."""
    p = ensure_runtime_dirs(paths or get_paths())
    c = cfg or load_config(p)
    out_dir = p.vydani_dir / issue
    out_dir.mkdir(parents=True, exist_ok=True)

    if compiled_by is not None:
        eff_compiled_by = compiled_by.strip()
    else:
        eff_compiled_by = ""
        if p.db_path.exists():
            try:
                with db_session(p.db_path) as conn:
                    eff_compiled_by = resolve_issue_compiled_by(conn, issue)
            except Exception:
                eff_compiled_by = ""

    _, _, issue_label, issue_upper, issue_gen, issue_loc = parse_issue_parts(issue)
    parsed = parse_markdown_to_sections(md_text)
    doc_title = parsed["doc_title"] or f"Sdělení {c.organization.short_name} – {issue_label}"
    badge_text = "Schválené vydání" if approved else "Pracovní návrh"

    env = Environment(
        loader=FileSystemLoader(str(p.templates_dir)),
        autoescape=select_autoescape(["html", "xml", "mjml", "j2"]),
    )

    logo_file = p.assets_dir / "logo_caspv.png"
    qr_file = p.assets_dir / "qr_archiv.png"

    # 1. PDF/UA přes WeasyPrint
    pdf_html = env.get_template("publish/pdf_bulletin.html").render(
        doc_title=doc_title,
        issue_upper=issue_upper,
        badge_text=badge_text,
        org=c.organization,
        pdf_font=c.pdf.font_family,
        primary_color=c.pdf.primary_color,
        accent_color=c.pdf.accent_color,
        logo_uri=logo_file.as_uri() if logo_file.exists() else "",
        qr_uri=qr_file.as_uri() if qr_file.exists() else "",
        sections=parsed["sections"],
        compiled_by=eff_compiled_by,
        compiled_by_css=_css_string_escape(eff_compiled_by),
    )
    pdf_path = out_dir / f"Sdeleni_CASPV_{issue}.pdf"
    fetcher = _safe_local_url_fetcher_factory([p.assets_dir])
    variant = c.pdf.variant if c.pdf.variant in ("pdf/ua-1", "pdf/ua-2") else "pdf/ua-1"
    weasyprint.HTML(string=pdf_html, url_fetcher=fetcher).write_pdf(str(pdf_path), pdf_variant=variant)

    reader = PdfReader(str(pdf_path))
    pdf_pages = len(reader.pages)

    # 2. Editovatelný DOCX pro kraje
    docx_path = out_dir / f"Sdeleni_CASPV_{issue}.docx"
    _build_docx(issue, md_text, docx_path, c, p, compiled_by=eff_compiled_by)

    # 3. Mobilní Web HTML5 (WCAG 2.2 AA)
    web_html = env.get_template("publish/web_bulletin.html").render(
        doc_title=doc_title,
        org=c.organization,
        primary_color=c.pdf.primary_color,
        accent_color=c.pdf.accent_color,
        sections=parsed["sections"],
        pdf_download_url=f"/vydani/{issue}/soubor/pdf",
        docx_download_url=f"/vydani/{issue}/soubor/docx",
        compiled_by=eff_compiled_by,
    )
    web_path = out_dir / f"Web_Sdeleni_CASPV_{issue}.html"
    web_path.write_text(web_html, encoding="utf-8")

    # 4. Responzivní HTML e-mail přes Rust mrml (Jinja2 -> MJML -> HTML)
    subject = f"Sdělení {c.organization.short_name} – {issue_label}"
    preheader = f"Přehled termínů, dotací a akcí v {issue_loc} Sdělení {c.organization.short_name} ({issue_label})."

    def _render_email_html(include_unsub: bool) -> str:
        mjml_str = env.get_template("publish/email_bulletin.mjml.j2").render(
            subject=subject,
            preheader=preheader,
            org=c.organization,
            primary_color=c.pdf.primary_color,
            accent_color=c.pdf.accent_color,
            issue_gen=issue_gen,
            page_count=pdf_pages,
            priorities=parsed["priorities"],
            personalie=parsed["personalie"],
            tip_mesice=parsed["tip_mesice"],
            web_url=c.organization.archiv_url,
            pdf_url=c.organization.archiv_url,
            docx_url=c.organization.archiv_url,
            greeting=c.editorial.greeting,
            signature_name=c.editorial.signature_name,
            signature_role=c.editorial.signature_role,
            compiled_by=eff_compiled_by,
            include_unsubscribe=include_unsub,
            unsubscribe_placeholder="{{unsubscribeUrl}}",
        )
        res = mrml.to_html(mjml_str)
        return res.content if hasattr(res, "content") else str(res)

    email_boldem_html = _render_email_html(include_unsub=True)
    email_preview_html = _render_email_html(include_unsub=False)

    email_5b_html_path = out_dir / "5B_Boldem_email.html"
    email_5b_html_path.write_text(email_boldem_html, encoding="utf-8")
    email_preview_path = out_dir / "email_preview.html"
    email_preview_path.write_text(email_preview_html, encoding="utf-8")

    txt_5a = _build_plain_email(issue, parsed, c, include_unsubscribe=False, compiled_by=eff_compiled_by)
    txt_5b = _build_plain_email(issue, parsed, c, include_unsubscribe=True, compiled_by=eff_compiled_by)
    (out_dir / "5A_KASPV_email.txt").write_text(txt_5a, encoding="utf-8")
    (out_dir / "5B_Boldem_email.txt").write_text(txt_5b, encoding="utf-8")

    # Uloží i čistý Markdown pro archiv
    clean_md_out = clean_bulletin_markdown(md_text, strip_citations=True)
    (out_dir / f"Sdeleni_CASPV_{issue}.md").write_text(clean_md_out, encoding="utf-8")

    manifest = {
        "issue": issue,
        "approved": approved,
        "compiled_by": eff_compiled_by,
        "subject": subject,
        "pdf_path": str(pdf_path),
        "pdf_pages": pdf_pages,
        "pdf_bytes": pdf_path.stat().st_size,
        "pdf_sha256": hashlib.sha256(pdf_path.read_bytes()).hexdigest(),
        "docx_path": str(docx_path),
        "docx_bytes": docx_path.stat().st_size,
        "docx_sha256": hashlib.sha256(docx_path.read_bytes()).hexdigest(),
        "web_path": str(web_path),
        "email_html_path": str(email_5b_html_path),
        "email_html_bytes": len(email_boldem_html.encode("utf-8")),
        "email_preview_path": str(email_preview_path),
        "pdf_variant": variant,
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


def publish_issue_from_db_or_sample(issue: str, approved: bool = False) -> dict[str, Any]:
    """Načte text vydání z DB (nebo vzorové šablony `vzor_sdeleni.md`) a spustí sazbu."""
    p = ensure_runtime_dirs(get_paths())
    cfg = load_config(p)
    sample_path = p.config_dir / "vzor_sdeleni.md"
    sample_md = sample_path.read_text(encoding="utf-8") if sample_path.exists() else ""
    with db_session(p.db_path) as conn:
        row = ensure_issue(conn, issue, initial_markdown=sample_md)
        md = row["current_markdown"] or sample_md
    return publish_issue(issue, md, approved=approved, cfg=cfg, paths=p)


def _inline_manual_md_to_html(md_line: str) -> str:
    """Bezpečně převede inline Markdown (`code`, odkazy, **bold**, *italic* a štítky rolí) na HTML s českou vlnou."""
    placeholders: dict[str, str] = {}
    counter = 0

    def store(frag: str) -> str:
        nonlocal counter
        counter += 1
        k = f"@@MPH{counter}@@"
        placeholders[k] = frag
        return k

    def repl_code(m: re.Match[str]) -> str:
        return store(f"<code>{html.escape(m.group(1))}</code>")

    def repl_link(m: re.Match[str]) -> str:
        raw_lbl = m.group(1)
        is_bold = raw_lbl.startswith("**") and raw_lbl.endswith("**") and len(raw_lbl) > 4
        if is_bold:
            raw_lbl = raw_lbl[2:-2]
        lbl_html = html.escape(apply_czech_nbsp(raw_lbl))
        if is_bold:
            lbl_html = f"<strong>{lbl_html}</strong>"
        raw_url = m.group(2).strip()
        if not re.match(r"^(https?://|mailto:|#|/)", raw_url, re.IGNORECASE):
            return lbl_html
        return store(f'<a href="{html.escape(raw_url, quote=True)}">{lbl_html}</a>')

    s = re.sub(r"`([^`]+)`", repl_code, md_line or "")
    s = LINK_RE.sub(repl_link, s)
    s = s.replace("[JEN SPRÁVCE]", store('<span class="role-badge role-badge-admin">Jen Správce</span>'))
    s = s.replace("[REDAKTOR I SPRÁVCE]", store('<span class="role-badge role-badge-both">Redaktor i Správce</span>'))
    s = s.replace("[REDAKTOR]", store('<span class="role-badge role-badge-editor">Redaktor</span>'))
    s = apply_czech_nbsp(s)
    escaped = html.escape(s)
    escaped = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<em>\1</em>", escaped)
    for k, frag in placeholders.items():
        escaped = escaped.replace(k, frag)
    return escaped


def _markdown_doc_to_html(md_text: str) -> str:
    """Převede obecný Markdown dokument (`PRIRUCKA_REDAKTORA.md`) do sémantického HTML pro PDF návod."""
    lines = (md_text or "").splitlines()
    out: list[str] = []
    i = 0
    skipped_h1 = False
    while i < len(lines):
        raw = lines[i]
        s = raw.strip()
        if not s:
            i += 1
            continue
        if s.startswith("# ") and not skipped_h1:
            skipped_h1 = True
            i += 1
            continue
        if s in ("---", "***", "___"):
            out.append("<hr />")
            i += 1
            continue
        if s.startswith(">"):
            q_lines: list[str] = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                q_lines.append(lines[i].strip()[1:].strip())
                i += 1
            q_raw = " ".join(part for part in q_lines if part)
            cls = "admin-callout" if ("[JEN SPRÁVCE]" in q_raw or "Jen Správce" in q_raw) else "info-callout"
            out.append(f'<div class="{cls}"><p>{_inline_manual_md_to_html(q_raw)}</p></div>')
            continue
        if s.startswith("|") and "|" in s[1:]:
            tbl_rows: list[list[str]] = []
            while i < len(lines):
                row_s = lines[i].strip()
                if not (row_s.startswith("|") and "|" in row_s[1:]):
                    break
                i += 1
                if re.match(r"^\|\s*[-:|\s]+\|$", row_s):
                    continue
                tbl_rows.append(_parse_table_row(row_s))
            if tbl_rows:
                hdr_cells = "".join(f'<th scope="col">{_inline_manual_md_to_html(c)}</th>' for c in tbl_rows[0])
                body_rows = "".join(
                    "<tr>" + "".join(f"<td>{_inline_manual_md_to_html(c)}</td>" for c in row) + "</tr>"
                    for row in tbl_rows[1:]
                )
                out.append(f"<table>\n<thead><tr>{hdr_cells}</tr></thead>\n<tbody>{body_rows}</tbody>\n</table>")
            continue
        if s.startswith("### "):
            out.append(f"<h3>{_inline_manual_md_to_html(s[4:].strip())}</h3>")
            i += 1
            continue
        if s.startswith("## "):
            heading_raw = s[3:].strip()
            if "ČÁST B" in heading_raw or "[JEN SPRÁVCE]" in heading_raw:
                h_cls = ' class="part-heading part-admin"'
            elif "ČÁST A" in heading_raw:
                h_cls = ' class="part-heading part-editor"'
            else:
                h_cls = ""
            out.append(f"<h2{h_cls}>{_inline_manual_md_to_html(heading_raw)}</h2>")
            i += 1
            continue
        if s.startswith("# "):
            out.append(f"<h2>{_inline_manual_md_to_html(s[2:].strip())}</h2>")
            i += 1
            continue
        if s.startswith(("- ", "* ")):
            items: list[str] = []
            while i < len(lines):
                cur = lines[i].strip()
                if not cur.startswith(("- ", "* ")):
                    break
                item_lines = [cur[2:].strip()]
                i += 1
                while i < len(lines) and lines[i].startswith(("  ", "\t")) and not lines[i].strip().startswith(("- ", "* ", "#", "---", ">", "|")):
                    cont = lines[i].strip()
                    if not cont:
                        break
                    item_lines.append(cont)
                    i += 1
                items.append(f"<li>{_inline_manual_md_to_html(' '.join(item_lines))}</li>")
            out.append("<ul>\n" + "\n".join(items) + "\n</ul>")
            continue
        if re.match(r"^\d+\.\s+", s):
            items = []
            while i < len(lines):
                cur = lines[i].strip()
                m_ol = re.match(r"^\d+\.\s+(.+)$", cur)
                if not m_ol:
                    break
                item_lines = [m_ol.group(1).strip()]
                i += 1
                while i < len(lines) and lines[i].startswith(("  ", "\t")) and not re.match(r"^\d+\.\s+", lines[i].strip()) and not lines[i].strip().startswith(("- ", "* ", "#", "---", ">", "|")):
                    cont = lines[i].strip()
                    if not cont:
                        break
                    item_lines.append(cont)
                    i += 1
                items.append(f"<li>{_inline_manual_md_to_html(' '.join(item_lines))}</li>")
            out.append("<ol>\n" + "\n".join(items) + "\n</ol>")
            continue

        para_lines = [s]
        i += 1
        while i < len(lines):
            nxt = lines[i].strip()
            if not nxt or nxt in ("---", "***", "___") or nxt.startswith(("#", "- ", "* ", ">", "|")) or re.match(r"^\d+\.\s+", nxt):
                break
            para_lines.append(nxt)
            i += 1
        out.append(f"<p>{_inline_manual_md_to_html(' '.join(para_lines))}</p>")

    return "\n".join(out)


def generate_manual_pdf_bytes(
    paths: RuntimePaths | None = None,
    base_url: str = "",
    include_admin_details: bool = True,
) -> bytes:
    """Vygeneruje živě v paměti vždy aktuální PDF návod podle běžící verze a aktuálního nastavení."""
    p = ensure_runtime_dirs(paths or get_paths())
    cfg = load_config(p)
    sources_count = len(load_web_sources(p).sources)

    admins_count = 0
    editors_count = 0
    if p.db_path.exists():
        try:
            with db_session(p.db_path) as conn:
                for u in list_users(conn):
                    if not u.get("is_active"):
                        continue
                    if u.get("role") == "admin":
                        admins_count += 1
                    else:
                        editors_count += 1
        except Exception:
            pass

    pravidla_dir = p.config_dir / "pravidla"
    rule_files = sorted(f.name for f in pravidla_dir.glob("*.txt")) if pravidla_dir.exists() else []
    rule_files_label = ", ".join(rule_files) if rule_files else "Výchozí vestavěná pravidla"

    manual_candidates = [
        p.app_root / "PRIRUCKA_REDAKTORA.md",
        Path(__file__).resolve().parent.parent / "PRIRUCKA_REDAKTORA.md",
    ]
    manual_md = ""
    for cand in manual_candidates:
        if cand.is_file():
            manual_md = cand.read_text(encoding="utf-8")
            break
    if not manual_md.strip():
        manual_md = (
            "# Příručka redaktora\n\n"
            "## Základní postup\n"
            "1. Vložte podklady v záložce **Podklady**.\n"
            "2. Upravte text v **Editoru** a zkontrolujte náhled PDF.\n"
            "3. Odešlete testovací e-mail, schvalte revizi a spusťte rozesílku.\n"
        )

    manual_body_html = _markdown_doc_to_html(manual_md)
    generated_at = datetime.now(ZoneInfo("Europe/Prague")).strftime("%d. %m. %Y %H:%M")

    env = Environment(
        loader=FileSystemLoader(str(p.templates_dir)),
        autoescape=select_autoescape(["html", "xml", "mjml", "j2"]),
    )
    logo_file = p.assets_dir / "logo_caspv.png"
    rendered_html = env.get_template("publish/pdf_manual.html").render(
        app_version=__version__,
        generated_at=generated_at,
        base_url=base_url.strip(),
        org=cfg.organization,
        cfg=cfg,
        pdf_font=cfg.pdf.font_family,
        primary_color=cfg.pdf.primary_color,
        accent_color=cfg.pdf.accent_color,
        logo_uri=logo_file.as_uri() if logo_file.exists() else "",
        sources_count=sources_count,
        podklady_retention_days=cfg.workflow.podklady_retention_days,
        admins_count=admins_count,
        editors_count=editors_count,
        rule_files_label=rule_files_label,
        include_admin_details=include_admin_details,
        manual_body_html=manual_body_html,
    )
    fetcher = _safe_local_url_fetcher_factory([p.assets_dir])
    variant = cfg.pdf.variant if cfg.pdf.variant in ("pdf/ua-1", "pdf/ua-2") else "pdf/ua-1"
    pdf_data = weasyprint.HTML(string=rendered_html, url_fetcher=fetcher).write_pdf(pdf_variant=variant)
    return bytes(pdf_data or b"")
