"""paper-feed command line."""
from __future__ import annotations

import argparse
import json
import logging
import sys

from . import config


def _out(data, as_json: bool, text: str | None = None) -> None:
    if as_json:
        print(json.dumps(data, default=str))
    else:
        print(text if text is not None else json.dumps(data, indent=1, default=str))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="paper-feed", description="A daily paper feed (Zotero + Obsidian).")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build", help="pick papers for a day and file them")
    b.add_argument("--date", default="tomorrow")
    b.add_argument("--dry-run", action="store_true", help="preview only: no Zotero, vault or history writes")
    b.add_argument("--force", action="store_true", help="re-pick entries not yet filed in Zotero")
    b.add_argument("--json", action="store_true")

    r = sub.add_parser("retry", help="finish pending Zotero filing (timer, every 15 min)")
    r.add_argument("--json", action="store_true")

    sub.add_parser("serve", help="run the API + MCP server on 127.0.0.1:8510")

    a = sub.add_parser("add", help="add one paper now")
    a.add_argument("identifier")
    a.add_argument("--collection", default="")
    a.add_argument("--json", action="store_true")

    s = sub.add_parser("status")
    s.add_argument("--json", action="store_true")

    p = sub.add_parser("preview")
    p.add_argument("--date", default="tomorrow")
    p.add_argument("--json", action="store_true")

    q = sub.add_parser("request", help="schedule papers for a day")
    q.add_argument("--date", default="tomorrow")
    q.add_argument("--count", type=int)
    q.add_argument("--topic", action="append", default=[])
    q.add_argument("--topic-count", type=int)
    q.add_argument("--include", action="append", default=[])
    q.add_argument("--exclude", action="append", default=[])
    q.add_argument("--hint", default=None)
    q.add_argument("--note", default=None)
    q.add_argument("--json", action="store_true")

    h = sub.add_parser("history")
    h.add_argument("--days", type=int, default=7)
    h.add_argument("--json", action="store_true")

    d = sub.add_parser("dismiss")
    d.add_argument("paper")
    d.add_argument("--reason", default="")
    d.add_argument("--json", action="store_true")

    f = sub.add_parser("feedback")
    f.add_argument("paper")
    f.add_argument("kind", choices=["liked", "disliked", "read"])
    f.add_argument("--json", action="store_true")

    c = sub.add_parser("capabilities", help="check zotero-mcp version + local write mode")
    c.add_argument("--json", action="store_true")

    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, stream=sys.stderr,
                        format="%(levelname)s %(name)s: %(message)s")
    for noisy in ("httpx", "httpcore", "fastembed", "huggingface_hub"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    if not config.VAULT.is_dir():
        print(f"paper-feed: no vault at {config.VAULT}; set PAPER_FEED_VAULT in {config.ENV_FILE}", file=sys.stderr)
        return 2

    if args.cmd == "serve":
        from .server import serve
        serve()
        return 0

    from . import ops
    if args.cmd == "build":
        from .pipeline import build
        if args.date == "scheduled":
            # timer: 21:30 builds tomorrow; a Persistent= catch-up at boot (before 20:00) builds today
            now = config.now()
            day = (now.date() + __import__("datetime").timedelta(days=1 if now.hour >= 20 else 0)).isoformat()
        else:
            day = ops.resolve_date(args.date).isoformat()
        if args.dry_run:
            pv = build(day, dry_run=True)
        else:
            with ops.lock(blocking=True):
                pv = build(day, force=args.force)
        _out(pv, args.json, ops.format_preview(pv))
        return 0
    if args.cmd == "retry":
        try:
            with ops.lock(blocking=False):
                res = ops.retry()
        except BlockingIOError:
            res = {"skipped": "a build is running"}
        _out(res, args.json)
        return 0
    if args.cmd == "add":
        from .pipeline import add_one
        with ops.lock(blocking=True):
            res = add_one(args.identifier, args.collection)
        _out(res, args.json)
        return 0 if res.get("ok") else 1
    if args.cmd == "status":
        _out(ops.status(), args.json)
        return 0
    if args.cmd == "preview":
        pv = ops.preview(args.date)
        _out(pv, args.json, ops.format_preview(pv))
        return 0
    if args.cmd == "request":
        res = ops.add_request(args.date, args.count, args.topic, args.topic_count, args.include, args.exclude,
                              args.hint, args.note, created_by="cli")
        _out(res, args.json)
        return 0
    if args.cmd == "history":
        _out(ops.history(args.days), args.json)
        return 0
    if args.cmd == "dismiss":
        _out(ops.dismiss(args.paper, args.reason), args.json)
        return 0
    if args.cmd == "feedback":
        _out(ops.feedback(args.paper, args.kind), args.json)
        return 0
    if args.cmd == "capabilities":
        from . import zotero
        res = {"zotero_mcp_version": zotero.check_version(), "zotero_running": zotero.running(),
               "capabilities": zotero.capabilities()}
        _out(res, args.json, f"zotero-mcp {res['zotero_mcp_version']}, Zotero running: {res['zotero_running']}\n"
                             f"{res['capabilities']}")
        return 0
    return 2
