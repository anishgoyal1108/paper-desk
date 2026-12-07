"""paper-feed-api: JSON API + MCP (streamable HTTP at /mcp) on 127.0.0.1:8510, optionally behind Tailscale Serve."""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import tarfile
import uuid
from pathlib import Path

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

from . import config, ops, zotero

log = logging.getLogger("paper-feed.server")

INSTRUCTIONS = """A daily paper feed on the user's desktop. It picks papers every evening at 21:30 (local time)
for the next day (default 3: 1 foundational + 2 recent), files them into Zotero collections with the PDF linked
into the Obsidian vault (ZotFlow then writes the literature note), and writes a digest note embedded in that day's daily note.
Use feed_request to schedule ahead ("5 papers tomorrow", "papers on X on Monday"); always tell the user the absolute
date and what was scheduled. Use feed_add to add one specific paper right now. Collections mirror the vault's
category files: /lit's classifier, /paper or the user (through zotero-hub) may create categories, and collection names come
from `zotero-hub categories`; an archive collection, if one is configured, is never used."""

mcp = MCPServer("paper-feed", instructions=INSTRUCTIONS, version="0.1.0")
RUNS = config.DATA / "runs"


def _exe() -> str:
    p = config.HOME / ".local/bin/paper-feed"
    return str(p) if p.exists() else sys.argv[0]


async def _run_cli(args: list[str], wait: float) -> tuple[bool, dict | None]:
    """Run `paper-feed <args> --json` detached; wait up to `wait` s for its JSON result."""
    RUNS.mkdir(parents=True, exist_ok=True)
    out = RUNS / f"{uuid.uuid4().hex}.json"
    fh = out.open("w")
    proc = await asyncio.create_subprocess_exec(_exe(), *args, "--json", stdin=asyncio.subprocess.DEVNULL,
                                                stdout=fh, stderr=None, cwd=config.DATA, start_new_session=True)
    fh.close()
    try:
        await asyncio.wait_for(proc.wait(), wait)
    except TimeoutError:
        return False, None
    try:
        data = json.loads(out.read_text() or "null")
    except ValueError:
        data = {"error": out.read_text()[-500:]}
    out.unlink(missing_ok=True)
    return True, data


def _j(x) -> str:
    return json.dumps(x, indent=1, default=str)


# ---- MCP tools ---------------------------------------------------------------------------

@mcp.tool()
async def feed_request(date: str = "tomorrow", count: int | None = None, topics: list[str] | None = None,
                       topic_count: int | None = None, include_ids: list[str] | None = None,
                       exclude_topics: list[str] | None = None, collection_hint: str | None = None,
                       note: str | None = None) -> str:
    """Schedule papers for a future day. Requests for the same day stack.

    date: YYYY-MM-DD or relative ("tomorrow", "day after tomorrow", "Monday", "in 3 days"), resolved in the feed's time zone.
    count: total papers for that day (default 3). Omit when only adding topics.
    topics: plain-language research topics, e.g. ["graph neural networks for molecules"].
    topic_count: how many of the day's papers must match `topics` (default: all of them).
    include_ids: DOIs / arXiv ids / titles that must be included.
    exclude_topics: topics to keep out.  collection_hint: preferred Zotero collection name.
    note: the user's original wording, stored with the request.
    Echo the returned absolute date and plan back to the user."""
    res = ops.add_request(date, count, topics, topic_count, include_ids, exclude_topics, collection_hint,
                          note, created_by="mcp", auto_build=True)
    return _j(res)


@mcp.tool()
async def feed_preview(date: str = "tomorrow", refresh: bool = False) -> str:
    """What was picked for a day (if built) or a dry-run preview of what would be picked, with reasons.
    refresh=True recomputes the dry run (takes ~1 minute; uses the day's LLM budget)."""
    d = ops.resolve_date(date).isoformat()
    pv = ops.preview(d)
    if pv["kind"] == "built" or (pv["kind"] == "dry-run" and not refresh):
        return ops.format_preview(pv)
    done, data = await _run_cli(["build", "--date", d, "--dry-run"], 150)
    if not done:
        return f"Dry run for {d} still running; call feed_preview('{d}') again in a minute."
    return ops.format_preview(ops.preview(d)) if data and "error" not in data else _j(data)


