#!/usr/bin/env python3
"""zotero-llm-sync: share the LLM for Zotero chats (Claude Code and Codex conversations, their agent runs and the
Claude session files) between machines through the vault (Obsidian Sync carries store/).

  export   this machine's chats -> store/<label>-<id8>/ (reads a copy of zotero.sqlite, fine while Zotero runs)
  import   the other machines' chats -> this zotero.sqlite (only while Zotero is closed: it locks the database)
  auto     export, then import if Zotero is closed (the timer)
  status   what each store holds and what is still waiting to be imported here
  setup    with Zotero closed: run the plugin's Claude Code in bypassPermissions (dangerously skip permissions)

A chat is identified by its ledger instance_id; papers travel as Zotero item keys, and local conversation keys,
itemIDs and folder paths are remapped on import. Import is a union (messages, runs, run events, session and scope
files), so it is idempotent and both machines converge. A chat deleted here (tombstoned) is never imported again;
it is not deleted on the other machine. Upstream (API-key) chats are not synced.
"""
import base64
import collections
import datetime as dt
import gzip
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HOME = Path.home()
ENV_FILE = HOME / ".config" / "zotero-llm-sync" / "env"  # written by install.sh: VAULT=..., optionally ZLS_STORE=...


def _env(name: str, default: str = "") -> str:
    if os.environ.get(name):
        return os.environ[name]
    try:
        for line in ENV_FILE.read_text().splitlines():
            k, sep, v = line.strip().partition("=")
            if sep and not k.startswith("#") and k.strip() == name:
                return v.strip().strip('"').strip("'")
    except OSError:
        pass
    return default


VAULT = Path(_env("VAULT", str(HOME / "Vault"))).expanduser()
# the ZLS_* variables point a test run at copies
STORE = Path(_env("ZLS_STORE", str(VAULT / "Scripts" / "zotero-llm-sync" / "store")))
STATE = Path(os.environ.get("ZLS_STATE", HOME / ".local" / "state" / "zotero-llm-sync"))
PROJECTS = Path(os.environ.get("ZLS_PROJECTS", HOME / ".claude" / "projects"))
P = "llm_for_zotero_"
SYSTEMS = {"claude_code": ("claude_conversations", "claude_messages"), "codex": ("codex_conversations", "codex_messages")}
ITEM_RE = re.compile(r'"(\w*[Ii]tem[Ii][Dd])":\s*(\d+)')
FILE_MAX = 5 << 20  # a scope or session file bigger than this stays local
SYNC_WARN = 200 << 20  # Obsidian Sync Plus: 200 MB per file


def log(*a):
    print("zotero-llm-sync:", *a, file=sys.stderr, flush=True)


def prefs_path() -> Path | None:
    for root in (HOME / ".zotero" / "zotero", HOME / ".var/app/org.zotero.Zotero/.zotero/zotero"):
        hits = sorted(root.glob("*/prefs.js"))
        if hits:
            return next((h for h in hits if ".default" in h.parent.name), hits[0])
    return None


def data_dir() -> Path:
    if os.environ.get("ZLS_DATA_DIR"):
        return Path(os.environ["ZLS_DATA_DIR"])
    p = prefs_path()
    m = re.search(r'"extensions\.zotero\.dataDir", "([^"]+)"', p.read_text()) if p else None
    return Path(m[1]) if m else HOME / "Zotero"


def zotero_running() -> bool:
    if os.environ.get("ZLS_DATA_DIR"):
        return False
    return subprocess.run(["pgrep", "-x", "zotero"], stdout=subprocess.DEVNULL).returncode == 0


def me() -> tuple[str, Path]:
    mid = os.environ.get("ZLS_MACHINE_ID") or Path("/etc/machine-id").read_text().strip()
    mine = sorted(STORE.glob(f"*-{mid[:8]}"))
    if mine:
        return mid, mine[0]
    try:
        label = json.loads(subprocess.run(["tailscale", "status", "--self", "--json"], capture_output=True, text=True,
                                          timeout=10).stdout)["Self"]["DNSName"].split(".")[0]
    except Exception:
        label = os.uname().nodename
    return mid, STORE / f"{label}-{mid[:8]}"


