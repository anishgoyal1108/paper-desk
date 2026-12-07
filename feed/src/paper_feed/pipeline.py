"""The daily build and one-off adds."""
from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import json
import logging
import re
from collections import Counter
from dataclasses import dataclass, field

import numpy as np

from . import config, db, dedupe, jobs, llm, net, pdf, rank, sources, vault, zotero
from .dedupe import LibItem
from .embed import embed, paper_text
from .sources import Candidate

log = logging.getLogger("paper-feed.pipeline")


@dataclass
class Req:
    total: int
    count_explicit: bool
    groups: list[tuple[list[str], int | None]] = field(default_factory=list)  # (topics, topic_count)
    queries: dict[str, list[str]] = field(default_factory=dict)
    includes: list[str] = field(default_factory=list)
    excludes: list[str] = field(default_factory=list)
    hint: str = ""
    request_ids: list[int] = field(default_factory=list)

    @property
    def topics(self) -> list[str]:
        out: list[str] = []
        for ts, _ in self.groups:
            out += [t for t in ts if t not in out]
        return out


def merged_request(date: str, cfg: config.Config) -> Req:
    rows = db.q("SELECT * FROM requests WHERE date=? AND active=1 ORDER BY id", date)
    count = None
    req = Req(total=cfg.default_count, count_explicit=False)
    for r in rows:
        req.request_ids.append(r["id"])
        if r["count"]:
            count = r["count"]
        topics = json.loads(r["topics"] or "[]")
        if topics:
            req.groups.append((topics, r["topic_count"]))
            for t, qs in json.loads(r["queries"] or "{}").items():
                req.queries[t] = qs
        req.includes += json.loads(r["include_ids"] or "[]")
        req.excludes += json.loads(r["exclude_topics"] or "[]")
        req.hint = r["collection_hint"] or req.hint
    explicit = sum(tc for _, tc in req.groups if tc)
    req.count_explicit = count is not None
    req.total = max(count or cfg.default_count, explicit, len(req.includes))
    return req


# ---- library ----------------------------------------------------------------------------

def library() -> tuple[list[LibItem], dict, str]:
    """Live Zotero library, or the last snapshot when Zotero is closed. Returns (items, meta, note)."""
    try:
        lib, meta = dedupe.zotero_library()
        db.kv_set("library_snapshot", {
            "taken": config.now().isoformat(timespec="minutes"),
            "items": [dataclasses.asdict(i) for i in lib],
            "collections": meta["collections"], "archive_keys": sorted(meta["archive_keys"]),
        })
        return lib, meta, ""
    except zotero.ZoteroDown:
        snap = db.kv_get("library_snapshot")
        if not snap:
            raise
        lib = [LibItem(**i) for i in snap["items"]]
        meta = {"collections": snap["collections"], "archive_keys": set(snap["archive_keys"])}
        return lib, meta, f"Zotero was closed; deduped against the library snapshot from {snap['taken']}"


def active_collections(meta: dict, cfg: config.Config) -> dict[str, tuple[str, str]]:
    """Top-level, non-archive collections: key -> (name, description)."""
    out = {}
    descs = cfg.collection_by_key
    for k, d in meta["collections"].items():
        if d.get("parentCollection") or k in meta["archive_keys"]:
            continue
        out[k] = (d["name"], descs[k].description if k in descs else d["name"])
    return out


# ---- sources ------------------------------------------------------------------------------

