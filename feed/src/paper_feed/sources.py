"""Candidate sources: Semantic Scholar, arXiv, OpenAlex, Crossref, Unpaywall.

Every source returns Candidate objects; identity merging happens in dedupe.merge().
"""
from __future__ import annotations

import datetime as dt
import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any

from . import config, net
from .util import arxiv_from_doi, clean_text, is_arxiv_doi, norm_arxiv, norm_doi, norm_title, openalex_abstract

log = logging.getLogger("paper-feed.sources")

S2 = "https://api.semanticscholar.org"
S2_FIELDS = ("paperId,externalIds,title,abstract,year,publicationDate,venue,journal,citationCount,"
             "influentialCitationCount,openAccessPdf,authors,publicationTypes")
OA = "https://api.openalex.org"
OA_SELECT = ("id,doi,title,publication_date,publication_year,cited_by_count,is_retracted,type,"
             "primary_location,best_oa_location,locations,ids,abstract_inverted_index,authorships,referenced_works")


@dataclass
class Candidate:
    title: str
    doi: str = ""          # published (non-arXiv) DOI when known
    arxiv: str = ""
    s2: str = ""
    openalex: str = ""
    year: int | None = None
    pub_date: str = ""
    venue: str = ""
    abstract: str = ""
    authors: list[str] = field(default_factory=list)
    citations: int = 0
    is_retracted: bool = False
    oa_pdf: list[str] = field(default_factory=list)
    sources: set[str] = field(default_factory=set)
    lib_refs: int = 0      # how many library items cite it (library gap)
    cites_lib: int = 0     # how many library items it cites
    topic_hits: set[str] = field(default_factory=set)
    journal_ref: str = ""
    kind: str = ""         # published | preprint

    @property
    def norm(self) -> str:
        return norm_title(self.title)

    def ids(self) -> list[str]:
        out = []
        if self.doi:
            out.append("doi:" + self.doi)
        if self.arxiv:
            out.append("arxiv:" + self.arxiv)
        if self.s2:
            out.append("s2:" + self.s2)
        if self.openalex:
            out.append("oa:" + self.openalex)
        return out

    def absorb(self, o: "Candidate") -> None:
        for f in ("doi", "arxiv", "s2", "openalex", "venue", "abstract", "pub_date", "journal_ref"):
            if not getattr(self, f) and getattr(o, f):
                setattr(self, f, getattr(o, f))
        if len(o.abstract) > len(self.abstract):
            self.abstract = o.abstract
        if o.doi and not self.doi:
            self.doi = o.doi
        # published year beats preprint year
        if o.doi and o.year and (not self.year or o.kind == "published"):
            self.year = o.year
        self.year = self.year or o.year
        if not self.authors:
            self.authors = o.authors
        self.citations = max(self.citations, o.citations)
        self.is_retracted = self.is_retracted or o.is_retracted
        self.oa_pdf += [u for u in o.oa_pdf if u not in self.oa_pdf]
        self.sources |= o.sources
        self.topic_hits |= o.topic_hits
        self.lib_refs = max(self.lib_refs, o.lib_refs)
        self.cites_lib = max(self.cites_lib, o.cites_lib)
        if o.kind == "published":
            self.kind = "published"
        self.kind = self.kind or o.kind

    def finalize(self) -> None:
        if self.doi and is_arxiv_doi(self.doi):
            self.arxiv = self.arxiv or arxiv_from_doi(self.doi)
            self.doi = ""
        self.kind = "published" if self.doi else ("preprint" if self.arxiv else (self.kind or "published"))
        if self.kind == "preprint" and (not self.venue or self.venue.lower() in ("arxiv.org", "arxiv (cornell university)")):
            self.venue = "arXiv"


# ---- Semantic Scholar ---------------------------------------------------------