def enc(path: str) -> str:
    """Claude Code's project folder name for a cwd."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def rows(db, sql, args=()):
    cur = db.execute(sql, args)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def snapshot(tmp: Path) -> sqlite3.Connection:
    """A consistent copy of zotero.sqlite (+ its WAL) that Zotero can keep running over."""
    zd = data_dir()
    src, wal = zd / "zotero.sqlite", zd / "zotero.sqlite-wal"
    for _ in range(5):
        stamp = [(f.stat().st_mtime_ns, f.stat().st_size) if f.exists() else None for f in (src, wal)]
        shutil.copy2(src, tmp / "z.sqlite")
        if wal.exists():
            shutil.copy2(wal, tmp / "z.sqlite-wal")
        if stamp == [(f.stat().st_mtime_ns, f.stat().st_size) if f.exists() else None for f in (src, wal)]:
            db = sqlite3.connect(tmp / "z.sqlite")
            if db.execute("pragma quick_check").fetchone()[0] == "ok":
                return db
            db.close()
        time.sleep(2)
    raise RuntimeError("zotero.sqlite kept changing while being copied; try again")


def read_files(base: Path) -> dict[str, str]:
    """Every file under `base` (relative path -> base64), small ones only."""
    out = {}
    if base.is_dir():
        for f in sorted(base.rglob("*")):
            if f.is_file() and f.stat().st_size <= FILE_MAX:
                out[str(f.relative_to(base))] = base64.b64encode(f.read_bytes()).decode()
    return out


# ------------------------------------------------------------------ export
def export() -> int:
    mid, mine = me()
    (mine / "conv").mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        db = snapshot(Path(tmp))
        if not db.execute(f"select 1 from sqlite_master where name='{P}conversation_key_ledger'").fetchone():
            log("no LLM for Zotero tables here; nothing to export")
            return 0
        keys = dict(db.execute("select itemID, key from items").fetchall())
        libs = {r["libraryID"]: {"type": r["type"], "group": r["groupID"]}
                for r in rows(db, "select libraryID, type, groupID from libraries left join groups using (libraryID)")}
        tomb = sorted(r[0] for r in db.execute(f"select instance_id from {P}conversation_deletion_tombstones"))
        old = json.loads((mine / "manifest.json").read_text()) if (mine / "manifest.json").exists() else {}
        convs, sizes = {}, []
        for led in rows(db, f"select * from {P}conversation_key_ledger where retired_at is null and system in "
                            f"({','.join('?' * len(SYSTEMS))})", tuple(SYSTEMS)):
            ct, mt = SYSTEMS[led["system"]]
            k = led["conversation_key"]
            conv = (rows(db, f"select * from {P}{ct} where conversation_key=?", (k,)) or [None])[0]
            msgs = rows(db, f"select * from {P}{mt} where conversation_key=? order by timestamp, id", (k,))
            if not conv or not msgs:  # an empty placeholder the plugin makes for every paper it opens
                continue
            runs = rows(db, f"select * from {P}agent_runs where conversation_key=? order by created_at", (k,))
            events = rows(db, f"select * from {P}agent_run_events where run_id in (select run_id from {P}agent_runs "
                              f"where conversation_key=?) order by run_id, seq, id", (k,))
            for r in msgs + events:
                r.pop("id", None)
            reg = rows(db, f"select * from {P}conversation_registry where conversation_id=?", (led["conversation_id"],))
            srch = rows(db, f"select * from {P}conversation_search_index where conversation_id=?", (led["conversation_id"],))
            ids = {led["paper_item_id"]} if led["paper_item_id"] else set()
            for r in msgs + events:
                for v in r.values():
                    if isinstance(v, str) and "tem" in v:
                        ids |= {int(m[2]) for m in ITEM_RE.finditer(v)}
            cwd = conv.get("cwd") or ""
            rec = {"instance_id": led["instance_id"], "system": led["system"], "kind": led["kind"], "home": str(HOME),
                   "library": libs.get(led["library_id"]), "paper_key": keys.get(led["paper_item_id"]),
                   "item_keys": {str(i): keys[i] for i in sorted(ids) if i in keys},
                   "ledger": led, "registry": reg[0] if reg else None, "search": srch[0] if srch else None,
                   "conversation": conv, "messages": msgs, "runs": runs, "events": events,
                   "sessions": read_files(PROJECTS / enc(cwd)) if cwd and led["system"] == "claude_code" else {},
                   "scope_files": read_files(Path(cwd)) if cwd else {}}
            blob = json.dumps(rec, sort_keys=True, separators=(",", ":"), default=str).encode()
            sha = hashlib.sha1(blob).hexdigest()
            f = mine / "conv" / f"{led['instance_id']}.json.gz"
            if (old.get("conversations") or {}).get(led["instance_id"], {}).get("sha") != sha or not f.exists():
                data = gzip.compress(blob, mtime=0)
                tmpf = f.with_suffix(".tmp")
                tmpf.write_bytes(data)
                tmpf.replace(f)
                if len(data) > SYNC_WARN:
                    sizes.append(f"{f.name} is {len(data) >> 20} MB (over Obsidian Sync Plus's 200 MB per-file limit)")
            convs[led["instance_id"]] = {"sha": sha, "title": conv.get("title") or conv.get("first_user_title"),
                                         "paper_key": rec["paper_key"], "messages": len(msgs),
                                         "last_activity_at": conv.get("last_activity_at")}
        db.close()
    for f in (mine / "conv").glob("*.json.gz"):  # chats deleted here leave the store
        if f.name.removesuffix(".json.gz") not in convs:
            f.unlink()
    man = {"machine": mid, "label": mine.name, "conversations": convs, "tombstones": tomb}
    if {k: v for k, v in old.items() if k != "exported_at"} != man:
        (mine / "manifest.json").write_text(json.dumps({**man, "exported_at": dt.datetime.now().isoformat(timespec="seconds")},
                                                       indent=1, sort_keys=True))
        log(f"exported {len(convs)} chats to {mine.name}")
    for s in sizes:
        log("warning:", s)
    return 0


# ------------------------------------------------------------------ import
class Local:
    """This machine's zotero.sqlite, opened for writing (Zotero closed)."""

    def __init__(self, db):
        self.db = db
        self.items = {(lib, key): iid for iid, lib, key in db.execute("select itemID, libraryID, key from items")}
        self.libs = {(r["type"], r["groupID"]): r["libraryID"]
                     for r in rows(db, "select libraryID, type, groupID from libraries left join groups using (libraryID)")}
        self.tomb = {r[0] for r in db.execute(f"select instance_id from {P}conversation_deletion_tombstones")}
        self.ledger = {r["instance_id"]: r for r in rows(db, f"select * from {P}conversation_key_ledger")}
        prof = collections.Counter(r["profile_signature"] for r in self.ledger.values())
        self.profile = prof.most_common(1)[0][0] if prof else None

    def lib(self, spec):
        return self.libs.get((spec["type"], spec["group"])) if spec else None

    def alloc(self, system, kind) -> int:
        c = rows(self.db, f"select * from {P}conversation_key_counters where system=? and kind=?", (system, kind))[0]
        key = c["next_key"]
        used = {r["conversation_key"] for r in self.ledger.values()}
        while key in used:
            key += 1
        if key >= c["range_end_exclusive"]:
            raise RuntimeError(f"{system}/{kind} conversation keys exhausted")
        self.db.execute(f"update {P}conversation_key_counters set next_key=?, updated_at=? where range_id=?",
                        (key + 1, int(time.time() * 1000), c["range_id"]))
        return key

    def insert(self, table, r):
        self.db.execute(f"insert into {P}{table} ({','.join(r)}) values ({','.join('?' * len(r))})", list(r.values()))


