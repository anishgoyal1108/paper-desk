"""Zotero: structured reads over the local REST API, writes through zotero-cli (zotero-mcp 0.15.1)."""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import httpx

from . import config, sources

log = logging.getLogger("paper-feed.zotero")
API = config.ZOTERO_API + "/api/users/0"


class ZoteroDown(RuntimeError):
    pass


class ZoteroError(RuntimeError):
    pass


def running() -> bool:
    try:
        return httpx.get(config.ZOTERO_API + "/connector/ping", timeout=3).status_code == 200
    except httpx.HTTPError:
        return False


def _get(path: str, params: dict | None = None) -> httpx.Response:
    try:
        r = httpx.get(API + path, params=params, timeout=30)
    except httpx.HTTPError as e:
        raise ZoteroDown(str(e)) from e
    if r.status_code >= 400:
        raise ZoteroError(f"GET {path}: HTTP {r.status_code} {r.text[:200]}")
    return r


def items_all(include_trashed: bool = True) -> list[dict]:
    """Every regular item (no attachments/notes), including the trash."""
    out: list[dict] = []
    start = 0
    while True:
        params = {"limit": 100, "start": start, "format": "json"}
        if include_trashed:
            params["includeTrashed"] = 1
        r = _get("/items", params)
        batch = r.json()
        out.extend(batch)
        total = int(r.headers.get("Total-Results", len(out)))
        start += len(batch)
        if not batch or start >= total:
            break
    return [i for i in out if i["data"].get("itemType") not in ("attachment", "note", "annotation")]


def item(key: str) -> dict:
    return _get(f"/items/{key}", {"format": "json"}).json()


def children(key: str) -> list[dict]:
    return _get(f"/items/{key}/children", {"format": "json"}).json()


def collections() -> list[dict]:
    return _get("/collections", {"format": "json", "limit": 100}).json()


def citekeys(keys: list[str]) -> dict[str, str]:
    if not keys:
        return {}
    try:
        r = httpx.post(config.ZOTERO_API + "/better-bibtex/json-rpc", timeout=15,
                       json={"jsonrpc": "2.0", "method": "item.citationkey", "params": [keys], "id": 1})
        res = r.json().get("result") or {}
        return {k: v for k, v in res.items() if v}
    except (httpx.HTTPError, ValueError) as e:
        raise ZoteroDown(f"BBT: {e}") from e


# ---- writes -----------------------------------------------------------------

def check_version() -> str:
    site = config.ZOTERO_MCP_VENV / "lib"
    found = sorted(site.glob("python*/site-packages/zotero_mcp_server-*.dist-info"))
    if not found:
        raise ZoteroError("zotero-mcp-server is not installed as a uv tool")
    ver = found[-1].name.removeprefix("zotero_mcp_server-").removesuffix(".dist-info")
    if ver != config.ZOTERO_MCP_VERSION:
        log.warning("zotero-mcp-server is %s; paper-feed was written against %s", ver, config.ZOTERO_MCP_VERSION)
    return ver


def capabilities() -> str:
    """zotero_write_capabilities from the zotero-mcp venv (markdown)."""
    py = config.ZOTERO_MCP_VENV / "bin/python"
    code = ("import zotero_mcp.cli as c; c.setup_zotero_environment()\n"
            "from zotero_mcp.tools.local_auth import write_capabilities\n"
            "class Ctx:\n  info=warning=error=debug=staticmethod(lambda *a, **k: None)\n"
            "print(write_capabilities(ctx=Ctx()))\n")
    r = subprocess.run([str(py), "-I", "-c", code], capture_output=True, text=True, timeout=60,
                       cwd=config.DATA, env=_cli_env())
    return (r.stdout or r.stderr).strip()


def _cli_env() -> dict[str, str]:
    e = {k: v for k, v in os.environ.items() if k in ("HOME", "PATH", "USER", "LANG", "XDG_RUNTIME_DIR")}
    e.setdefault("HOME", str(config.HOME))
    e.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    e["ZOTERO_LOCAL"] = "true"
    e["ZOTERO_NO_CLAUDE"] = "1"
    return e