def _from_s2(p: dict, source: str) -> Candidate | None:
    if not p or not p.get("title"):
        return None
    ext = p.get("externalIds") or {}
    doi = norm_doi(ext.get("DOI"))
    arx = norm_arxiv(ext.get("ArXiv"))
    c = Candidate(
        title=clean_text(p["title"]), doi=doi, arxiv=arx, s2=p.get("paperId") or "",
        year=p.get("year"), pub_date=p.get("publicationDate") or "",
        venue=(p.get("journal") or {}).get("name") or p.get("venue") or "",
        abstract=clean_text(p.get("abstract")),
        authors=[a.get("name", "") for a in (p.get("authors") or [])],
        citations=p.get("citationCount") or 0, sources={source},
    )
    pdf = (p.get("openAccessPdf") or {}).get("url")
    if pdf:
        c.oa_pdf.append(pdf)
    c.finalize()
    return c


def s2_batch(ids: list[str], fields: str = S2_FIELDS, ttl: float = 30 * 86400) -> list[dict | None]:
    out: list[dict | None] = []
    for i in range(0, len(ids), 400):
        chunk = ids[i:i + 400]
        try:
            res = net.post(f"{S2}/graph/v1/paper/batch", {"ids": chunk}, params={"fields": fields}, ttl=ttl)
        except net.HTTPError as e:
            # S2 answers 400 "No valid paper ids given" when it knows none of the chunk
            if e.status != 400 or "No valid paper ids" not in e.body:
                raise
            res = None
        out.extend(res if isinstance(res, list) else [None] * len(chunk))
    return out


def s2_library(lib_ids: list[str]) -> dict[str, dict]:
    """S2 records (with references) for library items, keyed by the id we asked with."""
    recs = s2_batch(lib_ids, fields="paperId,externalIds,title,year,references.externalIds,references.paperId")
    return {i: r for i, r in zip(lib_ids, recs) if r}


def s2_recommendations(pos: list[str], neg: list[str], limit: int = 100) -> list[Candidate]:
    if not pos:
        return []
    res = net.post(f"{S2}/recommendations/v1/papers", {"positivePaperIds": pos[:100], "negativePaperIds": neg[:100]},
                   params={"limit": limit, "fields": S2_FIELDS}, ttl=20 * 3600)
    return [c for c in (_from_s2(p, "s2-recs") for p in (res or {}).get("recommendedPapers", [])) if c]


def s2_search(query: str, limit: int = 40, year: str | None = None) -> list[Candidate]:
    params: dict[str, Any] = {"query": query, "limit": limit, "fields": S2_FIELDS}
    if year:
        params["year"] = year
    res = net.get(f"{S2}/graph/v1/paper/search", params=params, ttl=3 * 86400)
    return [c for c in (_from_s2(p, "s2-search") for p in (res or {}).get("data", [])) if c]


def s2_details(ids: list[str]) -> list[Candidate | None]:
    return [_from_s2(p, "s2") if p else None for p in s2_batch(ids)]


def _s2_one(sid: str) -> Candidate | None:
    try:
        return s2_details([sid])[0]
    except net.HTTPError as e:
        log.warning("S2 lookup of %s failed (%s); trying the other sources", sid, e)
        return None


# ---- arXiv ----------------------------------------------------------------------

ATOM = {"a": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}


def _arxiv_query(search: str, max_results: int) -> list[Candidate]:
    text = net.get("https://export.arxiv.org/api/query",
                   params={"search_query": search, "sortBy": "submittedDate", "sortOrder": "descending",
                           "max_results": max_results}, ttl=6 * 3600)
    if not isinstance(text, str):
        return []
    try:
        root = ET.fromstring(text)
    except ET.ParseError as e:
        log.warning("arXiv parse error: %s", e)
        return []
    out = []
    for e in root.findall("a:entry", ATOM):
        aid = norm_arxiv(e.findtext("a:id", "", ATOM))
        if not aid:
            continue
        pub = e.findtext("a:published", "", ATOM)[:10]
        c = Candidate(
            title=clean_text(e.findtext("a:title", "", ATOM)), arxiv=aid,
            doi=norm_doi(e.findtext("arxiv:doi", "", ATOM)),
            year=int(pub[:4]) if pub else None, pub_date=pub,
            abstract=clean_text(e.findtext("a:summary", "", ATOM)),
            authors=[clean_text(a.findtext("a:name", "", ATOM)) for a in e.findall("a:author", ATOM)],
            journal_ref=clean_text(e.findtext("arxiv:journal_ref", "", ATOM)),
            sources={"arxiv"},
        )
        c.venue = "arXiv"
        c.finalize()
        out.append(c)
    return out


