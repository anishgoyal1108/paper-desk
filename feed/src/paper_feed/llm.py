"""Small-budget `claude -p` calls (decision D4): no tools, no MCP, JSON-schema output."""
from __future__ import annotations

import json
import logging
import shutil
import subprocess

from . import config, db

log = logging.getLogger("paper-feed.llm")

SYSTEM = ("You are a terse JSON service inside a personal paper-recommendation pipeline. "
          "Answer only with JSON matching the given schema. No prose.")


class Unavailable(RuntimeError):
    pass


def used_today() -> tuple[int, int]:
    r = db.q1("SELECT COUNT(*) n, COALESCE(SUM(input_tokens + output_tokens), 0) t FROM llm_usage WHERE day=?",
              config.today().isoformat())
    return (r["n"], r["t"]) if r else (0, 0)


def budget_left(cfg: config.Config) -> bool:
    n, t = used_today()
    return cfg.llm_enabled and n < cfg.llm_max_calls and t < cfg.llm_max_tokens


def call(purpose: str, prompt: str, schema: dict, cfg: config.Config, timeout: int = 180) -> dict:
    if not budget_left(cfg):
        raise Unavailable("LLM budget for today is used up (or disabled)")
    exe = shutil.which("claude") or "/usr/bin/claude"
    cmd = [exe, "-p", "--model", cfg.llm_model, "--tools", "", "--strict-mcp-config",
           "--disable-slash-commands", "--no-session-persistence", "--output-format", "json",
           "--json-schema", json.dumps(schema), "--max-budget-usd", str(cfg.llm_max_usd),
           "--system-prompt", SYSTEM]
    day = config.today().isoformat()
    try:
        r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=timeout, cwd=config.DATA)
    except (subprocess.TimeoutExpired, OSError) as e:
        db.ex("INSERT INTO llm_usage(day, purpose, input_tokens, output_tokens, cost_usd, ok, note) VALUES(?,?,?,?,?,?,?)",
              day, purpose, 0, 0, 0, 0, str(e)[:200])
        raise Unavailable(str(e)) from e
    try:
        out = json.loads(r.stdout)
    except ValueError:
        db.ex("INSERT INTO llm_usage(day, purpose, input_tokens, output_tokens, cost_usd, ok, note) VALUES(?,?,?,?,?,?,?)",
              day, purpose, 0, 0, 0, 0, (r.stderr or r.stdout)[:200])
        raise Unavailable(f"claude -p returned non-JSON (exit {r.returncode}): {(r.stderr or r.stdout)[:200]}")
    u = out.get("usage") or {}
    tin = int(u.get("input_tokens", 0)) + int(u.get("cache_creation_input_tokens", 0)) + int(u.get("cache_read_input_tokens", 0))
    tout = int(u.get("output_tokens", 0))
    ok = not out.get("is_error") and out.get("subtype", "success") == "success"
    db.ex("INSERT INTO llm_usage(day, purpose, input_tokens, output_tokens, cost_usd, ok, note) VALUES(?,?,?,?,?,?,?)",
          day, purpose, tin, tout, float(out.get("total_cost_usd") or 0), int(ok), out.get("subtype", ""))
    if not ok:
        raise Unavailable(f"claude -p failed: {out.get('subtype')} {str(out.get('result'))[:200]}")
    res = out.get("structured_output")
    if res is None:
        txt = str(out.get("result") or "").strip()
        if txt.startswith("```"):
            txt = txt.strip("`").removeprefix("json").strip()
        try:
            res = json.loads(txt)
        except ValueError as e:
            raise Unavailable(f"claude -p result is not JSON: {txt[:200]}") from e
    return res


EXPAND_SCHEMA = {
    "type": "object",
    "properties": {"topics": {"type": "array", "items": {
        "type": "object",
        "properties": {"topic": {"type": "string"},
                       "queries": {"type": "array", "items": {"type": "string"}, "maxItems": 4}},
        "required": ["topic", "queries"]}}},
    "required": ["topics"],
}


def expand_topics(topics: list[str], cfg: config.Config) -> dict[str, list[str]]:
    prompt = ("Turn each research-interest phrase into 2-4 short scholarly search queries (3-7 words each, "
              "the terms papers would actually use; include close synonyms). Phrases:\n" +
              "\n".join(f"- {t}" for t in topics))
    res = call("expand", prompt, EXPAND_SCHEMA, cfg)
    return {t["topic"]: [q for q in t["queries"] if q.strip()] for t in res.get("topics", [])}


JUDGE_SCHEMA = {
    "type": "object",
    "properties": {
        "papers": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "id": {"type": "integer"},
                "relevance": {"type": "integer", "minimum": 1, "maximum": 5},
                "significance": {"type": "integer", "minimum": 1, "maximum": 5},
                "novelty": {"type": "integer", "minimum": 1, "maximum": 5},
                "collection": {"type": "string"},
                "reason": {"type": "string"}},
            "required": ["id", "relevance", "significance", "novelty", "collection", "reason"]}},
        "suggested_collection": {"type": "string"}},
    "required": ["papers"],
}


def judge(profile: str, collections: list[tuple[str, str]], items: list[dict], cfg: config.Config) -> dict:
    cols = "\n".join(f"- {n}: {d}" for n, d in collections)
    papers = "\n\n".join(
        f"[{it['id']}] {it['title']} ({it.get('venue') or 'n/a'}, {it.get('year') or 'n/a'}; "
        f"{it.get('citations', 0)} citations{'; preprint' if it.get('preprint') else ''})\n{it['abstract'][:700]}"
        for it in items)
    prompt = (
        f"Reader: {cfg.reader}. Interests:\n" + profile +
        "\n\nZotero collections (pick exactly one name, or \"none\" if none fits):\n" + cols +
        "\n\nScore each candidate 1-5 for relevance to the reader, significance (field impact / rigor), and "
        "novelty relative to what the reader already has. Give a one-line reason (<= 18 words) that says "
        "why it matters for this reader specifically. If several good papers fit no collection, "
        "suggest one new collection name in suggested_collection; otherwise leave it empty.\n\nCandidates:\n\n" + papers)
    return call("judge", prompt, JUDGE_SCHEMA, cfg)