def remapper(rec, loc: Local, lib, pid, key, cwd_local):
    """A function rewriting the peer's conversation key, paper itemID, library, profile, home and cwd in a string."""
    led = rec["ledger"]
    pk, ppid, plib, pprof = led["conversation_key"], led["paper_item_id"], led["library_id"], led["profile_signature"]
    pcwd = rec["conversation"].get("cwd") or ""
    ids = {}
    for i, k in rec["item_keys"].items():
        if (lib, k) in loc.items:
            ids[int(i)] = loc.items[(lib, k)]

    def fix(v):
        if not isinstance(v, str):
            return v
        if pcwd and cwd_local:
            v = v.replace(pcwd, cwd_local).replace(enc(pcwd), enc(cwd_local))
        if rec["home"] != str(HOME):
            v = v.replace(rec["home"], str(HOME))
        if pprof and loc.profile and pprof != loc.profile:
            v = v.replace(pprof, loc.profile)
        v = v.replace(str(pk), str(key))
        if ppid is not None and pid is not None:
            v = re.sub(rf"paper-{ppid}(?=\D|$)", f"paper-{pid}", v)
            v = re.sub(rf":{plib}:{ppid}(?=\D|$)", f":{lib}:{pid}", v)
        v = v.replace(f"lib-{plib}:", f"lib-{lib}:")
        if "tem" in v and ids:
            v = ITEM_RE.sub(lambda m: f'"{m[1]}":{ids.get(int(m[2]), int(m[2]))}', v)
        return v

    return fix