def arxiv_recent(cfg: config.Config, today: dt.date) -> list[Candidate]:
    start = (today - dt.timedelta(days=cfg.arxiv_days)).strftime("%Y%m%d0000")
    end = today.strftime("%Y%m%d2359")
    window = f"submittedDate:[{start} TO {end}]"
    out: list[Candidate] = []
    if cfg.arxiv_narrow:
        narrow = " OR ".join(f"cat:{c}" for c in cfg.arxiv_narrow)
        out += _arxiv_query(f"({narrow}) AND {window}", 400)
    if cfg.arxiv_broad and cfg.arxiv_broad_terms:
        broad = " OR ".join(f"cat:{c}" for c in cfg.arxiv_broad)
        terms = " OR ".join(f'abs:"{t}"' if " " in t else f"abs:{t}" for t in cfg.arxiv_broad_terms)
        out += _arxiv_query(f"({broad}) AND ({terms}) AND {window}", 300)
    return out


def arxiv_search(query: str, limit: int = 40) -> list[Candidate]:
    words = [w for w in re.findall(r"[A-Za-z0-9\-]+", query) if len(w) > 2]
    if not words:
        return []
    q = " AND ".join(f"all:{w}" for w in words[:6])
    return _arxiv_query(q, limit)


# ---- OpenAlex ----------------------------------------------------------------------

def _from_openalex(w: dict, source: str) -> Candidate | None:
    if not w or not w.get("title"):
        return None
    doi = norm_doi(w.get("doi"))
    arx = ""
    for loc in w.get("locations") or []:
        u = (loc.get("landing_page_url") or "") + " " + (loc.get("pdf_url") or "")
        a = norm_arxiv(u) if "arxiv.org" in u else ""
        if not a and (loc.get("doi") or "").lower().find("10.48550/arxiv.") >= 0:
            a = arxiv_from_doi(loc["doi"])
        if a:
            arx = a
            break
    src = ((w.get("primary_location") or {}).get("source") or {})
    c = Candidate(
        title=clean_text(w["title"]), doi=doi, arxiv=arx, openalex=(w.get("id") or "").rsplit("/", 1)[-1],
        year=w.get("publication_year"), pub_date=w.get("publication_date") or "",
        venue=src.get("display_name") or "", abstract=clean_text(openalex_abstract(w.get("abstract_inverted_index"))),
        authors=[(a.get("author") or {}).get("display_name", "") for a in (w.get("authorships") or [])],
        citations=w.get("cited_by_count") or 0, is_retracted=bool(w.get("is_retracted")), sources={source},
    )
    best = (w.get("best_oa_location") or {}).get("pdf_url")
    if best:
        c.oa_pdf.append(best)
    c.finalize()
    return c


def openalex_works(filter_: str, *, sort: str = "", per_page: int = 50, search: str = "",
                   source: str = "openalex", ttl: float = 86400) -> list[Candidate]:
    params: dict[str, Any] = {"filter": filter_, "per-page": per_page, "select": OA_SELECT}
    if sort:
        params["sort"] = sort
    if search:
        params["search"] = search
    try:
        res = net.get(f"{OA}/works", params=params, ttl=ttl)
    except net.BudgetExceeded as e:
        log.warning("OpenAlex skipped: %s", e)
        return []
    return [c for c in (_from_openalex(w, source) for w in (res or {}).get("results", [])) if c]


def openalex_raw(filter_: str, per_page: int = 50, ttl: float = 30 * 86400) -> list[dict]:
    try:
        res = net.get(f"{OA}/works", params={"filter": filter_, "per-page": per_page, "select": OA_SELECT}, ttl=ttl)
    except net.BudgetExceeded as e:
        log.warning("OpenAlex skipped: %s", e)
        return []
    return (res or {}).get("results", [])


