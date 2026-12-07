"""Operations shared by the CLI, the JSON API and the MCP tools."""
from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

from . import config, db, jobs, net, sources, vault, zotero
from .util import long_date, norm_arxiv, norm_doi, norm_title, parse_date


@contextmanager
def lock(blocking: bool = True, timeout: float = 900):
    config.DATA.mkdir(parents=True, exist_ok=True)
    f = open(config.LOCK_PATH, "a+")
    try:
        if blocking:
            import time
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() > deadline:
                        raise TimeoutError("another paper-feed build is still running")
                    time.sleep(2)
        else:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        try:
            fcntl.flock(f, fcntl.LOCK_UN)
        finally:
            f.close()


def locked() -> bool:
    try:
        with lock(blocking=False):
            return False
    except BlockingIOError:
        return True


def resolve_date(s: str | None) -> dt.date:
    return parse_date(s, config.today())


def build_time_passed(d: dt.date) -> bool:
    """Has the scheduled build for day d (21:30 the evening before) already happened?"""
    cfg_t = dt.time(21, 30)
    sched = dt.datetime.combine(d - dt.timedelta(days=1), cfg_t, tzinfo=config.TZ)
    return config.now() >= sched


def spawn_build(date: str, force: bool = False) -> None:
    """Detached `paper-feed build` (waits on the build lock itself)."""
    exe = Path(sys.argv[0]).resolve() if Path(sys.argv[0]).name == "paper-feed" else config.HOME / ".local/bin/paper-feed"
    cmd = [str(exe), "build", "--date", date] + (["--force"] if force else [])
    subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True, cwd=config.DATA)


def add_request(date: str | None = None, count: int | None = None, topics: list[str] | None = None,
                topic_count: int | None = None, include_ids: list[str] | None = None,
                exclude_topics: list[str] | None = None, collection_hint: str | None = None,
                text: str | None = None, created_by: str = "cli", auto_build: bool = False) -> dict:
    d = resolve_date(date)
    if d < config.today():
        raise ValueError(f"{d} is in the past")
    if count is not None and not (1 <= count <= 15):
        raise ValueError("count must be between 1 and 15")
    topics = [t.strip() for t in (topics or []) if t and t.strip()]
    rid = db.ex("""INSERT INTO requests(date, count, topics, topic_count, include_ids, exclude_topics,
                   collection_hint, text, created_by) VALUES(?,?,?,?,?,?,?,?,?)""",
                d.isoformat(), count, json.dumps(topics), topic_count if topics else None,
                json.dumps(include_ids or []), json.dumps(exclude_topics or []), collection_hint, text, created_by)
    from .pipeline import merged_request
    req = merged_request(d.isoformat(), config.load())
    built = db.q1("SELECT COUNT(*) n FROM recommendations WHERE date=? AND slot!='adhoc' AND state NOT IN ('dropped','duplicate')",
                  d.isoformat())["n"]
    action = "scheduled for the %s build" % ("21:30 " + (d - dt.timedelta(days=1)).isoformat())
    if built or build_time_passed(d):
        if auto_build:
            spawn_build(d.isoformat())
            action = "the digest for that day already exists or is due, so a top-up build was started now"
        else:
            action = "the build for that day already ran; run `paper-feed build --date %s` to top it up" % d
    return {"request_id": rid, "date": d.isoformat(), "date_long": long_date(d), "count": req.total,
            "topics": [{"topics": ts, "count": tc or "all"} for ts, tc in req.groups],
            "includes": req.includes, "excludes": req.excludes, "collection_hint": req.hint,
            "already_picked": built, "action": action}


def cancel_requests(date: str) -> dict:
    d = resolve_date(date)
    n = db.ex("UPDATE requests SET active=0 WHERE date=? AND active=1", d.isoformat())
    return {"date": d.isoformat(), "cancelled": n}


