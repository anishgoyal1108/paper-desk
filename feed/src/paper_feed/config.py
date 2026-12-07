"""Paths, config.toml and env loading.

Everything that differs between people comes from the environment or ~/.config/paper-feed/env (see
env.example): the vault and its folders, the time zone, an optional tailnet name and owner, and an optional
library proxy. Selection settings live in ~/.config/paper-feed/config.toml (see config.example.toml).
"""
from __future__ import annotations

import datetime as dt
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

HOME = Path.home()
DATA = Path(os.environ.get("PAPER_FEED_DATA", HOME / ".local/share/paper-feed"))
CACHE = DATA / "cache"
PDF_CACHE = CACHE / "pdf"
MODELS = CACHE / "models"
DB_PATH = DATA / "state.db"
LOCK_PATH = DATA / "build.lock"
CONF_DIR = Path(os.environ.get("PAPER_FEED_CONFIG", HOME / ".config/paper-feed"))
CONF_FILE = CONF_DIR / "config.toml"
ENV_FILE = CONF_DIR / "env"
SKILLS_DIR = HOME / ".claude/skills"


def _read_env_file() -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        for line in ENV_FILE.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def env(name: str, default: str = "") -> str:
    if os.environ.get(name):
        return os.environ[name]
    return _read_env_file().get(name, default)


def _rel(name: str, default: str) -> str:
    return env(name, default).strip().strip("/") or default


def _dirs(name: str, default: str = "") -> list[str]:
    return [d.strip().strip("/") for d in env(name, default).split(",") if d.strip().strip("/")]


def _zone() -> ZoneInfo:
    name = env("PAPER_FEED_TZ") or os.environ.get("TZ", "").lstrip(":")
    if not name:
        target = os.path.realpath("/etc/localtime")
        name = target.split("/zoneinfo/", 1)[1] if "/zoneinfo/" in target else "UTC"
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


# The vault and its folders (relative to the vault). The defaults match the Obsidian plugin's and
# zotero-hub's; if you change one, change all three.
VAULT = Path(env("PAPER_FEED_VAULT", str(HOME / "Vault"))).expanduser()
RESEARCH_REL = _rel("PAPER_FEED_RESEARCH_DIR", "Research")
RESEARCH_ROOT = VAULT / RESEARCH_REL
RESEARCH = VAULT / _rel("PAPER_FEED_PAPERS_DIR", f"{RESEARCH_REL}/Papers")
LIT_REL = _rel("PAPER_FEED_LIT_DIR", f"{RESEARCH_REL}/Literature")
LIT = VAULT / LIT_REL
CATS = VAULT / _rel("PAPER_FEED_CATS_DIR", f"{RESEARCH_REL}/_Categories")
FEED_REL = _rel("PAPER_FEED_FEED_DIR", f"{RESEARCH_REL}/_Feed")
FEED_DIR = VAULT / FEED_REL
INTAKE = VAULT / _rel("PAPER_FEED_INTAKE_DIR", f"{RESEARCH_REL}/_PDF intake")
# more folders whose notes or PDFs count as "already have it", and folder names the citekey search skips
NOTE_DIRS = [LIT_REL] + _dirs("PAPER_FEED_NOTE_DIRS")
PDF_DIRS = _dirs("PAPER_FEED_PDF_DIRS")
SKIP_DIRS = _dirs("PAPER_FEED_SKIP_DIRS", "Attachments")
# a Zotero collection (and its sub-collections) the feed never files into or counts as active; empty = none
ARCHIVE_NAME = env("PAPER_FEED_ARCHIVE_COLLECTION")

ZOTERO_API = "http://127.0.0.1:23119"
ZOTERO_CLI = HOME / ".local/bin/zotero-cli"
ZOTERO_MCP_VENV = HOME / ".local/share/uv/tools/zotero-mcp-server"
ZOTERO_MCP_VERSION = "0.15.1"

TZ = _zone()
PORT = int(env("PAPER_FEED_PORT", "8510"))
# optional: the name `tailscale serve` publishes this port under, and the Tailscale login allowed through it
TAILNET_HOST = env("PAPER_FEED_TAILNET_HOST").strip().lower()
OWNER_LOGIN = env("PAPER_FEED_OWNER_LOGIN").strip()
# optional: a library proxy login prefix, e.g. https://proxy.example.edu/login?url=
EZPROXY = env("PAPER_FEED_PROXY").strip()


def today() -> dt.date:
    return dt.datetime.now(TZ).date()


def now() -> dt.datetime:
    return dt.datetime.now(TZ)


@dataclass
class Collection:
    name: str
    key: str
    description: str = ""


@dataclass
class Config:
    default_count: int = 3
    foundational_share: float = 1 / 3
    recent_months: int = 18
    foundational_min_age_years: int = 5
    foundational_min_citations: int = 150
    pdf_max_mb: int = 100
    arxiv_days: int = 5
    arxiv_narrow: list[str] = field(default_factory=list)
    arxiv_broad: list[str] = field(default_factory=list)
    arxiv_broad_terms: list[str] = field(default_factory=list)
    openalex_daily_calls: int = 300
    categorize_threshold: float = 0.45
    hub_notes: list[str] = field(default_factory=list)
    venue_allow: list[str] = field(default_factory=list)
    venue_deny: list[str] = field(default_factory=list)
    collections: list[Collection] = field(default_factory=list)
    llm_enabled: bool = True
    llm_model: str = "haiku"
    llm_max_calls: int = 2
    llm_max_tokens: int = 20000
    llm_max_usd: float = 0.05
    notes_by: str = "stub"
    reader: str = "a graduate student"

    @property
    def collection_by_key(self) -> dict[str, Collection]:
        return {c.key: c for c in self.collections}

    @property
    def collection_by_name(self) -> dict[str, Collection]:
        return {c.name.lower(): c for c in self.collections}


def load() -> Config:
    cfg = Config()
    try:
        raw = tomllib.loads(CONF_FILE.read_text())
    except OSError:
        raw = {}
    for k, v in raw.items():
        if k in ("collections", "llm"):
            continue
        if hasattr(cfg, k):
            setattr(cfg, k, v)
    llm = raw.get("llm", {})
    cfg.llm_enabled = llm.get("enabled", cfg.llm_enabled)
    cfg.llm_model = llm.get("model", cfg.llm_model)
    cfg.llm_max_calls = llm.get("max_calls_per_day", cfg.llm_max_calls)
    cfg.llm_max_tokens = llm.get("max_tokens_per_day", cfg.llm_max_tokens)
    cfg.llm_max_usd = llm.get("max_budget_usd", cfg.llm_max_usd)
    if os.environ.get("PAPER_FEED_LLM_MAX_CALLS"):  # setup/testing override, never set in the units
        cfg.llm_max_calls = int(os.environ["PAPER_FEED_LLM_MAX_CALLS"])
    cfg.collections = [Collection(c["name"], c["key"], c.get("description", "")) for c in raw.get("collections", [])]
    return cfg
