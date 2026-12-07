"""Identifier and title normalization, date parsing."""
from __future__ import annotations

import datetime as dt
import html
import re
import unicodedata

from rapidfuzz import fuzz

ARXIV_NEW = re.compile(r"(?<![\d.])(\d{4}\.\d{4,5})(?:v\d+)?(?![\d])")
ARXIV_OLD = re.compile(r"\b([a-z][a-z\-]+(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?\b")
DOI_RE = re.compile(r"\b(10\.\d{4,9}/[^\s\"<>\]\[|]+)", re.I)


def norm_doi(s: str | None) -> str:
    if not s:
        return ""
    s = s.strip()
    s = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:\s*)", "", s, flags=re.I)
    s = s.rstrip(".,;)")
    return s.lower()


def arxiv_from_doi(doi: str) -> str:
    d = norm_doi(doi)
    if d.startswith("10.48550/arxiv."):
        return d.removeprefix("10.48550/arxiv.")
    return ""


def is_arxiv_doi(doi: str) -> bool:
    return norm_doi(doi).startswith("10.48550/arxiv.")


def norm_arxiv(s: str | None) -> str:
    if not s:
        return ""
    s = s.strip()
    s = re.sub(r"^(arxiv:|https?://(www\.|export\.)?arxiv\.org/(abs|pdf)/)", "", s, flags=re.I)
    s = s.removesuffix(".pdf")
    m = ARXIV_NEW.search(s) or ARXIV_OLD.search(s)
    return m.group(1) if m else ""


def find_arxiv(text: str | None) -> str:
    """arXiv id mentioned anywhere in text (extra field, url, ...)."""
    if not text:
        return ""
    m = re.search(r"arxiv(?:\.org/(?:abs|pdf)/|:\s*|\.)\s*([a-z\-]+(?:\.[A-Z]{2})?/\d{7}|\d{4}\.\d{4,5})", text, re.I)
    return m.group(1) if m else ""


def find_dois(text: str | None) -> list[str]:
    if not text:
        return []
    return [norm_doi(m.group(1)) for m in DOI_RE.finditer(text)]


def norm_title(s: str | None) -> str:
    if not s:
        return ""
    s = html.unescape(re.sub(r"<[^>]+>", " ", s))
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.lower()
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def title_similar(a: str, b: str, threshold: float = 92) -> bool:
    if not a or not b:
        return False
    return fuzz.ratio(a, b) >= threshold


def clean_text(s: str | None) -> str:
    if not s:
        return ""
    s = html.unescape(re.sub(r"<[^>]+>", " ", s))
    return re.sub(r"\s+", " ", s).strip()


def openalex_abstract(inv: dict | None) -> str:
    if not inv:
        return ""
    pos: list[tuple[int, str]] = []
    for word, idxs in inv.items():
        for i in idxs:
            pos.append((i, word))
    return " ".join(w for _, w in sorted(pos))


WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august",
          "september", "october", "november", "december"]


def parse_date(s: str | None, today: dt.date) -> dt.date:
    """ISO dates and the relative forms people use ("tomorrow", "Monday", "in 3 days")."""
    if s is None or str(s).strip() == "":
        return today + dt.timedelta(days=1)
    t = str(s).strip().lower()
    t = re.sub(r"^(on|for)\s+", "", t)
    try:
        return dt.date.fromisoformat(t)
    except ValueError:
        pass
    if t in ("today", "tonight"):
        return today
    if t in ("tomorrow", "tmrw", "tmr"):
        return today + dt.timedelta(days=1)
    if t in ("day after tomorrow", "the day after tomorrow", "overmorrow"):
        return today + dt.timedelta(days=2)
    m = re.fullmatch(r"(?:in\s+)?\+?(\d+)\s*(?:days?|d)?(?:\s+from now)?", t)
    if m:
        return today + dt.timedelta(days=int(m.group(1)))
    m = re.fullmatch(r"(next\s+)?(" + "|".join(WEEKDAYS) + r"|" + "|".join(w[:3] for w in WEEKDAYS) + r")", t)
    if m:
        name = m.group(2)
        wd = next(i for i, w in enumerate(WEEKDAYS) if w.startswith(name[:3]))
        delta = (wd - today.weekday()) % 7 or 7
        return today + dt.timedelta(days=delta)
    m = re.fullmatch(r"([a-z]+)\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?", t) or \
        re.fullmatch(r"(\d{1,2})(?:st|nd|rd|th)?\s+([a-z]+)\.?(?:,?\s+(\d{4}))?", t)
    if m:
        a, b, year = m.groups()
        mon_s, day_s = (a, b) if not a.isdigit() else (b, a)
        mon = next((i + 1 for i, mm in enumerate(MONTHS) if mm.startswith(mon_s[:3])), None)
        if mon:
            y = int(year) if year else today.year
            d = dt.date(y, mon, int(day_s))
            if not year and d < today:
                d = dt.date(y + 1, mon, int(day_s))
            return d
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?", t)
    if m:
        mon, day, year = int(m.group(1)), int(m.group(2)), m.group(3)
        y = int(year) + (2000 if year and len(year) == 2 else 0) if year else today.year
        return dt.date(y, mon, day)
    raise ValueError(f"can't parse date {s!r}; use YYYY-MM-DD, 'tomorrow', a weekday, or 'in N days'")


def long_date(d: dt.date) -> str:
    suffix = {1: "st", 2: "nd", 3: "rd", 21: "st", 22: "nd", 23: "rd", 31: "st"}.get(d.day, "th")
    return f"{d:%A, %B} {d.day}{suffix}, {d.year}"
