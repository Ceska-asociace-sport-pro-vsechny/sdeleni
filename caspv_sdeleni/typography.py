"""Sdílená česká typografie (ČSN 01 6910 / vlna), formátování dat a zaokrouhlování měn."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone, tzinfo
from decimal import Decimal, ROUND_HALF_UP

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore
    ZoneInfoNotFoundError = Exception  # type: ignore


MONTHS_CS_LOWER = {
    1: "leden",
    2: "únor",
    3: "březen",
    4: "duben",
    5: "květen",
    6: "červen",
    7: "červenec",
    8: "srpen",
    9: "září",
    10: "říjen",
    11: "listopad",
    12: "prosinec",
}

MONTHS_CS_TITLE = {k: v.capitalize() for k, v in MONTHS_CS_LOWER.items()}

MONTHS_CS_GENITIVE = {
    1: "lednového",
    2: "únorového",
    3: "březnového",
    4: "dubnového",
    5: "květnového",
    6: "červnového",
    7: "červencového",
    8: "srpnového",
    9: "zářijového",
    10: "říjnového",
    11: "listopadového",
    12: "prosincového",
}

MONTHS_CS_LOCATIVE = {
    1: "lednovém",
    2: "únorovém",
    3: "březnovém",
    4: "dubnovém",
    5: "květnovém",
    6: "červnovém",
    7: "červencovém",
    8: "srpnovém",
    9: "zářijovém",
    10: "říjnovém",
    11: "listopadovém",
    12: "prosincovém",
}

CITATION_TAG_RE = re.compile(r"\s*\[Zdroj\s*#\d+(?:[^\]]*)\]", re.IGNORECASE)
ROLE_TAG_RE = re.compile(r"\s*\[(KASPV|Oddíly|Cvičitelé|Akce|Vedení|Dotace)\]")


class _FallbackPragueTZ(tzinfo):
    """Přesný CET/CEST fallback pro prostředí bez IANA tzdata."""

    @staticmethod
    def _last_sunday(year: int, month: int) -> int:
        first_next = datetime(year + (1 if month == 12 else 0), 1 if month == 12 else month + 1, 1)
        last_day = first_next - timedelta(days=1)
        return last_day.day - ((last_day.weekday() + 1) % 7)

    def _is_dst(self, dt: datetime | None) -> bool:
        if dt is None:
            return False
        y = dt.year
        start = datetime(y, 3, self._last_sunday(y, 3), 2, 0)
        end = datetime(y, 10, self._last_sunday(y, 10), 3, 0)
        naive = dt.replace(tzinfo=None)
        return start <= naive < end

    def utcoffset(self, dt: datetime | None) -> timedelta:
        return timedelta(hours=2 if self._is_dst(dt) else 1)

    def dst(self, dt: datetime | None) -> timedelta:
        return timedelta(hours=1 if self._is_dst(dt) else 0)

    def tzname(self, dt: datetime | None) -> str:
        return "CEST" if self._is_dst(dt) else "CET"


def get_prague_tz(tz_name: str = "Europe/Prague") -> tzinfo:
    if ZoneInfo is not None:
        try:
            return ZoneInfo(tz_name)
        except ZoneInfoNotFoundError:
            pass
    return _FallbackPragueTZ()


def round_half_up_int(val: float | int | str) -> int:
    """Zaokrouhlí částku matematicky na nejbližší celé číslo."""
    s = str(val).strip().replace("\u00A0", "").replace(" ", "").replace(",", ".")
    return int(Decimal(s).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def round_money_to_integers(text: str) -> str:
    """Zaokrouhlí peněžní částky s desetinnými místy (Kč, CZK, EUR, €, USD) na celá čísla."""
    if not text:
        return text

    def _fmt_int(n: int) -> str:
        return f"{n:,}".replace(",", " ")

    def _repl_suffix(m: re.Match[str]) -> str:
        num_str, space, curr = m.group(1), m.group(2), m.group(3)
        return f"{_fmt_int(round_half_up_int(num_str))}{space}{curr}"

    text = re.sub(
        r"(?<!\d)(\d{1,3}(?:[ \u00A0]\d{3})*[.,]\d+|\d+[.,]\d+)([ \u00A0]?)(Kč|CZK|EUR|€|USD)(?![A-Za-zÀ-ž])",
        _repl_suffix,
        text,
    )
    text = re.sub(
        r"\$(\d+(?:[.,]\d+)?)[ \u00A0]*USD\b",
        lambda m: f"{_fmt_int(round_half_up_int(m.group(1)))} USD",
        text,
    )
    text = re.sub(
        r"\$(\d+[.,]\d+)(?![\d.,])",
        lambda m: f"${_fmt_int(round_half_up_int(m.group(1)))}",
        text,
    )
    return text


def apply_czech_nbsp(text: str, nbsp: str = "\u00A0") -> str:
    """Aplikuje zaokrouhlení měn a české pevné mezery (vlna) mimo URL."""
    if not text:
        return text
    text = round_money_to_integers(text)
    for _ in range(2):
        text = re.sub(r"(?<![\w.&;/])([ksvzouaiKSVZOUAI]) +", rf"\1{nbsp}", text)
    text = re.sub(r"(\d{1,2}\.) +(?=\d{1,2}\.|\d{4}\b|[a-záčďéěíňóřšťúůýž]+)", rf"\1{nbsp}", text)
    text = re.sub(r"(\d) +(?=\d{3}\b)", rf"\1{nbsp}", text)
    text = re.sub(
        r"(\d) +(%(?=\s|$|[.,;!?):])|(?:Kč|CZK|EUR|USD|hod\.|min\.|dnů|dny|den|let|rok|roky|tis\.|mil\.|str\.|km|m|kg|B|KB|MB)(?=\s|$|[.,;!?):]))",
        rf"\1{nbsp}\2",
        text,
    )
    return text


def apply_czech_quotes(text: str) -> str:
    """Převede rovné uvozovky v běžném textu mimo URL/kód na české „…“."""
    if not text or '"' not in text:
        return text
    return re.sub(r'(?<![=/\w])"([^"\n]{1,140})"', r"„\1“", text)


def strip_internal_citations(text: str) -> str:
    """Odstraní interní redakční citační štítky `[Zdroj #N]` před tiskem nebo rozesílkou."""
    if not text:
        return text
    cleaned = CITATION_TAG_RE.sub("", text)
    return re.sub(r" {2,}", " ", cleaned)


def clean_bulletin_markdown(md_text: str, strip_citations: bool = False) -> str:
    """Vyčistí plynulý Markdown od historických značek `<!-- PAGE -->` a zaokrouhlí částky."""
    if not md_text:
        return ""
    cleaned = re.sub(r"(?m)^\s*<!--\s*PAGE\s*-->\s*$", "", md_text)
    cleaned = re.sub(r"(?m)^###\s+.+?\(pokračování\)\s*$", "", cleaned)
    if strip_citations:
        cleaned = strip_internal_citations(cleaned)
    cleaned = round_money_to_integers(cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned + "\n"


def parse_issue_parts(issue: str) -> tuple[int, int, str, str, str, str]:
    """Vrátí `(rok, měsíc, 'leden 2027', 'LEDEN 2027', 'lednového', 'lednovém')`."""
    m = re.match(r"^(\d{4})[-_](\d{2})$", (issue or "").strip())
    if not m:
        now = datetime.now()
        year, month = now.year, now.month
    else:
        year, month = int(m.group(1)), int(m.group(2))
    low = MONTHS_CS_LOWER.get(month, f"{month:02d}")
    gen = MONTHS_CS_GENITIVE.get(month, "aktuálního")
    loc = MONTHS_CS_LOCATIVE.get(month, "aktuálním")
    return year, month, f"{low} {year}", f"{low.upper()} {year}", gen, loc


def format_issue_label(issue: str) -> str:
    return parse_issue_parts(issue)[2]


def format_cs_date(dt: datetime | None = None) -> str:
    d = dt or datetime.now(get_prague_tz())
    return f"{d.day}. {d.month}. {d.year}"