def openalex_by_dois(dois: list[str]) -> list[dict]:
    out: list[dict] = []
    for i in range(0, len(dois), 40):
        chunk = [d for d in dois[i:i + 40] if "|" not in d and "," not in d]
        if chunk:
            out += openalex_raw("doi:" + "|".join(chunk))
    return out


def openalex_citing(work_ids: list[str], since: dt.date) -> list[Candidate]:
    out: list[Candidate] = []
    for i in range(0, len(work_ids), 50):
        ids = "|".join(work_ids[i:i + 50])
        flt = f"cites:{ids},from_publication_date:{since.isoformat()},has_abstract:true"
        out += openalex_works(flt, sort="cited_by_count:desc", per_page=100, source="openalex-citing")
        out += openalex_works(flt, sort="publication_date:desc", per_page=100, source="openalex-citing")
    return out


def openalex_search(query: str, since: dt.date | None = None, per_page: int = 40) -> list[Candidate]:
    flt = "has_abstract:true"
    if since:
        flt += f",from_publication_date:{since.isoformat()}"
    return openalex_works(flt, search=query, per_page=per_page, source="openalex-search", ttl=3 * 86400)


def openalex_retracted(doi: str) -> bool:
    try:
        w = net.get(f"{OA}/works/doi:{doi}", params={"select": "id,is_retracted"}, ttl=7 * 86400)
        return bool((w or {}).get("is_retracted"))
    except (net.HTTPError, net.BudgetExceeded):
        return False


# ---- Crossref / Unpaywall -------------------------------------------------------------

def crossref(doi: str) -> dict:
    try:
        res = net.get(f"https://api.crossref.org/works/{doi}", ttl=30 * 86400)
        return (res or {}).get("message") or {}
    except net.HTTPError:
        return {}


def _cr_date(m: dict, key: str) -> str:
    parts = ((m.get(key) or {}).get("date-parts") or [[None]])[0]
    if not parts or parts[0] is None:
        return ""
    return "-".join(f"{p:02d}" if i else str(p) for i, p in enumerate(parts))


def crossref_dates(m: dict) -> dict[str, str]:
    return {k: _cr_date(m, k) for k in ("published-print", "published-online", "issued", "published")}


def crossref_retracted(m: dict) -> bool:
    for u in m.get("updated-by") or []:
        if str(u.get("type", "")).lower() in ("retraction", "removal", "withdrawal"):
            return True
    for u in m.get("update-to") or []:
        if str(u.get("type", "")).lower() in ("retraction", "removal", "withdrawal"):
            # this record is itself a retraction notice
            return True
    rel = m.get("relation") or {}
    return any(k in rel for k in ("is-retracted-by",))


def normalize_crossref(c: Candidate) -> None:
    """Fill venue/dates from Crossref; prefer the issue date over the online date."""
    if not c.doi:
        return
    m = crossref(c.doi)
    if not m:
        return
    if crossref_retracted(m):
        c.is_retracted = True
    ct = m.get("container-title") or []
    if ct and (not c.venue or c.venue == "arXiv"):
        c.venue = clean_text(ct[0])
    d = crossref_dates(m)
    issue = d["published-print"] or d["issued"]
    if issue:
        c.pub_date = issue if len(issue) >= 7 else c.pub_date or issue
        c.year = int(issue[:4])
    if not c.abstract and m.get("abstract"):
        c.abstract = clean_text(m["abstract"])
    c.kind = "published"


# only fields zotero-mcp maps: it pins a CSL `id` as the citation key and dumps unknown keys into Extra
CSL_KEYS = ("type", "title", "title-short", "author", "editor", "issued", "container-title", "publisher",
            "publisher-place", "volume", "issue", "page", "number-of-pages", "genre", "ISBN", "ISSN", "URL",
            "language", "abstract")


def doi_csl(doi: str) -> dict:
    """CSL JSON from the DOI's registration agency via doi.org, for DOIs Crossref lacks (DataCite, mEDRA)."""
    try:
        res = net.get(f"https://doi.org/{doi}", headers={"Accept": "application/vnd.citationstyles.csl+json"},
                      ttl=30 * 86400)
    except net.HTTPError:
        return {}
    if not isinstance(res, dict) or not res.get("title"):
        return {}
    return {**{k: res[k] for k in CSL_KEYS if res.get(k)}, "DOI": doi}


