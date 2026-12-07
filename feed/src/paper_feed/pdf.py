"""PDF prefetch (publisher recipes work on a campus or library network) + validation."""
from __future__ import annotations

import html
import logging
import re
import shutil
import subprocess
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit

from rapidfuzz import fuzz

from . import config
from .sources import Candidate, unpaywall_pdfs
from .util import norm_title

log = logging.getLogger("paper-feed.pdf")

UA = "Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0"
# APS DOIs are case-sensitive in their PDF URLs: canonical journal prefix -> URL code
APS_JOURNALS = {
    "PhysRevLett": "prl", "PhysRevX": "prx", "PhysRevA": "pra", "PhysRevB": "prb", "PhysRevC": "prc",
    "PhysRevD": "prd", "PhysRevE": "pre", "PhysRevResearch": "prresearch", "PhysRevApplied": "prapplied",
    "RevModPhys": "rmp", "PRXQuantum": "prxquantum", "PhysRevFluids": "prfluids", "PhysRevMaterials": "prmaterials",
    "PhysRevAccelBeams": "prab", "PhysRevPhysEducRes": "prper", "PRXEnergy": "prxenergy", "PRXLife": "prxlife",
}


@dataclass
class FetchResult:
    ok: bool
    path: Path | None = None
    source: str = ""        # publisher | oa | preprint
    method: str = ""
    url: str = ""
    tried: list[tuple[str, str]] = field(default_factory=list)
    links: list[str] = field(default_factory=list)


class Session:
    def __init__(self, workdir: Path):
        self.dir = workdir
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.jar = self.dir / "cookies.txt"
        self.cap = config.load().pdf_max_mb * 1024 * 1024

    def get(self, url: str, referer: str = "", out: Path | None = None) -> tuple[int, str, str, Path]:
        out = out or self.dir / f"r-{uuid.uuid4().hex[:8]}"
        cmd = ["curl", "-sS", "-L", "--max-redirs", "12", "-A", UA, "-b", str(self.jar), "-c", str(self.jar),
               "--compressed", "--max-time", "150", "--connect-timeout", "20", "--max-filesize", str(self.cap),
               "--speed-limit", "2000", "--speed-time", "30",  # bot walls (SPIE) stall instead of refusing
               "-H", "Accept: text/html,application/xhtml+xml,application/pdf;q=0.9,*/*;q=0.8",
               "-H", "Accept-Language: en-US,en;q=0.5", "-o", str(out),
               "-w", "%{http_code}\t%{url_effective}\t%{content_type}"]
        if referer:
            cmd += ["-e", referer]
        cmd.append(url)
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        except subprocess.TimeoutExpired:
            return 0, url, "", out
        parts = (r.stdout.strip().split("\t") + ["", "", ""])[:3]
        try:
            code = int(parts[0])
        except ValueError:
            code = 0
        return code, parts[1] or url, parts[2], out

    def landing(self, doi: str) -> str:
        code, final, _, out = self.get(f"https://doi.org/{doi}")
        out.unlink(missing_ok=True)
        return final if code else ""