def cli(*args: str, timeout: int = 240) -> dict:
    if not running():
        raise ZoteroDown("Zotero is not running")
    cmd = [str(config.ZOTERO_CLI), "--json", *args]
    # cwd has no .env: zotero-mcp calls load_dotenv() on the working directory
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=config.DATA, env=_cli_env())
    try:
        env = json.loads(r.stdout.strip().splitlines()[-1] if r.stdout.strip() else "{}")
    except ValueError:
        raise ZoteroError(f"zotero-cli {' '.join(args[:2])}: unparseable output: {r.stdout[-300:]} {r.stderr[-300:]}")
    if not env.get("ok"):
        msg = (env.get("error") or {}).get("message") or r.stderr[-300:]
        if "Connection refused" in msg or "connect" in msg.lower() and not running():
            raise ZoteroDown(msg)
        raise ZoteroError(f"zotero-cli {' '.join(args[:2])}: {msg}")
    return env.get("data") or {}


KEY_RE = re.compile(r"Item key: `([A-Z0-9]{8})`")


def add(*, doi: str = "", arxiv: str = "", collection_key: str = "", tags: list[str] | None = None) -> tuple[str, bool, str]:
    """Add by DOI (or arXiv abs URL); DOIs Crossref lacks go in as CSL JSON from doi.org.
    Returns (item_key, already_existed, text)."""
    args: list[str]
    if doi:
        args = ["add", "doi", doi]
    elif arxiv:
        args = ["add", "url", f"https://arxiv.org/abs/{arxiv}"]
    else:
        raise ZoteroError("need a DOI or an arXiv id")
    opts = ["-c", collection_key] if collection_key else []
    if tags:
        opts += ["--tags", ",".join(tags)]
    opts += ["--if-exists", "skip", "--attach-mode", "none"]
    text = cli(*args, *opts).get("text", "")
    if doi and text.startswith("DOI not found on CrossRef"):
        csl = sources.doi_csl(doi)
        if csl:
            text = cli("add", "csl-json", "--json", json.dumps([csl]), *opts).get("text", "")
    m = KEY_RE.search(text)
    if not m:
        raise ZoteroError(f"add returned no item key: {text[:300]}")
    return m.group(1), bool(re.search(r"^Already in library", text, re.M)), text


ATT_RE = re.compile(r"\(key `([A-Z0-9]{8})`\)|attached[^`]*`[A-Z0-9]{8}`[^`]*`([A-Z0-9]{8})`")


def attach(item_key: str, path: Path) -> str:
    data = cli("attach", item_key, "--file", str(path))
    text = data.get("text", "")
    if text.startswith("Error") or "not found" in text:
        raise ZoteroError(f"attach: {text[:300]}")
    m = ATT_RE.search(text)
    return (m.group(1) or m.group(2)) if m else ""


def edit(item_key: str, **fields: str) -> str:
    args = ["edit", item_key]
    for k, v in fields.items():
        args += [f"--{k.replace('_', '-')}", v]
    text = cli(*args).get("text", "")
    if text.startswith("Error"):
        raise ZoteroError(f"edit {item_key}: {text[:300]}")
    return text


def pdf_attachment(item_key: str) -> dict | None:
    """The item's PDF attachment child (prefers linked files)."""
    best = None
    for c in children(item_key):
        d = c["data"]
        if d.get("itemType") != "attachment":
            continue
        if d.get("contentType") != "application/pdf" and not str(d.get("path", "")).lower().endswith(".pdf") \
                and not str(d.get("filename", "")).lower().endswith(".pdf"):
            continue
        if best is None or (d.get("linkMode") == "linked_file" and best["data"].get("linkMode") != "linked_file"):
            best = c
    return best


def linked_path(att: dict) -> Path | None:
    p = att["data"].get("path", "")
    if att["data"].get("linkMode") == "linked_file" and p.startswith("attachments:"):
        return config.RESEARCH / p.removeprefix("attachments:")
    return None