@mcp.tool()
async def feed_build(date: str = "tomorrow", force: bool = False) -> str:
    """Build (or top up) a day's digest now: picks papers, prefetches PDFs, files them in Zotero.
    force=True re-picks entries that are not filed in Zotero yet. Takes 1-5 minutes."""
    d = ops.resolve_date(date).isoformat()
    args = ["build", "--date", d] + (["--force"] if force else [])
    done, data = await _run_cli(args, 50)
    if not done:
        return f"Build for {d} started and still running; check feed_status() or feed_preview('{d}') in a few minutes."
    return ops.format_preview(ops.preview(d)) if data and "error" not in data else _j(data)


@mcp.tool()
async def feed_status() -> str:
    """Queue, pending Zotero filing, recent runs, LLM budget used today, upcoming requests."""
    return _j(ops.status())


@mcp.tool()
async def feed_add(identifier: str, collection: str | None = None) -> str:
    """Add one paper to Zotero properly right now (DOI, arXiv id/URL, or exact title): dedupe, collection,
    publisher PDF on the campus network (else open access / preprint), linked into the vault by ZotMoov,
    citekey; ZotFlow then writes the literature note. collection: an existing collection name; omit to auto-categorize."""
    args = ["add", identifier] + (["--collection", collection] if collection else [])
    done, data = await _run_cli(args, 170)
    if not done:
        return "Still filing (waiting for the PDF or ZotMoov); check feed_status() shortly."
    return _j(data)


@mcp.tool()
async def feed_dismiss(paper: str, reason: str | None = None) -> str:
    """Never recommend this paper again (citekey, DOI, arXiv id or title). Removes it from an unfiled future digest."""
    return _j(ops.dismiss(paper, reason or ""))


@mcp.tool()
async def feed_feedback(paper: str, kind: str, note: str | None = None) -> str:
    """Record feedback on a feed paper (citekey/DOI/arXiv/title). kind: liked | disliked | read."""
    return _j(ops.feedback(paper, kind, note or ""))


@mcp.tool()
async def feed_history(days: int = 7) -> str:
    """Papers recommended over the last N days with their filing state and citekeys."""
    return _j(ops.history(days))


@mcp.tool()
async def feed_cancel(date: str) -> str:
    """Cancel all pending requests for a day (the default count applies again)."""
    return _j(ops.cancel_requests(date))


# ---- JSON API -------------------------------------------------------------------------------

@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> Response:
    return JSONResponse({"ok": True, "zotero": zotero.running()})


@mcp.custom_route("/api/status", methods=["GET"])
async def api_status(request: Request) -> Response:
    return JSONResponse(json.loads(_j(ops.status())))


@mcp.custom_route("/api/preview", methods=["GET"])
async def api_preview(request: Request) -> Response:
    return JSONResponse(json.loads(_j(ops.preview(request.query_params.get("date", "tomorrow")))))


@mcp.custom_route("/api/history", methods=["GET"])
async def api_history(request: Request) -> Response:
    return JSONResponse(json.loads(_j(ops.history(int(request.query_params.get("days", 7))))))


@mcp.custom_route("/api/request", methods=["POST"])
async def api_request(request: Request) -> Response:
    b = await request.json()
    try:
        res = ops.add_request(b.get("date"), b.get("count"), b.get("topics"), b.get("topic_count"),
                              b.get("include_ids"), b.get("exclude_topics"), b.get("collection_hint"),
                              b.get("note"), created_by="api", auto_build=True)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return JSONResponse(res)


@mcp.custom_route("/api/build", methods=["POST"])
async def api_build(request: Request) -> Response:
    b = await request.json()
    d = ops.resolve_date(b.get("date")).isoformat()
    ops.spawn_build(d, bool(b.get("force")))
    return JSONResponse({"started": d}, status_code=202)


