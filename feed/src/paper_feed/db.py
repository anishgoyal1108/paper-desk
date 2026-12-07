"""SQLite state (WAL). One connection per process."""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS papers(
  id INTEGER PRIMARY KEY,
  doi TEXT, arxiv TEXT, s2 TEXT, openalex TEXT,
  title TEXT NOT NULL, norm_title TEXT, year INTEGER, pub_date TEXT, venue TEXT,
  abstract TEXT, authors TEXT, citations INTEGER, kind TEXT, meta TEXT,
  created TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS papers_doi ON papers(doi);
CREATE INDEX IF NOT EXISTS papers_arxiv ON papers(arxiv);
CREATE INDEX IF NOT EXISTS papers_title ON papers(norm_title);

-- every id ever considered; reason says why it was rejected or what happened to it
CREATE TABLE IF NOT EXISTS seen(
  key TEXT PRIMARY KEY, paper_id INTEGER, reason TEXT, date TEXT,
  first_seen TEXT DEFAULT (datetime('now')), last_seen TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS recommendations(
  id INTEGER PRIMARY KEY, date TEXT NOT NULL, rank INTEGER, paper_id INTEGER NOT NULL,
  slot TEXT, collection TEXT, collection_key TEXT, confidence REAL,
  rationale TEXT, source TEXT, score REAL, judge TEXT,
  pdf_status TEXT, pdf_source TEXT, pdf_cache TEXT, pdf_file TEXT, pdf_links TEXT,
  zotero_key TEXT, attachment_key TEXT, citekey TEXT,
  state TEXT DEFAULT 'pending', step TEXT DEFAULT 'add', warnings TEXT DEFAULT '[]',
  created TEXT DEFAULT (datetime('now')), updated TEXT DEFAULT (datetime('now')),
  UNIQUE(date, paper_id)
);

CREATE TABLE IF NOT EXISTS requests(
  id INTEGER PRIMARY KEY, date TEXT NOT NULL, count INTEGER, topics TEXT, queries TEXT,
  topic_count INTEGER, include_ids TEXT, exclude_topics TEXT, collection_hint TEXT, text TEXT,
  created_by TEXT, active INTEGER DEFAULT 1, created TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS feedback(
  id INTEGER PRIMARY KEY, paper_id INTEGER, citekey TEXT, kind TEXT, reason TEXT,
  created TEXT DEFAULT (datetime('now'))
);

-- Zotero steps waiting for the local API
CREATE TABLE IF NOT EXISTS jobs(
  id INTEGER PRIMARY KEY, rec_id INTEGER UNIQUE, attempts INTEGER DEFAULT 0, last_error TEXT,
  done INTEGER DEFAULT 0, created TEXT DEFAULT (datetime('now')), updated TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS previews(date TEXT PRIMARY KEY, body TEXT, created TEXT DEFAULT (datetime('now')));
CREATE TABLE IF NOT EXISTS runs(
  id INTEGER PRIMARY KEY, kind TEXT, date TEXT, started TEXT DEFAULT (datetime('now')),
  finished TEXT, ok INTEGER, summary TEXT
);
CREATE TABLE IF NOT EXISTS http_cache(key TEXT PRIMARY KEY, status INTEGER, body BLOB, fetched REAL);
CREATE TABLE IF NOT EXISTS api_usage(day TEXT, host TEXT, n INTEGER, PRIMARY KEY(day, host));
CREATE TABLE IF NOT EXISTS llm_usage(
  id INTEGER PRIMARY KEY, day TEXT, purpose TEXT, input_tokens INTEGER, output_tokens INTEGER,
  cost_usd REAL, ok INTEGER, note TEXT, created TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS embeddings(key TEXT PRIMARY KEY, model TEXT, vec BLOB);
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT, updated TEXT DEFAULT (datetime('now')));
"""

_conn: sqlite3.Connection | None = None


def conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        config.DATA.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(config.DB_PATH, timeout=30, isolation_level=None, check_same_thread=False)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA busy_timeout=30000")
        c.execute("PRAGMA foreign_keys=ON")
        c.executescript(SCHEMA)
        _conn = c
    return _conn


def q(sql: str, *args: Any) -> list[sqlite3.Row]:
    return conn().execute(sql, args).fetchall()


def q1(sql: str, *args: Any) -> sqlite3.Row | None:
    return conn().execute(sql, args).fetchone()


def ex(sql: str, *args: Any) -> int:
    """INSERT -> new row id; anything else -> rows affected."""
    cur = conn().execute(sql, args)
    return (cur.lastrowid or 0) if sql.lstrip().upper().startswith("INSERT") else cur.rowcount


def kv_get(key: str, default: Any = None) -> Any:
    r = q1("SELECT value FROM kv WHERE key=?", key)
    return json.loads(r["value"]) if r else default


def kv_set(key: str, value: Any) -> None:
    ex("INSERT OR REPLACE INTO kv(key, value, updated) VALUES(?,?,datetime('now'))", key, json.dumps(value))


def upsert_paper(p: dict) -> int:
    """Insert or merge a paper by any shared id; returns its row id."""
    row = None
    for col in ("doi", "arxiv", "s2", "openalex"):
        if p.get(col):
            row = q1(f"SELECT * FROM papers WHERE {col}=?", p[col])
            if row:
                break
    fields = ("doi", "arxiv", "s2", "openalex", "title", "norm_title", "year", "pub_date", "venue",
              "abstract", "authors", "citations", "kind", "meta")
    vals = {k: p.get(k) for k in fields}
    for k in ("authors", "meta"):
        if vals[k] is not None and not isinstance(vals[k], str):
            vals[k] = json.dumps(vals[k])
    if row:
        sets, args = [], []
        for k, v in vals.items():
            if v not in (None, "") and (row[k] in (None, "") or k in ("citations", "doi", "kind", "venue", "pub_date", "year", "meta")):
                sets.append(f"{k}=?")
                args.append(v)
        if sets:
            ex(f"UPDATE papers SET {', '.join(sets)} WHERE id=?", *args, row["id"])
        return row["id"]
    cols = [k for k, v in vals.items() if v is not None]
    return ex(f"INSERT INTO papers({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})", *[vals[c] for c in cols])


def paper(pid: int) -> dict:
    r = q1("SELECT * FROM papers WHERE id=?", pid)
    d = dict(r) if r else {}
    for k in ("authors", "meta"):
        if d.get(k):
            try:
                d[k] = json.loads(d[k])
            except ValueError:
                pass
    return d


def mark_seen(keys: list[str], paper_id: int | None, reason: str, date: str | None) -> None:
    for k in keys:
        if not k:
            continue
        ex("""INSERT INTO seen(key, paper_id, reason, date) VALUES(?,?,?,?)
              ON CONFLICT(key) DO UPDATE SET last_seen=datetime('now'),
                reason=CASE WHEN seen.reason IN ('recommended','dismissed','disliked','retracted') THEN seen.reason ELSE excluded.reason END,
                paper_id=COALESCE(seen.paper_id, excluded.paper_id), date=COALESCE(excluded.date, seen.date)""",
           k, paper_id, reason, date)


def warnings(rec: sqlite3.Row | dict) -> list[str]:
    try:
        return json.loads(rec["warnings"] or "[]")
    except ValueError:
        return []


def add_warning(rec_id: int, msg: str) -> None:
    r = q1("SELECT warnings FROM recommendations WHERE id=?", rec_id)
    w = json.loads((r and r["warnings"]) or "[]")
    if msg not in w:
        w.append(msg)
    ex("UPDATE recommendations SET warnings=?, updated=datetime('now') WHERE id=?", json.dumps(w), rec_id)


def drop_warnings(rec_id: int, prefix: str) -> None:
    r = q1("SELECT warnings FROM recommendations WHERE id=?", rec_id)
    w = [x for x in json.loads((r and r["warnings"]) or "[]") if not x.startswith(prefix)]
    ex("UPDATE recommendations SET warnings=?, updated=datetime('now') WHERE id=?", json.dumps(w), rec_id)


def update_rec(rec_id: int, **kw: Any) -> None:
    if not kw:
        return
    sets = ", ".join(f"{k}=?" for k in kw)
    ex(f"UPDATE recommendations SET {sets}, updated=datetime('now') WHERE id=?", *kw.values(), rec_id)