def _try(warnings: list[str], label: str, fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except net.BudgetExceeded as e:
        warnings.append(f"{label}: {e}")
    except Exception as e:  # noqa: BLE001 - one source failing must not kill the build
        log.warning("%s failed: %s", label, e)
        warnings.append(f"{label} failed: {str(e)[:120]}")
    return None


def feedback_ids() -> tuple[list[str], list[str]]:
    """S2-style ids for liked (positive) and disliked/dismissed (negative) papers."""
    pos, neg = [], []
    for r in db.q("""SELECT f.kind, p.doi, p.arxiv, p.s2 FROM feedback f JOIN papers p ON p.id=f.paper_id""",):
        pid = r["s2"] or (f"DOI:{r['doi']}" if r["doi"] else f"ARXIV:{r['arxiv']}" if r["arxiv"] else "")
        if not pid:
            continue
        (pos if r["kind"] in ("liked", "read") else neg if r["kind"] in ("disliked", "dismissed") else []).append(pid)
    return pos, neg


def gather(cfg: config.Config, today: dt.date, lib: list[LibItem], req: Req, warnings: list[str],
           stats: dict) -> tuple[list[Candidate], set[str], list[Candidate]]:
    active = [it for it in lib if it.active]
    lib_ids = [f"DOI:{it.doi}" if it.doi else f"ARXIV:{it.arxiv}" for it in active if it.doi or it.arxiv]
    s2lib = _try(warnings, "S2 library lookup", sources.s2_library, lib_ids) or {}
    lib_s2 = {r["paperId"] for r in s2lib.values() if r.get("paperId")}
    out: list[Candidate] = []

    # library gap: works cited by >= 2 library papers that aren't in the library
    refs = Counter()
    for r in s2lib.values():
        for ref in r.get("references") or []:
            if ref.get("paperId"):
                refs[ref["paperId"]] += 1
    gap_ids = [pid for pid, n in refs.most_common() if n >= 2 and pid not in lib_s2][:300]
    gap = _try(warnings, "S2 library-gap details", sources.s2_details, gap_ids) or []
    for pid, c in zip(gap_ids, gap):
        if c:
            c.lib_refs = refs[pid]
            c.sources.add("library-gap")
            out.append(c)
    stats["library_gap"] = len([c for c in gap if c])

    pos, neg = feedback_ids()
    seeds = sorted(lib_s2) or lib_ids  # the recommendations endpoint also takes DOI:/ARXIV: ids
    recs = _try(warnings, "S2 recommendations", sources.s2_recommendations, seeds + pos, neg) or []
    out += recs
    stats["s2_recs"] = len(recs)

    since = today - dt.timedelta(days=int(cfg.recent_months * 30.5))
    oa_lib = _try(warnings, "OpenAlex library lookup", sources.openalex_by_dois, [it.doi for it in active if it.doi]) or []
    oa_ids = [w["id"].rsplit("/", 1)[-1] for w in oa_lib if w.get("id")]
    # library gap from OpenAlex references too (works when S2 is rate-limited)
    oa_refs = Counter()
    for w in oa_lib:
        for ref in w.get("referenced_works") or []:
            oa_refs[ref.rsplit("/", 1)[-1]] += 1
    oa_gap = [wid for wid, n in oa_refs.most_common() if n >= 2 and wid not in set(oa_ids)][:100]
    for i in range(0, len(oa_gap), 50):
        chunk = oa_gap[i:i + 50]
        works = _try(warnings, "OpenAlex library-gap details", sources.openalex_raw,
                     "openalex_id:" + "|".join(chunk), 50) or []
        for w in works:
            c = sources._from_openalex(w, "library-gap")
            if c:
                c.lib_refs = oa_refs[c.openalex]
                out.append(c)
    stats["library_gap"] = stats.get("library_gap", 0) + len(oa_gap)
    citing = _try(warnings, "OpenAlex citing works", sources.openalex_citing, oa_ids, since) or []
    for c in citing:
        c.cites_lib = max(c.cites_lib, 1)
    out += citing
    stats["openalex_citing"] = len(citing)

    arx = _try(warnings, "arXiv listing", sources.arxiv_recent, cfg, today) or []
    out += arx
    stats["arxiv"] = len(arx)

    for topic in req.topics:
        qs = req.queries.get(topic) or [topic]
        for q in qs[:3]:
            for label, fn in (("S2 search", sources.s2_search), ("OpenAlex search", sources.openalex_search),
                              ("arXiv search", sources.arxiv_search)):
                hits = _try(warnings, f"{label} '{q}'", fn, q) or []
                for h in hits:
                    h.topic_hits.add(topic)
                out += hits
    forced: list[Candidate] = []
    for ident in req.includes:
        c = _try(warnings, f"resolve {ident}", sources.resolve_identifier, ident)
        if c:
            c.sources.add("requested")
            forced.append(c)
        else:
            warnings.append(f"could not resolve requested paper {ident}")
    return out, lib_s2, forced


def fill_abstracts(cands: list[Candidate], warnings: list[str], limit: int = 160) -> None:
    need = [c for c in cands if not c.abstract and c.doi][:limit]
    if not need:
        return
    works = _try(warnings, "OpenAlex abstracts", sources.openalex_by_dois, [c.doi for c in need]) or []
    by_doi = {}
    for w in works:
        c = sources._from_openalex(w, "openalex")
        if c and c.doi:
            by_doi[c.doi] = c
    for c in need:
        o = by_doi.get(c.doi)
        if o:
            c.absorb(o)


def mark_cites_lib(scored: list[rank.Scored], lib_s2: set[str], warnings: list[str]) -> None:
    pre = [s for s in scored if s.c.kind == "preprint" and not s.c.cites_lib][:40]
    if not pre or not lib_s2:
        return
    ids = [f"ARXIV:{s.c.arxiv}" for s in pre]
    recs = _try(warnings, "S2 preprint references", sources.s2_batch, ids,
                "paperId,references.paperId", 7 * 86400) or []
    for s, r in zip(pre, recs):
        if r:
            s.c.cites_lib = sum(1 for ref in r.get("references") or [] if ref.get("paperId") in lib_s2)


def _collapse_search_warnings(warnings: list[str]) -> None:
    groups: dict[str, list[str]] = {}
    keep = []
    for w in warnings:
        m = re.match(r"^(S2 search|OpenAlex search|arXiv search) '.*' failed: (HTTP \d+)", w)
        if m:
            groups.setdefault(f"{m.group(1)} unavailable ({m.group(2)})", []).append(w)
        else:
            keep.append(w)
    warnings[:] = keep + [f"{k} for {len(v)} topic quer{'y' if len(v) == 1 else 'ies'}" for k, v in groups.items()]


# ---- build ------------------------------------------------------------------------------------

def _profile_text(cols: dict[str, tuple[str, str]], hub: list[rank.Anchor], topics: list[str]) -> str:
    lines = [f"- {n}: {d}" for n, d in cols.values()]
    lines += [f"- {a.label}: {a.text[:160]}" for a in hub if a.label.split()[-1].startswith("Q")]
    if topics:
        lines.append("- Requested for this day: " + "; ".join(topics))
    return "\n".join(lines)


def build(date: str, *, dry_run: bool = False, force: bool = False, wait_zotmoov: float = 90) -> dict:
    cfg = config.load()
    today = config.today()
    warnings: list[str] = []
    stats: dict = {}
    run_id = db.ex("INSERT INTO runs(kind, date) VALUES(?,?)", "build-dry" if dry_run else "build", date)
    req = merged_request(date, cfg)

    if force and not dry_run:
        for r in db.q("""SELECT id, paper_id FROM recommendations WHERE date=? AND slot!='adhoc'
                         AND zotero_key IS NULL AND state='pending'""", date):
            db.update_rec(r["id"], state="dropped")
            db.ex("UPDATE jobs SET done=1 WHERE rec_id=?", r["id"])
            db.ex("UPDATE seen SET reason='replaced' WHERE paper_id=? AND reason='recommended'", r["paper_id"])
    existing = [dict(r) for r in db.q("""SELECT * FROM recommendations WHERE date=? AND slot!='adhoc'
                                         AND state NOT IN ('dropped','duplicate') ORDER BY rank""", date)]
    need = req.total - len(existing)
    if need <= 0 and not dry_run:
        summary = {"date": date, "count": req.total, "existing": len(existing), "picks": [], "note": "already full"}
        db.ex("UPDATE runs SET finished=datetime('now'), ok=1, summary=? WHERE id=?", json.dumps(summary), run_id)
        jobs.process([r["id"] for r in existing], wait_zotmoov)
        vault.write_digest(date)
        return summary

    lib, meta, lib_note = library()
    if lib_note:
        warnings.append(lib_note)
    known, statuses = dedupe.build_known(lib)
    cols = active_collections(meta, cfg)

    # topic expansion (LLM call 1, only when a request has topics without cached queries)
    missing = [t for t in req.topics if t not in req.queries]
    llm_notes = []
    if missing and llm.budget_left(cfg):
        try:
            exp = llm.expand_topics(missing, cfg)
            req.queries.update(exp)
            for rid in req.request_ids:
                r = db.q1("SELECT topics, queries FROM requests WHERE id=?", rid)
                q = json.loads(r["queries"] or "{}")
                for t in json.loads(r["topics"] or "[]"):
                    if t in exp:
                        q[t] = exp[t]
                db.ex("UPDATE requests SET queries=? WHERE id=?", json.dumps(q), rid)
            llm_notes.append("topic queries expanded by LLM")
        except llm.Unavailable as e:
            warnings.append(f"LLM topic expansion skipped: {e}")

    raw, lib_s2, forced = gather(cfg, today, lib, req, warnings, stats)
    _collapse_search_warnings(warnings)
    cands = dedupe.merge(raw + forced)
    forced_keys = {k for c in forced for k in c.ids()}
    stats["candidates"] = len(cands)
    fill_abstracts(cands, warnings)

    kept: list[Candidate] = []
    rejected = Counter()
    for c in cands:
        is_forced = any(k in forced_keys for k in c.ids())
        where = known.match(c)
        reason = ""
        if where:
            reason = "in-zotero" if where.startswith("zotero") else "in-vault" if where.startswith("vault") else "feed-history"
            if is_forced:
                warnings.append(f"requested paper already {reason.replace('-', ' ')}: {c.title[:60]} ({where})")
        elif c.is_retracted:
            reason = "retracted"
        elif len(c.abstract) < 150 and not is_forced:
            reason = "no-abstract"
        elif rank.venue_flag(c.venue, cfg.venue_deny):
            reason = "venue-deny"
        if reason:
            rejected[reason] += 1
            if not dry_run:
                db.mark_seen(c.ids(), None, reason, date)
            continue
        kept.append(c)
    stats["rejected"] = dict(rejected)
    stats["kept"] = len(kept)

    hub = rank.hub_chunks(cfg)
    anchors = rank.library_anchors(lib, statuses) + hub
    for r in db.q("""SELECT f.kind, p.title, p.abstract FROM feedback f JOIN papers p ON p.id=f.paper_id
                     WHERE f.kind IN ('liked','disliked','dismissed')"""):
        anchors.append(rank.Anchor(r["title"][:60], paper_text(r["title"], r["abstract"] or ""), 1.2,
                                   "liked" if r["kind"] == "liked" else "disliked"))
    topics = req.topics
    scored, _ = rank.score_all(kept, anchors, topics, cfg, today)
    if req.excludes:
        X = embed(req.excludes)
        scored = [s for s in scored if float((X @ s.vec).max()) < 0.72]
    rank.combine(scored, topics)
    for s in scored:
        s.slot = rank.classify_slot(s, cfg, today)
    mark_cites_lib(sorted(scored, key=lambda s: -s.score), lib_s2, warnings)
    rank.combine(scored, topics)

    # shortlist -> Crossref normalization -> LLM judge (call 2)
    by = sorted(scored, key=lambda s: -s.score)
    zt = {t: dict(enumerate(rank.zscores([s.topic.get(t, 0) for s in by]))) for t in topics}
    def tmatch(i_s):  # noqa: E306
        i, s = i_s
        return any(rank.topic_match(s, t, zt[t], i) for t in topics)
    forced_s = [s for s in by if any(k in forced_keys for k in s.c.ids())]
    short: list[rank.Scored] = list(forced_s)

    def add_short(pool: list[rank.Scored], n: int) -> None:
        # diverse slice of the best of each pool, so the judge sees every interest, not one cluster
        top = [s for s in pool if s not in short][:max(n * 4, 20)]
        short.extend(rank.mmr_pick(top, n, short, lam=0.5))
    add_short([s for s in by if s.slot == "foundational"], 5)
    add_short([s for s in by if s.slot == "recent" and s.c.kind != "preprint"], 7)
    add_short([s for s in by if s.slot == "recent" and s.c.kind == "preprint"], 4)
    if topics:
        add_short([s for i, s in enumerate(by) if tmatch((i, s))], 10)
    add_short(by, max(0, 8 - len(short)))
    short = short[:24]
    for s in short:
        sources.normalize_crossref(s.c)
        if s.c.doi and not s.c.is_retracted and sources.openalex_retracted(s.c.doi):
            s.c.is_retracted = True
        s.slot = rank.classify_slot(s, cfg, today)
    short = [s for s in short if not s.c.is_retracted]

    judged = False
    suggested = ""
    topics_key = "|".join(sorted(topics))
    jkey = {id(s): "judge:" + hashlib.sha1((s.c.norm + "\0" + topics_key).encode()).hexdigest()[:20] for s in short}
    week_ago = (today - dt.timedelta(days=7)).isoformat()
    for s in short:  # judgments are reused for a week (dry run -> real build, top-ups)
        hit = db.kv_get(jkey[id(s)])
        if hit and hit.get("day", "") >= week_ago:
            s.judge = hit["j"]
    unjudged = [s for s in short if s.judge is None]
    if unjudged and llm.budget_left(cfg):
        items = [{"id": i, "title": s.c.title, "abstract": s.c.abstract, "venue": s.c.venue, "year": s.c.year,
                  "citations": s.c.citations, "preprint": s.c.kind == "preprint"} for i, s in enumerate(unjudged)]
        try:
            res = llm.judge(_profile_text(cols, hub, topics), [v for v in cols.values()], items, cfg)
            for p in res.get("papers", []):
                if 0 <= int(p.get("id", -1)) < len(unjudged):
                    s = unjudged[int(p["id"])]
                    s.judge = p
                    db.kv_set(jkey[id(s)], {"j": p, "day": today.isoformat()})
            suggested = (res.get("suggested_collection") or "").strip()
            if suggested:
                db.kv_set("suggested_collection:" + date, suggested)
            judged = True
            llm_notes.append(f"LLM judge on {len(unjudged)} candidates ({len(short) - len(unjudged)} cached)")
        except llm.Unavailable as e:
            warnings.append(f"LLM judge skipped (embeddings-only ranking): {e}")
    elif unjudged:
        llm_notes.append("embeddings-only for %d candidates (LLM budget used or disabled)" % len(unjudged))
    if short and not unjudged:
        judged = True
        llm_notes.append(f"LLM judgments reused for {len(short)} candidates")
        suggested = db.kv_get("suggested_collection:" + date, "")
    rank.combine(scored, topics)

    # eligibility: preprint-only papers need a citation link to the library or a strong judge score
    def eligible(s: rank.Scored) -> bool:
        if s in forced_s:
            return True
        if s.c.is_retracted:
            return False
        if s.c.kind == "preprint" and not s.c.cites_lib:
            return bool(s.judge and s.judge.get("relevance", 0) >= 4)
        if s.judge and s.judge.get("relevance", 5) <= 2:
            return False
        return True

    pool_all = [s for s in sorted(scored, key=lambda s: -s.score) if eligible(s)]
    pool_short = [s for s in pool_all if s in short]  # judged shortlist first, wider pool as fallback
    existing_s = []
    for r in existing:
        p = db.paper(r["paper_id"])
        existing_s.append(rank.Scored(c=Candidate(title=p["title"]),
                                      vec=embed([paper_text(p["title"], p.get("abstract") or "")])[0],
                                      slot=r["slot"] or ""))
    picks: list[rank.Scored] = [s for s in forced_s][:need]

    def take(pool: list[rank.Scored], n: int) -> int:
        avail = [s for s in pool if s not in picks]
        got = rank.mmr_pick(avail, max(0, n), picks + existing_s)
        picks.extend(got)
        return len(got)

    def fill(pref: list[rank.Scored], fallback: list[rank.Scored], n: int) -> int:
        got = take(pref, n)
        return got + take(fallback, n - got)

    idx = {id(s): i for i, s in enumerate(by)}
    for ts, tc in req.groups:
        left = need - len(picks)
        if left <= 0:
            break
        tpool = [s for s in pool_all if any(rank.topic_match(s, t, zt[t], idx.get(id(s), -1)) for t in ts)]
        tshort = [s for s in tpool if s in short]
        n = min(tc, left) if tc else left
        got_f = 0
        if tc is None and n >= 2:
            nf = round(n * cfg.foundational_share)
            got_f = fill([s for s in tshort if s.slot == "foundational"],
                         [s for s in tpool if s.slot == "foundational"], nf)
        before = len(picks)
        got = fill(tshort, tpool, n - got_f)
        for p_ in picks[before:]:
            if p_.slot != "foundational":
                p_.slot = "topic"
        if got_f + got < n:
            warnings.append(f"only {got_f + got} of {n} papers matched {' / '.join(ts)}")
    left = need - len(picks)
    if left > 0:
        total_f = round(req.total * cfg.foundational_share) if req.total >= 2 else 0
        have_f = sum(1 for p in picks + existing_s if p.slot == "foundational")
        fill([s for s in pool_short if s.slot == "foundational"], [s for s in pool_all if s.slot == "foundational"],
             min(left, max(0, total_f - have_f)))
        fill([s for s in pool_short if s.slot == "recent"], [s for s in pool_all if s.slot == "recent"],
             need - len(picks))
        fill(pool_short, pool_all, need - len(picks))
    picks = picks[:need]
    if len(picks) < need:
        warnings.append(f"only {len(picks)} of {need} papers passed the gates")

    # categorize + rationale
    lib_by_col: dict[str, list[str]] = {}
    for a in anchors:
        if a.kind == "library" and a.collection in cols:
            lib_by_col.setdefault(a.collection, []).append(a.text)
    lib_vecs = {k: embed(v) for k, v in lib_by_col.items()}
    desc_vecs = {k: embed([f"{n}: {d}"])[0] for k, (n, d) in cols.items()}
    names = {k: n for k, (n, _) in cols.items()}
    for s in picks:
        rank.categorize(s, lib_vecs, desc_vecs, names, cfg, req.hint)
        s.rationale = rank.rationale(s, topics)

    llm_used = db.q1("SELECT COUNT(*) n, COALESCE(SUM(input_tokens+output_tokens),0) t FROM llm_usage WHERE day=?",
                     today.isoformat())
    preview = {
        "date": date, "count": req.total, "existing": len(existing), "need": need,
        "picks": [{
            "rank": len(existing) + i + 1, "title": s.c.title, "authors": s.c.authors[:6], "venue": s.c.venue,
            "year": s.c.year, "doi": s.c.doi, "arxiv": s.c.arxiv, "slot": s.slot, "kind": s.c.kind,
            "collection": s.collection or "(uncategorized -> _Inbox)", "confidence": round(s.confidence, 2),
            "score": round(s.score, 2), "citations": s.c.citations, "sources": sorted(s.c.sources),
            "rationale": s.rationale, "judge": s.judge,
        } for i, s in enumerate(picks)],
        "shortlist": [{"title": s.c.title[:90], "slot": s.slot, "kind": s.c.kind, "score": round(s.score, 2),
                       "rel": round(s.rel, 3), "quality": round(s.quality, 2), "judge": s.judge,
                       "eligible": eligible(s), "picked": s in picks}
                      for s in sorted(short, key=lambda s: -s.score)],
        "warnings": warnings, "stats": stats, "suggested_collection": suggested if judged else "",
        "llm": "; ".join(llm_notes) + (f" (today: {llm_used['n']} calls, {llm_used['t']} tokens)" if llm_used else ""),
    }
    if dry_run:
        db.ex("INSERT OR REPLACE INTO previews(date, body, created) VALUES(?,?,datetime('now'))", date, json.dumps(preview))
        db.ex("UPDATE runs SET finished=datetime('now'), ok=1, summary=? WHERE id=?", json.dumps(
            {k: preview[k] for k in ("warnings", "stats", "llm", "suggested_collection")}), run_id)
        return preview

    # persist picks, prefetch PDFs, queue Zotero filing
    rec_ids = []
    for i, s in enumerate(picks):
        rec_ids.append(_persist_pick(s, date, len(existing) + i + 1))
    db.ex("UPDATE runs SET finished=datetime('now'), ok=1, summary=? WHERE id=?", json.dumps(
        {k: preview[k] for k in ("warnings", "stats", "llm", "suggested_collection")}), run_id)
    vault.write_digest(date)
    for rid in rec_ids:
        _prefetch(rid)
    vault.write_digest(date)
    jsum = jobs.process(rec_ids + [r["id"] for r in existing], wait_zotmoov)
    preview["filing"] = jsum
    vault.write_digest(date)
    return preview


def _paper_row(c: Candidate) -> dict:
    from .util import norm_title
    return {"doi": c.doi or None, "arxiv": c.arxiv or None, "s2": c.s2 or None, "openalex": c.openalex or None,
            "title": c.title, "norm_title": norm_title(c.title), "year": c.year, "pub_date": c.pub_date or None,
            "venue": c.venue or None, "abstract": c.abstract or None, "authors": c.authors, "citations": c.citations,
            "kind": c.kind, "meta": {"oa_pdf": c.oa_pdf, "sources": sorted(c.sources), "lib_refs": c.lib_refs,
                                     "cites_lib": c.cites_lib}}


def _persist_pick(s: rank.Scored, date: str, rnk: int, slot: str | None = None) -> int:
    pid = db.upsert_paper(_paper_row(s.c))
    rid = db.ex("""INSERT INTO recommendations(date, rank, paper_id, slot, collection, collection_key, confidence,
                   rationale, source, score, judge, pdf_status, state, step) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(date, paper_id) DO UPDATE SET state='pending', step='add', rank=excluded.rank""",
                date, rnk, pid, slot or s.slot, s.collection, s.collection_key, s.confidence, s.rationale,
                ",".join(sorted(s.c.sources)), s.score, json.dumps(s.judge) if s.judge else None, "pending",
                "pending", "add")
    rid = db.q1("SELECT id FROM recommendations WHERE date=? AND paper_id=?", date, pid)["id"]
    db.mark_seen(s.c.ids() + ["t:" + s.c.norm], pid, "recommended", date)
    jobs.enqueue(rid)
    return rid


def _prefetch(rid: int) -> None:
    rec = db.q1("SELECT * FROM recommendations WHERE id=?", rid)
    p = db.paper(rec["paper_id"])
    meta = p.get("meta") or {}
    c = Candidate(title=p["title"], doi=p.get("doi") or "", arxiv=p.get("arxiv") or "", kind=p.get("kind") or "",
                  oa_pdf=meta.get("oa_pdf", []) if isinstance(meta, dict) else [])
    res = pdf.fetch(c, f"rec{rid}")
    if res.ok and res.path:
        db.update_rec(rid, pdf_status="cached", pdf_source=res.source, pdf_cache=str(res.path))
    else:
        db.update_rec(rid, pdf_status="manual", pdf_links=json.dumps(res.links))
        tried = "; ".join(f"{m}: {o}" for m, o in res.tried)[:200]
        db.add_warning(rid, f"no PDF ({tried or 'nothing to try'})")
    db.update_rec(rid, step="add")


# ---- one-off add (/paper) -----------------------------------------------------------------------

def add_one(ident: str, collection: str = "", wait_zotmoov: float = 90) -> dict:
    cfg = config.load()
    today = config.today().isoformat()
    c = sources.resolve_identifier(ident)
    if not c:
        return {"ok": False, "error": f"could not resolve {ident!r} to a paper (try a DOI or arXiv id)"}
    sources.normalize_crossref(c)
    lib, meta, note = library()
    known = dedupe.Known()
    for it in lib:
        known.add("zotero-trash" if it.deleted else f"zotero:{it.key}", doi=it.doi, arxiv=it.arxiv, title=it.title)
    where = known.match(c)
    if where:
        key = where.split(":", 1)[1] if where.startswith("zotero:") else ""
        ck = ""
        if key:
            try:
                ck = zotero.citekeys([key]).get(key, "")
            except zotero.ZoteroDown:
                pass
        return {"ok": True, "status": "already-in-zotero", "where": where, "citekey": ck, "title": c.title}
    cols = active_collections(meta, cfg)
    s = rank.Scored(c=c, vec=embed([paper_text(c.title, c.abstract)])[0])
    if collection:
        allc = {k: d["name"] for k, d in meta["collections"].items() if k not in meta["archive_keys"]}
        match = [k for k, n in allc.items() if collection.lower() in (k.lower(), n.lower())]
        if not match:
            return {"ok": False, "error": f"no collection {collection!r}; existing: {', '.join(sorted(allc.values()))}. "
                                          "Make it first with `zotero-hub new-category` (as /paper does), then call this again."}
        s.collection_key, s.collection, s.confidence = match[0], allc[match[0]], 1.0
    else:
        anchors = rank.library_anchors(lib, {})
        lib_by_col: dict[str, list[str]] = {}
        for a in anchors:
            if a.collection in cols:
                lib_by_col.setdefault(a.collection, []).append(a.text)
        lib_vecs = {k: embed(v) for k, v in lib_by_col.items()}
        desc_vecs = {k: embed([f"{n}: {d}"])[0] for k, (n, d) in cols.items()}
        rank.categorize(s, lib_vecs, desc_vecs, {k: n for k, (n, _) in cols.items()}, cfg)
    s.rationale = "added on request"
    rid = _persist_pick(s, today, 0, slot="adhoc")
    _prefetch(rid)
    jsum = jobs.process([rid], wait_zotmoov)
    rec = dict(db.q1("SELECT * FROM recommendations WHERE id=?", rid))
    return {"ok": True, "status": rec["state"], "title": c.title, "doi": c.doi, "arxiv": c.arxiv,
            "collection": rec["collection"] or "(uncategorized -> _Inbox)", "zotero_key": rec["zotero_key"],
            "citekey": rec["citekey"], "pdf": rec["pdf_file"] or rec["pdf_status"], "pdf_source": rec["pdf_source"],
            "warnings": db.warnings(rec), "zotero": jsum.get("zotero"), "note": note}