@mcp.custom_route("/api/add", methods=["POST"])
async def api_add(request: Request) -> Response:
    b = await request.json()
    args = ["add", b["identifier"]] + (["--collection", b["collection"]] if b.get("collection") else [])
    done, data = await _run_cli(args, 170)
    return JSONResponse(data if done else {"running": True}, status_code=200 if done else 202)


async def _body(request: Request) -> dict:
    try:
        b = await request.json()
    except ValueError:
        return {}
    return b if isinstance(b, dict) else {}


@mcp.custom_route("/api/dismiss", methods=["POST"])
async def api_dismiss(request: Request) -> Response:
    b = await _body(request)
    paper = str(b.get("paper") or "").strip()
    if not paper:
        return JSONResponse({"error": "paper is required"}, status_code=400)
    res = await asyncio.to_thread(ops.dismiss, paper, str(b.get("reason") or ""))
    return JSONResponse(json.loads(_j(res)))


@mcp.custom_route("/api/feedback", methods=["POST"])
async def api_feedback(request: Request) -> Response:
    b = await _body(request)
    paper = str(b.get("paper") or "").strip()
    if not paper:
        return JSONResponse({"error": "paper is required"}, status_code=400)
    try:
        res = await asyncio.to_thread(ops.feedback, paper, str(b.get("kind") or ""), str(b.get("note") or ""))
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return JSONResponse(json.loads(_j(res)))


@mcp.custom_route("/api/cancel", methods=["POST"])
async def api_cancel(request: Request) -> Response:
    b = await _body(request)
    date = str(b.get("date") or "").strip()
    if not date:
        return JSONResponse({"error": "date is required"}, status_code=400)
    try:
        res = await asyncio.to_thread(ops.cancel_requests, date)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return JSONResponse(res)


@mcp.custom_route("/api/collections", methods=["GET"])
async def api_collections(request: Request) -> Response:
    return JSONResponse(json.loads(_j(await asyncio.to_thread(ops.collections))))


HUB = config.HOME / ".local/bin/zotero-hub"
INTAKE = config.INTAKE
HUB_PAGE = config.CATS / "_Hub.md"
ATTACH_MAX = 50 * 1024 * 1024
CITEKEY_RE = re.compile(r"^[A-Za-z0-9_:-]+$")


def _hub_env() -> dict[str, str]:
    uid = os.getuid()
    return {"HOME": str(config.HOME), "PATH": f"{config.HOME}/.local/bin:/usr/local/bin:/usr/bin", "LANG": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1", "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{uid}"),
            "DBUS_SESSION_BUS_ADDRESS": os.environ.get("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")}


async def _hub(*args: str, timeout: float = 25) -> tuple[int, dict]:
    proc = await asyncio.create_subprocess_exec("/usr/bin/python3", "-B", str(HUB), *args, stdin=asyncio.subprocess.DEVNULL,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                                env=_hub_env(), cwd=str(config.DATA))
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        return 124, {"error": f"zotero-hub {args[0]} took longer than {timeout:.0f} s"}
    try:
        data = json.loads(out or b"null")
    except ValueError:
        data = None
    if not isinstance(data, dict):
        data = {"error": ((err or out or b"").decode(errors="replace").strip().splitlines() or ["no output"])[-1][:300]}
    return proc.returncode or 0, data


def _hub_spawn(*args: str) -> None:
    subprocess.Popen(["/usr/bin/python3", "-B", str(HUB), *args], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True, cwd=str(config.DATA), env=_hub_env())


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _hub_failure(citekey: str) -> str:
    try:
        page = HUB_PAGE.read_text(encoding="utf-8")
    except OSError:
        return ""
    for ln in page.splitlines():
        if f"{citekey}.pdf" in ln and ("failed" in ln or "not a readable" in ln or "refused" in ln):
            return ln.lstrip("-[] x").strip()[:200]
    return ""


