"""Checks for paper-feed's configuration, auth middleware and the empty-by-default settings.

Synthetic HOME and env files; no Zotero, no network. Needs the project's dependencies (run it with the
project's environment, e.g. `uv run python tests/test_config.py`).
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
FAILS = []


def check(label, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + label + (f"  [{extra}]" if extra and not cond else ""))
    if not cond:
        FAILS.append(label)


def run(home: Path, code: str, extra_env: dict | None = None) -> dict:
    """Run `code` in a fresh interpreter (config is read at import) and return the JSON it prints."""
    env = {"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONDONTWRITEBYTECODE": "1", "TZ": ""}
    env.update(extra_env or {})
    prog = f"import sys, json; sys.path.insert(0, {str(SRC)!r})\n" + code
    r = subprocess.run([sys.executable, "-B", "-c", prog], capture_output=True, text=True, env=env, timeout=120)
    try:
        return json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"error": r.stdout[-500:] + r.stderr[-1500:]}


LAYOUT = """from paper_feed import config as c
v = c.VAULT
print(json.dumps({"lit": str(c.LIT.relative_to(v)), "feed": c.FEED_REL, "cats": str(c.CATS.relative_to(v)),
                  "papers": str(c.RESEARCH.relative_to(v)), "intake": str(c.INTAKE.relative_to(v)), "notes": c.NOTE_DIRS,
                  "pdfs": c.PDF_DIRS, "skip": c.SKIP_DIRS, "archive": c.ARCHIVE_NAME, "proxy": c.EZPROXY,
                  "tailnet": c.TAILNET_HOST, "owner": c.OWNER_LOGIN, "tz": c.TZ.key, "vault": str(v)}))
"""

with tempfile.TemporaryDirectory() as tmp:
    home = Path(tmp)
    (home / "vault").mkdir()
    d = run(home, LAYOUT, {"PAPER_FEED_VAULT": str(home / "vault"), "PAPER_FEED_TZ": "UTC"})
    check("defaults: neutral folders, nothing personal switched on",
          d.get("lit") == "Research/Literature" and d.get("feed") == "Research/_Feed" and d.get("cats") == "Research/_Categories"
          and d.get("papers") == "Research/Papers" and d.get("intake") == "Research/_PDF intake"
          and d.get("notes") == ["Research/Literature"] and d.get("pdfs") == [] and d.get("skip") == ["Attachments"]
          and d.get("archive") == "" and d.get("proxy") == "" and d.get("tailnet") == "" and d.get("owner") == "", d)

    conf = home / ".config/paper-feed"
    conf.mkdir(parents=True)
    (conf / "env").write_text("# synthetic\nPAPER_FEED_VAULT=" + str(home / "vault") + "\nPAPER_FEED_RESEARCH_DIR=/Lab/\n"
                              "PAPER_FEED_FEED_DIR=Daily/Papers\nPAPER_FEED_NOTE_DIRS=Notes, Clippings/\nPAPER_FEED_TZ=Europe/Berlin\n"
                              "PAPER_FEED_TAILNET_HOST=Desk.Example.ts.net\nPAPER_FEED_PROXY=https://proxy.example.edu/login?url=\n"
                              "PAPER_FEED_ARCHIVE_COLLECTION=Old stuff\n")
    d = run(home, LAYOUT)
    check("env file: research root, overrides, folder lists, time zone",
          d.get("lit") == "Lab/Literature" and d.get("feed") == "Daily/Papers" and d.get("notes") == ["Lab/Literature", "Notes", "Clippings"]
          and d.get("tz") == "Europe/Berlin" and d.get("archive") == "Old stuff", d)
    check("env file: tailnet host lower-cased, proxy kept", d.get("tailnet") == "desk.example.ts.net"
          and d.get("proxy") == "https://proxy.example.edu/login?url=", d)
    d = run(home, LAYOUT, {"PAPER_FEED_TZ": "Not/AZone"})
    check("an unknown time zone falls back to UTC", d.get("tz") == "UTC", d)
    d = run(home, LAYOUT, {"PAPER_FEED_FEED_DIR": "Elsewhere"})
    check("the process environment wins over the env file", d.get("feed") == "Elsewhere", d)

    (conf / "config.toml").write_text('arxiv_narrow = ["cs.LG"]\nreader = "a chemistry postdoc"\n[llm]\nmax_calls_per_day = 1\n')
    d = run(home, "from paper_feed import config as c\ncfg = c.load()\n"
                  "print(json.dumps({'narrow': cfg.arxiv_narrow, 'broad': cfg.arxiv_broad, 'reader': cfg.reader, 'calls': cfg.llm_max_calls}))")
    check("config.toml: lists, reader and [llm] are read; unset lists stay empty",
          d == {"narrow": ["cs.LG"], "broad": [], "reader": "a chemistry postdoc", "calls": 1}, d)

    (conf / "config.toml").write_text("")
    d = run(home, "import datetime as dt\nfrom paper_feed import config as c, sources\ncalls = []\n"
                  "sources._arxiv_query = lambda q, n: calls.append(q) or []\n"
                  "print(json.dumps({'out': len(sources.arxiv_recent(c.load(), dt.date(2026, 1, 10))), 'calls': calls}))")
    check("no arXiv categories configured: no arXiv query is made", d == {"out": 0, "calls": []}, d)

    d = run(home, "from paper_feed import vault\nprint(json.dumps([vault._link_label('https://proxy.example.edu/login?url=https://doi.org/10.1/x'), "
                  "vault._link_label('https://doi.org/10.1/x'), vault._link_label('https://arxiv.org/abs/2401.00001')]))")
    check("digest link labels", d == ["library proxy", "doi.org", "arXiv"], d)

    AUTH = """import asyncio
