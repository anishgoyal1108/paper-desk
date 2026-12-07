"""Interest profile, quality gate, scoring, slot mix, MMR and categorization."""
from __future__ import annotations

import datetime as dt
import math
import re
from dataclasses import dataclass, field

import numpy as np

from . import config
from .dedupe import LibItem
from .embed import embed, paper_text
from .sources import Candidate


@dataclass
class Anchor:
    label: str
    text: str
    weight: float
    kind: str               # library | hub | topic | liked | disliked
    collection: str = ""    # collection key (library anchors)
    citekey: str = ""


@dataclass
class Scored:
    c: Candidate
    vec: np.ndarray
    rel: float = 0.0
    topic: dict[str, float] = field(default_factory=dict)
    quality: float = 0.0
    judge: dict | None = None
    score: float = 0.0
    slot: str = ""
    anchor: Anchor | None = None
    collection_key: str = ""
    collection: str = ""
    confidence: float = 0.0
    rationale: str = ""
    flags: list[str] = field(default_factory=list)


def hub_chunks(cfg: config.Config) -> list[Anchor]:
    """Research questions (### Q1..Q5 sections) and reading-track headings from hub notes."""
    out: list[Anchor] = []
    for rel in cfg.hub_notes:
        p = config.VAULT / rel
        try:
            text = p.read_text(encoding="utf-8")
        except OSError:
            continue
        name = p.stem
        for m in re.finditer(r"^#{2,3}\s+(Q\d+\.?[^\n]*)\n(.*?)(?=^#{1,3}\s|\Z)", text, re.M | re.S):
            head = m.group(1).strip()
            q = re.search(r"\*\*Question\.\*\*\s*(.+?)(?:\n\n|\Z)", m.group(2), re.S)
            body = (q.group(1) if q else m.group(2))[:900]
            out.append(Anchor(f"{name} {head.split('.')[0]}", f"{head}. {body}", 1.2, "hub"))
        for m in re.finditer(r"^###\s+\d+\.\s+(.+)$", text, re.M):
            out.append(Anchor(f"{name}: {m.group(1).strip()}", m.group(1).strip(), 0.8, "hub"))
    return out


def library_anchors(lib: list[LibItem], statuses: dict[str, str]) -> list[Anchor]:
    out = []
    for it in lib:
        if not it.active or not it.title:
            continue
        w = 1.0
        st = statuses.get(it.citekey, "")
        if st in ("reading", "summarized"):
            w = 1.4
        if not it.abstract:
            w *= 0.7
        out.append(Anchor(it.citekey or it.key, paper_text(it.title, it.abstract), w, "library",
                          collection=it.collections[0] if it.collections else "", citekey=it.citekey))
    return out


def age_years(c: Candidate, today: dt.date) -> float:
    d = None
    if c.pub_date:
        try:
            d = dt.date.fromisoformat((c.pub_date + "-01-01")[:10] if len(c.pub_date) == 4 else
                                      (c.pub_date + "-01")[:10] if len(c.pub_date) == 7 else c.pub_date[:10])
        except ValueError:
            d = None
    if d is None and c.year:
        d = dt.date(c.year, 7, 1)
    if d is None:
        return 99.0
    return max(0.0, (today - d).days / 365.25)


def venue_flag(venue: str, patterns: list[str]) -> bool:
    v = (venue or "").lower()
    return any(re.search(p, v) for p in patterns)


def score_all(cands: list[Candidate], anchors: list[Anchor], topics: list[str], cfg: config.Config,
              today: dt.date) -> tuple[list[Scored], np.ndarray]:
    if not cands:
        return [], np.zeros((0, 384), dtype=np.float32)
    A = embed([a.text for a in anchors]) if anchors else np.zeros((0, 384), dtype=np.float32)
    C = embed([paper_text(c.title, c.abstract) for c in cands])
    T = embed(topics) if topics else np.zeros((0, 384), dtype=np.float32)
    pos = [i for i, a in enumerate(anchors) if a.kind != "disliked"]
    neg = [i for i, a in enumerate(anchors) if a.kind == "disliked"]
    W = np.array([anchors[i].weight for i in pos], dtype=np.float32)
    sims = C @ A[pos].T if pos else np.zeros((len(cands), 0))
    out: list[Scored] = []
    for i, c in enumerate(cands):
        s = Scored(c=c, vec=C[i])
        if sims.shape[1]:
            # best single match: averaging over neighbours would favour the densest collection
            row = sims[i] + 0.05 * np.log(W)
            s.rel = float(row.max())
            s.anchor = anchors[pos[int(np.argmax(row))]]
        if neg:
            dn = float((C[i] @ A[neg].T).max())
            s.rel -= max(0.0, dn - 0.80) * 2
        for j, t in enumerate(topics):
            s.topic[t] = float(C[i] @ T[j])
        # quality
        q = 0.0
        if venue_flag(c.venue, cfg.venue_allow):
            q += 0.35
        age = age_years(c, today)
        vel = c.citations / max(0.5, age)
        q += 0.45 * min(1.0, math.log1p(vel) / math.log1p(150))
        if c.lib_refs >= 2:
            q += 0.15 * min(c.lib_refs, 6) / 2
        if c.cites_lib:
            q += 0.15
        s.quality = q
        out.append(s)
    return out, C


