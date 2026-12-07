#!/usr/bin/env -S python3 -B
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime as dt
import difflib
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import yaml

HOME = Path.home()
CONFIG_FILE = Path(os.environ.get("ZOTERO_HUB_CONFIG", HOME / ".config/zotero-hub/config.toml"))
CACHE_DIR = Path(os.environ.get("ZOTERO_HUB_CACHE", HOME / ".cache/zotero-hub"))
STATE_DIR = Path(os.environ.get("ZOTERO_HUB_STATE", HOME / ".local/state/zotero-hub"))
LENS_DIR = Path(os.environ.get("ZOTERO_HUB_LENS", HOME / ".local/share/lens"))
API_BASE = os.environ.get("ZOTERO_HUB_API", "https://api.zotero.org")



def _layout() -> dict[str, str]:
    """Vault folders, relative to the vault, from the [layout] table of the config file. The defaults match
    the Obsidian plugin's and paper-feed's; if you change one, change all three."""
    try:
        raw = tomllib.loads(CONFIG_FILE.read_text()).get("layout", {})
    except (OSError, tomllib.TOMLDecodeError):
        raw = {}

    def get(key: str, default: str) -> str:
        return str(raw.get(key) or "").strip().strip("/") or default

    research = get("research", "Research")
    return {"lit": get("literature", f"{research}/Literature"), "cats": get("categories", f"{research}/_Categories"),
            "intake": get("intake", f"{research}/_PDF intake"), "papers": get("papers", f"{research}/Papers"),
            "hub": get("hub", "Scripts/zotero-hub"), "templates": get("zotflow_templates", "Templates/ZotFlow")}


_LAYOUT = _layout()
LIT = _LAYOUT["lit"]
CATS = _LAYOUT["cats"]
DELETED = CATS + "/_Deleted"
HUB_DIR = _LAYOUT["hub"]  # hub.lock and queue/ live here, inside the vault, so every device sees them
LOCK_REL = HUB_DIR + "/hub.lock"
QUEUE_REL = HUB_DIR + "/queue"
PIN = Path(__file__).resolve().parent / "zotflow-template" / "Source Note.md"  # next to this script
TEMPLATE_DIR_REL = _LAYOUT["templates"]
LIVE_TEMPLATE_REL = TEMPLATE_DIR_REL + "/Source Note.md"
INTAKE_REL = _LAYOUT["intake"]
DONE_REL = INTAKE_REL + "/_done"
RESEARCH_REL = _LAYOUT["papers"]
HUB_PAGE_REL = CATS + "/_Hub.md"
NEEDS_PDF_REL = CATS + "/_Needs PDF.md"
SKIP_LIT_DIRS = {"_Categories", "_Feed", "_Inbox", "_Local"}

LEASE_TTL = 600
LEASE_GRACE = 300
SETTLE = 90
CAUGHT_UP = 300
FENCE = 300
INELIGIBLE_RUNS = 3
HANDOVER_MAX_AGE = 600
DEBOUNCE = 600
NOTE_QUIET = 60
ZOTFLOW_EVERY = 900
ITEM_SETTLE = 600
NOTE_MAKE_SETTLE = 120
NOTE_MAKE_WINDOW = 30 * 86400
NOTE_MAKE_MAX = 10
KEY_CHECK_EVERY = 3600
MISSING_KEY_GRACE = 86400
INTAKE_MIN_AGE = 120
INTAKE_OLD = 3600
DONE_KEEP_DAYS = 14
CARD_REAPPLY_WINDOW = 3600
TEMP_MIN_AGE = 600
BREAKER = 3
MAX_DEPTH = 3
ANSWER_RULES_MAX = 750
LESSONS_MAX = 10
LESSON_WORDS = 25
CHAIN_ROWS_MAX = 8
CHAIN_WORDS_MAX = 2000
PROMPT_WORDS_MAX = 700
LOG_KEEP = 50

BAD_CHARS = '*"\\/<>:|?#^[]'
SECRET_PATTERNS = ("api_key", "zoteroapikey")


class HubError(Exception):
    pass


class Crash(BaseException):
    pass


class Backoff(HubError):
    pass


CRASH_AT = set(filter(None, os.environ.get("ZOTERO_HUB_CRASH_AT", "").split(",")))


def crashpoint(name: str) -> None:
    if name in CRASH_AT:
        raise Crash(name)


def now_ts() -> float:
    return time.time()


def iso(ts: float | None = None) -> str:
    return dt.datetime.fromtimestamp(now_ts() if ts is None else ts).astimezone().isoformat(timespec="seconds")


def parse_iso(s) -> float | None:
    if not s:
        return None
    if isinstance(s, (dt.datetime, dt.date)):
        d = s if isinstance(s, dt.datetime) else dt.datetime.combine(s, dt.time())
        return (d if d.tzinfo else d.astimezone()).timestamp()
    try:
        d = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.astimezone()
    return d.timestamp()


def words(s: str) -> int:
    return len(str(s or "").split())


def sha8(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode()
    return hashlib.sha256(data).hexdigest()[:8]


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def norm_ws(s: str) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()


def sanitize_basename(name: str) -> str:
    s = "".join("-" if c in BAD_CHARS else c for c in str(name))
    return norm_ws(s)


def link_alias(name: str) -> str:
    return "".join("-" if c in '[]|"\\' else c for c in str(name))


def cat_link(basename: str, name: str, folder: str = CATS) -> str:
    return f"[[{folder}/{basename}|{link_alias(name)}]]"


LINK_RE = re.compile(r"^\s*\[\[([^\]|#]*)(?:#[^\]|]*)?(?:\|([^\]]*))?\]\]\s*$")


def parse_link(v) -> tuple[str, str] | None:
    if not isinstance(v, str):
        return None
    m = LINK_RE.match(v)
    if not m:
        return None
    target = m.group(1).strip()
    if target.lower().endswith(".md"):
        target = target[:-3]
    return target, (m.group(2) or "").strip()


@dataclasses.dataclass
class Config:
    vault: Path
    vault_name: str
    research_dir: Path
    obsidian_config_dir: Path
    obsidian_cli: str
    label: str
    key_file: Path
    user_id: int
    initialized: bool
    attachment_title_max: int
    archive_key: str
    campaign_list: Path | None
    paper_feed_db: Path | None
    proxy_prefix: str


def load_config(path: Path = CONFIG_FILE) -> Config:
    try:
        raw = tomllib.loads(path.read_text())
    except FileNotFoundError:
        raise HubError(f"missing config {path}; run install.sh")
    vault = Path(raw["vault"])
    research_dir = Path(raw.get("research_dir", vault / RESEARCH_REL))
    return Config(
        vault=vault,
        vault_name=raw.get("vault_name", vault.name),
        research_dir=research_dir,
        obsidian_config_dir=Path(raw.get("obsidian_config_dir", HOME / ".config/obsidian")),
        obsidian_cli=raw.get("obsidian_cli", str(HOME / ".local/bin/obsidian")),
        label=os.environ.get("HUB_LABEL", raw.get("label", socket.gethostname())),
        key_file=Path(raw.get("key_file", HOME / ".config/zotero-hub/zotero-api-key")),
        user_id=int(raw["user_id"]),
        initialized=bool(raw.get("initialized", False)),
        attachment_title_max=int(raw.get("attachment_title_max", 150)),
        archive_key=raw.get("archive_key", ""),
        campaign_list=Path(raw["campaign_list"]) if raw.get("campaign_list") else None,
        paper_feed_db=Path(raw["paper_feed_db"]) if raw.get("paper_feed_db") else None,
        proxy_prefix=str(raw.get("proxy_prefix", "")).strip(),
    )


def set_config_flag(path: Path, key: str, value) -> None:
    text = path.read_text()
    line = f"{key} = {json.dumps(value) if not isinstance(value, bool) else str(value).lower()}"
    if re.search(rf"(?m)^{re.escape(key)}\s*=", text):
        text = re.sub(rf"(?m)^{re.escape(key)}\s*=.*$", line, text)
    else:
        text = text.rstrip("\n") + "\n" + line + "\n"
    atomic_write(path, text, mode=0o600)


def machine_id() -> str:
    if os.environ.get("HUB_MACHINE_ID"):
        return os.environ["HUB_MACHINE_ID"]
    try:
        return Path("/etc/machine-id").read_text().strip()
    except OSError:
        return socket.gethostname()


def fsync_dir(d: Path) -> None:
    try:
        fd = os.open(d, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def atomic_write(path: Path, data, mode: int = 0o644, expect: bytes | None = None, check_expect: bool = False) -> bool:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        data = data.encode("utf-8")
    tmp = path.parent / f".{path.name}.tmp-{secrets.token_hex(4)}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        if check_expect:
            try:
                cur = path.read_bytes()
            except FileNotFoundError:
                cur = None
            if cur != expect:
                tmp.unlink(missing_ok=True)
                return False
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    fsync_dir(path.parent)
    return True


def split_fm(text: str) -> tuple[str | None, str]:
    if not text.startswith("---\n") and not text.startswith("---\r\n"):
        return None, text
    t = text.replace("\r\n", "\n")
    end = t.find("\n---\n", 3)
    if end < 0:
        if t.endswith("\n---"):
            return t[4:len(t) - 4], ""
        return None, text
    return t[4:end + 1], t[end + 5:]


def parse_fm(text: str) -> tuple[dict | None, str, bool]:
    fm, body = split_fm(text)
    if fm is None:
        return {}, body, text.startswith("---")
    try:
        d = yaml.safe_load(fm) if fm.strip() else {}
    except yaml.YAMLError:
        return None, body, True
    if d is None:
        d = {}
    if not isinstance(d, dict):
        return None, body, True
    return d, body, False


KEY_LINE = re.compile(r"^([^\s#\-][^:]*?):(?:\s|$)")


def _yaml_scalar(v) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    return json.dumps(str(v), ensure_ascii=False)


def _yaml_block(key: str, v) -> list[str]:
    if isinstance(v, (list, tuple)):
        if not v:
            return [f"{key}: []"]
        return [f"{key}:"] + [f"  - {_yaml_scalar(x)}" for x in v]
    return [f"{key}: {_yaml_scalar(v)}"]


DELETE = object()


def fm_edit(text: str, updates: dict) -> str:
    fm, body = split_fm(text)
    if fm is None:
        lines: list[str] = []
        prefix_body = text
    else:
        lines = fm.rstrip("\n").split("\n") if fm.strip() else []
        prefix_body = body
    blocks: list[tuple[str | None, list[str]]] = []
    for ln in lines:
        m = KEY_LINE.match(ln)
        if m:
            blocks.append((m.group(1).strip(), [ln]))
        elif blocks:
            blocks[-1][1].append(ln)
        else:
            blocks.append((None, [ln]))
    done = set()
    out: list[str] = []
    for key, blk in blocks:
        if key is not None and key in updates:
            done.add(key)
            v = updates[key]
            if v is DELETE:
                continue
            out.extend(_yaml_block(key, v))
        else:
            out.extend(blk)
    for key, v in updates.items():
        if key not in done and v is not DELETE:
            out.extend(_yaml_block(key, v))
    new_fm = "\n".join(out)
    result = "---\n" + (new_fm + "\n" if new_fm else "") + "---\n" + prefix_body
    old = parse_fm(text)[0] if fm is not None else {}
    new = parse_fm(result)[0]
    if new is None:
        raise HubError("frontmatter edit produced invalid YAML")
    for k, v in (old or {}).items():
        if k in updates:
            continue
        if new.get(k) != v:
            raise HubError(f"frontmatter edit changed key {k!r}")
    for k, v in updates.items():
        if v is DELETE:
            if k in new:
                raise HubError(f"frontmatter edit did not delete {k!r}")
        elif _norm_val(new.get(k)) != _norm_val(v):
            raise HubError(f"frontmatter edit did not set {k!r}")
    return result


def _norm_val(v):
    if isinstance(v, tuple):
        return list(v)
    return v


PERSIST_BEG = "<!-- ZF_PERSIST_BEG_{} -->"
PERSIST_END = "<!-- ZF_PERSIST_END_{} -->"
PERSIST_ANY = re.compile(r"^\s*<!--\s*ZF_PERSIST_(BEG|END)_([A-Za-z0-9_-]{1,64})\s*-->\s*$")


def region_get(text: str, rid: str) -> str | None:
    lines = text.split("\n")
    beg, end = PERSIST_BEG.format(rid), PERSIST_END.format(rid)
    try:
        i = lines.index(beg)
        j = lines.index(end, i + 1)
    except ValueError:
        return None
    return "\n".join(lines[i + 1:j])


def region_set(text: str, rid: str, content: str) -> str:
    lines = text.split("\n")
    beg, end = PERSIST_BEG.format(rid), PERSIST_END.format(rid)
    if lines.count(beg) != 1 or lines.count(end) != 1:
        raise HubError(f"note has no single {rid!r} persist region")
    i, j = lines.index(beg), lines.index(end)
    if j < i:
        raise HubError(f"{rid!r} persist markers are reversed")
    inner = content.strip("\n").split("\n") if content.strip() else [""]
    return "\n".join(lines[:i + 1] + inner + lines[j:])


def persist_problems(text: str) -> tuple[list[str], str | None]:
    lines = text.split("\n")
    problems: list[str] = []
    fixed = list(lines)
    changed = False
    for n, ln in enumerate(lines):
        m = PERSIST_ANY.match(ln)
        if m and ln != f"<!-- ZF_PERSIST_{m.group(1)}_{m.group(2)} -->":
            fixed[n] = f"<!-- ZF_PERSIST_{m.group(1)}_{m.group(2)} -->"
            changed = True
        elif "ZF_PERSIST_" in ln and not m and "ZF_PERSIST_ORPHAN" not in ln:
            problems.append(f"line {n + 1}: marker not on its own line")
    stack: dict[str, int] = {}
    for n, ln in enumerate(fixed):
        m = PERSIST_ANY.match(ln)
        if not m:
            continue
        kind, rid = m.group(1), m.group(2)
        if kind == "BEG":
            if rid in stack:
                problems.append(f"region {rid}: opened twice")
            stack[rid] = n
        else:
            if rid not in stack:
                problems.append(f"region {rid}: END without BEG")
            else:
                del stack[rid]
    for rid in stack:
        problems.append(f"region {rid}: BEG without END")
    return problems, ("\n".join(fixed) if changed and not problems else None)


def orphan_regions(text: str) -> list[str]:
    if "ZF_PERSIST_ORPHAN" not in text and "Orphaned persist regions" not in text:
        return []
    ids = re.findall(r"ZF_PERSIST_ORPHAN_BEG_([A-Za-z0-9_-]{1,64})", text)
    return ids or ["(unnamed)"]


def zotero_file_name(item: dict, title_max: int) -> str:
    d = item.get("data", {})
    creators = d.get("creators") or []
    pri = [c for c in creators if c.get("creatorType") == "author"] or [c for c in creators if c.get("creatorType") == "editor"] or creators
    names = [(c.get("lastName") or c.get("name") or "").strip() for c in pri]
    names = [n for n in names if n]
    if not names:
        fc = ""
    elif len(names) == 1:
        fc = names[0]
    elif len(names) == 2:
        fc = f"{names[0]} and {names[1]}"
    else:
        fc = f"{names[0]} et al."
    year = ((item.get("meta") or {}).get("parsedDate") or "")[:4]
    if year == "0000":
        year = ""
    title = (d.get("title") or "")[:title_max].strip()
    s = " - ".join(p for p in (fc, year, title) if p)
    s = re.sub(r"<[^>]*>", "", s)
    s = re.sub(r'[\/\\\?\*:|"<>]', "", s)
    s = re.sub(r"[\r\n\t]+", " ", s)
    s = re.sub(r"[ - ]", " ", s)
    s = re.sub(r"[​-‎]", "", s)
    s = re.sub(r"[ - ]", " ", s)
    s = re.sub(r"[\u0000-\u0008\u000b\u000c\u000e-\u001f￾￿]", "", s)
    s = unicodedata.normalize("NFC", s)
    s = re.sub(r"[⁨⁩]", "", s)
    s = s.lstrip(".")
    return (s or "_") + ".pdf"


def norm_doi(s: str) -> str:
    s = str(s or "").strip().lower()
    s = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:\s*)", "", s)
    return s.rstrip(".")


def norm_title(s: str) -> str:
    s = unicodedata.normalize("NFKD", str(s or "")).lower()
    s = re.sub(r"<[^>]*>", "", s)
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


class Observations:
    def __init__(self, path: Path = CACHE_DIR / "observations.json"):
        self.path = path
        try:
            d = json.loads(path.read_text())
            self.d = d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            self.d = {}

    def get(self, k, default=None):
        return self.d.get(k, default)

    def set(self, k, v) -> None:
        self.d[k] = v

    def save(self) -> None:
        try:
            atomic_write(self.path, json.dumps(self.d, indent=1, sort_keys=True), mode=0o600)
        except OSError:
            pass


def log_line(msg: str) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        p = STATE_DIR / "hub.log"
        if p.exists() and p.stat().st_size > 2_000_000:
            p.replace(STATE_DIR / "hub.log.1")
        with open(p, "a", encoding="utf-8") as f:
            f.write(f"{iso()} {msg}\n")
    except OSError:
        pass


class Flock:
    def __init__(self, path: Path = STATE_DIR / "lock"):
        self.path = path
        self.fh = None

    def acquire(self, timeout: float = 120) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.path, "a+")
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    self.fh.close()
                    self.fh = None
                    return False
                time.sleep(0.5)

    def release(self) -> None:
        if self.fh:
            try:
                fcntl.flock(self.fh, fcntl.LOCK_UN)
            finally:
                self.fh.close()
                self.fh = None


@dataclasses.dataclass
class Coll:
    key: str
    name: str
    parent: str
    deleted: bool
    version: int


@dataclasses.dataclass
class Item:
    key: str
    version: int
    data: dict
    meta: dict

    @property
    def deleted(self) -> bool:
        return bool(self.data.get("deleted"))

    @property
    def collections(self) -> list[str]:
        return list(self.data.get("collections") or [])

    @property
    def citekey(self) -> str:
        ck = (self.data.get("citationKey") or "").strip()
        if ck:
            return ck
        m = re.search(r"(?mi)^\s*Citation Key:\s*(\S+)", self.data.get("extra") or "")
        return m.group(1) if m else ""

    @property
    def is_regular(self) -> bool:
        return self.data.get("itemType") not in ("attachment", "note", "annotation")