@mcp.custom_route("/api/attach", methods=["POST"])
async def api_attach(request: Request) -> Response:
    ck = request.query_params.get("citekey", "").strip()
    if not CITEKEY_RE.fullmatch(ck):
        return JSONResponse({"error": "citekey is required (letters, digits, _ : -)"}, status_code=400)
    try:
        size = int(request.headers.get("content-length") or "")
    except ValueError:
        return JSONResponse({"error": "Content-Length is required"}, status_code=411)
    if size > ATTACH_MAX:
        return JSONResponse({"error": "the PDF is larger than 50 MB"}, status_code=413)
    body = await request.body()
    if len(body) > ATTACH_MAX:
        return JSONResponse({"error": "the PDF is larger than 50 MB"}, status_code=413)
    if not body.startswith(b"%PDF-"):
        return JSONResponse({"error": "that file is not a PDF"}, status_code=415)
    rc, info = await _hub("resolve", ck, "--json")
    if rc != 0 or "error" in info:
        return JSONResponse({"error": info.get("error") or f"{ck} is not in Zotero"}, status_code=404)
    if info.get("pdf"):
        return JSONResponse({"error": f"{ck} already has a PDF ({info.get('pdf_file')}); nothing to add"}, status_code=409)
    digest = hashlib.sha256(body).hexdigest()
    INTAKE.mkdir(parents=True, exist_ok=True)
    rc, st = await _hub("status", "--json")
    holder = ((st.get("holder") or {}).get("label")) or "the hub"
    for folder, waiting in ((INTAKE, True), (INTAKE / "_done", False)):
        if not folder.is_dir():
            continue
        for p in folder.iterdir():
            if p.suffix.lower() != ".pdf" or p.name.startswith(".") or not p.is_file():
                continue
            if p.stat().st_size == len(body) and _sha256(p) == digest:
                if waiting:
                    return JSONResponse({"id": ck, "holder": holder, "note": f"already waiting in the intake folder as {p.name}"}, status_code=202)
                return JSONResponse({"error": f"this PDF was filed already ({p.name})"}, status_code=409)
    dest = INTAKE / f"{ck}.pdf"
    tmp = INTAKE / f".{ck}.pdf.tmp-{secrets.token_hex(4)}"
    try:
        with tmp.open("wb") as f:
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    if (st.get("this_machine") or {}).get("holds_lease"):
        _hub_spawn("intake", "--now")
    return JSONResponse({"id": ck, "holder": holder}, status_code=202)


@mcp.custom_route("/api/attach-status", methods=["GET"])
async def api_attach_status(request: Request) -> Response:
    ck = request.query_params.get("id", "").strip()
    if not CITEKEY_RE.fullmatch(ck):
        return JSONResponse({"error": "id is required"}, status_code=400)
    rc, info = await _hub("resolve", ck, "--json")
    if rc == 0 and info.get("pdf"):
        return JSONResponse({"id": ck, "status": "filed", "pdf": info.get("pdf_file")})
    failure = _hub_failure(ck)
    if failure:
        return JSONResponse({"id": ck, "status": f"failed: {failure}"})
    if (INTAKE / f"{ck}.pdf").exists():
        rc, st = await _hub("status", "--json")
        holder = ((st.get("holder") or {}).get("label")) or "the hub"
        return JSONResponse({"id": ck, "status": f"waiting for {holder}"})
    if (INTAKE / "_done" / f"{ck}.pdf").exists():
        return JSONResponse({"id": ck, "status": "filed"})
    return JSONResponse({"id": ck, "status": "failed: the file is not in the intake folder"})


@mcp.custom_route("/api/taxonomy", methods=["GET"])
async def api_taxonomy(request: Request) -> Response:
    (rc1, cats), (rc2, st) = await asyncio.gather(_hub("categories", "--json", "--members", "3"), _hub("status", "--json"))
    return JSONResponse({"categories": cats.get("categories", []), "source": cats.get("source"), "status": st,
                         "error": cats.get("error") or st.get("error")})


