"""Polite, cached HTTP for the scholarly APIs."""
from __future__ import annotations

import hashlib
import json
import logging
import time
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx

from . import config, db

log = logging.getLogger("paper-feed.net")

# minimum seconds between requests per host
MIN_INTERVAL = {
    "api.semanticscholar.org": 1.1,
    "export.arxiv.org": 3.1,
    "api.openalex.org": 0.12,
    "api.crossref.org": 0.25,
    "api.unpaywall.org": 0.2,
}
# hosts that get the contact email (decision D3) and the query param name
EMAIL_PARAM = {"api.crossref.org": "mailto", "api.openalex.org": "mailto", "api.unpaywall.org": "email"}
# daily caps on billable calls
DAILY_CAP_HOSTS = {"api.openalex.org"}

_last: dict[str, float] = {}
_cooldown: dict[str, float] = {}   # endpoint -> monotonic time until which it is skipped (persistent 429s)
COOLDOWN_S = 15 * 60
_client: httpx.Client | None = None


class BudgetExceeded(RuntimeError):
    pass


class HTTPError(RuntimeError):
    def __init__(self, status: int, url: str, body: str = ""):
        super().__init__(f"HTTP {status} for {url}")
        self.status = status
        self.body = body


def client() -> httpx.Client:
    global _client
    if _client is None:
        _client = httpx.Client(
            timeout=httpx.Timeout(30.0, connect=10.0),
            follow_redirects=True,
            headers={"User-Agent": "paper-feed/0.1 (personal research feed)"},
        )
    return _client


def _throttle(host: str) -> None:
    gap = MIN_INTERVAL.get(host, 0.0)
    wait = _last.get(host, 0.0) + gap - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    _last[host] = time.monotonic()


def _count(host: str) -> int:
    day = config.today().isoformat()
    db.ex("INSERT INTO api_usage(day, host, n) VALUES(?,?,1) ON CONFLICT(day, host) DO UPDATE SET n=n+1", day, host)
    r = db.q1("SELECT n FROM api_usage WHERE day=? AND host=?", day, host)
    return r["n"] if r else 0


def usage_today(host: str) -> int:
    r = db.q1("SELECT n FROM api_usage WHERE day=? AND host=?", config.today().isoformat(), host)
    return r["n"] if r else 0


def request(method: str, url: str, *, params: dict | None = None, json_body: Any = None,
            ttl: float = 7 * 86400, headers: dict | None = None, retries: int = 4) -> Any:
    """GET/POST returning parsed JSON (or text for non-JSON). Cached by (method, url, params, body)."""
    host = urlsplit(url).hostname or ""
    params = dict(params or {})
    email = config.env("CONTACT_EMAIL")
    if email and host in EMAIL_PARAM:
        params.setdefault(EMAIL_PARAM[host], email)
    if host == "api.openalex.org" and config.env("OPENALEX_API_KEY"):
        params.setdefault("api_key", config.env("OPENALEX_API_KEY"))
    hdrs = dict(headers or {})
    if host == "api.semanticscholar.org" and config.env("S2_API_KEY"):
        hdrs["x-api-key"] = config.env("S2_API_KEY")
    full = url + ("?" + urlencode(params) if params else "")
    # the cache key never contains the email or keys
    key_src = json.dumps([method, url, {k: v for k, v in params.items() if k not in ("mailto", "email", "api_key")}, json_body], sort_keys=True)
    key = hashlib.sha256(key_src.encode()).hexdigest()
    if ttl > 0:
        row = db.q1("SELECT status, body, fetched FROM http_cache WHERE key=?", key)
        if row and time.time() - row["fetched"] < ttl:
            if row["status"] >= 400:
                raise HTTPError(row["status"], url)
            return _decode(row["body"])
    if host in DAILY_CAP_HOSTS:
        cfg_cap = config.load().openalex_daily_calls
        if usage_today(host) >= cfg_cap:
            raise BudgetExceeded(f"{host}: daily cap {cfg_cap} reached")
    ckey = host + "/".join(urlsplit(url).path.split("/")[:5])  # per endpoint: S2 search is throttled hardest
    if _cooldown.get(ckey, 0) > time.monotonic():
        raise HTTPError(429, url, "host cooling down after repeated 429s")
    last_exc: Exception | None = None
    for attempt in range(retries):
        _throttle(host)
        try:
            r = client().request(method, full, json=json_body, headers=hdrs)
        except httpx.HTTPError as e:
            last_exc = e
            time.sleep(2 * (attempt + 1))
            continue
        _count(host)
        if r.status_code == 429 or r.status_code >= 500:
            ra = r.headers.get("retry-after")
            delay = float(ra) if ra and ra.isdigit() else min(20, 4 * 2 ** attempt)
            if r.status_code == 429 and host == "api.openalex.org" and "budget" in r.text.lower():
                raise BudgetExceeded(f"{host}: {r.text[:200]}")
            log.info("%s %s -> %s, retrying in %.0fs", method, host, r.status_code, delay)
            last_exc = HTTPError(r.status_code, url, r.text[:300])
            if attempt < retries - 1:
                time.sleep(min(delay, 30))
            continue
        if r.status_code >= 400:
            if r.status_code == 404 and ttl > 0:
                db.ex("INSERT OR REPLACE INTO http_cache(key, status, body, fetched) VALUES(?,?,?,?)",
                      key, 404, b"", time.time())
            raise HTTPError(r.status_code, url, r.text[:300])
        body = r.content
        if ttl > 0:
            db.ex("INSERT OR REPLACE INTO http_cache(key, status, body, fetched) VALUES(?,?,?,?)",
                  key, r.status_code, body, time.time())
        return _decode(body)
    if isinstance(last_exc, HTTPError) and last_exc.status == 429:
        _cooldown[ckey] = time.monotonic() + COOLDOWN_S
        log.warning("%s: still 429 after %d tries; skipping it for %d min", host, retries, COOLDOWN_S // 60)
    raise last_exc or RuntimeError(f"request failed: {url}")


def _decode(body: bytes) -> Any:
    try:
        return json.loads(body)
    except ValueError:
        return body.decode("utf-8", "replace")


def get(url: str, **kw: Any) -> Any:
    return request("GET", url, **kw)


def post(url: str, body: Any, **kw: Any) -> Any:
    return request("POST", url, json_body=body, **kw)


def prune_cache(max_age_days: int = 60) -> None:
    db.ex("DELETE FROM http_cache WHERE fetched < ?", time.time() - max_age_days * 86400)