def _from_csl(m: dict, doi: str) -> Candidate:
    issued = _cr_date(m, "issued")
    ct = m.get("container-title") or ""
    if isinstance(ct, list):
        ct = ct[0] if ct else ""
    c = Candidate(title=clean_text(m["title"]), doi=doi, sources={"doi.org"},
                  authors=[(a.get("literal") or f"{a.get('given', '')} {a.get('family', '')}").strip()
                           for a in m.get("author") or []],
                  year=int(issued[:4]) if issued else None, pub_date=issued, abstract=clean_text(m.get("abstract")),
                  venue=clean_text(ct or m.get("publisher")), kind="published")
    c.finalize()
    return c


def unpaywall_pdfs(doi: str) -> list[str]:
    if not config.env("CONTACT_EMAIL"):
        return []
    try:
        res = net.get(f"https://api.unpaywall.org/v2/{doi}", ttl=7 * 86400)
    except net.HTTPError:
        return []
    urls = []
    for loc in [(res or {}).get("best_oa_location")] + ((res or {}).get("oa_locations") or []):
        if loc and loc.get("url_for_pdf") and loc["url_for_pdf"] not in urls:
            urls.append(loc["url_for_pdf"])
    return urls


def resolve_identifier(ident: str) -> Candidate | None:
    """DOI, arXiv id/URL, S2 id or title → Candidate with metadata."""
    from .util import find_dois
    s = ident.strip()
    doi = norm_doi(s) if re.match(r"^(https?://(dx\.)?doi\.org/|doi:)?10\.\d{4,9}/", s, re.I) else ""
    if not doi:
        ds = find_dois(s)
        doi = ds[0] if ds and "doi.org" in s else ""
    arx = "" if doi else (norm_arxiv(s) if re.search(r"arxiv|^\d{4}\.\d{4,5}(v\d+)?$|^[a-z\-]+/\d{7}$", s, re.I) else "")
    if doi and is_arxiv_doi(doi):
        arx, doi = arxiv_from_doi(doi), ""
    if doi:
        found = _s2_one(f"DOI:{doi}")
        if found:
            found.doi = found.doi or doi
            found.finalize()
            return found
        m = crossref(doi)
        if m:
            c = Candidate(title=clean_text((m.get("title") or [""])[0]), doi=doi, sources={"crossref"},
                          authors=[f"{a.get('given', '')} {a.get('family', '')}".strip() for a in m.get("author") or []],
                          abstract=clean_text(m.get("abstract")))
            normalize_crossref(c)
            c.finalize()
            return c
        m = doi_csl(doi)
        return _from_csl(m, doi) if m else None
    if arx:
        found = _s2_one(f"ARXIV:{arx}")
        if found:
            return found
        try:
            text = net.get("https://export.arxiv.org/api/query", params={"id_list": arx}, ttl=86400)
            root = ET.fromstring(text)
            e = root.find("a:entry", ATOM)
            if e is not None and e.findtext("a:title", "", ATOM):
                pub = e.findtext("a:published", "", ATOM)[:10]
                c = Candidate(title=clean_text(e.findtext("a:title", "", ATOM)), arxiv=arx,
                              doi=norm_doi(e.findtext("arxiv:doi", "", ATOM)), year=int(pub[:4]) if pub else None,
                              pub_date=pub, abstract=clean_text(e.findtext("a:summary", "", ATOM)),
                              authors=[clean_text(a.findtext("a:name", "", ATOM)) for a in e.findall("a:author", ATOM)],
                              venue="arXiv", sources={"arxiv"})
                c.finalize()
                return c
        except (net.HTTPError, ET.ParseError, TypeError):
            pass
        return None
    if re.fullmatch(r"[0-9a-f]{40}", s):
        return s2_details([s])[0]
    hits = s2_search(s, limit=5)
    for h in hits:
        from .util import title_similar
        if title_similar(h.norm, norm_title(s), 85):
            return h
    return None