def collections() -> dict:
    from .dedupe import ARCHIVE_NAME
    try:
        cols = {c["key"]: c["data"] for c in zotero.collections()}
        source = "zotero"
    except (zotero.ZoteroDown, zotero.ZoteroError):
        snap = db.kv_get("library_snapshot")
        if not snap:
            return {"source": "none", "collections": []}
        cols = snap.get("collections") or {}
        source = f"snapshot {snap.get('taken', '')}".strip()
    archive = {k for k, d in cols.items() if ARCHIVE_NAME and d.get("name") == ARCHIVE_NAME}
    changed = True
    while changed:
        changed = False
        for k, d in cols.items():
            if d.get("parentCollection") in archive and k not in archive:
                archive.add(k)
                changed = True

    def path(key: str) -> str:
        names: list[str] = []
        while key in cols and len(names) <= len(cols):
            names.append(cols[key].get("name", ""))
            key = cols[key].get("parentCollection") or ""
        return " / ".join(reversed(names))

    descs = config.load().collection_by_key
    out = [{"name": d.get("name", ""), "key": k, "description": descs[k].description if k in descs else "",
            "path": path(k)} for k, d in cols.items() if k not in archive]
    return {"source": source, "collections": sorted(out, key=lambda c: c["path"].lower())}


def recs_for(date: str, include_adhoc: bool = False) -> list[dict]:
    rows = db.q(f"""SELECT r.*, p.title, p.authors, p.venue, p.year, p.doi, p.arxiv FROM recommendations r
                    JOIN papers p ON p.id=r.paper_id WHERE r.date=? {'' if include_adhoc else "AND r.slot!='adhoc'"}
                    ORDER BY r.rank""", date)
    out = []
    for r in rows:
        d = dict(r)
        d["authors"] = json.loads(d["authors"] or "[]")
        d["warnings"] = db.warnings(r)
        d["judge"] = json.loads(d["judge"]) if d.get("judge") else None
        out.append(d)
    return out


def preview(date: str | None) -> dict:
    d = resolve_date(date).isoformat()
    recs = recs_for(d)
    if recs:
        return {"date": d, "kind": "built", "papers": recs, "digest": str(vault.digest_path(d))}
    pv = db.q1("SELECT body, created FROM previews WHERE date=?", d)
    if pv:
        body = json.loads(pv["body"])
        body["kind"] = "dry-run"
        body["created"] = pv["created"]
        return body
    return {"date": d, "kind": "none"}


def status() -> dict:
    t = config.today()
    pend = db.q("""SELECT r.date, r.state, r.step, COUNT(*) n FROM jobs j JOIN recommendations r ON r.id=j.rec_id
                   WHERE j.done=0 GROUP BY r.date, r.state, r.step""")
    runs = db.q("SELECT kind, date, started, finished, ok FROM runs ORDER BY id DESC LIMIT 6")
    reqs = db.q("SELECT date, count, topics, topic_count, text FROM requests WHERE active=1 AND date>=? ORDER BY date",
                t.isoformat())
    llm_row = db.q1("SELECT COUNT(*) n, COALESCE(SUM(input_tokens+output_tokens),0) tok, COALESCE(SUM(cost_usd),0) usd "
                    "FROM llm_usage WHERE day=?", t.isoformat())
    cfg = config.load()
    stored = db.q("SELECT id, date, citekey FROM recommendations WHERE warnings LIKE '%ZotMoov has not%'")
    return {
        "today": t.isoformat(), "zotero_running": zotero.running(), "build_running": locked(),
        "pending_jobs": [dict(r) for r in pend],
        "unconverted_stored_attachments": [dict(r) for r in stored],
        "recent_runs": [dict(r) for r in runs],
        "upcoming_requests": [{**dict(r), "topics": json.loads(r["topics"] or "[]")} for r in reqs],
        "llm_today": {"calls": llm_row["n"], "tokens": llm_row["tok"], "usd": round(llm_row["usd"], 4),
                      "budget": {"calls": cfg.llm_max_calls, "tokens": cfg.llm_max_tokens}},
        "openalex_calls_today": net.usage_today("api.openalex.org"),
        "schedule": f"builds tomorrow's digest daily at 21:30 ({config.TZ.key}) with the shipped timer; retries Zotero filing every 15 min",
    }


