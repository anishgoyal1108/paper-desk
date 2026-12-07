"""Vault writers: literature-note stubs (Zotero Integration schema) and daily digest notes."""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import tempfile
from pathlib import Path

from . import config, db
from .util import long_date

SKIP_DIRS = {".git", ".obsidian", ".obsidian-mobile", ".trash", "node_modules", *config.SKIP_DIRS}


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".pf-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def find_citekey_note(citekey: str) -> Path | None:
    pat = re.compile(rf"^citekey:\s*{re.escape(citekey)}\s*$", re.M)
    for root, dirs, files in os.walk(config.VAULT):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
        for f in files:
            if not f.endswith(".md"):
                continue
            p = Path(root) / f
            try:
                with p.open(encoding="utf-8", errors="replace") as fh:
                    head = fh.read(4000)
            except OSError:
                continue
            if pat.search(head):
                return p
    return None


def _q(s: str) -> str:
    return (s or "").replace('"', "'")


def _year(item: dict) -> str:
    pd = (item.get("meta") or {}).get("parsedDate", "")
    return pd[:4] if pd[:4].isdigit() else ""


def _local_date(iso: str) -> str:
    try:
        return dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(config.TZ).date().isoformat()
    except ValueError:
        return iso[:10]


def stub_text(item: dict, citekey: str, pdf_rel: str, att_key: str, feed_date: str | None) -> str:
    """Byte-for-byte what the Zotero Integration literature-note template renders on a first import with no
    annotations (plus `feed:`), minus the `%% Import Date %%` footer so a later Ctrl+Alt+Z still
    counts as a first import and keeps the persist blocks."""
    d = item["data"]
    creators = d.get("creators") or []
    authors = [c for c in creators if str(c.get("creatorType", "")).startswith("author")] or creators
    venue = next((d.get(k) for k in ("publicationTitle", "proceedingsTitle", "conferenceName", "university",
                                     "institution", "repository", "publisher") if d.get(k)), "")
    pdf_name = pdf_rel.split("/")[-1] if pdf_rel else ""
    pdf_dir = pdf_rel.split("/")[-2] if pdf_rel and "/" in pdf_rel else ""
    title = d.get("title", "")
    year = _year(item)
    lines = ["---", "type: literature", f"citekey: {citekey}", f'title: "{_q(title)}"', "aliases:",
             f'  - "{_q(title)}"', "authors:"]
    for c in authors:
        name = c.get("name") or f"{c.get('firstName', '')} {c.get('lastName', '')}"
        lines.append(f'  - "{name}"')
    lines += [
        f"year: {year}",
        f'venue: "{_q(venue)}"',
        f'doi: "{d.get("DOI", "")}"',
        f'url: "{d.get("url", "")}"',
        f'zotero: "zotero://select/items/@{citekey}"',
        f'pdf: "{f"[[{pdf_name}]]" if pdf_name else ""}"',
        f'topic: "{pdf_dir}"',
        f"archive: {'true' if config.ARCHIVE_NAME and config.ARCHIVE_NAME in pdf_rel else 'false'}",
        "status: unread",
        "highlights: 0",
        f"added: {_local_date(d.get('dateAdded', ''))}",
    ]
    if feed_date:
        lines.append(f"feed: {feed_date}")
    lines += ["tags:", "  - literature", "---"]
    names = []
    for c in authors[:3]:
        names.append(c.get("lastName") or c.get("name") or "")
    who = ", ".join(names) + (" et al." if len(authors) > 3 else "")
    doi = d.get("DOI", "")
    src = f"> {who} — *{venue}*, {year}." + (f" [doi:{doi}](https://doi.org/{doi})" if doi else "")
    pdf_line = f"> PDF: {f'[[{pdf_name}]]' if pdf_name else 'none'} · [Zotero](zotero://select/items/@{citekey})"
    if att_key:
        pdf_line += f" · [Open in Zotero](zotero://open-pdf/library/items/{att_key})"
    body = "\n".join(lines) + f"\n# {title}\n\n> [!info] Source\n{src}\n{pdf_line}\n"
    abstract = re.sub(r"\n+", " ", d.get("abstractNote", "") or "")
    if abstract:
        body += f"\n> [!abstract]- Abstract\n> {abstract}\n"
    body += ("\n\n## Summary\n%% begin summary %%\n\n%% end summary %%\n\n"
             "## Highlights\n%% begin highlights %%\n%% end highlights %%\n\n"
             "## My notes\n%% begin notes %%\n\n%% end notes %%\n")
    return body


def write_stub(item: dict, citekey: str, pdf_rel: str, att_key: str, feed_date: str | None) -> tuple[Path, bool]:
    """Create <literature folder>/<citekey>.md unless a note with this citekey exists anywhere."""
    existing = find_citekey_note(citekey)
    if existing:
        return existing, False
    path = config.LIT / f"{citekey}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        return path, False
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(stub_text(item, citekey, pdf_rel, att_key, feed_date))
    return path, True


# ---- digest -------------------------------------------------------------------------

def digest_path(date: str) -> Path:
    return config.FEED_DIR / f"{date}.md"


def _may_overwrite(p: Path) -> bool:
    try:
        text = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return True
    return not text.strip() or re.search(r"^generator: paper-feed\s*$", text, re.M) is not None


