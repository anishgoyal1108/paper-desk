"""What you already have (Zotero incl. trash, the vault, feed history) and candidate merging."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

from rapidfuzz import fuzz, process

from . import config, db, zotero
from .sources import Candidate
from .util import arxiv_from_doi, find_arxiv, find_dois, is_arxiv_doi, norm_arxiv, norm_doi, norm_title

log = logging.getLogger("paper-feed.dedupe")

ARCHIVE_NAME = config.ARCHIVE_NAME  # "" = no archive collection


@dataclass
class LibItem:
    key: str
    title: str
    norm: str
    doi: str = ""
    arxiv: str = ""
    year: int | None = None
    abstract: str = ""
    collections: list[str] = field(default_factory=list)
    deleted: bool = False
    citekey: str = ""
    item_type: str = ""
    active: bool = False
    status: str = ""  # vault literature-note status, if any


@dataclass
class Known:
    dois: dict[str, str] = field(default_factory=dict)      # doi -> where
    arxivs: dict[str, str] = field(default_factory=dict)
    titles: list[str] = field(default_factory=list)          # normalized titles
    title_src: list[str] = field(default_factory=list)
    blocked: dict[str, str] = field(default_factory=dict)    # seen-key -> reason (never recommend again)

    def add(self, where: str, doi: str = "", arxiv: str = "", title: str = "") -> None:
        if doi:
            if is_arxiv_doi(doi):
                arxiv = arxiv or arxiv_from_doi(doi)
            else:
                self.dois.setdefault(doi, where)
        if arxiv:
            self.arxivs.setdefault(arxiv, where)
        t = norm_title(title)
        if len(t) >= 12:
            self.titles.append(t)
            self.title_src.append(where)

    def match(self, c: Candidate) -> str:
        """Where c is already known, or ''."""
        if c.doi and c.doi in self.dois:
            return self.dois[c.doi]
        if c.arxiv and c.arxiv in self.arxivs:
            return self.arxivs[c.arxiv]
        for k in c.ids():
            if k in self.blocked:
                return "feed:" + self.blocked[k]
        t = c.norm
        if len(t) >= 12 and self.titles:
            hit = process.extractOne(t, self.titles, scorer=fuzz.ratio, score_cutoff=92)
            if hit:
                return self.title_src[hit[2]]
        return ""


def zotero_library() -> tuple[list[LibItem], dict[str, dict]]:
    cols = {c["key"]: c["data"] for c in zotero.collections()}
    archive_keys = set()
    for k, d in cols.items():
        if ARCHIVE_NAME and d["name"] == ARCHIVE_NAME:
            archive_keys.add(k)
    # subcollections of the archive
    changed = True
    while changed:
        changed = False
        for k, d in cols.items():
            if d.get("parentCollection") in archive_keys and k not in archive_keys:
                archive_keys.add(k)
                changed = True
    items = []
    for it in zotero.items_all(include_trashed=True):
        d = it["data"]
        doi = norm_doi(d.get("DOI"))
        arx = arxiv_from_doi(doi) if is_arxiv_doi(doi) else ""
        if is_arxiv_doi(doi):
            doi = ""
        arx = arx or norm_arxiv(d.get("archiveID", "")) or find_arxiv(d.get("extra")) or \
            (norm_arxiv(d.get("url")) if "arxiv.org" in d.get("url", "") else "")
        year = None
        pd = (it.get("meta") or {}).get("parsedDate", "")
        if pd[:4].isdigit():
            year = int(pd[:4])
        colls = d.get("collections", [])
        items.append(LibItem(
            key=it["key"], title=d.get("title", ""), norm=norm_title(d.get("title")), doi=doi, arxiv=arx,
            year=year, abstract=d.get("abstractNote", ""), collections=colls, deleted=bool(d.get("deleted")),
            citekey=d.get("citationKey", ""), item_type=d.get("itemType", ""),
            active=bool(colls) and not any(c in archive_keys for c in colls) and not d.get("deleted"),
        ))
    return items, {"collections": cols, "archive_keys": archive_keys}


FM_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---", re.S)


def _fm_value(fm: str, key: str) -> str:
    m = re.search(rf"^{key}:[ \t]*(.*)$", fm, re.M)
    if not m:
        return ""
    v = m.group(1).strip()
    if v.startswith(("\"", "'")) and len(v) > 1:
        v = v[1:-1]
    return v


def vault_index(known: Known) -> dict[str, str]:
    """Adds vault titles/ids to `known`; returns {citekey: status} for literature notes."""
    statuses: dict[str, str] = {}
    for folder in config.NOTE_DIRS:
        root = config.VAULT / folder
        for p in root.rglob("*.md"):
            if config.FEED_REL in str(p):
                continue
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            m = FM_RE.match(text)
            fm = m.group(1) if m else ""
            where = f"vault:{p.relative_to(config.VAULT)}"
            title = _fm_value(fm, "title")
            doi = norm_doi(_fm_value(fm, "doi"))
            arx = norm_arxiv(_fm_value(fm, "arxiv"))
            known.add(where, doi=doi, arxiv=arx, title=title)
            ck =_fm_value(fm, "citekey")
            if ck:
                statuses[ck] = _fm_value(fm, "status")
            # DOI / arXiv links anywhere (clippings' link:, bodies)
            for d in find_dois(" ".join(re.findall(r"doi\.org/\S+", text))):
                known.add(where, doi=d)
            for a in re.findall(r"arxiv\.org/(?:abs|pdf)/([\w.\-/]+)", text):
                na = norm_arxiv(a)
                if na:
                    known.add(where, arxiv=na)
    for p in (pdf for root in (*(config.VAULT / d for d in config.PDF_DIRS), config.RESEARCH) for pdf in root.rglob("*.pdf")):
        parts = p.stem.split(" - ")
        title = parts[2] if len(parts) >= 3 else p.stem
        known.add(f"vault:{p.relative_to(config.VAULT)}", title=re.sub(r" \d+$", "", title))
    return statuses


def feed_history(known: Known) -> None:
    for r in db.q("SELECT key, reason FROM seen WHERE reason IN ('recommended','dismissed','disliked','retracted')"):
        known.blocked[r["key"]] = r["reason"]
    for r in db.q("""SELECT p.doi, p.arxiv, p.title FROM recommendations rec JOIN papers p ON p.id=rec.paper_id
                     WHERE rec.state NOT IN ('dropped')"""):
        known.add("feed:recommended", doi=r["doi"] or "", arxiv=r["arxiv"] or "", title=r["title"])


def build_known(lib: list[LibItem]) -> tuple[Known, dict[str, str]]:
    known = Known()
    for it in lib:
        known.add("zotero-trash" if it.deleted else f"zotero:{it.key}", doi=it.doi, arxiv=it.arxiv, title=it.title)
    statuses = vault_index(known)
    feed_history(known)
    return known, statuses


def merge(cands: list[Candidate]) -> list[Candidate]:
    """Union candidates that share any id or an exact normalized title (preprint <-> published)."""
    out: list[Candidate] = []
    index: dict[str, Candidate] = {}
    for c in cands:
        if not c.title:
            continue
        keys = c.ids() + (["t:" + c.norm] if len(c.norm) >= 12 else [])
        hit = next((index[k] for k in keys if k in index), None)
        if hit is None:
            out.append(c)
            hit = c
        else:
            hit.absorb(c)
        for k in hit.ids() + keys:
            index.setdefault(k, hit)
    for c in out:
        c.finalize()
    return out