def history(days: int = 7) -> list[dict]:
    since = (config.today() - dt.timedelta(days=days)).isoformat()
    fb = {r["paper_id"]: r["kind"] for r in db.q("SELECT paper_id, kind FROM feedback ORDER BY id")}
    rows = db.q("""SELECT r.paper_id, r.date, r.rank, r.slot, r.state, r.citekey, r.collection, r.pdf_status,
                   p.title, p.doi, p.arxiv FROM recommendations r JOIN papers p ON p.id=r.paper_id
                   WHERE r.date>=? ORDER BY r.date DESC, r.rank""", since)
    return [{**dict(r), "feedback": fb.get(r["paper_id"], "")} for r in rows]


def _find_paper(ident: str) -> int | None:
    s = ident.strip()
    r = db.q1("SELECT paper_id FROM recommendations WHERE citekey=?", s)
    if r:
        return r["paper_id"]
    for col, val in (("doi", norm_doi(s)), ("arxiv", norm_arxiv(s))):
        if val:
            r = db.q1(f"SELECT id FROM papers WHERE {col}=?", val)
            if r:
                return r["id"]
    nt = norm_title(s)
    if nt:
        r = db.q1("SELECT id FROM papers WHERE norm_title=?", nt)
        if r:
            return r["id"]
    return None


def dismiss(ident: str, reason: str = "") -> dict:
    pid = _find_paper(ident)
    if pid is None:
        c = sources.resolve_identifier(ident)
        if not c:
            return {"ok": False, "error": f"unknown paper {ident!r}"}
        from .pipeline import _paper_row
        pid = db.upsert_paper(_paper_row(c))
    p = db.paper(pid)
    db.ex("INSERT INTO feedback(paper_id, kind, reason) VALUES(?,?,?)", pid, "dismissed", reason)
    keys = [k for k in (f"doi:{p.get('doi')}" if p.get("doi") else "", f"arxiv:{p.get('arxiv')}" if p.get("arxiv") else "",
                        f"s2:{p.get('s2')}" if p.get("s2") else "", "t:" + (p.get("norm_title") or "")) if k]
    db.mark_seen(keys, pid, "dismissed", None)
    db.ex("UPDATE seen SET reason='dismissed' WHERE paper_id=?", pid)
    dropped = []
    for r in db.q("""SELECT id, date FROM recommendations WHERE paper_id=? AND zotero_key IS NULL
                     AND state='pending' AND date>=?""", pid, config.today().isoformat()):
        db.update_rec(r["id"], state="dropped")
        db.ex("UPDATE jobs SET done=1 WHERE rec_id=?", r["id"])
        vault.write_digest(r["date"])
        dropped.append(r["date"])
    return {"ok": True, "title": p.get("title"), "dropped_from": dropped,
            "note": "it will never be recommended again" + ("; that day gets a replacement at its next build" if dropped else "")}


def feedback(ident: str, kind: str, reason: str = "") -> dict:
    if kind not in ("liked", "disliked", "read"):
        raise ValueError("kind must be liked, disliked or read")
    pid = _find_paper(ident)
    if pid is None:
        return {"ok": False, "error": f"no feed paper matches {ident!r} (use a citekey, DOI, arXiv id or exact title)"}
    db.ex("INSERT INTO feedback(paper_id, kind, reason) VALUES(?,?,?)", pid, kind, reason)
    if kind == "disliked":
        db.ex("UPDATE seen SET reason='disliked' WHERE paper_id=?", pid)
    return {"ok": True, "title": db.paper(pid).get("title"), "recorded": kind,
            "effect": {"liked": "used as a positive seed for recommendations",
                       "disliked": "used as a negative seed; similar papers are pushed down",
                       "read": "counted as a positive seed"}[kind]}