def local_cwd(rec, loc: Local, lib, pid, key) -> str:
    pcwd = rec["conversation"].get("cwd") or ""
    if not pcwd:
        return ""
    return remapper({**rec, "conversation": {**rec["conversation"], "cwd": ""}}, loc, lib, pid, key, "")(pcwd)


def write_files(base: Path, files: dict, fix, longer_wins: bool) -> int:
    n = 0
    for rel, b64 in files.items():
        f = base / fix(rel)
        data = base64.b64decode(b64)
        if f.suffix == ".jsonl":
            data = fix(data.decode("utf-8", "replace")).encode()
        if f.exists() and not (longer_wins and len(data) > f.stat().st_size):
            continue
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)
        n += 1
    return n


def merge(rec, loc: Local) -> str | None:
    """Bring one peer chat into this database; returns what changed, or None when it has to wait."""
    sysname, kind = rec["system"], rec["kind"]
    ct, mt = SYSTEMS[sysname]
    lib = loc.lib(rec["library"])
    if lib is None:
        return None
    pid = None
    if kind == "paper":
        pid = loc.items.get((lib, rec["paper_key"]))
        if pid is None:  # the paper hasn't reached this library yet (Zotero sync)
            return None
    peer = rec["conversation"]
    have = loc.ledger.get(rec["instance_id"])
    if have:
        key, cid = have["conversation_key"], have["conversation_id"]
        conv = (rows(loc.db, f"select * from {P}{ct} where conversation_key=?", (key,)) or [{}])[0]
        cwd = conv.get("cwd") or local_cwd(rec, loc, lib, pid, key)
    else:
        key = loc.alloc(sysname, kind)
        cwd = local_cwd(rec, loc, lib, pid, key)
    fix = remapper(rec, loc, lib, pid, key, cwd)
    msgs = [{k: fix(v) for k, v in m.items()} | {"conversation_key": key} for m in rec["messages"]]
    runs = [{k: fix(v) for k, v in r.items()} | {"conversation_key": key} for r in rec["runs"]]
    events = [{k: fix(v) for k, v in e.items()} for e in rec["events"]]
    added = collections.Counter()
    if not have:
        cid = fix(rec["ledger"]["conversation_id"])
        base = {"library_id": lib, "paper_item_id": pid}
        loc.insert("conversation_key_ledger", {**{k: fix(v) for k, v in rec["ledger"].items()}, **base, "conversation_key": key,
                                               "conversation_id": cid, "profile_signature": loc.profile or rec["ledger"]["profile_signature"],
                                               "retired_at": None, "retirement_reason": None})
        if rec["registry"]:
            loc.insert("conversation_registry", {**{k: fix(v) for k, v in rec["registry"].items()}, **base, "conversation_id": cid,
                                                 "legacy_conversation_key": key, "is_paper_restore_target": 0, "valid": 1,
                                                 "invalid_reason": None,
                                                 "profile_signature": loc.profile or rec["registry"]["profile_signature"]})
        if rec["search"]:
            loc.insert("conversation_search_index", {**{k: fix(v) for k, v in rec["search"].items()}, **base, "conversation_id": cid,
                                                     "legacy_conversation_key": key, "search_key": f"{sysname}:{key}"})
        loc.insert(ct, {**{k: fix(v) for k, v in peer.items()}, **base, "conversation_key": key, "conversation_id": cid, "cwd": cwd})
        loc.ledger[rec["instance_id"]] = {"conversation_key": key, "conversation_id": cid}
        added["chat"] += 1
    # messages: one per (role, timestamp); a longer text replaces a partial one caught mid-stream
    mine = {(m["role"], m["timestamp"]): (m["id"], len(m["text"] or ""))
            for m in rows(loc.db, f"select id, role, timestamp, text from {P}{mt} where conversation_key=?", (key,))}
    for m in msgs:
        m["conversation_id"] = cid
        got = mine.get((m["role"], m["timestamp"]))
        if not got:
            loc.insert(mt, m)
            added["messages"] += 1
        elif len(m["text"] or "") > got[1]:
            loc.db.execute(f"update {P}{mt} set text=? where id=?", (m["text"], got[0]))
            added["messages updated"] += 1
    mruns = {r["run_id"]: r for r in rows(loc.db, f"select run_id, status from {P}agent_runs where conversation_key=?", (key,))}
    for r in runs:
        if r["run_id"] not in mruns:
            if loc.db.execute(f"select 1 from {P}agent_runs where run_id=?", (r["run_id"],)).fetchone():
                continue  # belongs to another conversation here; leave it
            loc.insert("agent_runs", r)
            added["runs"] += 1
        elif mruns[r["run_id"]]["status"] == "running" and r["status"] != "running":
            loc.db.execute(f"update {P}agent_runs set status=?, completed_at=?, final_text=? where run_id=?",
                           (r["status"], r["completed_at"], r["final_text"], r["run_id"]))
            added["runs finished"] += 1
    seen = set(loc.db.execute(f"select run_id, seq from {P}agent_run_events where run_id in (select run_id from {P}agent_runs "
                              f"where conversation_key=?)", (key,)).fetchall())
    ours = {r[0] for r in loc.db.execute(f"select run_id from {P}agent_runs where conversation_key=?", (key,))}
    for e in events:
        if e["run_id"] in ours and (e["run_id"], e["seq"]) not in seen:
            loc.insert("agent_run_events", e)
            added["events"] += 1
    if have and added:
        cur = (rows(loc.db, f"select * from {P}{ct} where conversation_key=?", (key,)) or [{}])[0]
        newer = (peer.get("last_activity_at") or 0) > (cur.get("last_activity_at") or 0)
        loc.db.execute(f"update {P}{ct} set user_turn_count=max(user_turn_count, ?), last_activity_at=max(coalesce(last_activity_at, 0), ?), "
                       f"updated_at=max(updated_at, ?), title=coalesce(title, ?), first_user_title=coalesce(first_user_title, ?)"
                       + (", provider_session_id=?" if newer else "") + " where conversation_key=?",
                       [peer.get("user_turn_count") or 0, peer.get("last_activity_at") or 0, peer.get("updated_at") or 0,
                        fix(peer.get("title")), fix(peer.get("first_user_title"))] + ([peer.get("provider_session_id")] if newer else []) + [key])
        if rec["search"]:
            s = rec["search"]
            loc.db.execute(f"update {P}conversation_search_index set body_text=?, title=?, last_activity_at=?, user_turn_count=?, indexed_at=? "
                           f"where conversation_id=? and user_turn_count < ?",
                           (fix(s["body_text"]), fix(s["title"]), s["last_activity_at"], s["user_turn_count"], s["indexed_at"], cid,
                            s["user_turn_count"]))
        if rec["registry"]:
            loc.db.execute(f"update {P}conversation_registry set updated_at=max(updated_at, ?), title=coalesce(title, ?) where conversation_id=?",
                           (rec["registry"]["updated_at"], fix(rec["registry"]["title"]), cid))
    if cwd:
        if sysname == "claude_code":
            added["session files"] += write_files(PROJECTS / enc(cwd), rec["sessions"], fix, longer_wins=True)
        added["scope files"] += write_files(Path(cwd), rec["scope_files"], fix, longer_wins=False)
    return ", ".join(f"{n} {k}" for k, n in added.items() if n) or "up to date"