@mcp.custom_route("/api/taxonomy-sync", methods=["POST"])
async def api_taxonomy_sync(request: Request) -> Response:
    b = await _body(request)
    args = ["sync"]
    ck = str(b.get("citekey") or "").strip()
    if ck:
        if not CITEKEY_RE.fullmatch(ck):
            return JSONResponse({"error": "bad citekey"}, status_code=400)
        args += ["--note", ck]
    if b.get("allow_deletes") is True:
        args.append("--allow-deletes")
    _hub_spawn(*args)
    return JSONResponse({"started": " ".join(args)}, status_code=202)


@mcp.custom_route("/bootstrap/skills.tar.gz", methods=["GET"])
async def skills_tar(request: Request) -> Response:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name in ("feed", "paper"):
            d = config.SKILLS_DIR / name
            if d.is_dir():
                tar.add(d, arcname=name, filter=lambda ti: (setattr(ti, "uid", 0), setattr(ti, "gid", 0),
                                                            setattr(ti, "uname", ""), setattr(ti, "gname", ""), ti)[-1])
    return Response(buf.getvalue(), media_type="application/gzip",
                    headers={"Content-Disposition": "attachment; filename=paper-feed-skills.tar.gz"})


# ---- auth ------------------------------------------------------------------------------------

class Auth:
    """Bearer token on everything but /health. When Tailscale Serve adds an identity header it must be
    PAPER_FEED_OWNER_LOGIN (unset = no tailnet identity is allowed), and requests addressed to
    PAPER_FEED_TAILNET_HOST must carry that header."""

    def __init__(self, app, token: str):
        self.app = app
        self.token = token

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] == "/health":
            return await self.app(scope, receive, send)
        h = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        login = h.get("tailscale-user-login")
        host = h.get("host", "").split(":")[0].lower()
        fwd = h.get("x-forwarded-host", "").split(":")[0].lower()
        via_tailnet = bool(config.TAILNET_HOST) and config.TAILNET_HOST in (host, fwd)
        if login is not None and (not config.OWNER_LOGIN or login != config.OWNER_LOGIN):
            return await self._deny(send, 403, "tailnet identity not allowed")
        if via_tailnet and login is None:
            return await self._deny(send, 403, "tailnet requests must carry a Tailscale identity")
        tok = h.get("authorization", "")
        tok = tok[7:].strip() if tok.lower().startswith("bearer ") else ""
        if not tok or not secrets.compare_digest(tok, self.token):
            return await self._deny(send, 401, "bad or missing bearer token")
        return await self.app(scope, receive, send)

    @staticmethod
    async def _deny(send, code: int, msg: str):
        body = json.dumps({"error": msg}).encode()
        await send({"type": "http.response.start", "status": code,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                                (b"www-authenticate", b"Bearer")]})
        await send({"type": "http.response.body", "body": body})


def app():
    token = config.env("PAPER_FEED_TOKEN")
    if len(token) < 32:
        raise SystemExit("PAPER_FEED_TOKEN missing or too short in ~/.config/paper-feed/env")
    hosts = ["127.0.0.1", "localhost"] + ([config.TAILNET_HOST] if config.TAILNET_HOST else [])
    sec = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[f"{h}:{config.PORT}" for h in hosts] + hosts,
        allowed_origins=([f"https://{config.TAILNET_HOST}:{config.PORT}"] if config.TAILNET_HOST else [])
        + [f"http://127.0.0.1:{config.PORT}", f"http://localhost:{config.PORT}"],
    )
    inner = mcp.streamable_http_app(streamable_http_path="/mcp", json_response=True, stateless_http=True,
                                    transport_security=sec)
    return Auth(inner, token)


def serve() -> None:
    import uvicorn
    uvicorn.run(app(), host="127.0.0.1", port=config.PORT, log_level="info", proxy_headers=False,
                server_header=False)
