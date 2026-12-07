"""Zotero filing state machine. Resumable: Zotero may be closed at any step."""
from __future__ import annotations

import json
import logging
import re
import stat
import subprocess
import time
from pathlib import Path

from . import config, db, vault, zotero
from .sources import crossref, crossref_dates

log = logging.getLogger("paper-feed.jobs")
MAX_ATTEMPTS = 6


def enqueue(rec_id: int) -> None:
    db.ex("INSERT OR IGNORE INTO jobs(rec_id) VALUES(?)", rec_id)
    db.ex("UPDATE jobs SET done=0, updated=datetime('now') WHERE rec_id=?", rec_id)


def pending(rec_ids: list[int] | None = None) -> list[dict]:
    rows = db.q("""SELECT j.id jid, j.attempts, r.* FROM jobs j JOIN recommendations r ON r.id=j.rec_id
                   WHERE j.done=0 ORDER BY r.date, r.rank""")
    out = [dict(r) for r in rows]
    if rec_ids is not None:
        out = [r for r in out if r["id"] in rec_ids]
    return out


def update_fields(item_key: str, fields: dict) -> str:
    """zotero_update_item(fields=...) through the zotero-mcp venv (zotero-cli edit lacks citation_key)."""
    py = config.ZOTERO_MCP_VENV / "bin/python"
    code = ("import json, sys, zotero_mcp.cli as c; c.setup_zotero_environment()\n"
            "from zotero_mcp.tools.write import update_item\n"
            "class Ctx:\n  info=warning=error=debug=staticmethod(lambda *a, **k: None)\n"
            "a = json.load(sys.stdin)\nprint(update_item(item_key=a['k'], fields=a['f'], ctx=Ctx()))\n")
    r = subprocess.run([str(py), "-I", "-c", code], input=json.dumps({"k": item_key, "f": fields}),
                       capture_output=True, text=True, timeout=120, cwd=config.DATA, env=zotero._cli_env())
    out = (r.stdout or r.stderr).strip()
    if "Error" in out[:40]:
        raise zotero.ZoteroError(out[:300])
    return out


def _fix_date(rec: dict, paper: dict) -> None:
    """Crossref often reports the online date; prefer the issue (print) date when the year differs."""
    if not paper.get("doi"):
        return
    m = crossref(paper["doi"])
    if not m:
        return
    d = crossref_dates(m)
    issue = d["published-print"]
    if not issue:
        return
    it = zotero.item(rec["zotero_key"])
    zdate = it["data"].get("date", "")
    zyear = ((it.get("meta") or {}).get("parsedDate") or zdate)[:4]
    if zyear != issue[:4]:
        zotero.edit(rec["zotero_key"], date=issue)
        db.add_warning(rec["id"], f"date set to issue date {issue} (Crossref online date was {zdate or '?'})")


def _fill_abstract(rec: dict, paper: dict) -> None:
    """Crossref has no abstract for many publishers (IEEE); the feed already has one from S2/OpenAlex/arXiv."""
    if not paper.get("abstract"):
        return
    it = zotero.item(rec["zotero_key"])
    if not (it["data"].get("abstractNote") or "").strip():
        zotero.edit(rec["zotero_key"], abstract=paper["abstract"])


def _wait_zotmoov(rec: dict, timeout: float) -> dict | None:
    deadline = time.monotonic() + timeout
    while True:
        att = zotero.pdf_attachment(rec["zotero_key"])
        if att:
            p = zotero.linked_path(att)
            if p and p.exists():
                return att
        if time.monotonic() > deadline:
            return None
        time.sleep(3)