def _authors_short(authors: list[str]) -> str:
    if not authors:
        return ""
    last = authors[0].split()[-1] if authors[0].split() else authors[0]
    return f"{last} et al." if len(authors) > 2 else (f"{last} & {authors[1].split()[-1]}" if len(authors) == 2 else last)


def _link_label(u: str) -> str:
    if config.EZPROXY and u.startswith(config.EZPROXY):
        return "library proxy"
    if "arxiv.org" in u:
        return "arXiv"
    return "doi.org"


def request_summary(date: str) -> str:
    parts = []
    for r in db.q("SELECT * FROM requests WHERE date=? AND active=1 ORDER BY id", date):
        bits = []
        if r["count"]:
            bits.append(f"{r['count']} papers")
        topics = json.loads(r["topics"] or "[]")
        if topics:
            tc = f"{r['topic_count']} on " if r["topic_count"] else "on "
            bits.append(tc + " / ".join(topics))
        if r["text"]:
            bits = [r["text"]]
        if bits:
            parts.append(", ".join(bits))
    return "; ".join(parts)


def render_digest(date: str) -> str:
    recs = db.q("""SELECT r.*, p.title, p.authors, p.venue, p.year, p.doi, p.arxiv FROM recommendations r
                   JOIN papers p ON p.id=r.paper_id WHERE r.date=? AND r.slot!='adhoc'
                   AND r.state NOT IN ('dropped','duplicate') ORDER BY r.rank""", date)
    req = request_summary(date)
    d = dt.date.fromisoformat(date)
    fm = ["---", "type: paper-feed", f"date: {date}", "generator: paper-feed", f"count: {len(recs)}",
          f"request: {json.dumps(req)}", "tags:", "  - paper-feed", "---"]
    out = [f"*Paper feed for {long_date(d)}*", ""]
    if not recs:
        out.append("No papers picked yet.")
    warnings_all: list[str] = []
    for i, r in enumerate(recs, 1):
        authors = json.loads(r["authors"] or "[]") if r["authors"] else []
        title = (r["title"] or "").replace("|", "-").replace("[", "(").replace("]", ")")
        head = f"[[{r['citekey']}|{title}]]" if r["citekey"] else f"{title}"
        meta = " · ".join(x for x in [_authors_short(authors), f"*{r['venue']}*" if r["venue"] else "",
                                       str(r["year"] or "")] if x)
        out.append(f"{i}. **{head}** — {meta}")
        coll = r["collection"] or "uncategorized → Papers/_Inbox"
        if r["pdf_file"]:
            label = {"publisher": "publisher PDF", "oa": "open-access PDF", "preprint": "preprint"}.get(r["pdf_source"] or "", "PDF")
            pdf = f"[[{r['pdf_file']}|PDF]] ({label})"
        elif r["pdf_status"] == "manual":
            links = json.loads(r["pdf_links"] or "[]")
            pdf = "manual: " + " · ".join(f"[{_link_label(u)}]({u})" for u in links)
        elif r["pdf_status"] == "cached":
            pdf = "PDF ready, waiting for Zotero" + (" (preprint)" if r["pdf_source"] == "preprint" else "")
        else:
            pdf = "PDF pending"
        state = {"pending": " · ⏳ pending Zotero", "filing": " · ⏳ filing", "failed": " · ⚠ filing failed"}.get(r["state"], "")
        out.append(f"\t- 📁 {coll} · {pdf} · {r['slot']}{state}")
        if r["rationale"]:
            out.append(f"\t- 💡 {r['rationale']}")
        links = []
        if r["doi"]:
            links.append(f"[doi](https://doi.org/{r['doi']})")
        if r["arxiv"]:
            links.append(f"[arXiv](https://arxiv.org/abs/{r['arxiv']})")
        if links and not r["citekey"]:
            out.append(f"\t- 🔗 {' · '.join(links)}")
        warnings_all += [f"{title[:50]}: {w}" for w in db.warnings(r)]
    run = db.q1("SELECT * FROM runs WHERE kind='build' AND date=? AND ok=1 ORDER BY id DESC LIMIT 1", date)
    meta = json.loads(run["summary"]) if run and run["summary"] else {}
    built = (run["finished"] or run["started"]) if run else ""
    if built:
        try:
            built = dt.datetime.fromisoformat(built + "+00:00").astimezone(config.TZ).strftime("%Y-%m-%d %H:%M %Z")
        except ValueError:
            pass
    footer = [f"> Built {built} by paper-feed" if built else "> Built by paper-feed"]
    if meta.get("llm"):
        footer.append(f"> Ranking: {meta['llm']}")
    for w in (meta.get("warnings") or []) + warnings_all:
        footer.append(f"> ⚠ {w}")
    if meta.get("suggested_collection"):
        footer.append(f"> 💡 Suggested new collection: **{meta['suggested_collection']}** "
                      "(to add it, make it a category: a new file in `_Categories`, or `/lens`; zotero-hub mirrors it to Zotero)")
    out += ["", "> [!note]- Feed details"] + footer
    return "\n".join(fm) + "\n" + "\n".join(out) + "\n"


def write_digest(date: str) -> Path | None:
    p = digest_path(date)
    if not _may_overwrite(p):
        return None
    atomic_write(p, render_digest(date))
    return p