def peers():
    mid, _ = me()
    for d in sorted(STORE.glob("*")):
        man = d / "manifest.json"
        if d.is_dir() and man.exists():
            m = json.loads(man.read_text())
            if m.get("machine") != mid:
                yield d, m


def import_() -> int:
    if zotero_running():
        log("Zotero is running; import waits until it is closed")
        return 0
    STATE.mkdir(parents=True, exist_ok=True)
    stf = STATE / "imported.json"
    state = json.loads(stf.read_text()) if stf.exists() else {}
    todo = [(d, iid, info) for d, m in peers() for iid, info in (m.get("conversations") or {}).items()
            if state.get(f"{d.name}/{iid}") != info["sha"] and (d / "conv" / f"{iid}.json.gz").exists()]
    if not todo:
        return 0
    zdb = data_dir() / "zotero.sqlite"
    bak = STATE / "backup"
    bak.mkdir(exist_ok=True)
    shutil.copy2(zdb, bak / f"zotero.sqlite.{dt.datetime.now():%Y%m%d-%H%M%S}")
    for old in sorted(bak.glob("zotero.sqlite.*"))[:-3]:
        old.unlink()
    db = sqlite3.connect(zdb, timeout=10)
    db.execute("begin immediate")
    loc = Local(db)
    done, waiting = {}, 0
    try:
        for d, iid, info in todo:
            if iid in loc.tomb:
                done[f"{d.name}/{iid}"] = info["sha"]
                continue
            rec = json.loads(gzip.decompress((d / "conv" / f"{iid}.json.gz").read_bytes()))
            if rec["system"] not in SYSTEMS:
                continue
            res = merge(rec, loc)
            if res is None:
                waiting += 1
                continue
            done[f"{d.name}/{iid}"] = info["sha"]
            if res != "up to date":
                log(f"{d.name}: {(info.get('title') or iid)[:50]}: {res}")
        if db.execute("pragma foreign_key_check").fetchall():
            raise RuntimeError("foreign key check failed")
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
    stf.write_text(json.dumps({**state, **done}, indent=1, sort_keys=True))
    if waiting:
        log(f"{waiting} chats wait for their paper to reach this Zotero library")
    return 0