class Snapshot:
    def __init__(self, version: int, colls: list[dict], items: list[dict], archive_key: str):
        self.version = version
        self.raw_colls = colls
        self.raw_items = items
        self.collections: dict[str, Coll] = {}
        for c in colls:
            d = c.get("data", c)
            self.collections[c["key"]] = Coll(c["key"], d.get("name", ""), d.get("parentCollection") or "",
                                              bool(d.get("deleted")), int(c.get("version", d.get("version", 0))))
        self.items: dict[str, Item] = {}
        self.children: dict[str, list[Item]] = {}
        for it in items:
            obj = Item(it["key"], int(it.get("version", 0)), it.get("data", {}), it.get("meta") or {})
            if obj.is_regular:
                self.items[obj.key] = obj
            elif obj.data.get("parentItem"):
                self.children.setdefault(obj.data["parentItem"], []).append(obj)
        self.archive: set[str] = set()
        if archive_key:
            frontier = {archive_key}
            while frontier:
                self.archive |= frontier
                frontier = {k for k, c in self.collections.items() if c.parent in frontier and k not in self.archive}

    def live_keys(self) -> set[str]:
        return {k for k, c in self.collections.items() if not c.deleted and k not in self.archive}

    def by_citekey(self, ck: str) -> Item | None:
        found = [i for i in self.items.values() if i.citekey == ck and not i.deleted]
        return found[0] if len(found) == 1 else (found[0] if found else None)

    def pdf_children(self, item_key: str) -> list[Item]:
        kids = [c for c in self.children.get(item_key, [])
                if c.data.get("itemType") == "attachment" and not c.deleted
                and (c.data.get("contentType") == "application/pdf" or str(c.data.get("path", "")).lower().endswith(".pdf"))]
        kids.sort(key=lambda c: (c.data.get("linkMode") != "linked_file", c.data.get("dateAdded", ""), c.key))
        return kids

    def coll_path(self, key: str) -> list[str]:
        names: list[str] = []
        seen = set()
        while key and key in self.collections and key not in seen:
            seen.add(key)
            names.append(self.collections[key].name)
            key = self.collections[key].parent
        return list(reversed(names))

    def to_json(self) -> dict:
        return {"version": self.version, "collections": self.raw_colls, "items": self.raw_items}


class ZApi:
    def __init__(self, cfg: Config, obs: Observations, base: str = API_BASE):
        self.cfg = cfg
        self.obs = obs
        self.base = base.rstrip("/")
        try:
            self.key = cfg.key_file.read_text().strip()
        except OSError:
            self.key = ""
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.prefix = f"/users/{cfg.user_id}"
        self.reachable = False

    def _wait_backoff(self) -> None:
        until = float(self.obs.get("backoff_until", 0) or 0)
        wait = until - now_ts()
        if wait > 0:
            if wait > 30:
                raise Backoff(f"Zotero asked to back off for {int(wait)} s more")
            time.sleep(wait)

    def req(self, method: str, path: str, body=None, headers: dict | None = None, ok=(200, 204, 304), attempts: int = 4):
        if not self.key:
            raise HubError(f"no Zotero API key in {self.cfg.key_file}")
        for attempt in range(attempts):
            self._wait_backoff()
            h = {"Zotero-API-Key": self.key, "Zotero-API-Version": "3"}
            if headers:
                h.update(headers)
            data = None
            if body is not None:
                data = json.dumps(body).encode()
                h["Content-Type"] = "application/json"
            r = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
            try:
                with self.opener.open(r, timeout=45) as resp:
                    status, raw, hdr = resp.status, resp.read(), resp.headers
            except urllib.error.HTTPError as e:
                status, raw, hdr = e.code, e.read(), e.headers
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                if attempt + 1 < attempts:
                    time.sleep(2 * (attempt + 1))
                    continue
                raise HubError(f"Zotero unreachable: {getattr(e, 'reason', e)}")
            self.reachable = True
            if hdr.get("Backoff"):
                try:
                    self.obs.set("backoff_until", now_ts() + float(hdr["Backoff"]))
                except ValueError:
                    pass
            if status in (429, 503):
                ra = hdr.get("Retry-After")
                try:
                    wait = float(ra) if ra else 5 * (2 ** attempt)
                except ValueError:
                    wait = 5 * (2 ** attempt)
                if wait > 120 or attempt + 1 >= attempts:
                    self.obs.set("backoff_until", now_ts() + wait)
                    raise Backoff(f"Zotero answered {status}; retry after {int(wait)} s")
                time.sleep(wait)
                continue
            txt = raw.decode("utf-8", "replace")
            if self.key and self.key in txt:
                txt = txt.replace(self.key, "<key>")
            parsed = None
            if txt.strip():
                try:
                    parsed = json.loads(txt)
                except ValueError:
                    parsed = txt
            if status not in ok:
                raise ZHttp(status, parsed if isinstance(parsed, str) else json.dumps(parsed)[:300], hdr)
            return status, parsed, hdr
        raise HubError("Zotero request failed")

    def key_info(self) -> dict:
        st, d, h = self.req("GET", "/keys/current")
        d = dict(d or {})
        d.pop("key", None)
        return d

    def snapshot(self, use_cache: bool = True) -> Snapshot:
        cache = CACHE_DIR / "snapshot.json"
        cached = None
        if use_cache:
            try:
                cached = json.loads(cache.read_text())
                if int(cached.get("user_id", -1)) != self.cfg.user_id:
                    cached = None
            except (OSError, ValueError):
                cached = None
        for restart in range(4):
            hdrs = {"If-Modified-Since-Version": str(cached["version"])} if cached else None
            st, cvers, h = self.req("GET", f"{self.prefix}/collections?format=versions&includeTrashed=1", headers=hdrs)
            if st == 304 and cached:
                return Snapshot(int(cached["version"]), cached["collections"], cached["items"], self.cfg.archive_key)
            lmv = int(h["Last-Modified-Version"])
            st, ivers, h2 = self.req("GET", f"{self.prefix}/items?format=versions&includeTrashed=1")
            if int(h2["Last-Modified-Version"]) != lmv:
                time.sleep(2 * (restart + 1))
                continue
            colls, items, stable = [], [], True
            ck = list(cvers or {})
            for i in range(0, len(ck), 50):
                st, batch, hh = self.req("GET", f"{self.prefix}/collections?collectionKey={','.join(ck[i:i + 50])}&includeTrashed=1&limit=50")
                if int(hh["Last-Modified-Version"]) != lmv:
                    stable = False
                    break
                colls += batch
            ik = list(ivers or {})
            for i in range(0, len(ik), 50) if stable else []:
                st, batch, hh = self.req("GET", f"{self.prefix}/items?itemKey={','.join(ik[i:i + 50])}&includeTrashed=1&limit=50")
                if int(hh["Last-Modified-Version"]) != lmv:
                    stable = False
                    break
                items += batch
            if not stable or len(colls) != len(ck) or len(items) != len(ik):
                time.sleep(2 * (restart + 1))
                continue
            slim_items = [{"key": i["key"], "version": i["version"], "data": i["data"], "meta": {"parsedDate": (i.get("meta") or {}).get("parsedDate", "")}} for i in items]
            slim_colls = [{"key": c["key"], "version": c["version"], "data": c["data"]} for c in colls]
            try:
                atomic_write(cache, json.dumps({"user_id": self.cfg.user_id, "version": lmv, "collections": slim_colls, "items": slim_items}), mode=0o600)
            except OSError:
                pass
            return Snapshot(lmv, slim_colls, slim_items, self.cfg.archive_key)
        raise HubError("the Zotero library kept changing during the read; will retry next run")

    def get_collection(self, key: str) -> dict:
        st, d, h = self.req("GET", f"{self.prefix}/collections/{key}")
        return d

    def get_item(self, key: str) -> dict:
        st, d, h = self.req("GET", f"{self.prefix}/items/{key}")
        return d

    def patch_collection(self, key: str, version: int, fields: dict) -> None:
        self.req("PATCH", f"{self.prefix}/collections/{key}", fields, {"If-Unmodified-Since-Version": str(version)})

    def list_collections(self) -> dict[str, dict]:
        st, vers, h = self.req("GET", f"{self.prefix}/collections?format=versions&includeTrashed=1")
        keys = list(vers or {})
        out = {}
        for i in range(0, len(keys), 50):
            st, batch, hh = self.req("GET", f"{self.prefix}/collections?collectionKey={','.join(keys[i:i + 50])}&includeTrashed=1&limit=50")
            for c in batch:
                out[c["key"]] = c
        return out

    def create_collection(self, name: str, parent: str) -> str:
        def find() -> str | None:
            for k, c in self.list_collections().items():
                d = c["data"]
                if d.get("name") == name and (d.get("parentCollection") or "") == (parent or "") and not d.get("deleted"):
                    return k
            return None
        found = find()
        if found:
            return found
        body = [{"name": name, "parentCollection": parent or False}]
        try:
            crashpoint("collection-before-post")
            st, d, h = self.req("POST", f"{self.prefix}/collections", body, {"Zotero-Write-Token": secrets.token_hex(16)})
            crashpoint("collection-after-post")
            key = ((d or {}).get("successful") or {}).get("0", {}).get("key")
            if key:
                return key
        except ZHttp:
            pass
        found = find()
        if not found:
            raise HubError(f"could not create collection {name!r}")
        return found

    def patch_item(self, key: str, version: int, fields: dict) -> None:
        self.req("PATCH", f"{self.prefix}/items/{key}", fields, {"If-Unmodified-Since-Version": str(version)})

    def children(self, key: str) -> list[dict]:
        st, d, h = self.req("GET", f"{self.prefix}/items/{key}/children?includeTrashed=1")
        return d or []

    def create_linked_pdf(self, parent: str, title: str, rel_path: str) -> str:
        def find() -> str | None:
            for c in self.children(parent):
                d = c["data"]
                if d.get("itemType") == "attachment" and not d.get("deleted") and (
                        d.get("contentType") == "application/pdf" or str(d.get("path", "")).lower().endswith(".pdf")):
                    return c["key"]
            return None
        found = find()
        if found:
            return found
        body = [{"itemType": "attachment", "parentItem": parent, "linkMode": "linked_file", "title": title,
                 "accessDate": "", "note": "", "tags": [], "relations": {}, "contentType": "application/pdf",
                 "charset": "", "path": "attachments:" + rel_path}]
        try:
            crashpoint("attachment-before-post")
            st, d, h = self.req("POST", f"{self.prefix}/items", body, {"Zotero-Write-Token": secrets.token_hex(16)})
            crashpoint("attachment-after-post")
            ok = (d or {}).get("successful") or {}
            if "0" in ok:
                return ok["0"]["key"]
            failed = (d or {}).get("failed") or {}
            if failed:
                raise HubError(f"Zotero refused the linked-file attachment: {json.dumps(failed)[:300]}")
        except ZHttp as e:
            found = find()
            if found:
                return found
            raise HubError(f"Zotero refused the linked-file attachment: HTTP {e.status} {e.body[:200]}")
        found = find()
        if not found:
            raise HubError("linked-file attachment was not created")
        return found


class ZHttp(HubError):
    def __init__(self, status: int, body: str, headers=None):
        super().__init__(f"HTTP {status}: {body[:200]}")
        self.status = status
        self.body = body
        self.headers = headers


class Obsidian:
    def __init__(self, cfg: Config):
        self.cfg = cfg

    def running(self) -> bool:
        lock = self.cfg.obsidian_config_dir / "SingletonLock"
        try:
            target = os.readlink(lock)
        except OSError:
            return False
        m = re.search(r"-(\d+)$", target)
        if m and b"obsidian" in self._cmdline(m.group(1)).lower():
            return True
        # under Flatpak the lock holds a PID from the sandbox's namespace; its Electron children carry the config dir
        # (Chromium rewrites their titles, so the args come space-joined rather than NUL-separated)
        flag = re.compile(re.escape(f"--user-data-dir={self.cfg.obsidian_config_dir}".encode()) + rb"(?:[\s\0]|$)")
        return any(flag.search(self._cmdline(p)) for p in os.listdir("/proc") if p.isdigit())

    @staticmethod
    def _cmdline(pid: str) -> bytes:
        try:
            return Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            return b""

    def vault_open(self) -> bool:
        try:
            d = json.loads((self.cfg.obsidian_config_dir / "obsidian.json").read_text())
        except (OSError, ValueError):
            return False
        for v in (d.get("vaults") or {}).values():
            if os.path.realpath(v.get("path", "")) == os.path.realpath(self.cfg.vault) and v.get("open"):
                return True
        return False

    def available(self) -> bool:
        return self.running() and self.vault_open() and os.access(self.cfg.obsidian_cli, os.X_OK)

    def cli(self, *args: str, timeout: float = 60) -> str:
        if not self.available():
            raise HubError("Obsidian is not running with this vault open")
        env = {k: v for k, v in os.environ.items() if k in ("HOME", "USER", "LANG", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "PATH")}
        r = subprocess.run([self.cfg.obsidian_cli, f"vault={self.cfg.vault_name}", *args], capture_output=True, text=True,
                           timeout=timeout, env=env, stdin=subprocess.DEVNULL)
        out = (r.stdout or "") + (r.stderr or "")
        try:
            key = self.cfg.key_file.read_text().strip()
        except OSError:
            key = ""
        lines = [ln for ln in out.splitlines() if not any(p in ln.lower() for p in SECRET_PATTERNS) and not (key and key in ln)]
        if r.returncode != 0:
            raise HubError(f"obsidian {args[0]} failed: {' '.join(lines)[:200]}")
        return "\n".join(lines)

    def sync_status(self) -> str | None:
        try:
            out = self.cli("sync:status", timeout=30)
        except (HubError, subprocess.TimeoutExpired, OSError):
            return None
        m = re.search(r"(?m)^status:\s*(\S+)", out)
        return m.group(1) if m else None

    def settled_status(self, wait: float = 30) -> str | None:
        deadline = time.monotonic() + wait
        st = self.sync_status()
        while st == "syncing" and time.monotonic() < deadline:
            time.sleep(3)
            st = self.sync_status()
        if st == "syncing":
            return "syncing-long"
        return st

    def eval(self, code: str, timeout: float = 60) -> str:
        out = self.cli("eval", f"code={code}", timeout=timeout)
        if out.startswith("Error"):
            raise HubError(out[:300])
        return out[3:].strip() if out.startswith("=> ") else out.strip()

    def rename(self, old_rel: str, new_rel: str) -> None:
        code = ("(async()=>{const f=app.vault.getAbstractFileByPath(%s);if(!f)return 'missing';"
                "if(app.vault.getAbstractFileByPath(%s))return 'exists';"
                "await app.fileManager.renameFile(f,%s);return 'ok'})()") % (json.dumps(old_rel), json.dumps(new_rel), json.dumps(new_rel))
        for attempt in range(3):
            res = self.eval(code)
            if res == "ok":
                return
            if res == "missing" and attempt < 2:
                time.sleep(2)
                continue
            raise HubError(f"rename {old_rel} -> {new_rel}: {res}")

    def ensure_folder(self, rel: str) -> None:
        code = "(async()=>{if(!app.vault.getAbstractFileByPath(%s))await app.vault.createFolder(%s);return 'ok'})()" % (json.dumps(rel), json.dumps(rel))
        self.eval(code)

    def zotflow_sync(self) -> None:
        res = self.eval("app.commands.executeCommandById('zotflow:sync-all-libraries')")
        if res.strip() != "true":
            raise HubError(f"ZotFlow sync command did not run ({res[:80]})")

    def zotflow_note_template(self) -> str | None:
        try:
            return self.eval("app.plugins.plugins.zotflow?.settings?.librarySourceNotePathTemplate ?? ''")
        except (HubError, subprocess.TimeoutExpired):
            return None

    def zotflow_open_note(self, item_key: str, quiet: bool = True) -> None:
        # ZotFlow's obsidian://zotflow?type=open-note action: writes the item's source note if it is missing, then opens it.
        # quiet: a missing note opens through workspace.getLeaf(true).openFile, so that call gets a no-op leaf for the
        # length of the action and no tab appears
        call = "await app.plugins.plugins.zotflow.handleProtocolCall({type:'open-note',libraryID:'%d',key:%s});" % (
            self.cfg.user_id, json.dumps(item_key))
        if quiet:
            call = ("const ws=app.workspace,g=ws.getLeaf;ws.getLeaf=function(a,...r){return a===true?{openFile:async()=>{}}:g.call(this,a,...r)};"
                    "try{" + call + "}finally{ws.getLeaf=g}")
        res = self.eval("(async()=>{" + call + "return 'ok'})()")
        if res != "ok":
            raise HubError(f"ZotFlow open-note did not run ({res[:80]})")

    def zotflow_version(self) -> int | None:
        code = ("(async()=>{const db=await new Promise((res,rej)=>{const r=indexedDB.open('zotflow-dev');r.onsuccess=()=>res(r.result);"
                "r.onerror=()=>rej(r.error);r.onupgradeneeded=()=>{r.transaction.abort();rej(new Error('no db'))}});"
                "try{const rec=await new Promise((res,rej)=>{const q=db.transaction(['libraries'],'readonly').objectStore('libraries').get(%d);"
                "q.onsuccess=()=>res(q.result);q.onerror=()=>rej(q.error)});return String(rec&&rec.itemVersion||0)}finally{db.close()}})()") % self.cfg.user_id
        try:
            return int(self.eval(code))
        except (HubError, ValueError, subprocess.TimeoutExpired):
            return None

    def sync_deleted(self) -> list[tuple[str, str]]:
        out = self.cli("sync:deleted", timeout=60)
        res = []
        for ln in out.splitlines():
            m = re.match(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d): (.*) \[[^\]]*\]$", ln)
            if m:
                res.append((m.group(1), m.group(2)))
        return res

    def sync_versions(self, rel: str) -> list[dict]:
        code = ("(async()=>{const s=app.internalPlugins.plugins.sync.instance;const h=await s.getHistory(%s,null);"
                "return JSON.stringify((h.items||[]).map(x=>({uid:x.uid,ts:x.ts,size:x.size,deleted:!!x.deleted})))})()") % json.dumps(rel)
        try:
            return json.loads(self.eval(code))
        except ValueError:
            raise HubError(f"unreadable sync history for {rel}")

    def sync_content(self, uid) -> str:
        code = ("(async()=>{const s=app.internalPlugins.plugins.sync.instance;const b=await s.getContentForVersion(%s);"
                "return JSON.stringify(typeof b==='string'?b:new TextDecoder().decode(b))})()") % json.dumps(uid)
        try:
            return json.loads(self.eval(code))
        except ValueError:
            raise HubError(f"unreadable sync version {uid}")

    def sync_restore_uid(self, uid, rel: str) -> None:
        code = ("(async()=>{const s=app.internalPlugins.plugins.sync.instance;await s.restoreVersion(%s,%s);return 'ok'})()") % (json.dumps(uid), json.dumps(rel))
        res = self.eval(code)
        if res != "ok":
            raise HubError(f"restore of {rel} failed: {res[:100]}")



HEAD_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
ROW_RE = re.compile(r"^\s*\d+[.)]\s+\*\*(?P<label>[^*]+?)\*\*\s*:?\s*(?P<q>.*)$")


def norm_heading(s: str) -> str:
    return re.sub(r"\s+", " ", s.strip().rstrip(".:!?;,").strip()).lower()