def fix_manual_pdfs() -> list[int]:
    since = (config.today() - dt.timedelta(days=60)).isoformat()
    rows = db.q("""SELECT id, date, slot, zotero_key FROM recommendations
                   WHERE pdf_status='manual' AND zotero_key IS NOT NULL AND date>=?""", since)
    fixed, dates = [], set()
    for r in rows:
        try:
            att = zotero.pdf_attachment(r["zotero_key"])
        except zotero.ZoteroDown:
            break
        except zotero.ZoteroError:
            continue
        path = zotero.linked_path(att) if att else None
        if not path or not path.exists():
            continue
        db.update_rec(r["id"], attachment_key=att["key"], pdf_file=path.name, pdf_status="filed", state="filed")
        db.drop_warnings(r["id"], "no PDF")
        fixed.append(r["id"])
        if r["slot"] != "adhoc":
            dates.add(r["date"])
    for d in sorted(dates):
        vault.write_digest(d)
    return fixed


def retry() -> dict:
    out = jobs.process(None)
    if zotero.running():
        out["manual_pdfs_fixed"] = fix_manual_pdfs()
    topups = [d for d in db.kv_get("topup_dates", []) if d >= config.today().isoformat()]
    db.kv_set("topup_dates", [])
    out["topups"] = topups
    if topups and zotero.running():
        from .pipeline import build
        for d in topups:
            build(d)
    if zotero.running():
        # keep the library snapshot fresh for builds that run while Zotero is closed
        from .pipeline import library
        try:
            library()
        except zotero.ZoteroDown:
            pass
    net.prune_cache()
    return out


def format_preview(pv: dict) -> str:
    lines = []
    if pv.get("kind") == "built":
        lines.append(f"Digest for {pv['date']} ({len(pv['papers'])} papers) — {pv.get('digest', '')}")
        for r in pv["papers"]:
            who = (r["authors"][0].split()[-1] + " et al.") if r["authors"] else ""
            lines.append(f"{r['rank']}. [{r['state']}] {r['title']} — {who} {r.get('venue') or ''} {r.get('year') or ''}")
            lines.append(f"   {r['slot']} · {r['collection'] or 'uncategorized'} · PDF {r['pdf_status']}"
                         f"{' (' + r['pdf_source'] + ')' if r.get('pdf_source') else ''}"
                         f"{' · ' + r['citekey'] if r.get('citekey') else ''}")
            lines.append(f"   why: {r['rationale']}")
            for w in r["warnings"]:
                lines.append(f"   ⚠ {w}")
        return "\n".join(lines)
    if pv.get("kind") == "none":
        return f"Nothing built or previewed for {pv['date']} yet."
    lines.append(f"Preview for {pv['date']}: {pv.get('need', 0)} new of {pv['count']} "
                 f"({pv.get('existing', 0)} already picked)")
    for p in pv.get("picks", []):
        who = (p["authors"][0].split()[-1] + " et al.") if p["authors"] else ""
        ids = p["doi"] or (f"arXiv:{p['arxiv']}" if p["arxiv"] else "")
        lines.append(f"{p['rank']}. {p['title']} — {who} · {p.get('venue') or 'n/a'} · {p.get('year') or ''} · {ids}")
        lines.append(f"   {p['slot']} ({p['kind']}, {p['citations']} cites) · {p['collection']} "
                     f"(conf {p['confidence']}) · score {p['score']} · via {', '.join(p['sources'])}")
        lines.append(f"   why: {p['rationale']}")
    if pv.get("llm"):
        lines.append(f"LLM: {pv['llm']}")
    if pv.get("suggested_collection"):
        lines.append(f"Suggested new collection: {pv['suggested_collection']}")
    for w in pv.get("warnings", []):
        lines.append(f"⚠ {w}")
    if pv.get("stats"):
        lines.append("stats: " + json.dumps(pv["stats"]))
    if pv.get("filing"):
        lines.append("filing: " + json.dumps(pv["filing"]))
    return "\n".join(lines)