from paper_feed import server
async def inner(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})
auth = server.Auth(inner, "t" * 40)
async def call(headers, path="/api/status"):
    sent = []
    async def send(m): sent.append(m)
    async def receive(): return {"type": "http.request", "body": b""}
    scope = {"type": "http", "path": path, "headers": [(k.encode(), v.encode()) for k, v in headers.items()]}
    await auth(scope, receive, send)
    return sent[0]["status"]
good = {"authorization": "Bearer " + "t" * 40, "host": "127.0.0.1:8510"}
res = {
  "health": asyncio.run(call({}, "/health")),
  "no_token": asyncio.run(call({"host": "127.0.0.1:8510"})),
  "token": asyncio.run(call(good)),
  "login": asyncio.run(call(dict(good, **{"tailscale-user-login": "someone@example"}))),
  "tailnet_no_login": asyncio.run(call(dict(good, host="desk.example.ts.net"))),
  "owner": asyncio.run(call(dict(good, host="desk.example.ts.net", **{"tailscale-user-login": "me@example"}))),
}
print(json.dumps(res))
"""
    d = run(home, AUTH, {"PAPER_FEED_OWNER_LOGIN": ""})
    check("auth without an owner: token required, any tailnet identity refused",
          d == {"health": 200, "no_token": 401, "token": 200, "login": 403, "tailnet_no_login": 403, "owner": 403}, d)
    d = run(home, AUTH, {"PAPER_FEED_OWNER_LOGIN": "me@example"})
    check("auth with an owner: only that identity passes the tailnet name",
          d.get("owner") == 200 and d.get("login") == 403 and d.get("tailnet_no_login") == 403 and d.get("token") == 200, d)
    (conf / "env").write_text("PAPER_FEED_VAULT=" + str(home / "vault") + "\n")
    d = run(home, AUTH)
    check("auth without a tailnet host: loopback with a token still works", d.get("token") == 200 and d.get("no_token") == 401, d)

    r = subprocess.run([sys.executable, "-B", "-c", f"import sys; sys.path.insert(0, {str(SRC)!r}); from paper_feed.cli import main; sys.exit(main(['status']))"],
                       capture_output=True, text=True, timeout=60, env={"HOME": str(home), "PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1",
                                                                         "PAPER_FEED_VAULT": str(home / "missing")})
    check("the CLI refuses to run without a vault", r.returncode == 2 and "PAPER_FEED_VAULT" in r.stderr, r.stderr[-300:])

print("\n" + (f"{len(FAILS)} FAILED" if FAILS else "ALL PASSED"))
sys.exit(1 if FAILS else 0)