def zscores(xs: list[float]) -> list[float]:
    if not xs:
        return []
    a = np.array(xs, dtype=np.float64)
    sd = a.std() or 1.0
    return list((a - a.mean()) / sd)


def combine(scored: list[Scored], topics: list[str]) -> None:
    """Embedding relevance + quality; once judged, the judge's 1-5 scores dominate (small embedding
    differences inside a shortlist say little)."""
    zr = zscores([s.rel for s in scored])
    zt = {t: zscores([s.topic.get(t, 0.0) for s in scored]) for t in topics}
    # one scale for judged and unjudged papers (an unjudged paper counts as a neutral 3/3/3), so a
    # partially spent LLM budget can't let unjudged candidates outrank judged ones
    for i, s in enumerate(scored):
        tz = max(zt[t][i] for t in topics) if topics else 0.0
        j = s.judge or {}
        nov_w = 0.15 if s.slot == "foundational" else 0.4
        score = 0.4 * zr[i] + 0.6 * s.quality + 0.3 * tz + 0.6 * (j.get("relevance", 3) - 3) + \
            0.4 * (j.get("significance", 3) - 3) + nov_w * (j.get("novelty", 3) - 3)
        if j and j.get("novelty", 3) <= 2 and s.slot != "foundational":
            score -= 0.3
        s.score = score


def topic_match(s: Scored, topic: str, ztopic: dict[int, float], idx: int) -> bool:
    return s.topic.get(topic, 0) >= 0.62 or ztopic.get(idx, 0) >= 1.5


def classify_slot(s: Scored, cfg: config.Config, today: dt.date) -> str:
    age = age_years(s.c, today)
    if age <= cfg.recent_months / 12:
        return "recent"
    if age >= cfg.foundational_min_age_years and (s.c.citations >= cfg.foundational_min_citations or s.c.lib_refs >= 2):
        return "foundational"
    return "other"


def mmr_pick(pool: list[Scored], k: int, chosen: list[Scored], lam: float = 0.6) -> list[Scored]:
    picks: list[Scored] = []
    pool = list(pool)
    if not pool or k <= 0:
        return picks
    lo = min(s.score for s in pool)
    hi = max(s.score for s in pool)
    span = (hi - lo) or 1.0
    while pool and len(picks) < k:
        best, best_v = None, -1e9
        for s in pool:
            rel = (s.score - lo) / span
            others = chosen + picks
            div = max((float(s.vec @ o.vec) for o in others), default=0.0)
            v = lam * rel - (1 - lam) * div
            if v > best_v:
                best, best_v = s, v
        if best is None:
            break
        picks.append(best)
        pool.remove(best)
    return picks


def categorize(s: Scored, lib_vecs: dict[str, np.ndarray], desc_vecs: dict[str, np.ndarray],
               names: dict[str, str], cfg: config.Config, hint: str = "") -> None:
    keys = [k for k in names if k in lib_vecs or k in desc_vecs]
    if not keys:
        return
    raw = []
    for k in keys:
        v = 0.0
        if k in lib_vecs and len(lib_vecs[k]):
            sims = np.sort(lib_vecs[k] @ s.vec)[-3:]
            v = float(sims.mean())
        if k in desc_vecs:
            d = float(desc_vecs[k] @ s.vec)
            v = 0.75 * v + 0.25 * d if v else d
        raw.append(v)
    a = np.array(raw)
    p = np.exp((a - a.max()) / 0.03)
    p = p / p.sum()
    if s.judge:
        jc = (s.judge.get("collection") or "").strip().lower()
        for i, k in enumerate(keys):
            if names[k].lower() == jc:
                p = 0.7 * p
                p[i] += 0.3
        if jc == "none":
            p = 0.8 * p
    if hint:
        for i, k in enumerate(keys):
            if hint.lower() in (k.lower(), names[k].lower()) and p[i] >= 0.2:
                p[i] += 0.15
        p = p / p.sum()
    i = int(np.argmax(p))
    s.confidence = float(p[i])
    if s.confidence >= cfg.categorize_threshold:
        s.collection_key, s.collection = keys[i], names[keys[i]]
    else:
        s.collection_key, s.collection = "", ""


def rationale(s: Scored, topics: list[str]) -> str:
    if s.judge and s.judge.get("reason"):
        why = s.judge["reason"].strip().rstrip(".")
    else:
        why = ""
    bits = []
    a = s.anchor
    if a is not None:
        if a.kind == "library" and a.citekey:
            bits.append(f"close to [[{a.citekey}]]")
        elif a.kind == "hub":
            bits.append(f"relates to {a.label}")
    if topics:
        best = max(topics, key=lambda t: s.topic.get(t, 0))
        if s.topic.get(best, 0) >= 0.62:
            bits.append(f'requested topic "{best}"')
    if s.c.lib_refs >= 2:
        bits.append(f"cited by {s.c.lib_refs} papers in your library")
    elif s.c.cites_lib:
        bits.append(f"cites {s.c.cites_lib} of your papers" if s.c.cites_lib > 1 else "cites your library")
    tail = "; ".join(bits)
    if why and tail:
        return f"{why} ({tail})"
    if not why and tail:
        return tail[:1].upper() + tail[1:]
    return why or "Matches your library"