def _text(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _is_pdf(p: Path) -> bool:
    try:
        with p.open("rb") as f:
            return f.read(5).startswith(b"%PDF")
    except OSError:
        return False


def validate(p: Path, title: str, cap_mb: int) -> tuple[bool, str]:
    try:
        size = p.stat().st_size
    except OSError:
        return False, "missing"
    if size < 10_000:
        return False, f"too small ({size} B)"
    if size > cap_mb * 1024 * 1024:
        return False, f"over {cap_mb} MB"
    if not _is_pdf(p):
        return False, "not a PDF (no %PDF magic)"
    info = subprocess.run(["pdfinfo", str(p)], capture_output=True, text=True, timeout=60)
    m = re.search(r"^Pages:\s+(\d+)", info.stdout, re.M)
    pages = int(m.group(1)) if m else 0
    if pages < 2:
        return False, f"pdfinfo: {pages} pages"
    txt = subprocess.run(["pdftotext", "-f", "1", "-l", "2", str(p), "-"], capture_output=True, text=True,
                         timeout=60).stdout
    nt, nx = norm_title(title), norm_title(txt)
    if not nt:
        return True, f"{pages} pages"
    score = fuzz.partial_ratio(nt, nx) if nx else 0
    words = [w for w in nt.split() if len(w) > 3]
    frac = (sum(1 for w in words if w in nx) / len(words)) if words else 0
    if score < 85 and frac < 0.8:
        return False, f"title not on first pages (match {score:.0f}, words {frac:.0%})"
    return True, f"{pages} pages, title match {max(score, frac * 100):.0f}"


def _publisher_urls(s: Session, doi: str) -> list[tuple[str, str]]:
    """(method, url) attempts for the publisher copy; some need the DOI landing URL."""
    prefix, suffix = doi.split("/", 1)
    if prefix == "10.1038":
        return [("nature", f"https://www.nature.com/articles/{suffix}.pdf")]
    if prefix == "10.1103":
        head, _, rest = suffix.partition(".")
        canon = next((k for k in APS_JOURNALS if k.lower() == head.lower()), "")
        if canon:
            return [("aps", f"https://journals.aps.org/{APS_JOURNALS[canon]}/pdf/10.1103/{canon}.{rest.upper()}")]
    if prefix == "10.48550":
        return []
    return [("landing", "")]


def _fetch_pdf(s: Session, url: str, referer: str = "") -> tuple[Path | None, str]:
    code, final, ctype, out = s.get(url, referer)
    if code == 200 and _is_pdf(out):
        return out, f"200 {final}"
    note = f"{code} {ctype.split(';')[0]} {final[:90]}"
    if code == 200 and "html" in ctype:
        # IEEE stampPDF wraps the PDF in a frame
        page = _text(out)
        m = re.search(r'<iframe[^>]+src="([^"]+)"', page) or re.search(r'"(https://ieeexplore\.ieee\.org/[^"]+\.pdf[^"]*)"', page)
        if m and "ieee" in final:
            inner = urljoin(final, html.unescape(m.group(1)))
            code2, final2, _, out2 = s.get(inner, final)
            if code2 == 200 and _is_pdf(out2):
                out.unlink(missing_ok=True)
                return out2, f"200 {final2}"
            note += f" | iframe {code2}"
    out.unlink(missing_ok=True)
    return None, note


def _optica(s: Session, landing: str) -> tuple[Path | None, str]:
    u = urlsplit(landing)
    uri = (parse_qs(u.query).get("uri") or [""])[0]
    journal = u.path.strip("/").split("/")[0]
    if not uri or not journal:
        return None, f"no uri in {landing}"
    abstract = f"https://opg.optica.org/{journal}/abstract.cfm?uri={uri}"
    view = f"https://opg.optica.org/{journal}/viewmedia.cfm?uri={uri}&seq=0"
    code, final, ctype, out = s.get(view, abstract)
    if code == 200 and _is_pdf(out):
        return out, "viewmedia direct"
    page = _text(out)
    out.unlink(missing_ok=True)
    m = re.search(r"""['"](/checkjs\.cfm\?[^'"]+)['"]""", page)
    if m:
        c2, f2, _, o2 = s.get(urljoin(final, html.unescape(m.group(1))), final)
        page += _text(o2)
        o2.unlink(missing_ok=True)
    m = re.search(r"""window\.location\.replace\(\s*['"]([^'"]+)['"]""", page)
    target = urljoin(final, html.unescape(m.group(1))) if m else view
    code, final, ctype, out = s.get(target, abstract)
    if code == 200 and _is_pdf(out):
        return out, f"js-check -> {final[:80]}"
    page = _text(out)
    out.unlink(missing_ok=True)
    m = re.search(r"""(/directpdfaccess/[^'"\s]+\.pdf[^'"\s]*)""", page)
    if m:
        link = urljoin("https://opg.optica.org/", html.unescape(m.group(1)))
        code, final, ctype, out = s.get(link, target)
        if code == 200 and _is_pdf(out):
            return out, "directpdfaccess"
        out.unlink(missing_ok=True)
        return None, f"directpdfaccess {code}"
    return None, f"optica: no pdf link (last {code})"


def _landing_pdf(s: Session, doi: str) -> tuple[Path | None, str, str]:
    """Resolve the DOI; use publisher-specific recipes or the citation_pdf_url meta tag."""
    code, landing, ctype, out = s.get(f"https://doi.org/{doi}")
    page = _text(out)
    if code == 200 and _is_pdf(out):
        return out, "doi -> pdf", landing
    out.unlink(missing_ok=True)
    host = urlsplit(landing).hostname or ""
    if "ieeexplore.ieee.org" in host:
        m = re.search(r"/document/(\d+)", landing)
        if m:
            p, note = _fetch_pdf(s, f"https://ieeexplore.ieee.org/stampPDF/getPDF.jsp?tp=&arnumber={m.group(1)}", landing)
            return p, f"ieee {note}", landing
    if "opg.optica.org" in host:
        p, note = _optica(s, landing)
        return p, f"optica {note}", landing
    if code in (401, 403) or not code:
        return None, f"landing {code} {host}", landing
    m = re.search(r"""<meta[^>]+name=["']citation_pdf_url["'][^>]+content=["']([^"']+)["']""", page, re.I) or \
        re.search(r"""<meta[^>]+content=["']([^"']+)["'][^>]+name=["']citation_pdf_url["']""", page, re.I)
    if m:
        p, note = _fetch_pdf(s, urljoin(landing, html.unescape(m.group(1))), landing)
        return p, f"citation_pdf_url {note}", landing
    return None, f"landing {code} {host}: no citation_pdf_url", landing


def fetch(c: Candidate, key: str) -> FetchResult:
    """Publisher first (campus), then open access, then the arXiv preprint."""
    cfg = config.load()
    work = config.PDF_CACHE / f"work-{key}"
    s = Session(work)
    res = FetchResult(ok=False)
    final = config.PDF_CACHE / f"{key}.pdf"

    def accept(p: Path | None, source: str, method: str, url: str = "") -> bool:
        if not p:
            return False
        ok, why = validate(p, c.title, cfg.pdf_max_mb)
        res.tried.append((method, ("ok: " if ok else "invalid: ") + why))
        if ok:
            shutil.move(str(p), final)
            res.ok, res.path, res.source, res.method, res.url = True, final, source, method, url
            return True
        p.unlink(missing_ok=True)
        return False

    try:
        landing = ""
        if c.doi:
            for method, url in _publisher_urls(s, c.doi):
                if method == "landing":
                    p, note, landing = _landing_pdf(s, c.doi)
                    res.tried.append(("publisher", note))
                    if accept(p, "publisher", "publisher:" + note.split()[0], landing):
                        return res
                else:
                    p, note = _fetch_pdf(s, url)
                    res.tried.append((method, note))
                    if accept(p, "publisher", method, url):
                        return res
            oa = list(c.oa_pdf)
            for u in unpaywall_pdfs(c.doi):
                if u not in oa:
                    oa.append(u)
            for u in oa:
                if "arxiv.org" in u:
                    continue
                p, note = _fetch_pdf(s, u)
                res.tried.append(("oa", note))
                if accept(p, "oa", "oa", u):
                    return res
        if c.arxiv:
            u = f"https://arxiv.org/pdf/{c.arxiv}"
            p, note = _fetch_pdf(s, u)
            res.tried.append(("arxiv", note))
            if accept(p, "preprint", "arxiv", u):
                return res
        links = []
        if c.doi:
            links += [f"https://doi.org/{c.doi}", config.EZPROXY + f"https://doi.org/{c.doi}"]
        if c.arxiv:
            links.append(f"https://arxiv.org/abs/{c.arxiv}")
        res.links = links
        return res
    finally:
        shutil.rmtree(work, ignore_errors=True)