def sections(body: str) -> dict[str, str]:
    out: dict[str, list[str]] = {}
    cur = None
    for ln in body.replace("\r\n", "\n").split("\n"):
        m = HEAD_RE.match(ln)
        if m and len(m.group(1)) <= 2:
            cur = norm_heading(m.group(2)) if len(m.group(1)) == 2 else None
            if cur is not None:
                out.setdefault(cur, [])
            continue
        if cur is not None:
            out[cur].append(ln)
    return {k: "\n".join(v) for k, v in out.items()}


def norm_text(s: str) -> str:
    lines = []
    for ln in s.replace("\r\n", "\n").split("\n"):
        ln = ln.rstrip()
        if HEAD_RE.match(ln):
            continue
        lines.append(ln)
    t = "\n".join(lines)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip("\n")


def ask_rows(text: str) -> list[tuple[str, str]]:
    rows = []
    for ln in text.split("\n"):
        m = ROW_RE.match(ln)
        if m:
            rows.append((m.group("label").strip(), m.group("q").strip()))
    return rows


def lesson_bullets(text: str) -> list[str]:
    return [re.sub(r"^\s*[-*]\s+", "", ln).strip() for ln in text.split("\n") if re.match(r"^\s*[-*]\s+\S", ln)]


@dataclasses.dataclass
class CatFile:
    rel: str
    path: Path
    text: str
    fm: dict | None
    body: str
    broken: bool
    mtime: float
    deleted_dir: bool = False

    @property
    def basename(self) -> str:
        return Path(self.rel).stem

    def g(self, k, default=""):
        if not self.fm:
            return default
        v = self.fm.get(k, default)
        return default if v is None else v

    @property
    def name(self) -> str:
        return str(self.g("name", self.basename) or self.basename)

    @property
    def key(self) -> str:
        return str(self.g("zotero_key", "") or "")

    @property
    def status(self) -> str:
        return str(self.g("status", "active") or "active").strip().lower()

    @property
    def has_bases(self) -> bool:
        return bool(self.fm) and bool(self.g("synced_at", "")) and "synced_name" in self.fm

    @property
    def aliases(self) -> list[str]:
        a = self.g("aliases", [])
        if isinstance(a, str):
            return [a]
        return [str(x) for x in a] if isinstance(a, list) else []

    @property
    def secs(self) -> dict[str, str]:
        return sections(self.body)

    def link(self) -> str:
        folder = DELETED if self.deleted_dir else CATS
        return cat_link(self.basename, self.name, folder)


def read_text(p: Path) -> str | None:
    try:
        return p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def load_cat(vault: Path, rel: str, deleted_dir: bool = False) -> CatFile | None:
    p = vault / rel
    t = read_text(p)
    if t is None:
        return None
    fm, body, broken = parse_fm(t)
    try:
        mt = p.stat().st_mtime
    except OSError:
        mt = 0
    return CatFile(rel, p, t, fm, body, broken, mt, deleted_dir)


class Categories:
    def __init__(self, vault: Path, root_rel: str = CATS, include_deleted: bool = True):
        self.vault = vault
        self.root_rel = root_rel
        self.files: list[CatFile] = []
        self.deleted: list[CatFile] = []
        self.special: dict[str, CatFile] = {}
        base = vault / root_rel
        if base.is_dir():
            for p in sorted(base.iterdir()):
                if p.is_file() and p.suffix == ".md":
                    rel = f"{root_rel}/{p.name}"
                    cf = load_cat(vault, rel)
                    if cf is None:
                        continue
                    if p.name.startswith("_"):
                        self.special[p.stem] = cf
                    elif not p.name.startswith("."):
                        self.files.append(cf)
            d = base / "_Deleted"
            if include_deleted and d.is_dir():
                for p in sorted(d.iterdir()):
                    if p.is_file() and p.suffix == ".md" and not p.name.startswith("."):
                        cf = load_cat(vault, f"{root_rel}/_Deleted/{p.name}", deleted_dir=True)
                        if cf:
                            self.deleted.append(cf)

    def categories(self) -> list[CatFile]:
        return [c for c in self.files if not c.broken and str(c.g("type", "")) == "category"]

    def by_key(self, key: str) -> list[CatFile]:
        return [c for c in self.categories() if c.key == key]

    def find(self, ref: str, include_deleted: bool = False) -> CatFile | None:
        if not isinstance(ref, str) or not ref.strip():
            return None
        lk = parse_link(ref)
        cats = self.categories() + ([c for c in self.deleted if not c.broken] if include_deleted else [])
        if lk:
            target, alias = lk
            tl = target.lower()
            for c in cats:
                if c.rel[:-3].lower() == tl:
                    return c
            last = tl.split("/")[-1]
            if "/" not in target or tl.startswith((CATS + "/").lower()):
                for c in cats:
                    if c.basename.lower() == last:
                        return c
            for probe in (alias, target.split("/")[-1]):
                hit = self._by_name(probe, cats)
                if hit:
                    return hit
            return None
        r = ref.strip()
        for c in cats:
            if c.basename.lower() == r.lower():
                return c
        return self._by_name(r, cats)

    @staticmethod
    def _by_name(probe: str, cats: list[CatFile]) -> CatFile | None:
        if not probe:
            return None
        p = probe.strip().lower()
        hits = [c for c in cats if p in {c.name.lower(), str(c.g("synced_name", "")).lower(), link_alias(c.name).lower()} | {a.lower() for a in c.aliases} | {link_alias(a).lower() for a in c.aliases}]
        return hits[0] if len(hits) == 1 else (hits[0] if hits and all(h is hits[0] for h in hits) else None)

    def parent_of(self, c: CatFile) -> tuple[CatFile | None, bool]:
        p = c.g("parent", "")
        if not p:
            return None, True
        hit = self.find(str(p))
        return hit, hit is not None

    def ancestors(self, c: CatFile) -> list[CatFile] | None:
        chain = []
        seen = {c.rel}
        cur = c
        while True:
            par, ok = self.parent_of(cur)
            if not ok:
                return None
            if par is None:
                return list(reversed(chain))
            if par.rel in seen:
                return None
            seen.add(par.rel)
            chain.append(par)
            cur = par

    def depth(self, c: CatFile) -> int:
        a = self.ancestors(c)
        return (len(a) + 1) if a is not None else 99

    def children_of(self, c: CatFile) -> list[CatFile]:
        out = []
        for x in self.categories():
            if x is c:
                continue
            par, ok = self.parent_of(x)
            if par is c:
                out.append(x)
        return out


def chain_for(cats: Categories, cat: CatFile) -> dict:
    base = cats.special.get("_Base")
    if base is None or base.broken:
        raise HubError("_Base.md is missing or unreadable")
    anc = cats.ancestors(cat)
    if anc is None:
        raise HubError(f"{cat.name}: parent link does not resolve or forms a cycle")
    bsec = base.secs
    parts: list[str] = []
    files = [base.rel]

    def add(label: str, text: str) -> None:
        t = norm_text(text)
        if t:
            parts.append(f"[{label}]\n{t}")

    add("Base · Card format", bsec.get("card format", ""))
    add("Base · Rules", bsec.get("rules", ""))
    add("Base · Lessons", bsec.get("lessons", ""))
    rows: dict[str, str] = {}
    order: list[str] = []
    levels = anc + [cat]
    for i, f in enumerate(levels):
        files.append(f.rel)
        s = f.secs
        lab = "Category" if f is cat else f"Level {i + 1}"
        for label, q in ask_rows(s.get("ask", "")):
            if label not in rows:
                order.append(label)
            rows[label] = q
        add(f"{lab} · Answer rules", s.get("answer rules", ""))
        add(f"{lab} · Lessons", s.get("lessons", ""))
    if not rows:
        for label, q in ask_rows(bsec.get("default rows", "")):
            if label not in rows:
                order.append(label)
            rows[label] = q
    last = ask_rows(bsec.get("last row", ""))
    row_list = [{"label": k, "question": rows[k]} for k in order if all(k != lr[0] for lr in last)]
    row_list += [{"label": k, "question": q} for k, q in last]
    rows_txt = "\n".join(f"{i + 1}. **{r['label']}**: {r['question']}" for i, r in enumerate(row_list))
    parts.append(f"[Rows]\n{rows_txt}")
    text = "\n\n".join(parts) + "\n"
    return {"category": cat.name, "text": text, "rows": row_list, "hash": sha8(text), "files": files,
            "words": words(text)}


@dataclasses.dataclass
class Note:
    rel: str
    path: Path
    text: str
    fm: dict | None
    broken: bool
    mtime: float

    def g(self, k, default=None):
        return (self.fm or {}).get(k, default)

    @property
    def zkey(self) -> str:
        return str(self.g("zotero-key", "") or "")

    @property
    def citekey(self) -> str:
        return str(self.g("citekey", "") or "")


def scan_notes(vault: Path) -> list[Note]:
    out = []
    root = vault / LIT
    if not root.is_dir():
        return out
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = os.path.relpath(dirpath, vault)
        dirnames[:] = [d for d in dirnames if not d.startswith(".") and not (rel_dir == LIT and d in SKIP_LIT_DIRS)]
        for fn in filenames:
            if not fn.endswith(".md") or fn.startswith("."):
                continue
            p = Path(dirpath) / fn
            t = read_text(p)
            if t is None:
                continue
            fm, body, broken = parse_fm(t)
            try:
                mt = p.stat().st_mtime
            except OSError:
                mt = 0
            if broken or (fm and (fm.get("zotero-key") or fm.get("type") == "literature")):
                out.append(Note(os.path.relpath(p, vault), p, t, fm, broken, mt))
    return out


def as_list(v) -> list:
    if v is None:
        return []
    if isinstance(v, list):
        return v
    return [v]


def _timing_overrides() -> None:
    raw = os.environ.get("ZOTERO_HUB_TIMING")
    if not raw:
        return
    for k, v in json.loads(raw).items():
        if k in globals() and isinstance(globals()[k], (int, float)):
            globals()[k] = v


_timing_overrides()