# ------------------------------------------------------------------ misc
def status() -> int:
    mid, mine = me()
    st = json.loads((STATE / "imported.json").read_text()) if (STATE / "imported.json").exists() else {}
    for d in sorted(STORE.glob("*")):
        if not (d / "manifest.json").exists():
            continue
        m = json.loads((d / "manifest.json").read_text())
        convs = m.get("conversations") or {}
        pend = sum(st.get(f"{d.name}/{i}") != v["sha"] for i, v in convs.items()) if d != mine else 0
        print(f"{d.name}{' (this machine)' if d == mine else ''}: {len(convs)} chats, exported {m.get('exported_at')}"
              + (f", {pend} not imported here yet" if pend else ""))
    print("Zotero is running: imports wait" if zotero_running() else "Zotero is closed")
    return 0


def setup() -> int:
    """Claude Code in the plugin: bypassPermissions (the bridge then passes allowDangerouslySkipPermissions)."""
    if zotero_running():
        log("quit Zotero first: it rewrites prefs.js on exit")
        return 1
    p = prefs_path()
    if not p:
        log("no Zotero profile found")
        return 1
    line = 'user_pref("extensions.zotero.llmforzotero.claudeCodePermissionMode", "bypassPermissions");'
    s = p.read_text()
    s2, n = re.subn(r'^user_pref\("extensions\.zotero\.llmforzotero\.claudeCodePermissionMode", "[^"]*"\);$', line, s, flags=re.M)
    if not n:
        s2 = s.rstrip("\n") + "\n" + line + "\n"
    if s2 != s:
        shutil.copy2(p, p.with_name("prefs.js.before-zotero-llm-sync"))
        p.write_text(s2)
    for f in (data_dir() / "agent-runtime").glob("*/.claude/settings.json"):
        t = f.read_text()
        t2 = re.sub(r'"defaultMode":\s*"[^"]*"', '"defaultMode": "bypassPermissions"', t)
        if t2 != t:
            f.write_text(t2)
    log("Claude Code in LLM for Zotero now runs with bypassPermissions")
    return 0


def main(argv) -> int:
    cmd = argv[1] if len(argv) > 1 else "auto"
    if cmd == "export":
        return export()
    if cmd == "import":
        return import_()
    if cmd == "auto":
        export()
        return import_()
    if cmd == "status":
        return status()
    if cmd == "setup":
        return setup()
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