def run(rec: dict, wait_zotmoov: float = 90) -> str:
    """Advance one recommendation; returns the step it stopped at."""
    rid = rec["id"]
    paper = db.paper(rec["paper_id"])
    step = rec["step"] or "add"
    feed_date = rec["date"] if rec["slot"] != "adhoc" else None

    if step == "add":
        tags = ["source/paper-feed"] + ([f"feed/{rec['date']}"] if feed_date else [])
        key, existed, text = zotero.add(doi=paper.get("doi") or "", arxiv=paper.get("arxiv") or "",
                                        collection_key=rec["collection_key"] or "", tags=tags)
        if existed:
            db.update_rec(rid, zotero_key=key, state="duplicate" if feed_date else "exists", step="done")
            db.add_warning(rid, "already in Zotero (dedupe miss); replaced at the next build")
            db.ex("UPDATE jobs SET done=1, updated=datetime('now') WHERE rec_id=?", rid)
            topups = set(db.kv_get("topup_dates", []))
            if feed_date:
                topups.add(feed_date)
            db.kv_set("topup_dates", sorted(topups))
            return "duplicate"
        db.update_rec(rid, zotero_key=key, state="filing", step="date")
        rec.update(zotero_key=key, step="date")
        step = "date"

    if step == "date":
        _fix_date(rec, paper)
        _fill_abstract(rec, paper)
        nxt = "attach" if rec.get("pdf_cache") else "citekey"
        db.update_rec(rid, step=nxt)
        step = nxt

    if step == "attach":
        p = Path(rec["pdf_cache"])
        if not p.exists():
            db.add_warning(rid, "cached PDF vanished before filing")
            db.update_rec(rid, step="citekey", pdf_status="manual")
            step = "citekey"
        else:
            att = zotero.attach(rec["zotero_key"], p)
            db.update_rec(rid, attachment_key=att, step="zotmoov")
            step = "zotmoov"

    if step == "zotmoov":
        att = _wait_zotmoov(rec, wait_zotmoov)
        if att is None:
            db.add_warning(rid, "ZotMoov has not converted the stored PDF to a linked file yet")
            return "zotmoov"
        path = zotero.linked_path(att)
        st = path.stat()
        if stat.S_IMODE(st.st_mode) != 0o644:
            db.add_warning(rid, f"PDF mode is {oct(stat.S_IMODE(st.st_mode))}, expected 0o644")
        rel = str(path.relative_to(config.RESEARCH))
        db.update_rec(rid, attachment_key=att["key"], pdf_file=path.name, pdf_status="filed", step="title")
        rec.update(attachment_key=att["key"], pdf_file=path.name)
        # drop the stored-file warning if an earlier pass added it
        w = [x for x in db.warnings(db.q1("SELECT warnings FROM recommendations WHERE id=?", rid))
             if not x.startswith("ZotMoov has not")]
        db.update_rec(rid, warnings=json.dumps(w))
        step = "title"
        rec["_pdf_rel"] = rel

    if step == "title":
        if rec.get("pdf_source") == "preprint" and paper.get("arxiv"):
            att_key = rec.get("attachment_key") or db.q1("SELECT attachment_key FROM recommendations WHERE id=?", rid)[0]
            zotero.edit(att_key, title=f"arXiv preprint ({paper['arxiv']})")
        db.update_rec(rid, step="citekey")
        step = "citekey"

    if step == "citekey":
        ck = zotero.citekeys([rec["zotero_key"]]).get(rec["zotero_key"], "")
        if not ck:
            raise zotero.ZoteroError("Better BibTeX returned no citekey yet")
        it = zotero.item(rec["zotero_key"])
        year = ((it.get("meta") or {}).get("parsedDate") or "")[:4]
        m = re.search(r"\d{4}", ck)
        if year and m and m.group(0) != year:
            new = ck[:m.start()] + year + ck[m.end():]
            update_fields(rec["zotero_key"], {"citation_key": new})
            ck = zotero.citekeys([rec["zotero_key"]]).get(rec["zotero_key"], new)
        db.update_rec(rid, citekey=ck, step="stub")
        rec["citekey"] = ck
        step = "stub"

    if step == "stub":
        it = zotero.item(rec["zotero_key"])
        att = zotero.pdf_attachment(rec["zotero_key"])
        pdf_rel, att_key = "", ""
        if att and zotero.linked_path(att):
            pdf_rel = str(zotero.linked_path(att).relative_to(config.RESEARCH))
            att_key = att["key"]
        ck = rec.get("citekey") or db.q1("SELECT citekey FROM recommendations WHERE id=?", rid)[0]
        if config.load().notes_by != "zotflow":
            path, created = vault.write_stub(it, ck, pdf_rel, att_key, feed_date)
            if not created:
                db.add_warning(rid, f"literature note already existed: {path.relative_to(config.VAULT)}")
        has_pdf = bool(pdf_rel)
        if has_pdf:
            db.drop_warnings(rid, "no PDF")
        db.update_rec(rid, step="done", state="filed" if has_pdf else "manual",
                      pdf_status="filed" if has_pdf else "manual")
        db.ex("UPDATE jobs SET done=1, updated=datetime('now') WHERE rec_id=?", rid)
        if rec.get("pdf_cache"):
            Path(rec["pdf_cache"]).unlink(missing_ok=True)
        return "done"
    return step


def process(rec_ids: list[int] | None = None, wait_zotmoov: float = 90) -> dict:
    jobs = pending(rec_ids)
    summary = {"pending": len(jobs), "done": 0, "waiting": 0, "failed": 0, "zotero": "up", "errors": []}
    if not jobs:
        return summary
    if not zotero.running():
        summary["zotero"] = "down"
        return summary
    dates = set()
    for j in jobs:
        dates.add(j["date"])
        try:
            res = run(j, wait_zotmoov)
        except zotero.ZoteroDown:
            summary["zotero"] = "down"
            break
        except (zotero.ZoteroError, OSError, ValueError, KeyError) as e:
            att = j["attempts"] + 1
            db.ex("UPDATE jobs SET attempts=?, last_error=?, updated=datetime('now') WHERE id=?", att, str(e)[:500], j["jid"])
            summary["errors"].append(f"rec {j['id']}: {e}")
            log.warning("filing rec %s failed at %s: %s", j["id"], j["step"], e)
            if att >= MAX_ATTEMPTS:
                db.update_rec(j["id"], state="failed")
                db.add_warning(j["id"], f"filing failed after {att} attempts: {str(e)[:120]}")
                db.ex("UPDATE jobs SET done=1 WHERE id=?", j["jid"])
                summary["failed"] += 1
            continue
        if res in ("done", "duplicate"):
            summary["done"] += 1
        else:
            summary["waiting"] += 1
    for d in dates:
        vault.write_digest(d)
    return summary