class Hub:
    def __init__(self, cfg: Config, dry_run: bool = False, allow_deletes: bool = False,
                 api: ZApi | None = None, obsidian: Obsidian | None = None, obs: Observations | None = None):
        self.cfg = cfg
        self.vault = cfg.vault
        self.dry = dry_run
        self.allow_deletes = allow_deletes
        self.obs = obs or Observations()
        self.api = api or ZApi(cfg, self.obs)
        self.ob = obsidian or Obsidian(cfg)
        self.mid = machine_id()
        self.events: list[str] = []
        self.needs: list[str] = []
        self.plan: list[str] = []
        self.warnings: list[str] = []
        self.zotero_changed = False
        self.flock = Flock()
        self.holder = False
        self.can_write = False
        self.status = None
        self.template_ok = True
        self.snap: Snapshot | None = None
        self.held_notes: set[str] = set()
        self.unmatched_intake: list[str] = []
        self.counts: dict[str, int] = {}

    def act(self, desc: str) -> bool:
        if self.dry:
            self.plan.append(desc)
            return False
        log_line(desc)
        return True

    def event(self, msg: str) -> None:
        self.events.append(f"{dt.datetime.now().strftime('%Y-%m-%d %H:%M')} {msg}")
        log_line(("dry-run event: " if self.dry else "event: ") + msg)

    def need(self, msg: str) -> None:
        if msg not in self.needs:
            self.needs.append(msg)

    def abs(self, rel: str) -> Path:
        return self.vault / rel

    def write_rel(self, rel: str, new: str, old: str | None, desc: str) -> bool:
        if not self.act(f"write {rel}: {desc}"):
            return True
        p = self.abs(rel)
        expect = old.encode("utf-8") if old is not None else None
        ok = atomic_write(p, new, expect=expect, check_expect=True)
        if not ok:
            log_line(f"skip {rel}: changed underneath")
            return False
        if read_text(p) != new:
            self.warnings.append(f"{rel}: write did not verify")
            return False
        return True

    def edit_fm(self, rel: str, old_text: str, updates: dict, desc: str) -> bool:
        new = fm_edit(old_text, updates)
        if new == old_text:
            return True
        return self.write_rel(rel, new, old_text, desc)

    def rename_rel(self, old: str, new: str, desc: str) -> bool:
        if old == new:
            return True
        if not self.act(f"rename {old} -> {new}: {desc}"):
            return True
        try:
            self.ob.rename(old, new)
        except HubError as e:
            self.warnings.append(f"rename {old} failed: {e}")
            return False
        return self.abs(new).exists()

    def read_lock(self) -> dict | None:
        t = read_text(self.abs(LOCK_REL))
        if t is None:
            return None
        try:
            d = json.loads(t)
        except ValueError:
            return None
        return d if isinstance(d, dict) and d.get("machine_id") else None

    def write_lock(self, d: dict) -> None:
        if not self.act(f"write {LOCK_REL}: {json.dumps({k: d.get(k) for k in ('label', 'released', 'expires')})}"):
            return
        atomic_write(self.abs(LOCK_REL), json.dumps(d, indent=1) + "\n")

    def eligibility(self) -> tuple[bool, str]:
        if not self.ob.running():
            return False, "Obsidian is not running"
        if not self.ob.vault_open():
            return False, "the vault is not open in Obsidian"
        st = self.ob.settled_status()
        self.status = st
        if st is None:
            return False, "the Obsidian CLI does not answer"
        if st not in ("synced", "syncing", "syncing-long"):
            return False, f"Obsidian Sync is {st}"
        if not self.api.reachable:
            return False, "the Zotero Web API is unreachable"
        checked = float(self.obs.get("key_checked_at", 0) or 0)
        if now_ts() - checked > KEY_CHECK_EVERY or not self.obs.get("key_ok"):
            try:
                info = self.api.key_info()
                ok = bool(((info.get("access") or {}).get("user") or {}).get("write")) and int(info.get("userID", -1)) == self.cfg.user_id
            except HubError:
                ok = False
            self.obs.set("key_checked_at", now_ts())
            self.obs.set("key_ok", ok)
        if not self.obs.get("key_ok"):
            return False, "the Zotero key lacks write access or does not work"
        return True, "eligible"

    def update_streak(self) -> float:
        if self.status == "synced":
            if not self.obs.get("synced_since"):
                self.obs.set("synced_since", now_ts())
        else:
            self.obs.set("synced_since", None)
        s = self.obs.get("synced_since")
        return now_ts() - float(s) if s else 0.0

    def queue_entries(self) -> list[dict]:
        out = []
        d = self.abs(QUEUE_REL)
        if not d.is_dir():
            return out
        for p in sorted(d.glob("*.jsonl")):
            for ln in (read_text(p) or "").splitlines():
                try:
                    e = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(e, dict):
                    e["_machine"] = p.stem
                    out.append(e)
        return out

    def append_queue(self, entry: dict) -> None:
        entry = {"id": secrets.token_hex(8), "time": iso(), **entry}
        if not self.act(f"append queue/{self.mid}.jsonl: {entry.get('op')}"):
            return
        p = self.abs(QUEUE_REL) / f"{self.mid}.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def lease(self, init: bool = False, force_takeover: bool = False) -> None:
        eligible, why = self.eligibility()
        streak = self.update_streak()
        lock = self.read_lock()
        mine = bool(lock and lock.get("machine_id") == self.mid and not lock.get("released"))
        if eligible:
            self.obs.set("ineligible_streak", 0)
        else:
            self.obs.set("ineligible_streak", int(self.obs.get("ineligible_streak", 0) or 0) + 1)
        t = now_ts()
        if mine:
            if not eligible and int(self.obs.get("ineligible_streak", 0)) >= INELIGIBLE_RUNS:
                self.release(lock, why)
                return
            req = self.handover_request(lock)
            if req:
                self.release(lock, f"handover requested by {req.get('_machine', '?')[:8]}", released_for=req.get("_machine"))
                return
            if eligible and streak >= FENCE:
                lock.update(renewed=iso(t), expires=iso(t + LEASE_TTL), label=self.cfg.label)
                self.write_lock(lock)
                self.holder = True
                self.can_write = True
            elif eligible:
                self.holder = True
                self.can_write = False
                self.warnings.append(f"waiting for Obsidian Sync to stay synced for {int(FENCE / 60)} min before writing")
            else:
                self.holder = True
                self.can_write = False
                self.warnings.append(f"holder not eligible ({why}); not writing")
            return
        if not eligible:
            return
        if not (self.cfg.initialized or init):
            self.warnings.append("this machine is not initialized; run `zotero-hub lease takeover --init` once")
            return
        free = lock is None
        if lock:
            exp = parse_iso(lock.get("expires")) or 0
            if lock.get("released"):
                rel_for = lock.get("released_for")
                rel_at = parse_iso(lock.get("renewed")) or 0
                free = (not rel_for) or rel_for == self.mid or t - rel_at > LEASE_TTL + LEASE_GRACE
            elif t > exp + LEASE_GRACE:
                free = True
        if not free and not force_takeover:
            return
        prev = lock or {}
        new = {"machine_id": self.mid, "label": self.cfg.label, "taken_at": iso(t), "renewed": iso(t), "expires": iso(t + LEASE_TTL),
               "released": False, "released_for": "", "zotflow_synced": prev.get("zotflow_synced", "")}
        self.write_lock(new)
        if self.dry:
            self.holder = self.can_write = True
            return
        self.flock.release()
        time.sleep(SETTLE)
        if not self.flock.acquire(600):
            raise HubError("could not re-take the local lock after the settle")
        again = self.read_lock()
        if again and again.get("machine_id") == self.mid and not again.get("released"):
            self.holder = True
            self.event(f"took the hub lease ({self.cfg.label})")
            if init and not self.cfg.initialized:
                set_config_flag(CONFIG_FILE, "initialized", True)
                self.cfg.initialized = True
            self.can_write = self.update_streak() >= CAUGHT_UP
            if not self.can_write:
                self.warnings.append(f"caught-up gate: waiting until Obsidian Sync has been synced for {int(CAUGHT_UP / 60)} min")

    def handover_request(self, lock: dict) -> dict | None:
        renewed = parse_iso(lock.get("taken_at") or "") or 0
        best = None
        for e in self.queue_entries():
            if e.get("op") != "handover" or e.get("_machine") == self.mid:
                continue
            ts = parse_iso(e.get("time")) or 0
            if now_ts() - ts > HANDOVER_MAX_AGE or ts < renewed:
                continue
            if best is None or ts > (parse_iso(best.get("time")) or 0):
                best = e
        return best

    def release(self, lock: dict, why: str, released_for: str | None = None) -> None:
        lock = dict(lock)
        lock.update(released=True, renewed=iso(), released_for=released_for or "")
        self.write_lock(lock)
        self.event(f"released the hub lease: {why}")
        self.holder = False
        self.can_write = False

    def notes_index(self, snap: Snapshot, notes: list[Note]):
        by_key: dict[str, list[Note]] = {}
        by_ck: dict[str, list[Note]] = {}
        for n in notes:
            if n.zkey:
                by_key.setdefault(n.zkey, []).append(n)
                if n.citekey:
                    by_ck.setdefault(n.citekey, []).append(n)
        return by_key, by_ck

    def managed(self, snap: Snapshot, notes: list[Note]) -> list[tuple[Note, Item]]:
        out = []
        for n in notes:
            if n.broken or not n.zkey or str(n.g("type", "")) != "literature":
                continue
            it = snap.items.get(n.zkey)
            if it is None or it.deleted:
                continue
            if n.g("archive") is True or set(it.collections) & snap.archive:
                continue
            out.append((n, it))
        return out

    def resolve_note_cats(self, cats: Categories, n: Note) -> tuple[list[str] | None, list[str]]:
        if "categories" not in (n.fm or {}):
            return None, []
        keys, bad = [], []
        for v in as_list(n.g("categories")):
            if v is None or v == "":
                continue
            c = cats.find(str(v), include_deleted=True)
            if c is None:
                bad.append(str(v))
                continue
            if c.deleted_dir or c.status in ("trashed", "gone"):
                continue
            if c.key:
                if c.key not in keys:
                    keys.append(c.key)
            else:
                bad.append(str(v))
        return keys, bad

    def expected_basename(self, cats: Categories, f: CatFile, name: str) -> str:
        base = sanitize_basename(name)
        taken = {c.basename.lower() for c in cats.categories() if c.rel != f.rel}
        taken |= {k.lower() for k in cats.special}
        if base.lower() not in taken:
            return base
        par, ok = cats.parent_of(f)
        alt = f"{base} ({par.basename if par else 'top'})"
        if alt.lower() not in taken:
            self.warnings.append(f"name clash: {name!r} is filed as {alt!r}")
            return alt
        n = 2
        while f"{alt} {n}".lower() in taken:
            n += 1
        return f"{alt} {n}"

    def bases_for(self, name: str, parent_key: str, basename: str) -> dict:
        return {"synced_name": name, "parent_key": parent_key or "", "synced_file": basename, "synced_at": iso()}

    def parent_link_for_key(self, cats: Categories, key: str) -> str:
        if not key:
            return ""
        hits = cats.by_key(key)
        return hits[0].link() if hits else ""

    def categories_pass(self, snap: Snapshot) -> None:
        cats = Categories(self.vault)
        coll = snap.collections
        live = {k: c for k, c in coll.items() if k not in snap.archive}
        quiet = {f.rel for f in cats.files + cats.deleted if now_ts() - f.mtime < NOTE_QUIET}
        self.recent_cats = quiet
        files = [f for f in cats.categories() if f.rel not in quiet]
        for f in cats.files:
            if f.broken:
                self.need(f"{f.rel}: frontmatter does not parse; fix it by hand or let the doctor restore it")
        dup: dict[str, list[CatFile]] = {}
        for f in cats.categories():
            if f.key:
                dup.setdefault(f.key, []).append(f)
        for key, fs in dup.items():
            if len(fs) < 2 or any(f.rel in quiet for f in fs):
                continue
            keepers = [f for f in fs if f.basename == str(f.g("synced_file", ""))]
            if len(keepers) != 1:
                self.need(f"two category files claim collection {key}: " + ", ".join(f.basename for f in fs))
                continue
            for f in fs:
                if f is keepers[0]:
                    continue
                upd = {"zotero_key": "", "status": "proposed", "created_by": "copy", "synced_name": DELETE,
                       "synced_file": DELETE, "synced_at": DELETE, "parent_key": ""}
                if self.edit_fm(f.rel, f.text, upd, "copy of another category; key cleared"):
                    self.need(f"{f.basename} looks like a copy of {keepers[0].basename}; set `status: active` on it to make a new collection")
                    self.event(f"cleared the copied collection key in {f.basename}")
        cats = Categories(self.vault)
        files = cats.categories()
        claimed = {f.key for f in files if f.key}
        unclaimed = {k: c for k, c in live.items() if not c.deleted and k not in claimed}
        for f in files:
            if f.rel in quiet or f.key or f.status not in ("active", "proposed"):
                continue
            par, ok = cats.parent_of(f)
            if not ok or (par and not par.key):
                continue
            pk = par.key if par else ""
            hits = [c for c in unclaimed.values() if c.name == f.name and c.parent == pk]
            if len(hits) == 1:
                c = hits[0]
                if self.edit_fm(f.rel, f.text, {"zotero_key": c.key, **self.bases_for(c.name, c.parent, f.basename)}, f"adopt collection {c.key}"):
                    self.event(f"adopted collection {c.name!r} for {f.basename}")
                unclaimed.pop(c.key, None)
        cats = Categories(self.vault)
        first_seen: set[str] = set()
        for f in cats.categories():
            if f.has_bases or f.rel in quiet:
                continue
            if f.key:
                c = coll.get(f.key)
                if c is None:
                    continue
                upd = self.bases_for(c.name, c.parent, f.basename)
            else:
                par, ok = cats.parent_of(f)
                if not ok:
                    self.need(f"{f.basename}: its parent link does not resolve")
                    continue
                upd = self.bases_for(f.name, par.key if par else "", f.basename)
            if self.edit_fm(f.rel, f.text, upd, "first sight: base keys"):
                first_seen.add(f.rel)
        cats = Categories(self.vault)
        missing = self.obs.get("missing_keys", {}) or {}
        seen_missing = set()
        to_delete: list[tuple[CatFile, str, str]] = []
        for f in cats.categories():
            if not f.key or f.key in coll:
                continue
            seen_missing.add(f.key)
            if f.rel in quiet:
                continue
            since = missing.setdefault(f.key, now_ts())
            if f.status == "deleted" or now_ts() - since > MISSING_KEY_GRACE:
                to_delete.append((f, "gone", f"{f.basename}: collection {f.key} is gone from Zotero; file moved to _Deleted"))
            else:
                self.need(f"{f.basename}: collection {f.key} is not on the server (live or trashed); waiting {int((MISSING_KEY_GRACE - (now_ts() - since)) / 3600)} h before filing it under _Deleted")
        for k in list(missing):
            if k not in seen_missing:
                missing.pop(k)
        self.obs.set("missing_keys", missing)
        for f in cats.categories():
            c = coll.get(f.key) if f.key else None
            if c and c.deleted and f.rel not in quiet:
                to_delete.append((f, "trashed", f"{f.basename}: collection trashed in Zotero; file moved to _Deleted"))
        if len(to_delete) > BREAKER and not self.allow_deletes:
            self.warnings.append(f"circuit breaker: {len(to_delete)} category files would move to _Deleted; holding all")
            for f, st, msg in to_delete:
                self.need(f"{f.basename} would move to _Deleted ({st}); held by the circuit breaker (Sync now → allow deletes)")
        else:
            for f, st, msg in to_delete:
                if self.move_to_deleted(cats, f, st):
                    self.event(msg)
        cats = Categories(self.vault)
        for f in cats.deleted:
            c = coll.get(f.key) if f.key else None
            if c and not c.deleted and f.status == "trashed" and f.key in live:
                dest = f"{CATS}/{f.basename}.md"
                if self.abs(dest).exists():
                    self.need(f"collection {c.name!r} was restored in Zotero but {dest} exists; move {f.rel} back by hand")
                    continue
                if self.rename_rel(f.rel, dest, "collection restored in Zotero"):
                    t = read_text(self.abs(dest)) if not self.dry else f.text
                    if t is not None:
                        self.edit_fm(dest, t, {"status": "active"}, "restored")
                    self.event(f"{f.basename}: collection restored in Zotero; file moved back")
        cats = Categories(self.vault)
        for rel in [f.rel for f in cats.categories()]:
            f = next((x for x in cats.categories() if x.rel == rel), None)
            if f is None or f.rel in first_seen or f.rel in quiet or not f.has_bases or not f.key:
                continue
            c = coll.get(f.key)
            if c is None or c.deleted or f.key in snap.archive:
                continue
            self.merge_one(cats, f, c, snap)
            cats = Categories(self.vault)
        cats = Categories(self.vault)
        claimed = {f.key for f in cats.categories() if f.key} | {f.key for f in cats.deleted if f.key}
        new_in_z = [c for k, c in live.items() if not c.deleted and k not in claimed]
        new_in_z.sort(key=lambda c: len(snap.coll_path(c.key)))
        for c in new_in_z:
            self.create_file_for(cats, c, snap)
            cats = Categories(self.vault)
        cats = Categories(self.vault)
        todo = [f for f in cats.categories() if f.rel not in quiet and not f.key and (f.status == "active" or (f.status == "proposed" and str(f.g("created_by", "")) == "classifier"))]
        todo.sort(key=lambda f: cats.depth(f))
        created_keys: dict[str, str] = {}
        for f in todo:
            par, ok = cats.parent_of(f)
            if not ok:
                self.need(f"{f.basename}: its parent link does not resolve, so its collection can't be made")
                continue
            if par is not None and par.rel in [x.rel for x in todo] and not par.key and par.rel not in created_keys:
                continue
            pk = (par.key or created_keys.get(par.rel, "")) if par else ""
            if par is not None and not pk:
                continue
            if pk in snap.archive:
                self.need(f"{f.basename}: parent is inside the archive collection; not created")
                continue
            if cats.depth(f) > MAX_DEPTH:
                self.need(f"{f.basename}: deeper than {MAX_DEPTH} levels; not created")
                continue
            if self.dry:
                key = f"NEW-{len(created_keys) + 1}"
                self.plan.append(f"create collection {f.name!r} under {pk or 'top level'}")
            else:
                key = self.api.create_collection(f.name, pk)
                self.zotero_changed = True
                crashpoint("after-create-before-file")
            created_keys[f.rel] = key
            if self.edit_fm(f.rel, f.text, {"zotero_key": key, **self.bases_for(f.name, pk, f.basename)}, f"collection {key} created"):
                self.event(f"created collection {f.name!r} ({key})")
        if not self.dry and created_keys:
            self.snap = snap = self.api.snapshot()
        cats = Categories(self.vault)
        tomb = [f for f in cats.categories() if f.status == "deleted" and f.rel not in quiet]
        if len(tomb) > BREAKER and not self.allow_deletes:
            self.warnings.append(f"circuit breaker: {len(tomb)} categories are marked deleted; holding all (Sync now → allow deletes)")
            for f in tomb:
                self.need(f"{f.basename} is marked deleted; held by the circuit breaker")
            tomb = []
        for f in tomb:
            self.carry_tombstone(cats, f, snap)
            cats = Categories(self.vault)

    def merge_one(self, cats: Categories, f: CatFile, c: Coll, snap: Snapshot) -> None:
        B_name = str(f.g("synced_name", ""))
        B_parent = str(f.g("parent_key", "") or "")
        V_name = f.name
        base_rel = f.rel
        aliases = list(f.aliases)
        renamed_file = f.basename != str(f.g("synced_file", "")) and V_name == B_name
        if renamed_file:
            V_name = f.basename
        z_changed = c.name != B_name
        v_changed = V_name != B_name
        new_name = B_name
        if v_changed and z_changed and V_name != c.name:
            new_name = c.name
            self.event(f"{f.basename}: renamed on both sides; Zotero wins ({c.name!r})")
        elif z_changed:
            new_name = c.name
        elif v_changed:
            new_name = V_name
            if self.act(f"PATCH collection {c.key} name -> {new_name!r}"):
                try:
                    self.api.patch_collection(c.key, c.version, {"name": new_name})
                    self.zotero_changed = True
                except ZHttp as e:
                    if e.status == 412:
                        self.warnings.append(f"{f.basename}: collection changed meanwhile; retry next run")
                        return
                    raise
            crashpoint("rename-after-patch")
        par, ok = cats.parent_of(f)
        if not ok:
            self.need(f"{f.basename}: its parent link does not resolve; fix the `parent` property")
            return
        V_parent = par.key if par else ""
        if par is not None and not par.key:
            return
        new_parent = B_parent
        restore_parent = False
        if V_parent != B_parent and c.parent != B_parent and V_parent != c.parent:
            new_parent = c.parent
            self.event(f"{f.basename}: moved on both sides; Zotero wins")
        elif c.parent != B_parent:
            new_parent = c.parent
        elif V_parent != B_parent:
            desc = set()
            frontier = {c.key}
            while frontier:
                desc |= frontier
                frontier = {k for k, x in snap.collections.items() if x.parent in frontier and k not in desc}
            if V_parent in desc or V_parent in snap.archive:
                restore_parent = True
                self.event(f"{f.basename}: refused a move that would create a cycle or enter Archive; parent restored")
            else:
                new_parent = V_parent
                if self.act(f"PATCH collection {c.key} parent -> {V_parent or 'top level'}"):
                    try:
                        ver = self.api.get_collection(c.key).get("version", c.version)
                        self.api.patch_collection(c.key, ver, {"parentCollection": V_parent or False})
                        self.zotero_changed = True
                    except ZHttp as e:
                        if e.status == 412:
                            self.warnings.append(f"{f.basename}: collection changed meanwhile; retry next run")
                            return
                        raise
        want_base = self.expected_basename(cats, f, new_name)
        if f.basename == str(f.g("synced_file", "")) and new_name == B_name:
            want_base = f.basename
        new_rel = f"{CATS}/{want_base}.md"
        if new_rel != base_rel and self.abs(new_rel).exists():
            self.need(f"{f.basename}: wanted to rename it to {want_base} but that file exists")
            new_rel = base_rel
            want_base = f.basename
        if new_rel != base_rel:
            if not self.rename_rel(base_rel, new_rel, "category renamed"):
                return
            crashpoint("rename-after-file")
        cur_text = (read_text(self.abs(new_rel)) if not self.dry else f.text) or f.text
        upd = {}
        if new_name != B_name and B_name and B_name not in aliases:
            aliases.append(B_name)
        old_name_in_file = f.name
        if old_name_in_file not in (new_name, B_name) and old_name_in_file not in aliases:
            aliases.append(old_name_in_file)
        if aliases != f.aliases:
            upd["aliases"] = aliases
        if f.name != new_name:
            upd["name"] = new_name
        if restore_parent:
            upd["parent"] = self.parent_link_for_key(cats, B_parent)
        elif new_parent != V_parent:
            upd["parent"] = self.parent_link_for_key(cats, new_parent)
            if new_parent and not upd["parent"]:
                return
        bases = self.bases_for(new_name, new_parent if not restore_parent else B_parent, want_base)
        if (bases["synced_name"], bases["parent_key"], bases["synced_file"]) != (B_name, B_parent, str(f.g("synced_file", ""))) or upd:
            upd.update(bases)
        if upd:
            self.edit_fm(new_rel, cur_text, upd, "merge with Zotero")
        if new_name != B_name:
            self.event(f"category {B_name!r} is now {new_name!r}")

    def move_to_deleted(self, cats: Categories, f: CatFile, status: str) -> bool:
        dest = f"{DELETED}/{f.basename}.md"
        if self.abs(dest).exists():
            dest = f"{DELETED}/{f.basename} ({dt.datetime.now().strftime('%Y%m%d%H%M%S')}).md"
        if not self.dry:
            try:
                self.ob.ensure_folder(DELETED)
            except HubError as e:
                self.warnings.append(f"could not create {DELETED}: {e}")
                return False
        if not self.rename_rel(f.rel, dest, f"category {status}"):
            return False
        t = read_text(self.abs(dest)) if not self.dry else f.text
        if t is not None:
            self.edit_fm(dest, t, {"status": status}, f"status {status}")
        return True

    def create_file_for(self, cats: Categories, c: Coll, snap: Snapshot) -> None:
        restored = self.try_restore_deleted(c.key)
        if restored:
            self.need(f"{restored} came back from Sync history because collection {c.name!r} still exists in Zotero. To delete a category, set `status: deleted` in its file.")
            self.event(f"restored {restored} from Sync history")
            return
        parent_link = self.parent_link_for_key(cats, c.parent)
        if c.parent and not parent_link:
            return
        tmp = CatFile("", Path(), "", {"name": c.name, "parent": parent_link}, "", False, 0)
        base = self.expected_basename(cats, tmp, c.name)
        rel = f"{CATS}/{base}.md"
        fm = {"type": "category", "name": c.name, "parent": parent_link, "status": "active", "created_by": "zotero",
              "zotero_key": c.key, **self.bases_for(c.name, c.parent, base), "lens_hash": ""}
        body = (f"# {c.name}\n\n## Classify when\n(describe when a paper belongs here)\n\n## Ask\n\n## Answer rules\n\n"
                f"## Lessons\n\n## Changelog\n- {dt.date.today().isoformat()} made by the hub from Zotero collection {c.key}\n")
        text = "---\n" + "\n".join(x for k, v in fm.items() for x in _yaml_block(k, v)) + "\n---\n" + body
        if self.abs(rel).exists():
            self.need(f"collection {c.name!r} has no category file and {rel} is taken")
            return
        if self.act(f"create {rel} for collection {c.key}"):
            fd = os.open(self.abs(rel), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
        self.event(f"new collection {c.name!r} in Zotero; made {base}.md")

    def try_restore_deleted(self, key: str) -> str | None:
        if self.dry:
            return None
        try:
            deleted = self.ob.sync_deleted()
        except HubError:
            return None
        for _, path in deleted:
            if not path.startswith(CATS + "/") or not path.endswith(".md") or "/_Deleted/" in path:
                continue
            if self.abs(path).exists():
                continue
            try:
                versions = self.ob.sync_versions(path)
            except HubError:
                continue
            for v in [x for x in versions if not x.get("deleted") and x.get("size")][:5]:
                try:
                    content = self.ob.sync_content(v["uid"])
                except HubError:
                    continue
                fm, _, broken = parse_fm(content)
                if fm and str(fm.get("zotero_key", "")) == key:
                    try:
                        self.ob.sync_restore_uid(v["uid"], path)
                    except HubError:
                        return None
                    for _ in range(10):
                        if self.abs(path).exists():
                            return Path(path).stem
                        time.sleep(1)
                    return None
        return None

    def carry_tombstone(self, cats: Categories, f: CatFile, snap: Snapshot) -> None:
        if not f.key:
            self.move_to_deleted(cats, f, "trashed")
            return
        c = snap.collections.get(f.key)
        if c is None:
            self.move_to_deleted(cats, f, "gone")
            return
        if f.key in snap.archive:
            self.need(f"{f.basename}: refusing to delete inside the archive collection")
            return
        kids = [k for k, x in snap.collections.items() if x.parent == f.key and not x.deleted] + [x.basename for x in cats.children_of(f)]
        if kids:
            self.need(f"{f.basename} is marked deleted but has sub-categories; delete or move them first")
            return
        if not c.deleted:
            members = [it for it in snap.items.values() if f.key in it.collections and not it.deleted]
            for it in members:
                new = [k for k in it.collections if k != f.key]
                if c.parent and c.parent not in new:
                    new.append(c.parent)
                if self.act(f"PATCH item {it.key} collections: move from {f.key} to {c.parent or '(none)'}"):
                    try:
                        self.api.patch_item(it.key, it.version, {"collections": new})
                    except ZHttp as e:
                        if e.status == 412:
                            self.warnings.append(f"{f.basename}: an item changed while deleting; retry next run")
                            return
                        raise
                crashpoint("tombstone-after-member")
            if self.act(f"PATCH collection {f.key} deleted=true"):
                ver = self.api.get_collection(f.key).get("version", c.version)
                try:
                    self.api.patch_collection(f.key, ver, {"deleted": True})
                except ZHttp as e:
                    self.need(f"{f.basename}: could not trash the collection ({e}); tombstone kept")
                    return
            self.zotero_changed = True
            crashpoint("tombstone-after-trash")
        if self.move_to_deleted(cats, f, "trashed"):
            self.event(f"deleted category {f.name!r}: members moved to the parent, collection trashed")

    def memberships_pass(self, snap: Snapshot, only_ck: str | None = None) -> None:
        cats = Categories(self.vault)
        notes = scan_notes(self.vault)
        by_key, by_ck = self.notes_index(snap, notes)
        live = snap.live_keys()
        plans = []
        for n in notes:
            if n.broken:
                self.need(f"{n.rel}: frontmatter does not parse")
        for n, it in self.managed(snap, notes):
            if only_ck and n.citekey != only_ck and it.citekey != only_ck:
                continue
            if len(by_key.get(n.zkey, [])) > 1 or (n.citekey and len(by_ck.get(n.citekey, [])) > 1):
                self.held_notes.add(n.rel)
                continue
            if now_ts() - n.mtime < NOTE_QUIET:
                self.held_notes.add(n.rel)
                continue
            V, bad = self.resolve_note_cats(cats, n)
            if bad:
                self.need(f"{Path(n.rel).stem}: categories entry {bad[0]!r} doesn't match a category")
                self.held_notes.add(n.rel)
                continue
            Z = set(it.collections) & live
            S_raw = n.g("categories-synced")
            first = "categories-synced" not in (n.fm or {})
            S = {str(k) for k in as_list(S_raw) if k} & set(snap.collections)
            if V is None:
                V = sorted(S)
            Vs = set(V)
            pending = {str(k) for k in as_list(n.g("categories-pending")) if k}
            pend_at = parse_iso(n.g("categories-pending-at")) or 0
            if first:
                R = Z | Vs
                D = set()
                passed = set()
            else:
                D = S - Vs
                passed = (pending & D) if pending and now_ts() - pend_at >= DEBOUNCE else set()
                R = ((S & Z) - passed) | (Vs - S) | (Z - S)
            R &= live
            new_pending = (D - passed) & Z
            nofile = [k for k in R if not cats.by_key(k)]
            if nofile:
                self.need(f"{it.citekey}: collection {nofile[0]} has no category file yet; note not written")
                self.held_notes.add(n.rel)
                continue
            removing_vault = passed & Z
            removing_z = (S - Z) & Vs
            plans.append((n, it, Z, R, S_raw, first, pending, new_pending, removing_vault, removing_z))
        losers = [p for p in plans if p[8] or p[9]]
        if len(losers) > BREAKER and not self.allow_deletes:
            self.warnings.append(f"circuit breaker: {len(losers)} notes would lose a category this run; holding all of them")
            for p in losers:
                self.held_notes.add(p[0].rel)
                self.need(f"{p[1].citekey} would lose a category; held by the circuit breaker (Sync now → allow deletes)")
            plans = [p for p in plans if not (p[8] or p[9])]
        for n, it, Z, R, S_raw, first, pending, new_pending, removing_vault, removing_z in plans:
            if Z != R:
                new_cols = [k for k in it.collections if not (k in Z and k not in R)] + sorted(R - Z)
                if self.act(f"PATCH item {it.key} ({it.citekey}) collections {sorted(Z)} -> {sorted(R)}"):
                    try:
                        self.api.patch_item(it.key, it.version, {"collections": new_cols})
                    except ZHttp as e:
                        if e.status != 412:
                            raise
                        fresh = self.api.get_item(it.key)
                        fz = set(fresh["data"].get("collections") or []) & live
                        if fz != R:
                            new_cols = [k for k in fresh["data"].get("collections") or [] if not (k in fz and k not in R)] + sorted(R - fz)
                            self.api.patch_item(it.key, fresh["version"], {"collections": new_cols})
                    self.zotero_changed = True
                for k in removing_vault:
                    self.event(f"removed {self.cat_name(cats, k)!r} from {it.citekey} (removed in the vault)")
                crashpoint("membership-after-patch")
                continue
            note_ver = n.g("item-version")
            try:
                note_ver = int(note_ver)
            except (TypeError, ValueError):
                note_ver = 0
            mod = parse_iso(it.data.get("dateModified")) or 0
            if note_ver < it.version and now_ts() - mod < ITEM_SETTLE:
                continue
            want_links = self.links_for(cats, R - new_pending)
            pdf = self.pdf_value(snap, it.key)
            upd = {}
            if not same_list(as_list(n.g("categories")), want_links) or "categories" not in (n.fm or {}):
                upd["categories"] = want_links
            if first or sorted(str(x) for x in as_list(S_raw)) != sorted(R):
                upd["categories-synced"] = sorted(R)
            if new_pending:
                if pending != new_pending:
                    upd["categories-pending"] = sorted(new_pending)
                    if not pending or not new_pending <= pending:
                        upd["categories-pending-at"] = iso()
            else:
                if "categories-pending" in (n.fm or {}):
                    upd["categories-pending"] = DELETE
                if "categories-pending-at" in (n.fm or {}):
                    upd["categories-pending-at"] = DELETE
            if n.g("pdf") != pdf or "pdf" not in (n.fm or {}):
                upd["pdf"] = pdf
            if upd:
                if new_pending and new_pending != pending:
                    self.event(f"{it.citekey}: removal of {', '.join(self.cat_name(cats, k) for k in sorted(new_pending))} pending for {int(DEBOUNCE / 60)} min (undo by putting it back)")
                for k in removing_z:
                    self.event(f"removed {self.cat_name(cats, k)!r} from {it.citekey} (removed in Zotero)")
                self.edit_fm(n.rel, n.text, upd, "categories/pdf")
                crashpoint("membership-after-note")

    def cat_name(self, cats: Categories, key: str) -> str:
        hits = cats.by_key(key)
        if hits:
            return hits[0].name
        c = self.snap.collections.get(key) if self.snap else None
        return c.name if c else key

    def links_for(self, cats: Categories, keys) -> list[str]:
        files = []
        for k in keys:
            hits = cats.by_key(k)
            if hits:
                files.append(hits[0])
        files.sort(key=lambda f: f.rel.lower())
        return [f.link() for f in files]

    def pdf_value(self, snap: Snapshot, item_key: str) -> str:
        for c in snap.pdf_children(item_key):
            if c.data.get("linkMode") == "linked_file":
                p = str(c.data.get("path", ""))
                if p.startswith("attachments:"):
                    p = p[len("attachments:"):]
                return f"[[{p.replace(chr(92), '/').split('/')[-1]}]]"
        return ""

    def lens_hash_pass(self) -> None:
        cats = Categories(self.vault)
        for f in cats.categories():
            if f.status not in ("active", "proposed"):
                continue
            try:
                h = chain_for(cats, f)["hash"]
            except HubError as e:
                self.need(f"{f.basename}: lens chain: {e}")
                continue
            if str(f.g("lens_hash", "")) != h:
                self.edit_fm(f.rel, f.text, {"lens_hash": h}, "lens hash")


def same_list(a, b) -> bool:
    return [str(x) for x in a] == [str(x) for x in b]


DOI_RE = re.compile(r"\b(10\.\d{4,9}/[^\s\"<>{}]+)", re.I)
ARXIV_RE = re.compile(r"arXiv\s*:\s*(\d{4}\.\d{4,5})(?:v\d+)?", re.I)


def pdf_ok(p: Path) -> bool:
    try:
        r = subprocess.run(["pdfinfo", str(p)], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0 and "Pages:" in r.stdout


def pdf_head_text(p: Path, pages: int = 2) -> str:
    try:
        r = subprocess.run(["pdftotext", "-q", "-l", str(pages), str(p), "-"], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return r.stdout or ""


def zotero_desktop_running() -> bool:
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open("http://127.0.0.1:23119/connector/ping", timeout=3) as r:
            return r.status == 200
    except (urllib.error.URLError, OSError):
        return False


def item_matches_ids(it: Item, dois: set[str], arxivs: set[str]) -> bool:
    d = norm_doi(it.data.get("DOI", ""))
    if d and d in dois:
        return True
    hay = " ".join(str(it.data.get(k, "")) for k in ("DOI", "extra", "url", "archiveID")).lower()
    for a in arxivs:
        if a in hay or f"10.48550/arxiv.{a}" == d:
            return True
    return False


def safe_segment(s: str) -> str:
    s = re.sub(r'[\/\\\?\*:|"<>]', "", s)
    return s.strip().lstrip(".") or "_"


def render_card(card: dict, rows: list[dict], pdf_file: str, link: str, chain_hash: str, model: str, day: str) -> str:
    def cell(s: str) -> str:
        return norm_ws(s).replace("|", "\\|")
    out = [f"> [!tldr] {norm_ws(card['tldr'])}", "", "| | |", "|---|---|"]
    for r in card["rows"]:
        out.append(f"| **{cell(r['label'])}** | {cell(r['answer'])} |")
    out += ["", "> [!quote]- Evidence"]
    for r in card["rows"]:
        ev = r.get("evidence")
        if not ev:
            continue
        q = norm_ws(ev.get("quote", "")).replace('"', "'")
        page = ev.get("page")
        ref = f" [[{pdf_file}#page={page}|p. {page}]]" if pdf_file and page else (f" p. {page}" if page else "")
        out.append(f"> - **{r['label']}**: \"{q}\"{ref}")
    fam = next((f for f in ("opus", "sonnet", "haiku", "fable") if f in str(model).lower()), str(model) or "unknown")
    out.append(f"> lens: {link} · {chain_hash} · {day} · {fam}")
    return "\n".join(out)


def check_card(card, rows: list[dict]) -> list[str]:
    errs = []
    if not isinstance(card, dict):
        return ["card is not a JSON object"]
    tldr = card.get("tldr")
    if not isinstance(tldr, str) or not tldr.strip():
        errs.append("tldr is missing")
    elif words(tldr) > 20:
        errs.append(f"tldr has {words(tldr)} words (max 20)")
    crow = card.get("rows")
    if not isinstance(crow, list):
        return errs + ["rows is not a list"]
    want = [r["label"] for r in rows]
    got = [r.get("label") if isinstance(r, dict) else None for r in crow]
    if got != want:
        errs.append(f"row labels {got} do not match the chain {want}")
    total = words(tldr or "")
    for r in crow:
        if not isinstance(r, dict):
            errs.append("a row is not an object")
            continue
        a = r.get("answer")
        lab = r.get("label")
        if not isinstance(a, str) or not a.strip():
            errs.append(f"{lab}: empty answer")
            continue
        total += words(a)
        if words(a) > 15:
            errs.append(f"{lab}: answer has {words(a)} words (max 15)")
        ev = r.get("evidence")
        exempt = lab == "Catch" or a.strip().startswith(("Not stated", "Can't tell", "Not tested", "Not testable", "Not shown"))
        if ev is None:
            if not exempt:
                errs.append(f"{lab}: evidence missing")
        elif not isinstance(ev, dict):
            errs.append(f"{lab}: evidence is not an object")
        else:
            if words(ev.get("quote", "")) > 20:
                errs.append(f"{lab}: evidence quote has {words(ev.get('quote', ''))} words (max 20)")
            if not isinstance(ev.get("page"), int) or ev.get("page") < 1:
                errs.append(f"{lab}: evidence needs an integer page")
    if total > 120:
        errs.append(f"tldr plus answers total {total} words (max 120)")
    return errs


def runs_dir(citekey: str) -> Path:
    return LENS_DIR / "runs" / citekey


def newest_record(citekey: str, mode: str = "real") -> dict | None:
    d = runs_dir(citekey)
    if not d.is_dir():
        return None
    for p in sorted(d.glob("*.json"), reverse=True):
        try:
            rec = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if rec.get("mode") == mode:
            rec["_path"] = str(p)
            return rec
    return None


class HubOps(Hub):
    def find_note(self, snap: Snapshot, citekey: str) -> tuple[Note | None, Item | None]:
        it = snap.by_citekey(citekey)
        notes = scan_notes(self.vault)
        if it:
            hits = [n for n in notes if n.zkey == it.key]
            return (hits[0] if len(hits) == 1 else None), it
        hits = [n for n in notes if n.citekey == citekey and n.zkey]
        if len(hits) == 1:
            return hits[0], snap.items.get(hits[0].zkey)
        return None, None

    def intake_pass(self, snap: Snapshot, now_flag: bool = False) -> None:
        d = self.abs(INTAKE_REL)
        if not d.is_dir():
            return
        seen = self.obs.get("intake_first_seen", {}) or {}
        present = set()
        for p in sorted(d.iterdir()):
            if not p.is_file() or p.name.startswith(".") or p.suffix.lower() != ".pdf":
                continue
            present.add(p.name)
            first = seen.setdefault(p.name, now_ts())
            try:
                age = now_ts() - p.stat().st_mtime
            except OSError:
                continue
            if age < INTAKE_MIN_AGE and not now_flag:
                continue
            if not pdf_ok(p):
                if now_ts() - first > INTAKE_OLD:
                    self.need(f"{INTAKE_REL}/{p.name} is not a readable PDF")
                continue
            try:
                self.intake_one(snap, p)
            except HubError as e:
                self.warnings.append(f"intake {p.name}: {e}")
                self.event(f"intake {p.name} failed: {e}")
            if p.exists() and now_ts() - first > INTAKE_OLD:
                self.need(f"{INTAKE_REL}/{p.name} has waited more than an hour")
        for k in list(seen):
            if k not in present:
                seen.pop(k)
        self.obs.set("intake_first_seen", seen)
        done = self.abs(DONE_REL)
        if done.is_dir():
            for p in done.iterdir():
                try:
                    if p.is_file() and now_ts() - p.stat().st_mtime > DONE_KEEP_DAYS * 86400:
                        if self.act(f"delete {DONE_REL}/{p.name} (older than {DONE_KEEP_DAYS} days)"):
                            p.unlink()
                except OSError:
                    pass

    def match_intake(self, snap: Snapshot, p: Path) -> Item | None:
        it = snap.by_citekey(p.stem)
        if it:
            return it
        text = pdf_head_text(p)
        dois = {norm_doi(m.group(1).rstrip(").,;]")) for m in DOI_RE.finditer(text)}
        arx = {m.group(1) for m in ARXIV_RE.finditer(text)}
        live = [i for i in snap.items.values() if not i.deleted and not (set(i.collections) & snap.archive)]
        hits = [i for i in live if item_matches_ids(i, dois, arx)]
        if len(hits) == 1:
            return hits[0]
        lines = [norm_title(x) for x in text.split("\f")[0].split("\n")[:60] if x.strip()]
        cands = lines + [f"{a} {b}" for a, b in zip(lines, lines[1:])] + [f"{a} {b} {c}" for a, b, c in zip(lines, lines[1:], lines[2:])]
        best, best_r = None, 0.0
        for i in live:
            t = norm_title(i.data.get("title", ""))
            if len(t) < 12:
                continue
            for c in cands:
                if abs(len(c) - len(t)) > 0.3 * len(t):
                    continue
                r = difflib.SequenceMatcher(None, t, c).ratio()
                if r > best_r:
                    best, best_r = i, r
        return best if best_r >= 0.9 else None

    def same_sha_in_research(self, p: Path) -> Path | None:
        size = p.stat().st_size
        digest = None
        for dirpath, dirnames, filenames in os.walk(self.cfg.research_dir):
            for fn in filenames:
                if not fn.lower().endswith(".pdf"):
                    continue
                q = Path(dirpath) / fn
                try:
                    if q.stat().st_size != size:
                        continue
                except OSError:
                    continue
                digest = digest or sha256_file(p)
                if sha256_file(q) == digest:
                    return q
        return None

    def intake_one(self, snap: Snapshot, p: Path) -> None:
        it = self.match_intake(snap, p)
        if it is None:
            self.unmatched_intake.append(p.name)
            return
        kids = [c for c in self.api.children(it.key) if c["data"].get("itemType") == "attachment" and not c["data"].get("deleted")
                and (c["data"].get("contentType") == "application/pdf" or str(c["data"].get("path", "")).lower().endswith(".pdf"))]
        if kids:
            self.move_done(p, f"{it.citekey} already has a PDF in Zotero")
            return
        target = self.same_sha_in_research(p)
        if target is None:
            folder = self.cfg.research_dir / "_Inbox"
            for k in it.collections:
                if k in snap.archive or k not in snap.collections or snap.collections[k].deleted:
                    continue
                folder = self.cfg.research_dir.joinpath(*[safe_segment(x) for x in snap.coll_path(k)])
                break
            name = zotero_file_name({"data": it.data, "meta": it.meta}, self.cfg.attachment_title_max)
            target = folder / name
            n = 2
            while target.exists() and sha256_file(target) != sha256_file(p):
                target = folder / f"{name[:-4]} {n}.pdf"
                n += 1
            if not target.exists():
                if self.act(f"copy {p.name} -> {target.relative_to(self.vault)}"):
                    atomic_write(target, p.read_bytes())
                crashpoint("intake-after-copy")
        rel = str(target.relative_to(self.cfg.research_dir))
        if self.act(f"create linked-file attachment for {it.citekey}: attachments:{rel}"):
            try:
                self.api.create_linked_pdf(it.key, target.name, rel)
            except HubError as e:
                if zotero_desktop_running():
                    self.event(f"{it.citekey}: Web API refused the linked file ({e}); left for zotero-cli")
                raise
            crashpoint("intake-after-attach")
            kids = self.api.children(it.key)
            if not any(c["data"].get("linkMode") == "linked_file" and str(c["data"].get("path", "")).endswith(target.name) for c in kids):
                raise HubError("the attachment did not verify")
        self.zotero_changed = True
        note, _ = self.find_note(snap, it.citekey)
        if note is not None and note.g("pdf") != f"[[{target.name}]]":
            self.edit_fm(note.rel, note.text, {"pdf": f"[[{target.name}]]"}, "pdf from intake")
        self.move_done(p, f"filed the PDF for {it.citekey}")

    def move_done(self, p: Path, why: str) -> None:
        d = self.abs(DONE_REL)
        dest = d / p.name
        if dest.exists():
            dest = d / f"{p.stem} {dt.datetime.now().strftime('%Y%m%d%H%M%S')}.pdf"
        if self.act(f"move {p.name} to _done ({why})"):
            d.mkdir(parents=True, exist_ok=True)
            os.replace(p, dest)
            os.utime(dest)
        self.event(f"intake: {why}")

    def template_check(self, fix: bool) -> None:
        pin = PIN
        live = self.abs(LIVE_TEMPLATE_REL)
        try:
            want = (pin.with_name(pin.name + ".sha256").read_text().split() or [""])[0]
        except OSError:
            self.template_ok = False
            self.need("the pinned ZotFlow template's .sha256 is missing; ZotFlow syncs are held")
            return
        try:
            pin_ok = sha256_file(pin) == want and "settings" not in pin.read_text(encoding="utf-8")
        except OSError:
            pin_ok = False
        if not pin_ok:
            self.template_ok = False
            self.need("the pinned ZotFlow template does not match its hash or mentions settings; ZotFlow syncs are held")
            return
        try:
            good = sha256_file(live) == want and "settings" not in live.read_text(encoding="utf-8")
        except OSError:
            good = False
        if good:
            return
        self.template_ok = False
        if fix and self.act(f"restore {LIVE_TEMPLATE_REL} from the pinned copy"):
            atomic_write(live, pin.read_bytes())
            self.event("restored the ZotFlow template from the pinned copy")
            self.template_ok = sha256_file(live) == want
        if not self.template_ok:
            self.need("the live ZotFlow template differs from the pinned copy; ZotFlow syncs are held until it matches")

    def doctor(self, snap: Snapshot | None, fix: bool) -> list[str]:
        found: list[str] = []
        for folder in (CATS, DELETED, LIT, INTAKE_REL, HUB_DIR, QUEUE_REL, TEMPLATE_DIR_REL):
            d = self.abs(folder)
            if not d.is_dir():
                continue
            for p in d.glob(".*.tmp-*"):
                try:
                    if now_ts() - p.stat().st_mtime < TEMP_MIN_AGE:
                        continue
                except OSError:
                    continue
                found.append(f"leftover temp file {folder}/{p.name}")
                if fix and self.act(f"delete leftover temp file {folder}/{p.name}"):
                    p.unlink(missing_ok=True)
        cats = Categories(self.vault)
        broken = [c for c in cats.files + cats.deleted + list(cats.special.values()) if c.broken]
        notes = scan_notes(self.vault)
        broken += [n for n in notes if n.broken]
        for b in broken:
            found.append(f"frontmatter does not parse: {b.rel}")
            if fix and now_ts() - b.mtime > NOTE_QUIET:
                self.restore_from_history(b.rel, b.text)
        for qp in sorted(self.abs(QUEUE_REL).glob("*.jsonl")) if self.abs(QUEUE_REL).is_dir() else []:
            for i, ln in enumerate((read_text(qp) or "").splitlines()):
                try:
                    json.loads(ln)
                except ValueError:
                    found.append(f"{QUEUE_REL}/{qp.name} line {i + 1} is not JSON (ignored)")
        self.template_check(fix)
        if snap is not None:
            pdf_names = {fn for _, _, fns in os.walk(self.cfg.research_dir) for fn in fns if fn.lower().endswith(".pdf")}
            by_key, by_ck = self.notes_index(snap, notes)
            for k, ns in by_key.items():
                if len(ns) > 1:
                    found.append(f"two notes for one Zotero item {k}: " + ", ".join(Path(n.rel).name for n in ns))
                    self.need(f"two notes for one Zotero item: {', '.join(Path(n.rel).name for n in ns)}; keep one and delete the other by hand")
            for k, ns in by_ck.items():
                if len(ns) > 1 and len({n.zkey for n in ns}) > 1:
                    found.append(f"two notes share citekey {k}")
                    self.need(f"two notes share the citekey {k}")
            for n in notes:
                if n.broken:
                    continue
                if n.zkey and not n.g("type"):
                    found.append(f"{n.rel}: has zotero-key but no type (template render error?)")
                    self.need(f"{Path(n.rel).name} has no `type`; ZotFlow's template may have failed to render")
                probs, repaired = persist_problems(n.text)
                if repaired and fix:
                    self.write_rel(n.rel, repaired, n.text, "repair persist markers")
                elif probs:
                    found.append(f"{n.rel}: persist markers: {'; '.join(probs)}")
                    self.need(f"{Path(n.rel).name}: malformed persist markers ({probs[0]}); ZotFlow won't update it")
                orph = orphan_regions(n.text)
                if orph:
                    found.append(f"{n.rel}: orphaned persist regions {orph}")
                    self.need(f"{Path(n.rel).name} has an 'Orphaned persist regions' section ({', '.join(orph)})")
                it = snap.items.get(n.zkey) if n.zkey else None
                if it and it.citekey and Path(n.rel).stem != it.citekey and len(by_key.get(n.zkey, [])) == 1:
                    dest = str(Path(n.rel).parent / f"{it.citekey}.md")
                    found.append(f"{n.rel}: basename is not the citekey {it.citekey}")
                    if fix and not self.abs(dest).exists() and now_ts() - n.mtime > NOTE_QUIET:
                        if self.rename_rel(n.rel, dest, "note renamed to its citekey"):
                            self.event(f"renamed {Path(n.rel).name} to {it.citekey}.md")
                if it and n.g("pdf"):
                    lk = parse_link(str(n.g("pdf")))
                    if lk and lk[0].split("/")[-1] not in pdf_names:
                        found.append(f"{n.rel}: pdf {lk[0]} not found under Research")
            for it in snap.items.values():
                if it.deleted or set(it.collections) & snap.archive:
                    continue
                for c in snap.children.get(it.key, []):
                    cd = c.data
                    if cd.get("itemType") != "attachment" or cd.get("deleted"):
                        continue
                    if cd.get("contentType") != "application/pdf" and not str(cd.get("path", "")).lower().endswith(".pdf"):
                        continue
                    if cd.get("linkMode") == "linked_file" and str(cd.get("path", "")).startswith("attachments:"):
                        fp = self.cfg.research_dir / str(cd["path"])[len("attachments:"):]
                        if not fp.exists():
                            found.append(f"{it.citekey}: linked PDF missing on disk: {fp.relative_to(self.vault)}")
                            self.need(f"{it.citekey}: its linked PDF is missing on disk ({fp.name})")
                    elif cd.get("linkMode") in ("imported_file", "imported_url"):
                        found.append(f"{it.citekey}: stored PDF that ZotMoov never moved")
                        self.need(f"{it.citekey} has a stored PDF that ZotMoov never moved: in Zotero, select it and run ZotMoov's move command")
            for f in cats.categories():
                if f.status == "deleted":
                    found.append(f"tombstone not carried out yet: {f.basename}")
            self.card_doctor(snap, notes, fix, found)
        return found

    def restore_from_history(self, rel: str, current: str) -> None:
        q = STATE_DIR / "quarantine"
        if not self.act(f"quarantine and restore {rel} from Sync history"):
            return
        q.mkdir(parents=True, exist_ok=True)
        (q / f"{dt.datetime.now().strftime('%Y%m%d%H%M%S')}-{Path(rel).name}").write_text(current, encoding="utf-8")
        try:
            versions = self.ob.sync_versions(rel)
        except HubError as e:
            self.need(f"{rel}: frontmatter is broken and Sync history is unavailable ({e})")
            return
        for v in [x for x in versions if not x.get("deleted") and x.get("size")]:
            try:
                content = self.ob.sync_content(v["uid"])
            except HubError:
                continue
            fm, _, broken = parse_fm(content)
            if fm is not None and not broken and content != current:
                try:
                    self.ob.sync_restore_uid(v["uid"], rel)
                    self.event(f"restored {rel} from Sync history; the broken copy is in the quarantine folder")
                except HubError as e:
                    self.need(f"{rel}: restore failed ({e})")
                return
        self.need(f"{rel}: frontmatter is broken and no good version is in Sync history")

    def card_doctor(self, snap: Snapshot, notes: list[Note], fix: bool, found: list[str]) -> None:
        root = LENS_DIR / "runs"
        if not root.is_dir():
            return
        for d in root.iterdir():
            if not d.is_dir():
                continue
            rec = newest_record(d.name)
            if not rec:
                continue
            note, it = self.find_note(snap, d.name)
            if note is None:
                continue
            region = region_get(note.text, "lens") or ""
            line = next((ln for ln in rec.get("card_md", "").splitlines() if ln.startswith("> lens:")), "")
            if line and line in region:
                continue
            age = now_ts() - (parse_iso(rec.get("created")) or 0)
            if age <= CARD_REAPPLY_WINDOW and fix and now_ts() - note.mtime > NOTE_QUIET:
                if self.apply_card(note, rec["card_md"]):
                    self.event(f"re-applied the card for {d.name} from its run record")
            else:
                found.append(f"{d.name}: note lacks the card from its newest run record")

    def apply_card(self, note: Note, card_md: str) -> bool:
        if region_get(note.text, "lens") is None:
            self.need(f"{Path(note.rel).name} has no lens region; open the item in ZotFlow or run a ZotFlow update")
            return False
        new = region_set(note.text, "lens", card_md)
        new = fm_edit(new, {"status": "summarized"})
        return self.write_rel(note.rel, new, note.text, "card")

    def campaign_dois(self) -> set[str]:
        p = self.cfg.campaign_list
        if not p:
            return set()
        t = read_text(p) or ""
        out = set()
        for ln in t.splitlines():
            if ln.startswith("|") and re.search(r"^\|\s*\d+\s*\|", ln):
                m = DOI_RE.search(ln)
                if m:
                    out.add(norm_doi(m.group(1).rstrip("|").strip()))
        return out

    def ezproxy_links(self) -> dict[str, str]:
        p = self.cfg.paper_feed_db
        if not p or not p.exists():
            return {}
        out = {}
        try:
            con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=5)
            for doi, links in con.execute("SELECT p.doi, r.pdf_links FROM recommendations r JOIN papers p ON p.id=r.paper_id WHERE r.pdf_links IS NOT NULL AND p.doi IS NOT NULL"):
                for u in json.loads(links or "[]"):
                    if self.cfg.proxy_prefix and u.startswith(self.cfg.proxy_prefix):
                        out[norm_doi(doi)] = u
            con.close()
        except (sqlite3.Error, ValueError):
            pass
        return out

    def write_needs_pdf(self, snap: Snapshot) -> None:
        notes = scan_notes(self.vault)
        by_key = {n.zkey: n for n in notes if n.zkey}
        camp = self.campaign_dois()
        ez = self.ezproxy_links()
        camp_rows, queue_rows = [], []
        for it in sorted(snap.items.values(), key=lambda i: i.citekey):
            if it.deleted or set(it.collections) & snap.archive or snap.pdf_children(it.key):
                continue
            doi = norm_doi(it.data.get("DOI", ""))
            n = by_key.get(it.key)
            st = str((n.g("status") if n else "") or "")
            label = f"[[{it.citekey}]]" if it.citekey else it.data.get("title", it.key)
            links = []
            if doi:
                links.append(f"[doi.org](https://doi.org/{doi})")
                if doi in ez:
                    links.append(f"[library proxy]({ez[doi]})")
            row = f"- {label}: {norm_ws(it.data.get('title', ''))[:90]}" + (f" · {' · '.join(links)}" if links else "")
            if doi and doi in camp:
                camp_rows.append(row)
            elif st in ("unread", "reading"):
                queue_rows.append(row)
        total = len(camp_rows) + len(queue_rows)
        body = [f"**{total} paper{'s' if total != 1 else ''} need a PDF.** Add one in any of three ways:",
                "- Paper Desk → LIT → Needs PDF → **Add PDF**;",
                "- drag it into Zotero on the desktop or laptop, then press Ctrl+Alt+Z (a ZotFlow sync);",
                f"- drop it into `{INTAKE_REL}/` named `<citekey>.pdf`.", ""]
        if camp_rows:
            body += ["## Campaign papers", *camp_rows, ""]
        if queue_rows:
            body += ["## Reading queue", *queue_rows, ""]
        if self.unmatched_intake:
            body += ["## Couldn't match", *[f"- `{x}` in `{INTAKE_REL}`: rename it to `<citekey>.pdf`" for x in self.unmatched_intake], ""]
        self.write_page(NEEDS_PDF_REL, "needs-pdf", "\n".join(body))

    def write_page(self, rel: str, kind: str, body: str, force_after: float = 0) -> None:
        p = self.abs(rel)
        old = read_text(p)
        if old is not None:
            ofm, obody, _ = parse_fm(old)
            if obody.strip() == body.strip():
                upd = parse_iso((ofm or {}).get("updated"))
                if not force_after or (upd and now_ts() - upd < force_after):
                    return
        text = f"---\ntype: {kind}\ngenerator: zotero-hub\nupdated: {iso()}\n---\n{body.rstrip()}\n"
        self.write_rel(rel, text, old, "rebuilt")

    def write_hub_page(self, snap: Snapshot) -> None:
        old = read_text(self.abs(HUB_PAGE_REL)) or ""
        old_log = []
        if "## Log" in old:
            old_log = [ln for ln in old.split("## Log", 1)[1].splitlines() if ln.startswith("- ")]
        log = ([f"- {e}" for e in reversed(self.events)] + old_log)[:LOG_KEEP]
        lock = self.read_lock() or {}
        cats = Categories(self.vault)
        notes = scan_notes(self.vault)
        managed = self.managed(snap, notes)
        pending = sum(1 for n, _ in managed if n.g("categories-pending"))
        holder = f"{lock.get('label', '?')} holds the lease" + (" (released)" if lock.get("released") else "")
        line1 = f"**Hub:** {holder} · renewed {str(lock.get('renewed', ''))[11:16]}"
        line2 = f"Last run {dt.datetime.now().strftime('%Y-%m-%d %H:%M')} on {self.cfg.label}" + (f" · ⚠ {self.warnings[0]}" if self.warnings else "")
        line3 = f"{len(cats.categories())} categories · {len(managed)} notes · {pending} pending removals · {len(self.held_notes)} held"
        sugg = []
        for e in self.queue_entries():
            if e.get("op") != "suggest":
                continue
            n, it = self.find_note(snap, str(e.get("citekey", "")))
            if n is None:
                continue
            c = cats.find(str(e.get("remove", "")))
            if c is None:
                continue
            V, _ = self.resolve_note_cats(cats, n)
            if V and c.key in V:
                sugg.append(f"- [ ] [[{e.get('citekey')}]]: remove **{c.name}** — {e.get('why', '')} ({str(e.get('time', ''))[:10]})")
        body = [line1, line2, line3, "", "## Needs you", *([f"- [ ] {x}" for x in self.needs] or ["- nothing"]), "",
                "## Suggestions", *(sugg or ["- none"]), "", "## Log", *log]
        stable = [line1, line3, *body[3:]]
        p = self.abs(HUB_PAGE_REL)
        prev_body = parse_fm(old)[1] if old else ""
        prev_stable = prev_body.rstrip("\n").split("\n")
        if prev_stable[:1] + prev_stable[2:] == stable and not self.events:
            upd = parse_iso((parse_fm(old)[0] or {}).get("updated"))
            if upd and now_ts() - upd < 1800:
                return
        text = f"---\ntype: hub-status\ngenerator: zotero-hub\nupdated: {iso()}\n---\n" + "\n".join(body).rstrip() + "\n"
        self.write_rel(HUB_PAGE_REL, text, old if old else None, "rebuilt")

    def notes_pass(self, snap: Snapshot) -> None:
        """Ask ZotFlow for the literature note of each recently added top-level item that has none.

        A ZotFlow sync writes notes only with "Auto-update source notes after sync" on, which stays off, so feed
        papers and Connector saves would otherwise wait for someone to open them in ZotFlow. Items older than
        NOTE_MAKE_WINDOW and items whose note this machine already made are left alone, so a note deleted on
        purpose stays deleted."""
        if not self.holder or not self.template_ok:
            return
        now = now_ts()
        made = dict(self.obs.get("notes_made") or {})
        have = {n.zkey for n in scan_notes(self.vault) if n.zkey}
        want = []
        for it in snap.items.values():
            if not it.is_regular or it.deleted or it.data.get("parentItem") or it.key in have or it.key in made:
                continue
            age = now - (parse_iso(it.data.get("dateAdded")) or 0)
            # wait out a new item's settle time, and for its citekey (the note is named by it) for up to an hour
            if age > NOTE_MAKE_WINDOW or age < NOTE_MAKE_SETTLE or (not it.citekey and age < 3600):
                continue
            want.append(it)
        if not want:
            return
        if len(want) > NOTE_MAKE_MAX:
            self.need(f"{len(want)} recently added Zotero items have no literature note. That many looks like a scan "
                      "problem, so none were made; `zotero-hub zotflow-sync --wait --note <citekey>` makes one")
            return
        if not self.ob.available():
            return
        tmpl = self.ob.zotflow_note_template()
        if tmpl is None:
            return
        if not tmpl.startswith(LIT + "/"):
            # e.g. a machine whose ZotFlow settings point elsewhere: its notes would land outside LIT
            self.need(f"ZotFlow on {self.cfg.label} writes notes to `{tmpl}`, not `{LIT}/`, so no notes were made; "
                      f"let Obsidian Sync deliver its settings, or set ZotFlow's library source note path template to `{LIT}/{{{{citationKey | default: key}}}}`")
            return
        v = self.ob.zotflow_version()
        if v is None:
            return
        ready = [it for it in want if v >= it.version]
        if len(ready) < len(want):
            self.zotero_changed = True  # ZotFlow hasn't seen these yet: zotflow_trigger syncs it now, the next run makes them
        asked = []
        for it in sorted(ready, key=lambda i: i.data.get("dateAdded", "")):
            if not self.act(f"ask ZotFlow for the literature note of {it.citekey or it.key}"):
                continue
            try:
                self.ob.zotflow_open_note(it.key)
            except HubError as e:
                self.warnings.append(f"ZotFlow note for {it.citekey or it.key} failed: {e}")
                break
            asked.append(it)
        if asked:
            have = {n.zkey for n in scan_notes(self.vault) if n.zkey}
            for it in asked:
                if it.key in have:
                    made[it.key] = iso()
                    self.event(f"{it.citekey or it.key}: literature note made by ZotFlow")
                else:
                    self.warnings.append(f"ZotFlow made no note for {it.citekey or it.key}; tried again next run")
        self.obs.set("notes_made", {k: t for k, t in made.items() if now - (parse_iso(t) or now) < 2 * NOTE_MAKE_WINDOW})

    def zotflow_trigger(self, force: bool = False) -> None:
        lock = self.read_lock() or {}
        last = parse_iso(lock.get("zotflow_synced")) or 0
        due = force or self.zotero_changed or now_ts() - last >= ZOTFLOW_EVERY
        if not due and self.snap is not None:
            # changes made in Zotero desktop (ZotMoov renaming a linked PDF) would otherwise wait ZOTFLOW_EVERY,
            # and until then ZotFlow's reader opens the old path and stays blank
            v = self.ob.zotflow_version()
            due = v is not None and v < self.snap.version
        if not due:
            return
        if not self.template_ok:
            self.warnings.append("ZotFlow sync held: the template check failed")
            return
        if self.act("trigger zotflow:sync-all-libraries"):
            try:
                self.ob.zotflow_sync()
            except HubError as e:
                self.warnings.append(f"ZotFlow trigger failed: {e}")
                return
            if self.holder and lock.get("machine_id") == self.mid:
                lock["zotflow_synced"] = iso()
                self.write_lock(lock)

    def sync(self, only_ck: str | None = None) -> int:
        if not self.flock.acquire(90):
            print("another zotero-hub run holds the lock; skipping")
            return 0
        t0 = now_ts()
        try:
            try:
                self.snap = self.api.snapshot()
            except HubError as e:
                self.warnings.append(str(e))
            findings = self.doctor(self.snap, fix=False)
            if self.dry:
                self.holder = self.can_write = True
            else:
                self.lease()
            if self.can_write and self.snap is not None:
                if not self.dry:
                    self.needs = []
                    self.doctor(self.snap, fix=True)
                self.categories_pass(self.snap)
                self.memberships_pass(self.snap, only_ck)
                self.intake_pass(self.snap)
                self.lens_hash_pass()
                self.notes_pass(self.snap)
                self.zotflow_trigger()
                self.write_needs_pdf(self.snap)
                self.write_hub_page(self.snap)
            self.obs.set("last_run", {"at": iso(), "holder": self.holder, "can_write": self.can_write,
                                      "status": self.status, "warnings": self.warnings[:10], "needs": self.needs[:20],
                                      "findings": findings[:20], "seconds": round(now_ts() - t0, 1)})
            log_line(f"{'dry-run ' if self.dry else ''}sync done holder={self.holder} write={self.can_write} events={len(self.events)} warnings={self.warnings[:3]}")
            return 0
        finally:
            if not self.dry:
                self.obs.save()
            self.flock.release()


def load_snapshot_readonly(hub: HubOps) -> tuple[Snapshot | None, str]:
    try:
        return hub.api.snapshot(), "zotero"
    except HubError:
        try:
            c = json.loads((CACHE_DIR / "snapshot.json").read_text())
            return Snapshot(int(c["version"]), c["collections"], c["items"], hub.cfg.archive_key), "cache"
        except (OSError, ValueError, KeyError):
            return None, "none"


def categories_json(hub: HubOps, members: int = 0, snap: Snapshot | None = None, source: str = "zotero", root: Path | None = None) -> dict:
    cats = Categories(root or hub.vault) if root is None else Categories(root, ".")
    out = []
    for f in cats.categories():
        par, ok = cats.parent_of(f)
        mem = [i for i in snap.items.values() if f.key and f.key in i.collections and not i.deleted] if snap else []
        try:
            ch = chain_for(cats, f)
            chain_rows = [r["label"] for r in ch["rows"]]
        except HubError:
            chain_rows = []
        out.append({"name": f.name, "basename": f.basename, "link": f.link(), "key": f.key, "status": f.status,
                    "created_by": str(f.g("created_by", "")), "parent": par.name if par else "",
                    "parent_key": par.key if par else "", "depth": cats.depth(f),
                    "classify_when": norm_text(f.secs.get("classify when", "")),
                    "rows": [r[0] for r in ask_rows(f.secs.get("ask", ""))], "chain_rows": chain_rows,
                    "lens_hash": str(f.g("lens_hash", "")), "members": len(mem),
                    "member_titles": [norm_ws(i.data.get("title", ""))[:120] for i in sorted(mem, key=lambda i: i.data.get("dateAdded", ""), reverse=True)[:members]]})
    out.sort(key=lambda c: (c["depth"], c["name"].lower()))
    return {"categories": out, "source": source, "version": snap.version if snap else None,
            "archive": "the archive collection is never used"}


def cmd_categories(hub: HubOps, a) -> int:
    snap, source = load_snapshot_readonly(hub)
    d = categories_json(hub, a.members, snap, source)
    if a.json:
        print(json.dumps(d, ensure_ascii=False, indent=1))
        return 0
    by_parent: dict[str, list[dict]] = {}
    for c in d["categories"]:
        by_parent.setdefault(c["parent"], []).append(c)

    def show(parent: str, depth: int) -> None:
        for c in by_parent.get(parent, []):
            flag = "" if c["status"] == "active" else f" [{c['status']}]"
            print(f"{'  ' * depth}- {c['name']}{flag} ({c['key'] or 'no collection yet'}, {c['members']} papers)")
            for t in c["member_titles"]:
                print(f"{'  ' * depth}    · {t}")
            show(c["name"], depth + 1)
    show("", 0)
    return 0


def cmd_status(hub: HubOps, a) -> int:
    lock = hub.read_lock() or {}
    lr = hub.obs.get("last_run") or {}
    t = now_ts()
    d = {"holder": {k: lock.get(k) for k in ("label", "machine_id", "renewed", "expires", "released", "zotflow_synced")},
         "this_machine": {"label": hub.cfg.label, "machine_id": hub.mid, "initialized": hub.cfg.initialized,
                          "holds_lease": bool(lock.get("machine_id") == hub.mid and not lock.get("released") and (parse_iso(lock.get("expires")) or 0) > t)},
         "last_run": lr, "warnings": lr.get("warnings", []), "needs": lr.get("needs", []),
         "suggestions": [e for e in hub.queue_entries() if e.get("op") == "suggest"][-20:]}
    page = read_text(hub.abs(HUB_PAGE_REL)) or ""
    m = re.search(r"## Needs you\n(.*?)\n## ", page, re.S)
    if m:
        d["hub_page_needs"] = [ln[6:] for ln in m.group(1).splitlines() if ln.startswith("- [ ] ")]
    if a.json:
        print(json.dumps(d, ensure_ascii=False, indent=1))
        return 0
    h = d["holder"]
    print(f"holder: {h.get('label') or 'none'}{' (released)' if h.get('released') else ''}, renewed {h.get('renewed')}, expires {h.get('expires')}")
    print(f"this machine: {hub.cfg.label} ({'holds the lease' if d['this_machine']['holds_lease'] else 'not holder'}){'' if hub.cfg.initialized else ', not initialized'}")
    print(f"last run: {lr.get('at')} ({lr.get('seconds')} s), writing: {lr.get('can_write')}")
    for w in d["warnings"]:
        print(f"warning: {w}")
    for n in d.get("hub_page_needs", []):
        print(f"needs you: {n}")
    return 0


def cmd_lease(hub: HubOps, a) -> int:
    if a.action == "status":
        lock = hub.read_lock()
        print(json.dumps(lock, indent=1) if lock else "no hub.lock (or unreadable)")
        ok, why = hub.eligibility()
        print(f"this machine ({hub.cfg.label}): {'eligible' if ok else 'not eligible: ' + why}; sync status {hub.status}")
        return 0
    if not hub.flock.acquire(120):
        print("busy: another zotero-hub run holds the lock")
        return 1
    try:
        hub.snap = hub.api.snapshot()
        if a.action == "takeover":
            hub.lease(init=a.init, force_takeover=True)
            print("holder" if hub.holder else "not taken: " + "; ".join(hub.warnings or ["not eligible"]))
            return 0 if hub.holder else 1
        if a.action == "release":
            lock = hub.read_lock()
            if lock and lock.get("machine_id") == hub.mid and not lock.get("released"):
                hub.release(lock, "released by hand")
                print("released")
                return 0
            print("this machine does not hold the lease")
            return 1
        if a.action == "request":
            ok, why = hub.eligibility()
            if not ok:
                print(f"not eligible: {why}")
                return 1
            hub.append_queue({"op": "handover"})
            print("handover requested; the holder releases at its next run")
            return 0
    finally:
        hub.obs.save()
        hub.flock.release()
    return 1


def holds_lease(hub: HubOps) -> bool:
    lock = hub.read_lock() or {}
    return bool(lock.get("machine_id") == hub.mid and not lock.get("released") and (parse_iso(lock.get("expires")) or 0) > now_ts())


def vault_basenames(vault: Path) -> set[str]:
    out = set()
    for dirpath, dirnames, filenames in os.walk(vault):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for fn in filenames:
            if fn.endswith(".md"):
                out.add(fn[:-3].lower())
    return out


def cmd_new_category(hub: HubOps, a) -> int:
    name = norm_ws(a.name)
    if not name or any(c in name for c in BAD_CHARS) or words(name) > 4:
        print(json.dumps({"error": "a name is 1-4 words without * \" \\ / < > : | ? # ^ [ ]"}))
        return 2
    if not hub.flock.acquire(120):
        print(json.dumps({"error": "busy"}))
        return 1
    try:
        cats = Categories(hub.vault)
        parent = None
        if a.parent:
            parent = cats.find(a.parent)
            if parent is None:
                print(json.dumps({"error": f"no category named {a.parent!r}"}))
                return 2
            if parent.key == hub.cfg.archive_key or "archive" in parent.name.lower():
                print(json.dumps({"error": "the archive collection is never used"}))
                return 2
            if cats.depth(parent) + 1 > MAX_DEPTH:
                print(json.dumps({"error": f"depth would exceed {MAX_DEPTH}"}))
                return 2
        base = sanitize_basename(name)
        for c in cats.categories():
            r = max(difflib.SequenceMatcher(None, name.lower(), c.name.lower()).ratio(),
                    difflib.SequenceMatcher(None, base.lower(), c.basename.lower()).ratio())
            if r >= 0.85:
                print(json.dumps({"reused": c.name, "link": c.link(), "ratio": round(r, 2)}))
                return 0
        if base.lower() in {c.basename.lower() for c in cats.files} | {k.lower() for k in cats.special}:
            print(json.dumps({"error": f"{base}.md already exists in _Categories"}))
            return 2
        if base.lower() in vault_basenames(hub.vault):
            print(json.dumps({"error": f"a note named {base}.md already exists elsewhere in the vault"}))
            return 2
        status = a.status or ("proposed" if a.created_by == "classifier" else "active")
        fm = {"type": "category", "name": name, "parent": parent.link() if parent else "", "status": status,
              "created_by": a.created_by, "zotero_key": "", "lens_hash": ""}
        cw = norm_ws(a.classify_when) or "(describe when a paper belongs here)"
        body = (f"# {name}\n\n## Classify when\n{cw}\n\n## Ask\n\n## Answer rules\n\n## Lessons\n\n## Changelog\n"
                f"- {dt.date.today().isoformat()} created by {a.created_by}\n")
        text = "---\n" + "\n".join(x for k, v in fm.items() for x in _yaml_block(k, v)) + "\n---\n" + body
        rel = f"{CATS}/{base}.md"
        try:
            fd = os.open(hub.abs(rel), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            print(json.dumps({"error": f"{base}.md already exists"}))
            return 2
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        result = {"created": base, "link": cat_link(base, name), "status": status, "key": ""}
        if holds_lease(hub) and (status == "active" or a.created_by == "classifier") and (not parent or parent.key):
            try:
                key = hub.api.create_collection(name, parent.key if parent else "")
                t = read_text(hub.abs(rel))
                new = fm_edit(t, {"zotero_key": key, **hub.bases_for(name, parent.key if parent else "", base)})
                atomic_write(hub.abs(rel), new, expect=t.encode(), check_expect=True)
                result["key"] = key
                hub.zotero_changed = True
            except HubError as e:
                result["note"] = f"collection will be made by the next hub run ({e})"
        print(json.dumps(result, ensure_ascii=False))
        return 0
    finally:
        hub.obs.save()
        hub.flock.release()


def cmd_assign(hub: HubOps, a) -> int:
    if not hub.flock.acquire(120):
        print("busy: another zotero-hub run holds the lock")
        return 1
    try:
        snap = hub.api.snapshot()
        hub.snap = snap
        note, it = hub.find_note(snap, a.citekey)
        if note is None or it is None:
            print(f"no note for {a.citekey} (ZotFlow may not have made it yet)")
            return 2
        cats = Categories(hub.vault)
        add = []
        for ref in a.categories:
            c = cats.find(ref)
            if c is None:
                print(f"unknown category {ref!r}")
                return 2
            if c.status in ("deleted", "trashed", "gone"):
                print(f"category {c.name!r} is {c.status}")
                return 2
            add.append(c)
        V, bad = hub.resolve_note_cats(cats, note)
        cur = list(V or [])
        cur_links = [str(x) for x in as_list(note.g("categories")) if x]
        new_cats = [c for c in add if not c.key or c.key not in cur]
        if not new_cats:
            print(f"{a.citekey}: already in {', '.join(c.name for c in add)}")
            return 0
        both = holds_lease(hub) and all(c.key for c in new_cats)
        added_keys = []
        if both:
            want = [c.key for c in new_cats if c.key not in it.collections]
            if want:
                try:
                    hub.api.patch_item(it.key, it.version, {"collections": it.collections + want})
                except ZHttp as e:
                    if e.status != 412:
                        raise
                    fresh = hub.api.get_item(it.key)
                    cols = fresh["data"].get("collections") or []
                    hub.api.patch_item(it.key, fresh["version"], {"collections": cols + [k for k in want if k not in cols]})
                hub.zotero_changed = True
            added_keys = [c.key for c in new_cats]
        links = cur_links + [c.link() for c in new_cats]
        upd = {"categories": links}
        if both and "categories-synced" in (note.fm or {}):
            upd["categories-synced"] = sorted(set(str(x) for x in as_list(note.g("categories-synced")) if x) | set(added_keys))
        new = fm_edit(note.text, upd)
        if not atomic_write(note.path, new, expect=note.text.encode(), check_expect=True):
            print(f"{a.citekey}: the note changed underneath; try again")
            return 1
        if read_text(note.path) != new:
            print(f"{a.citekey}: write did not verify")
            return 1
        if both and hub.zotero_changed and hub.ob.available() and hub.template_ok:
            with contextlib.suppress(HubError, subprocess.TimeoutExpired):
                hub.ob.zotflow_sync()
        print(f"{a.citekey}: added {', '.join(c.name for c in new_cats)}" + ("" if both else " (note only; the hub syncs Zotero)"))
        return 0
    finally:
        hub.obs.save()
        hub.flock.release()


def cmd_suggest(hub: HubOps, a) -> int:
    hub.append_queue({"op": "suggest", "citekey": a.citekey, "remove": a.remove, "why": norm_ws(a.why)[:200]})
    print(f"suggested removing {a.remove!r} from {a.citekey}")
    return 0


def find_category(cats: Categories, ref: str) -> CatFile:
    c = cats.find(ref)
    if c is None:
        raise HubError(f"no category {ref!r}")
    return c


def cmd_lens_chain(hub: HubOps, a) -> int:
    cats = Categories(Path(a.root), ".") if a.root else Categories(hub.vault)
    try:
        ch = chain_for(cats, find_category(cats, a.category))
    except HubError as e:
        print(json.dumps({"error": str(e)}) if a.json else f"error: {e}")
        return 2
    if a.json:
        print(json.dumps(ch, ensure_ascii=False, indent=1))
    else:
        print(ch["text"])
        print(f"hash {ch['hash']} · {len(ch['rows'])} rows · {ch['words']} words")
    return 0


def load_json_arg(s: str):
    p = Path(s)
    if p.exists():
        return json.loads(p.read_text())
    return json.loads(s)


def cmd_card(hub: HubOps, a) -> int:
    if a.action == "check":
        cats = Categories(Path(a.root), ".") if a.root else Categories(hub.vault)
        ch = chain_for(cats, find_category(cats, a.category))
        try:
            card = load_json_arg(a.json_file)
        except ValueError as e:
            print(f"FAIL: not JSON ({e})")
            return 1
        errs = check_card(card, ch["rows"])
        if errs:
            print("FAIL: " + "; ".join(errs))
            return 1
        print(f"OK: {len(ch['rows'])} rows, {words(card['tldr']) + sum(words(r['answer']) for r in card['rows'])} words")
        return 0
    if a.action == "reapply":
        snap, _ = load_snapshot_readonly(hub)
        rec = newest_record(a.citekey)
        if not rec:
            print(f"no real run record for {a.citekey}")
            return 2
        note, it = hub.find_note(snap, a.citekey)
        if note is None:
            print(f"no note for {a.citekey}")
            return 2
        if not hub.flock.acquire(120):
            print("busy")
            return 1
        try:
            ok = hub.apply_card(note, rec["card_md"])
        finally:
            hub.flock.release()
        print(f"{a.citekey}: card re-applied from {Path(rec['_path']).name}" if ok else f"{a.citekey}: not written")
        return 0 if ok else 1
    snap, _ = load_snapshot_readonly(hub)
    if snap is None:
        print("Zotero data unavailable")
        return 2
    note, it = hub.find_note(snap, a.citekey)
    if a.action == "record" and getattr(a, "classify_only", False):
        return record_classification(hub, a, snap, it)
    if not a.json_file or not a.category:
        print("card record/write need a card JSON file and --category")
        return 2
    lens_root = Path(a.lens_root) if getattr(a, "lens_root", None) else None
    cats = Categories(lens_root, ".") if lens_root else Categories(hub.vault)
    cat = find_category(cats, a.category)
    ch = chain_for(cats, cat)
    card = load_json_arg(a.json_file)
    errs = check_card(card, ch["rows"])
    if errs:
        print("FAIL: " + "; ".join(errs))
        return 1
    live_cats = Categories(hub.vault)
    vcat = live_cats.find(a.category) or cat
    pdf_file = ""
    if note is not None:
        lk = parse_link(str(note.g("pdf") or ""))
        pdf_file = lk[0] if lk else ""
    if not pdf_file and it is not None:
        v = hub.pdf_value(snap, it.key)
        pdf_file = parse_link(v)[0] if parse_link(v) else ""
    model = a.model or card.get("model") or "opus"
    md = render_card(card, ch["rows"], pdf_file, vcat.link(), ch["hash"], model, dt.date.today().isoformat())
    text_path = Path(a.text) if a.text else LENS_DIR / "text" / f"{a.citekey}.txt"
    try:
        text_sha8 = sha8(text_path.read_bytes())
    except OSError:
        text_sha8 = ""
    try:
        classifier = load_json_arg(a.classifier_json) if a.classifier_json else None
    except (ValueError, OSError):
        classifier = None
    reader_sha8 = ""
    if a.reader_file:
        try:
            reader_sha8 = sha8(Path(a.reader_file).read_bytes())
        except OSError:
            reader_sha8 = ""
    mode = "real" if a.action == "write" else a.mode
    rec = {"citekey": a.citekey, "doi": (it.data.get("DOI", "") if it else ""), "mode": mode,
           "lens_root": str(lens_root or (hub.vault / CATS)), "text_path": str(text_path), "text_sha8": text_sha8,
           "classifier": classifier, "primary": cat.name,
           "categories_json": categories_json(hub, 5, snap)["categories"],
           "chain": {"hash": ch["hash"], "text": ch["text"], "rows": ch["rows"], "files": ch["files"]},
           "card": card, "card_md": md, "model": model, "reader_file": a.reader_file or "", "reader_sha8": reader_sha8,
           "kind": "card", "created": iso()}
    rp = write_record(a.citekey, rec)
    if getattr(a, "out", None):
        Path(a.out).parent.mkdir(parents=True, exist_ok=True)
        atomic_write(Path(a.out), md + "\n")
    if a.action == "record":
        print(str(rp))
        return 0
    if note is None:
        print(f"record saved ({rp.name}) but no note for {a.citekey}")
        return 2
    if not hub.flock.acquire(120):
        print("busy")
        return 1
    try:
        fresh = scan_notes(hub.vault)
        note = next((n for n in fresh if n.zkey == note.zkey), note)
        ok = hub.apply_card(note, md)
    finally:
        hub.flock.release()
    if not ok:
        print(f"record saved ({rp.name}) but the note write did not go through; the doctor re-applies it within the hour")
        return 1
    print(f"{a.citekey}: card written ({cat.name}, {ch['hash']}); record {rp.name}")
    return 0


def write_record(citekey: str, rec: dict) -> Path:
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    d = runs_dir(citekey)
    d.mkdir(parents=True, exist_ok=True)
    rp = d / f"{stamp}.json"
    tmp = d / f".{stamp}.json.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(fd, "w") as fh:
        json.dump(rec, fh, ensure_ascii=False, indent=1)
        fh.flush()
        os.fsync(fh.fileno())
    os.link(tmp, rp)
    os.unlink(tmp)
    json.loads(rp.read_text())
    return rp


def record_classification(hub: HubOps, a, snap: Snapshot, it: Item | None) -> int:
    if not a.classifier_json:
        print("--classify-only needs --classifier-json")
        return 2
    try:
        classifier = load_json_arg(a.classifier_json)
    except (ValueError, OSError) as e:
        print(f"FAIL: classifier JSON unreadable ({e})")
        return 1
    if not isinstance(classifier, dict) or not classifier.get("primary"):
        print("FAIL: classifier JSON has no primary")
        return 1
    text_path = Path(a.text) if a.text else LENS_DIR / "text" / f"{a.citekey}.txt"
    try:
        text_sha8 = sha8(text_path.read_bytes())
    except OSError:
        text_sha8 = ""
    reader_sha8 = ""
    if a.reader_file:
        try:
            reader_sha8 = sha8(Path(a.reader_file).read_bytes())
        except OSError:
            pass
    rec = {"citekey": a.citekey, "doi": (it.data.get("DOI", "") if it else ""), "mode": "dry", "kind": "classify",
           "lens_root": str(Path(a.lens_root) if a.lens_root else hub.vault / CATS), "text_path": str(text_path),
           "text_sha8": text_sha8, "classifier": classifier, "primary": classifier.get("primary"),
           "categories_json": categories_json(hub, 5, snap)["categories"], "chain": None, "card": None, "card_md": "",
           "model": a.model or "", "classifier_file": a.reader_file or "", "classifier_sha8": reader_sha8, "created": iso()}
    rp = write_record(a.citekey, rec)
    if a.out:
        atomic_write(Path(a.out), json.dumps(classifier, ensure_ascii=False, indent=1) + "\n")
    print(str(rp))
    return 0


def lint_file(hub: HubOps, path: Path, cats: Categories | None = None) -> list[str]:
    errs = []
    t = read_text(path)
    if t is None:
        return [f"{path}: unreadable"]
    fm, body, broken = parse_fm(t)
    if broken:
        return [f"{path.name}: frontmatter does not parse"]
    fm = fm or {}
    sec = sections(body)
    typ = str(fm.get("type", ""))

    def lessons_ok(text: str, who: str) -> None:
        b = lesson_bullets(text)
        if len(b) > LESSONS_MAX:
            errs.append(f"{who}: {len(b)} lessons (max {LESSONS_MAX})")
        for x in b:
            if words(x) > LESSON_WORDS:
                errs.append(f"{who}: a lesson has {words(x)} words (max {LESSON_WORDS})")
    if typ == "category":
        for s in ("classify when", "ask", "answer rules", "lessons", "changelog"):
            if s not in sec:
                errs.append(f"{path.name}: missing section '{s}'")
        ar = norm_text(sec.get("answer rules", ""))
        if words(ar) > ANSWER_RULES_MAX:
            errs.append(f"{path.name}: Answer rules have {words(ar)} words (max {ANSWER_RULES_MAX})")
        lessons_ok(sec.get("lessons", ""), path.name)
        for ln in sec.get("ask", "").split("\n"):
            if ln.strip() and re.match(r"^\s*\d+[.)]", ln) and not ROW_RE.match(ln):
                errs.append(f"{path.name}: Ask row not in the form '1. **Label**: question': {ln.strip()[:60]}")
        cats = cats or Categories(hub.vault)
        me = next((c for c in cats.categories() if c.path.resolve() == path.resolve()), None)
        if me is not None:
            if cats.ancestors(me) is None:
                errs.append(f"{path.name}: parent link does not resolve or forms a cycle")
            elif cats.depth(me) > MAX_DEPTH:
                errs.append(f"{path.name}: deeper than {MAX_DEPTH} levels")
            else:
                try:
                    ch = chain_for(cats, me)
                    if len(ch["rows"]) > CHAIN_ROWS_MAX:
                        errs.append(f"{path.name}: chain has {len(ch['rows'])} rows (max {CHAIN_ROWS_MAX})")
                    if ch["words"] > CHAIN_WORDS_MAX:
                        errs.append(f"{path.name}: chain has {ch['words']} words (max {CHAIN_WORDS_MAX})")
                except HubError as e:
                    errs.append(f"{path.name}: {e}")
    elif typ == "lens-base":
        for s in ("card format", "default rows", "last row", "rules", "lessons", "changelog"):
            if s not in sec:
                errs.append(f"{path.name}: missing section '{s}'")
        lessons_ok(sec.get("lessons", ""), path.name)
        cats = cats or Categories(hub.vault)
        for c in cats.categories():
            try:
                ch = chain_for(cats, c)
                if len(ch["rows"]) > CHAIN_ROWS_MAX or ch["words"] > CHAIN_WORDS_MAX:
                    errs.append(f"{path.name}: makes the chain of {c.name} exceed a cap")
            except HubError:
                pass
    elif typ == "lens-classifier":
        for s in ("how to classify", "output", "lessons", "changelog"):
            if s not in sec:
                errs.append(f"{path.name}: missing section '{s}'")
        lessons_ok(sec.get("lessons", ""), path.name)
    elif fm.get("name") and (fm.get("model") or "agents" in path.parts):
        if words(body) > PROMPT_WORDS_MAX:
            errs.append(f"{path.name}: prompt has {words(body)} words (max {PROMPT_WORDS_MAX})")
    else:
        errs.append(f"{path.name}: not a lens file (type is {typ!r})")
    return errs


def resolve_item(snap: Snapshot, ref: str) -> Item | None:
    ref = ref.strip()
    it = snap.by_citekey(ref)
    if it:
        return it
    d = norm_doi(ref)
    arx = re.sub(r"^(arxiv:\s*|https?://arxiv\.org/(abs|pdf)/|10\.48550/arxiv\.)", "", ref.strip(), flags=re.I).strip()
    arx = re.sub(r"v\d+$", "", arx)
    live = [i for i in snap.items.values() if not i.deleted]
    if d.startswith("10."):
        hits = [i for i in live if norm_doi(i.data.get("DOI", "")) == d]
        if hits:
            return hits[0]
    if re.fullmatch(r"\d{4}\.\d{4,5}", arx):
        hits = [i for i in live if item_matches_ids(i, set(), {arx})]
        if hits:
            return hits[0]
    t = norm_title(ref)
    if len(t) >= 6:
        hits = [i for i in live if t in norm_title(i.data.get("title", ""))]
        if len(hits) == 1:
            return hits[0]
    return None


def cmd_resolve(hub: HubOps, a) -> int:
    snap, source = load_snapshot_readonly(hub)
    if snap is None:
        print(json.dumps({"error": "Zotero data unavailable (no network and no cache)"}))
        return 2
    refs = a.ref if isinstance(a.ref, list) else [a.ref]
    all_notes = scan_notes(hub.vault)
    cats = Categories(hub.vault)
    outs = [resolve_one(hub, snap, source, r, all_notes, cats) for r in refs]
    if len(refs) == 1:
        print(json.dumps(outs[0], ensure_ascii=False, indent=1 if a.json else None))
        return 2 if "error" in outs[0] else 0
    print(json.dumps(outs, ensure_ascii=False, indent=1 if a.json else None))
    return 0


def resolve_one(hub: HubOps, snap: Snapshot, source: str, ref: str, all_notes: list[Note], cats: Categories) -> dict:
    it = resolve_item(snap, ref)
    if it is None:
        return {"ref": ref, "error": f"no Zotero item matches {ref!r}"}
    notes = [n for n in all_notes if n.zkey == it.key]
    note = notes[0] if len(notes) == 1 else None
    ck = it.citekey or it.key
    pdf = ""
    for c in snap.pdf_children(it.key):
        pth = str(c.data.get("path", ""))
        if c.data.get("linkMode") == "linked_file" and pth.startswith("attachments:"):
            cand = hub.cfg.research_dir / pth[len("attachments:"):]
            if cand.exists():
                pdf = str(cand)
                break
    text = LENS_DIR / "text" / f"{ck}.txt"
    rec = newest_record(ck)
    info = {"path": str(text), "exists": text.exists(), "sha8": "", "record_sha8": (rec or {}).get("text_sha8", ""), "fresh": False, "pages": 0}
    if text.exists():
        raw = text.read_bytes()
        info["sha8"] = sha8(raw)
        info["pages"] = raw.count(b"\f")
        newer_pdf = bool(pdf) and Path(pdf).stat().st_mtime > text.stat().st_mtime
        info["fresh"] = bool(raw.strip()) and not newer_pdf and info["record_sha8"] in ("", info["sha8"])
    names = []
    if note is not None:
        for v in as_list(note.g("categories")):
            c = cats.find(str(v)) if v else None
            if c:
                names.append(c.name)
    return {"ref": ref, "citekey": ck, "item_key": it.key, "title": it.data.get("title", ""), "doi": it.data.get("DOI", ""),
           "note": note.rel if note else f"{LIT}/{ck}.md", "note_exists": note is not None,
           "duplicate_notes": [n.rel for n in notes] if len(notes) > 1 else [],
           "pdf": pdf, "pdf_file": Path(pdf).name if pdf else "", "categories": names,
           "status": str(note.g("status", "")) if note else "", "archive": bool(set(it.collections) & snap.archive),
           "text": info, "source": source}


def cmd_lint(hub: HubOps, a) -> int:
    cats = Categories(hub.vault)
    paths = [Path(p) for p in a.files] if a.files else [c.path for c in cats.categories()] + [c.path for k, c in cats.special.items() if k in ("_Base", "_Classifier")]
    errs = []
    for p in paths:
        errs += lint_file(hub, p if p.is_absolute() else Path.cwd() / p, cats)
    for e in errs:
        print(e)
    if not errs:
        print(f"lint OK ({len(paths)} file{'s' if len(paths) != 1 else ''})")
    return 1 if errs else 0


def cmd_zotflow_sync(hub: HubOps, a) -> int:
    hub.template_check(fix=False)
    if not hub.template_ok:
        print("held: the ZotFlow template does not match the pinned copy")
        return 1
    if not hub.ob.available():
        print("Obsidian is not running with the vault open; ZotFlow needs desktop Obsidian open")
        return 1
    want_key = None
    if a.note:
        snap, _ = load_snapshot_readonly(hub)
        it = snap.by_citekey(a.note) if snap else None
        want_key = it.key if it else None
        if want_key and any(n.zkey == want_key for n in scan_notes(hub.vault)):
            print(f"note for {a.note} exists")
            return 0
    hub.ob.zotflow_sync()
    if holds_lease(hub) and hub.flock.acquire(30):
        try:
            lock = hub.read_lock()
            if lock and lock.get("machine_id") == hub.mid:
                lock["zotflow_synced"] = iso()
                hub.write_lock(lock)
        finally:
            hub.flock.release()
    if not a.wait:
        print("ZotFlow sync started")
        return 0
    deadline = time.monotonic() + 120
    opened = False
    while time.monotonic() < deadline:
        time.sleep(5)
        if want_key:
            hit = [n for n in scan_notes(hub.vault) if n.zkey == want_key]
            if hit:
                print(f"note ready: {hit[0].rel}")
                return 0
            # a sync writes notes only with ZotFlow's "Auto-update source notes after sync" on (it is off),
            # so once ZotFlow has the item, ask it for this one note
            v = None if opened else hub.ob.zotflow_version()
            if v is not None and v >= it.version:
                tmpl = hub.ob.zotflow_note_template() or ""
                if not tmpl.startswith(LIT + "/"):
                    print(f"ZotFlow here writes notes to `{tmpl}`, not `{LIT}/`; fix its library source note path template first")
                    return 1
                try:
                    hub.ob.zotflow_open_note(want_key)
                except HubError as e:
                    print(e)
                    return 1
                opened = True
        elif not a.note:
            v = hub.ob.zotflow_version()
            try:
                st, _, h = hub.api.req("GET", f"{hub.api.prefix}/items/top?format=versions&limit=1")
                server = int(h["Last-Modified-Version"])
            except HubError:
                server = None
            if v is not None and server is not None and v >= server:
                print(f"ZotFlow is at library version {v}")
                return 0
    if a.note and not want_key:
        print(f"{a.note} is not in the hub's Zotero snapshot yet; run this again after the next hub run (2 min)")
        return 1
    if a.note:
        print(f"Note not created yet for {a.note}; ZotFlow has not caught up with Zotero within 2 min")
        return 1
    print("ZotFlow sync started; it has not caught up within 2 min")
    return 1


def cmd_intake(hub: HubOps, a) -> int:
    if not holds_lease(hub):
        print("not the hub holder; the holder processes the intake folder")
        return 0
    if not hub.flock.acquire(120):
        print("busy")
        return 1
    try:
        hub.holder = hub.can_write = True
        snap = hub.api.snapshot()
        hub.snap = snap
        hub.intake_pass(snap, now_flag=a.now)
        if hub.zotero_changed and hub.ob.available():
            hub.zotflow_trigger(force=True)
        for e in hub.events:
            print(e)
        if hub.unmatched_intake:
            print("couldn't match: " + ", ".join(hub.unmatched_intake))
        for w in hub.warnings:
            print("warning: " + w)
        return 0
    finally:
        hub.obs.save()
        hub.flock.release()


def cmd_doctor(hub: HubOps, a) -> int:
    if a.fix and not holds_lease(hub):
        print("only the hub holder fixes; reporting instead")
        a.fix = False
    if not hub.flock.acquire(120):
        print("busy")
        return 1
    try:
        snap, _ = load_snapshot_readonly(hub)
        found = hub.doctor(snap, fix=a.fix)
        for f in found:
            print(f)
        for e in hub.events:
            print("fixed: " + e)
        if not found:
            print("doctor: nothing to fix")
        return 0
    finally:
        hub.obs.save()
        hub.flock.release()


def cmd_sync(hub: HubOps, a) -> int:
    rc = hub.sync(a.note)
    if hub.dry:
        print(f"dry run: {len(hub.plan)} writes")
        for p in hub.plan:
            print("  " + p)
    for w in hub.warnings:
        print("warning: " + w)
    for e in hub.events:
        print("event: " + e)
    return rc


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="zotero-hub", description="Zotero collections <-> category files, memberships, PDF intake and ZotFlow triggers")
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("sync")
    p.add_argument("--note")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--allow-deletes", action="store_true")
    p = sp.add_parser("doctor")
    p.add_argument("--fix", action="store_true")
    p = sp.add_parser("status")
    p.add_argument("--json", action="store_true")
    p = sp.add_parser("lease")
    p.add_argument("action", choices=["status", "takeover", "release", "request"])
    p.add_argument("--init", action="store_true")
    p = sp.add_parser("categories")
    p.add_argument("--json", action="store_true")
    p.add_argument("--members", type=int, default=0)
    p = sp.add_parser("new-category")
    p.add_argument("--name", required=True)
    p.add_argument("--parent", default="")
    p.add_argument("--classify-when", default="")
    p.add_argument("--created-by", choices=["classifier", "user"], required=True)
    p.add_argument("--status", choices=["active", "proposed"])
    p = sp.add_parser("assign")
    p.add_argument("citekey")
    p.add_argument("categories", nargs="+")
    p = sp.add_parser("suggest")
    p.add_argument("citekey")
    p.add_argument("--remove", required=True)
    p.add_argument("--why", required=True)
    p = sp.add_parser("lens-chain")
    p.add_argument("category")
    p.add_argument("--json", action="store_true")
    p.add_argument("--root")
    p = sp.add_parser("card")
    csp = p.add_subparsers(dest="action", required=True)
    q = csp.add_parser("check")
    q.add_argument("json_file")
    q.add_argument("--category", required=True)
    q.add_argument("--root")
    for nm in ("record", "write"):
        q = csp.add_parser(nm)
        q.add_argument("citekey")
        q.add_argument("json_file", nargs="?" if nm == "record" else None)
        q.add_argument("--category", required=(nm == "write"))
        q.add_argument("--classifier-json")
        q.add_argument("--reader-file")
        q.add_argument("--text")
        q.add_argument("--model")
        q.add_argument("--lens-root")
        q.add_argument("--out")
        if nm == "record":
            q.add_argument("--mode", choices=["real", "dry"], default="dry")
            q.add_argument("--classify-only", action="store_true")
    q = csp.add_parser("reapply")
    q.add_argument("citekey")
    p = sp.add_parser("resolve")
    p.add_argument("ref", nargs="+")
    p.add_argument("--json", action="store_true")
    p = sp.add_parser("lint")
    p.add_argument("files", nargs="*")
    p = sp.add_parser("zotflow-sync")
    p.add_argument("--wait", action="store_true")
    p.add_argument("--note")
    p = sp.add_parser("intake")
    p.add_argument("--now", action="store_true")
    a = ap.parse_args(argv)
    try:
        cfg = load_config()
    except HubError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    hub = HubOps(cfg, dry_run=getattr(a, "dry_run", False), allow_deletes=getattr(a, "allow_deletes", False))
    cmds = {"sync": cmd_sync, "doctor": cmd_doctor, "status": cmd_status, "lease": cmd_lease, "categories": cmd_categories,
            "new-category": cmd_new_category, "assign": cmd_assign, "suggest": cmd_suggest, "lens-chain": cmd_lens_chain,
            "card": cmd_card, "lint": cmd_lint, "zotflow-sync": cmd_zotflow_sync, "intake": cmd_intake,
            "resolve": cmd_resolve}
    try:
        return cmds[a.cmd](hub, a)
    except Backoff as e:
        print(f"backing off: {e}", file=sys.stderr)
        hub.obs.save()
        return 0
    except HubError as e:
        print(f"error: {e}", file=sys.stderr)
        log_line(f"error in {a.cmd}: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
