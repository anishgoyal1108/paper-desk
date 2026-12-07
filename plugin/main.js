"use strict";

const {
  Plugin, ItemView, Modal, PluginSettingTab, Setting, Notice, Platform, MarkdownRenderer, Component, normalizePath,
} = require("obsidian");

const VIEW_TYPE = "paper-desk";
const LOG_MAX = 200;
const TICK_MS = 1500;
const LIST_IDLE_MS = 10000;
const HEALTH_MS = 30000;
const HEALTH_RETRY_MS = 3000;
// Vault folders, relative to the vault root. The defaults match zotero-hub's [layout] and paper-feed's
// PAPER_FEED_* folders; if you change one, change all three.
const FOLDER_DEFAULTS = {
  litDir: "Research/Literature",
  feedDir: "Research/_Feed",
  catsDir: "Research/_Categories",
  intakeDir: "Research/_PDF intake",
  hubDir: "Scripts/zotero-hub",
};
const DEFAULTS = Object.assign({ bridgeUrl: "", litModel: "opus", proxyPrefix: "" }, FOLDER_DEFAULTS);
const LIT_MODELS = { opus: "Opus (best for whole papers)", sonnet: "Sonnet (cheaper)" };
const TABS = { lit: "LIT", lens: "LENS", feed: "FEED", paper: "PAPER" };
const KIND_LABEL = { lit: "LIT", feed: "FEED", paper: "PAPER", lens: "LENS" };
const STATUS_LABEL = {
  running: "Running", waiting_reply: "Waiting for you", done: "Done", error: "Error", cancelled: "Cancelled",
};
const PDF_SOURCE = { publisher: "publisher", oa: "open access", preprint: "preprint" };
const QUIET_TOOLS = new Set(["ToolSearch", "TodoWrite", "TaskCreate", "TaskUpdate", "TaskList", "TaskGet"]);
const NET_ERROR = /Failed to fetch|Load failed|NetworkError|network error|network connection was lost/i;
const ATTACH_MAX = 50 * 1024 * 1024;
const TAXONOMY_DELAY_MS = 95000;
const BAD_CHARS = "*\"\\/<>:|?#^[]";

// Set from the settings by applyLayout(); module-level so the pure helpers below can use them.
let LIT_DIR, FEED_DIR, CATS_DIR, DELETED_DIR, HUB_DIR, QUEUE_DIR, LOCK_PATH, HUB_PAGE, CAMPAIGN_PAGE, INTAKE_DIR;
let PROXY = "";

function cleanDir(v, fallback) {
  const s = String(v == null ? "" : v).trim().replace(/^\/+|\/+$/g, "");
  return s || fallback;
}

function applyLayout(settings) {
  const o = settings || {};
  LIT_DIR = cleanDir(o.litDir, FOLDER_DEFAULTS.litDir);
  FEED_DIR = cleanDir(o.feedDir, FOLDER_DEFAULTS.feedDir);
  CATS_DIR = cleanDir(o.catsDir, FOLDER_DEFAULTS.catsDir);
  DELETED_DIR = `${CATS_DIR}/_Deleted`;
  HUB_DIR = cleanDir(o.hubDir, FOLDER_DEFAULTS.hubDir);
  QUEUE_DIR = `${HUB_DIR}/queue`;
  LOCK_PATH = `${HUB_DIR}/hub.lock`;
  HUB_PAGE = `${CATS_DIR}/_Hub.md`;
  CAMPAIGN_PAGE = `${CATS_DIR}/_Campaign.md`;
  INTAKE_DIR = cleanDir(o.intakeDir, FOLDER_DEFAULTS.intakeDir);
  PROXY = String(o.proxyPrefix || "").trim();
}

applyLayout(DEFAULTS);

function inDir(file, dir) {
  const f = String(file || "");
  return f.startsWith(`${dir}/`) || f.includes(`/${dir}/`);
}

function pad2(n) { return String(n).padStart(2, "0"); }

function isoDay(d) { return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`; }

function parseDay(s) {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(s || ""));
  return m ? new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3])) : null;
}

function addDays(day, n) {
  const d = parseDay(day);
  d.setDate(d.getDate() + n);
  return isoDay(d);
}

function dayChip(day, today) {
  const d = parseDay(day);
  const num = String(d.getDate());
  if (day === today) return { top: "Today", bottom: num };
  if (day === addDays(today, 1)) return { top: "Tmrw", bottom: num };
  return { top: d.toLocaleDateString("en-US", { weekday: "short" }), bottom: num };
}

function longDay(day) {
  const d = parseDay(day);
  return d ? d.toLocaleDateString("en-US", { weekday: "long", month: "long", day: "numeric", year: "numeric" }) : String(day);
}

function utcDate(s) {
  const m = /^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?/.exec(String(s || ""));
  return m ? new Date(Date.UTC(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +(m[6] || 0))) : null;
}

function fmtWhen(d) {
  if (!d || isNaN(d.getTime())) return "";
  return d.toLocaleString("en-US", { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
}

function fmtEpoch(sec) { return sec ? fmtWhen(new Date(Number(sec) * 1000)) : ""; }

function fmtDuration(ms) {
  if (ms == null || isNaN(ms)) return "";
  const s = Math.max(0, Math.round(Number(ms) / 1000));
  return s < 60 ? `${s} s` : `${Math.floor(s / 60)} min ${pad2(s % 60)} s`;
}

function fmtCost(usd) {
  const n = Number(usd);
  return n > 0 ? `≈ $${n.toFixed(2)} list price` : "";
}

function parseLinks(v) {
  if (Array.isArray(v)) return v.filter((x) => typeof x === "string");
  if (typeof v === "string" && v.trim().startsWith("[")) {
    try {
      const a = JSON.parse(v);
      return Array.isArray(a) ? a.filter((x) => typeof x === "string") : [];
    } catch { return []; }
  }
  return [];
}

function classifyIdentifier(s) {
  const t = String(s || "").trim();
  if (!t) return "empty";
  if (/^(https?:\/\/(dx\.)?doi\.org\/|doi:\s*)?10\.\d{4,9}\/\S+$/i.test(t)) return "doi";
  if (/arxiv\.org\/(abs|pdf)\//i.test(t) || /^(arxiv:\s*)?\d{4}\.\d{4,5}(v\d+)?$/i.test(t)
      || /^(arxiv:\s*)?[a-z-]+(\.[A-Z]{2})?\/\d{7}(v\d+)?$/i.test(t)) return "arxiv";
  return "text";
}

function baseName(p) { return String(p || "").split("/").pop(); }

function stepFor(ev, citekey) {
  if (!ev || ev.event !== "tool") return null;
  const name = String((ev.data && ev.data.name) || "");
  const input = (ev.data && ev.data.input) || {};
  const file = String(input.file_path || input.path || input.notebook_path || "");
  const command = String(input.command || "");
  const lit = !!citekey;
  if (QUIET_TOOLS.has(name)) return null;
  if (name.startsWith("mcp__zotero__")) return "Looking it up in Zotero";
  if (name.startsWith("mcp__paper-feed__")) return "Asking paper-feed";
  if (name === "Read") {
    if (/\.pdf$/i.test(file) || (lit && /\.(txt|png|jpe?g)$/i.test(file))) return "Reading the PDF";
    if (/SKILL\.md$/.test(file)) return "Reading the skill";
    return `Reading ${baseName(file) || "a file"}`;
  }
  if (name === "Bash") {
    const writes = /\bpython3?\b|\bperl\b|sed -i|\btee\b/.test(command)
      || /(^|[^0-9&])>{1,2}\s*(?!\/dev\/null)[^\s&|]/.test(command);
    if (lit && writes && (command.includes(`${citekey}.md`) || /summary/i.test(command))) return "Writing the summary";
    if (/pdftotext|pdfinfo|pdftoppm|mutool|pypdf|fitz|pymupdf/i.test(command)) return "Reading the PDF";
    const hub = /\bzotero-hub\s+(\S+)/.exec(command);
    if (hub) {
      if (hub[1] === "card") return "Writing the card";
      if (hub[1] === "lens-chain") return "Reading the lens";
      if (["categories", "assign", "new-category", "suggest"].includes(hub[1])) return "Filing it in categories";
      if (["resolve", "zotflow-sync"].includes(hub[1])) return "Looking it up";
      if (hub[1] === "lint") return "Checking the lens";
      return "Asking the hub";
    }
    if (/SKILL\.md/.test(command)) return "Reading the skill";
    if (/\b(grep|rg|find)\b/.test(command)) return "Searching the vault";
    return "Running a command";
  }
  if (/^(Write|Edit|MultiEdit)$/.test(name)) {
    if (/\/\.local\/share\/lens\//.test(file)) return "Saving work files";
    if (inDir(file, CATS_DIR)) return `Editing ${baseName(file).replace(/\.md$/, "")}`;
    if ((lit && /\.md$/i.test(file)) || inDir(file, LIT_DIR)) return "Writing the summary";
    return `Editing ${baseName(file)}`;
  }
  if (name === "Grep" || name === "Glob") return "Searching the vault";
  if (name === "Skill") return `Loading the ${input.skill || input.command || ""} skill`.replace(/\s+/g, " ");
  if (name === "WebFetch" || name === "WebSearch") return "Looking it up online";
  if (name === "Task" || name === "Agent") {
    const agent = String(input.subagent_type || "");
    if (/classifier/.test(agent)) return "Classifying the paper";
    if (/reader/.test(agent)) return "Reading the paper";
    return "Working with a helper";
  }
  return `Using ${name.replace(/^mcp__.+?__/, "")}`;
}

function stepsOf(events, citekey) {
  const steps = [];
  let current = null;
  for (const ev of events || []) {
    const s = stepFor(ev, citekey);
    if (!s) continue;
    current = s;
    if (!steps.includes(s)) steps.push(s);
  }
  return { steps, current };
}

function transcriptOf(events) {
  let text = "";
  for (const ev of events || []) {
    if (ev.event === "delta") text += (ev.data && ev.data.text) || "";
    else if (ev.event === "reply") text += `${text && !text.endsWith("\n\n") ? "\n\n" : ""}> You: ${(ev.data && ev.data.text) || ""}\n\n`;
    else if (ev.event === "result" && text && !text.endsWith("\n\n")) text += "\n\n";
  }
  return text.trim();
}

function fmDay(v) {
  if (v == null || v === "") return "";
  if (v instanceof Date && !isNaN(v.getTime())) return isoDay(v);
  return String(v).slice(0, 10);
}

function hasPdf(fm) {
  const v = fm && fm.pdf;
  const s = Array.isArray(v) ? v.join("") : String(v == null ? "" : v);
  return s.replace(/[[\]"'\s]/g, "").length > 0;
}

function isArchived(v) { return v === true || String(v).toLowerCase() === "true"; }

function buildQueue(entries) {
  return entries
    .filter((e) => e.fm && ["unread", "reading"].includes(String(e.fm.status || "").toLowerCase()) && !isArchived(e.fm.archive))
    .map((e) => ({
      path: e.path,
      citekey: e.fm.citekey ? String(e.fm.citekey) : "",
      title: String(e.fm.title || e.basename || e.path),
      topic: e.fm.topic ? String(e.fm.topic) : "",
      status: String(e.fm.status).toLowerCase(),
      feed: fmDay(e.fm.feed),
      added: fmDay(e.fm.added),
      pdf: hasPdf(e.fm),
    }))
    .sort((a, b) => (b.feed || b.added).localeCompare(a.feed || a.added) || a.title.localeCompare(b.title));
}

function applyJobDetail(st, d, after) {
  if (st.cursor !== after) return false;
  if (d.reset) st.events = (d.events || []).slice();
  else if (d.live !== false) st.events.push(...(d.events || []));
  st.cursor = d.next || 0;
  st.live = d.live !== false;
  for (const k of ["kind", "arg", "model", "status", "cancelling", "started", "finished", "cost_usd", "duration_ms",
    "result", "error", "session_id"]) if (k in d) st[k] = d[k];
  st.detailStatus = d.status;
  st.loaded = true;
  return true;
}

function paperIdent(p) { return String(p.citekey || p.doi || p.arxiv || p.title || ""); }

function authorsLine(p) {
  const a = Array.isArray(p.authors) ? p.authors : [];
  const who = a.length > 3 ? `${a.slice(0, 3).join(", ")} et al.` : a.join(", ");
  return [who, p.venue, p.year].filter(Boolean).join(" · ");
}

function pdfState(p) {
  const st = String(p.pdf_status || p.pdf || "").toLowerCase();
  const source = PDF_SOURCE[p.pdf_source] || p.pdf_source || "";
  if (st === "manual" || String(p.state || "").toLowerCase() === "manual") {
    let links = parseLinks(p.pdf_links);
    if (!links.length && p.doi) links = [`https://doi.org/${p.doi}`].concat(PROXY ? [`${PROXY}https://doi.org/${p.doi}`] : []);
    return { kind: "manual", links };
  }
  if (st === "filed" || p.pdf_file || /\.pdf$/i.test(String(p.pdf || ""))) {
    return { kind: "filed", file: p.pdf_file || (/\.pdf$/i.test(String(p.pdf || "")) ? p.pdf : ""), source };
  }
  return { kind: "pending", detail: st || String(p.state || ""), source };
}

function linkLabel(href) {
  const h = String(href || "");
  if (/^https?:\/\/(dx\.)?doi\.org\//i.test(h)) return "doi.org";
  if ((PROXY && h.startsWith(PROXY)) || /doi\.org/i.test(h)) return "library proxy";
  try { return new URL(h).hostname; } catch { return "link"; }
}

function echoLines(res) {
  const lines = [String(res.date_long || res.date || "")];
  lines.push(`${res.count} paper${Number(res.count) === 1 ? "" : "s"} in total`);
  for (const g of res.topics || []) lines.push(`${g.count === "all" ? "all of them" : g.count} on ${(g.topics || []).join(" / ")}`);
  if ((res.includes || []).length) lines.push(`must include: ${res.includes.join(", ")}`);
  if ((res.excludes || []).length) lines.push(`excluding: ${res.excludes.join(", ")}`);
  if (res.collection_hint) lines.push(`collection hint: ${res.collection_hint}`);
  lines.push(`Action: ${res.action}`);
  return lines;
}

function runKey(r) { return `${r.kind}|${r.date}|${r.started}`; }

function sleep(ms) { return new Promise((resolve) => window.setTimeout(resolve, ms)); }

function explainError(e, url) {
  const msg = String((e && e.message) || e);
  if (e && e.timeout) return msg;
  if (e && e.name === "AbortError") return "cancelled";
  if (NET_ERROR.test(msg)) {
    return `can't reach ${url}. On the computer that runs it: systemctl --user start claude-bridge. On another device: `
      + "is your private network (Tailscale or similar) connected, is that computer awake, and is the Bridge URL its address?";
  }
  const s = String((e && e.status) || (msg.match(/^(\d{3})\b/) || [])[1] || "");
  const detail = msg.replace(/^\d{3}:?\s*/, "");
  if (e && e.paperFeed && (s === "401" || s === "403")) {
    return `paper-feed refused the bridge (${s}): restart paper-feed-api.service on the desktop`;
  }
  if (s === "403") return "the bridge rejected this app's origin (403). On the desktop check CLAUDE_BRIDGE_ORIGINS and "
    + "journalctl --user -u claude-bridge -f to see the Origin it sent";
  if (s === "401") return "bad token (401). Tap Test connection in settings to fetch a fresh one";
  if (s === "404" && !(e && e.paperFeed) && !/no such job|unknown paper-feed route/.test(detail)) {
    return "the bridge has no Paper Desk routes (404). Restart claude-bridge on the desktop";
  }
  if (s === "502") return `the desktop failed: ${detail}`;
  if (s === "504") return `timed out on the desktop: ${detail}`;
  return detail || msg;
}

function renderLinked(el, text, onOpen) {
  const re = /\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|([^\]]+))?\]\]/g;
  let last = 0;
  let m;
  const src = String(text || "");
  while ((m = re.exec(src))) {
    if (m.index > last) el.appendChild(document.createTextNode(src.slice(last, m.index)));
    const target = m[1];
    const a = el.createEl("a", { cls: "pd-link", text: m[2] || m[1], href: "#" });
    a.addEventListener("click", (ev) => { ev.preventDefault(); onOpen(target); });
    last = re.lastIndex;
  }
  if (last < src.length) el.appendChild(document.createTextNode(src.slice(last)));
}

function externalLink(parent, text, href) {
  return parent.createEl("a", { cls: "pd-ext", text, href, attr: { target: "_blank", rel: "noopener" } });
}

function asList(v) {
  if (v == null || v === "") return [];
  return Array.isArray(v) ? v.filter((x) => x != null && x !== "").map(String) : [String(v)];
}

function sanitizeBasename(name) {
  let s = "";
  for (const c of String(name || "")) s += BAD_CHARS.includes(c) ? "-" : c;
  return s.replace(/\s+/g, " ").trim();
}

function linkAlias(name) { return String(name || "").replace(/[[\]|"\\]/g, "-"); }

function catLink(basename, name) { return `[[${CATS_DIR}/${basename}|${linkAlias(name)}]]`; }

function parseWikilink(v) {
  const m = /^\s*\[\[([^\]|#]*)(?:#[^\]|]*)?(?:\|([^\]]*))?\]\]\s*$/.exec(String(v == null ? "" : v));
  if (!m) return null;
  let target = m[1].trim();
  if (/\.md$/i.test(target)) target = target.slice(0, -3);
  return { target, alias: (m[2] || "").trim() };
}

function normHeading(h) { return String(h).trim().replace(/[.:!?;,]+$/, "").trim().replace(/\s+/g, " ").toLowerCase(); }

function stripFrontmatter(text) { return String(text || "").replace(/^---\r?\n[\s\S]*?\r?\n---\r?\n?/, ""); }

function parseSections(body) {
  const out = {};
  let cur = null;
  for (const ln of String(body || "").replace(/\r\n/g, "\n").split("\n")) {
    const m = /^(#{1,6})\s+(.*?)\s*#*\s*$/.exec(ln);
    if (m && m[1].length <= 2) {
      cur = m[1].length === 2 ? normHeading(m[2]) : null;
      if (cur !== null && !(cur in out)) out[cur] = [];
      continue;
    }
    if (cur !== null) out[cur].push(ln);
  }
  const res = {};
  for (const [k, v] of Object.entries(out)) res[k] = v.join("\n").trim();
  return res;
}

function askRows(text) {
  const rows = [];
  for (const ln of String(text || "").split("\n")) {
    const m = /^\s*\d+[.)]\s+\*\*([^*]+?)\*\*\s*:?\s*(.*)$/.exec(ln);
    if (m) rows.push({ label: m[1].trim(), question: m[2].trim() });
  }
  return rows;
}

function byName(pool, probe) {
  const p = String(probe || "").trim().toLowerCase();
  if (!p) return null;
  const hits = pool.filter((c) => [c.name, c.syncedName, linkAlias(c.name), ...c.aliases, ...c.aliases.map(linkAlias)]
    .some((x) => x && String(x).toLowerCase() === p));
  return hits.length === 1 ? hits[0] : null;
}

function resolveCategory(cats, ref, includeDeleted) {
  const pool = includeDeleted ? cats.all : cats.list;
  const lk = parseWikilink(ref);
  if (lk) {
    const t = lk.target.toLowerCase();
    const hit = pool.find((c) => c.path.replace(/\.md$/i, "").toLowerCase() === t);
    if (hit) return hit;
    const last = t.split("/").pop();
    if (!t.includes("/") || t.startsWith(`${CATS_DIR}/`.toLowerCase())) {
      const base = pool.find((c) => c.basename.toLowerCase() === last);
      if (base) return base;
    }
    return byName(pool, lk.alias) || byName(pool, lk.target.split("/").pop());
  }
  const r = String(ref == null ? "" : ref).trim().toLowerCase();
  if (!r) return null;
  return pool.find((c) => c.basename.toLowerCase() === r) || byName(pool, r);
}

function buildCategories(entries) {
  const all = entries.filter((e) => e.fm && String(e.fm.type || "") === "category" && !String(e.basename).startsWith("_")).map((e) => ({
    path: e.path, basename: e.basename, name: String(e.fm.name || e.basename), parentRef: String(e.fm.parent || ""),
    status: String(e.fm.status || "active").toLowerCase(), createdBy: String(e.fm.created_by || ""),
    key: String(e.fm.zotero_key || ""), lensHash: String(e.fm.lens_hash || ""), syncedName: String(e.fm.synced_name || ""),
    aliases: asList(e.fm.aliases), deleted: !!e.deleted, parent: null, children: [], depth: 1,
  }));
  const cats = { all, list: all.filter((c) => !c.deleted) };
  for (const c of cats.list) c.parent = c.parentRef ? resolveCategory(cats, c.parentRef) : null;
  for (const c of cats.list) {
    let d = 1;
    let p = c.parent;
    const seen = new Set([c.path]);
    while (p && !seen.has(p.path)) { seen.add(p.path); d += 1; p = p.parent; }
    if (p) c.parent = null;
    c.depth = p ? 1 : d;
  }
  for (const c of cats.list) if (c.parent) c.parent.children.push(c);
  const byNameSort = (a, b) => a.name.localeCompare(b.name);
  for (const c of cats.list) c.children.sort(byNameSort);
  cats.roots = cats.list.filter((c) => !c.parent).sort(byNameSort);
  return cats;
}

function flattenTree(cats) {
  const out = [];
  const walk = (c) => { out.push(c); for (const ch of c.children) walk(ch); };
  for (const r of cats.roots) walk(r);
  return out;
}

function descendants(c) {
  const out = [];
  const walk = (x) => { out.push(x); for (const ch of x.children) walk(ch); };
  walk(c);
  return out;
}

function noteCategories(fm, cats) {
  const out = [];
  for (const ref of asList(fm && fm.categories)) {
    const c = resolveCategory(cats, ref);
    if (c && !out.includes(c)) out.push(c);
  }
  return out;
}

function parseLensLine(text) {
  const lines = String(text || "").split("\n");
  const i = lines.indexOf("<!-- ZF_PERSIST_BEG_lens -->");
  const j = i >= 0 ? lines.indexOf("<!-- ZF_PERSIST_END_lens -->", i + 1) : -1;
  if (i < 0 || j < 0) return null;
  for (const ln of lines.slice(i + 1, j)) {
    const m = /^> lens: \[\[([^\]|]+)(?:\|[^\]]*)?\]\] · ([0-9a-f]{8}) · (\S+) · (\S+)/.exec(ln);
    if (m) return { categoryPath: m[1].replace(/\.md$/i, ""), hash: m[2], date: m[3], model: m[4] };
  }
  return null;
}

function cardStale(lens, cats) {
  if (!lens) return false;
  const c = resolveCategory(cats, `[[${lens.categoryPath}]]`);
  if (!c || ["deleted", "trashed", "gone"].includes(c.status)) return true;
  return c.lensHash !== lens.hash;
}

function openSuggestions(lines, notes, cats) {
  const out = [];
  for (const ln of lines) {
    let e;
    try { e = JSON.parse(ln); } catch { continue; }
    if (!e || e.op !== "suggest" || !e.citekey) continue;
    const n = notes.get(String(e.citekey));
    if (!n) continue;
    const c = resolveCategory(cats, String(e.remove || ""));
    if (!c || !noteCategories(n.fm, cats).includes(c)) continue;
    if (out.some((s) => s.citekey === String(e.citekey) && s.category === c)) continue;
    out.push({ citekey: String(e.citekey), category: c, why: String(e.why || ""), time: String(e.time || ""), path: n.path });
  }
  return out;
}

function categoryFileText(o) {
  const q = (v) => JSON.stringify(String(v));
  const fm = [["type", "category"], ["name", o.name], ["parent", o.parentLink || ""], ["status", o.status], ["created_by", o.createdBy],
    ["zotero_key", ""], ["lens_hash", ""]];
  const cw = String(o.classifyWhen || "").replace(/\s+/g, " ").trim() || "(describe when a paper belongs here)";
  return `---\n${fm.map(([k, v]) => `${k}: ${q(v)}`).join("\n")}\n---\n# ${o.name}\n\n## Classify when\n${cw}\n\n## Ask\n\n## Answer rules\n\n## Lessons\n\n## Changelog\n- ${o.day} created by ${o.createdBy}\n`;
}

function validateCategoryName(name) {
  const n = String(name || "").replace(/\s+/g, " ").trim();
  if (!n) return "Type a name";
  if ([...n].some((c) => BAD_CHARS.includes(c))) return "A name can't contain * \" \\ / < > : | ? # ^ [ ]";
  if (n.split(" ").length > 4) return "Keep the name to four words or fewer";
  return "";
}

function hubSummary(text) {
  const lines = stripFrontmatter(text).split("\n");
  const status = [];
  for (const ln of lines) {
    if (ln.startsWith("## ")) break;
    if (ln.trim()) status.push(ln.trim());
  }
  const section = (name) => {
    const i = lines.findIndex((l) => /^##\s/.test(l) && normHeading(l.replace(/^#+\s*/, "")) === name);
    if (i < 0) return [];
    const out = [];
    for (const l of lines.slice(i + 1)) {
      if (/^##\s/.test(l)) break;
      const m = /^- \[ \] (.*)$/.exec(l);
      if (m) out.push(m[1]);
    }
    return out;
  };
  return { status, needs: section("needs you"), suggestions: section("suggestions") };
}

function campaignLine(text) {
  for (const ln of stripFrontmatter(text).split("\n")) if (ln.trim()) return ln.trim();
  return "";
}

function holderLine(lock) {
  if (!lock || !lock.label) return "No hub has run yet";
  const t = lock.renewed ? new Date(lock.renewed) : null;
  const when = t && !isNaN(t.getTime()) ? ` (renewed ${t.toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit" })})` : "";
  return lock.released ? `${lock.label} released the hub lease${when}` : `${lock.label} holds the hub lease${when}`;
}

function isPdfBuffer(buf) {
  if (!buf || buf.byteLength < 5) return false;
  const b = new Uint8Array(buf, 0, 5);
  return String.fromCharCode(...b) === "%PDF-";
}

function rateLimitOf(events) {
  let hit = null;
  for (const ev of events || []) {
    if (ev && ev.event === "rate_limit") hit = ev.data && ev.data.status === "rejected" ? ev.data : null;
  }
  return hit;
}

function lensArgLabel(arg) {
  const s = String(arg || "");
  const i = s.indexOf("\n");
  if (i < 0) return s;
  const rest = s.slice(i + 1).replace(/\s+/g, " ").trim();
  return `${s.slice(0, i).trim()}: ${rest.length > 90 ? `${rest.slice(0, 90)}…` : rest}`;
}

class Bridge {
  constructor(plugin) { this.plugin = plugin; this.token = null; }

  get base() { return String(this.plugin.settings.bridgeUrl || "").trim().replace(/\/+$/, ""); }

  async fetchWithTimeout(url, init, ms) {
    if (!this.base) throw new Error("no Bridge URL yet: set it in Paper Desk's settings");
    const ctl = new AbortController();
    let timedOut = false;
    const timer = window.setTimeout(() => { timedOut = true; ctl.abort(); }, ms);
    try {
      return await fetch(url, Object.assign({}, init, { signal: ctl.signal }));
    } catch (e) {
      if (timedOut) {
        const t = new Error(`timed out after ${Math.round(ms / 1000)} s`);
        t.timeout = true;
        throw t;
      }
      throw e;
    } finally {
      window.clearTimeout(timer);
    }
  }

  async ensureToken() {
    if (this.token) return this.token;
    const res = await this.fetchWithTimeout(`${this.base}/token`, {}, 10000);
    if (!res.ok) {
      const e = new Error(`token handshake failed (${res.status})`);
      e.status = res.status;
      throw e;
    }
    this.token = (await res.json()).token;
    return this.token;
  }

  async call(method, path, body, ms) {
    const token = await this.ensureToken();
    const t0 = Date.now();
    const headers = { Authorization: `Bearer ${token}` };
    if (body !== undefined) headers["Content-Type"] = "application/json";
    let res;
    try {
      res = await this.fetchWithTimeout(`${this.base}${path}`, {
        method, headers, body: body !== undefined ? JSON.stringify(body) : undefined,
      }, ms || 15000);
    } catch (e) {
      this.plugin.log(`${method} ${path} failed: ${e.message}`);
      this.plugin.noteFailure();
      throw e;
    }
    const text = await res.text();
    let data = null;
    try { data = text ? JSON.parse(text) : null; } catch { data = null; }
    if (!res.ok || method !== "GET") this.plugin.log(`${method} ${path} → ${res.status} (${Date.now() - t0} ms)`);
    if (!res.ok) {
      const paperFeed = path.startsWith("/paper-feed/") && !!data && typeof data.error === "string";
      if (res.status === 401 && !paperFeed) this.token = null;
      let detail = data && (data.detail !== undefined ? data.detail : data.error);
      if (detail === undefined || detail === null) detail = text.slice(0, 200) || res.statusText;
      const e = new Error(`${res.status}: ${typeof detail === "string" ? detail : JSON.stringify(detail)}`);
      e.status = res.status;
      e.data = data;
      e.paperFeed = paperFeed;
      throw e;
    }
    return { status: res.status, data };
  }

  async health() {
    const res = await this.fetchWithTimeout(`${this.base}/health`, {}, 8000);
    if (!res.ok) {
      const e = new Error(`health returned ${res.status}`);
      e.status = res.status;
      throw e;
    }
    return res.json();
  }

  startJob(kind, arg, model) {
    // workspace = this vault's name; the bridge can use it to choose the folder a job runs in.
    const body = { kind, arg, workspace: this.plugin.app.vault.getName() };
    if (model) body.model = model;
    return this.call("POST", "/jobs", body).then((r) => r.data);
  }

  jobs(limit) { return this.call("GET", `/jobs?limit=${limit || 30}`).then((r) => (r.data && r.data.jobs) || []); }

  job(id, after) { return this.call("GET", `/jobs/${id}?after=${after || 0}`).then((r) => r.data); }

  reply(id, text) { return this.call("POST", `/jobs/${id}/reply`, { text }).then((r) => r.data); }

  cancelJob(id) { return this.call("DELETE", `/jobs/${id}`).then((r) => r.data); }

  pf(name, opts) {
    const o = opts || {};
    const qs = o.query ? `?${new URLSearchParams(o.query).toString()}` : "";
    return this.call(o.body !== undefined ? "POST" : "GET", `/paper-feed/api/${name}${qs}`, o.body, o.ms || 35000);
  }

  async upload(citekey, buffer, onProgress) {
    const token = await this.ensureToken();
    const url = `${this.base}/paper-feed/api/attach?citekey=${encodeURIComponent(citekey)}`;
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open("POST", url);
      xhr.setRequestHeader("Authorization", `Bearer ${token}`);
      xhr.setRequestHeader("Content-Type", "application/pdf");
      xhr.timeout = 120000;
      if (xhr.upload && onProgress) xhr.upload.onprogress = (ev) => { if (ev.lengthComputable) onProgress(ev.loaded / ev.total); };
      xhr.onload = () => {
        let data = null;
        try { data = xhr.responseText ? JSON.parse(xhr.responseText) : null; } catch { data = null; }
        this.plugin.log(`POST attach ${citekey} → ${xhr.status}`);
        if (xhr.status >= 200 && xhr.status < 300) { resolve({ status: xhr.status, data }); return; }
        const paperFeed = !!data && typeof data.error === "string";
        if (xhr.status === 401 && !paperFeed) this.token = null;
        const detail = data && (data.error !== undefined ? data.error : data.detail);
        const e = new Error(`${xhr.status}: ${detail || xhr.statusText || "upload failed"}`);
        e.status = xhr.status;
        e.data = data;
        e.paperFeed = paperFeed;
        reject(e);
      };
      xhr.onerror = () => { this.plugin.noteFailure(); reject(new TypeError("Failed to fetch")); };
      xhr.ontimeout = () => { const e = new Error("timed out after 120 s"); e.timeout = true; reject(e); };
      xhr.send(buffer);
    });
  }

  async testConnection() {
    const steps = [];
    const t0 = Date.now();
    const h = await this.health();
    steps.push(`health ok (${Date.now() - t0} ms)`);
    this.token = null;
    await this.ensureToken();
    steps.push("token ok");
    const t1 = Date.now();
    const r = await this.pf("status");
    steps.push(`paper-feed ok (${Date.now() - t1} ms, Zotero ${r.data && r.data.zotero_running ? "running" : "not running"})`);
    steps.push(`desktop Obsidian ${h.obsidian ? "open" : "closed"}`);
    return steps.join(" · ");
  }
}

class ConfirmModal extends Modal {
  constructor(app, opts) { super(app); this.opts = opts; }

  onOpen() {
    const { contentEl } = this;
    this.modalEl.addClass("pd-modal");
    this.setTitle(this.opts.title);
    for (const line of [].concat(this.opts.body || [])) contentEl.createEl("p", { text: line });
    const row = contentEl.createDiv({ cls: "pd-modal-actions" });
    row.createEl("button", { text: "Cancel" }).addEventListener("click", () => this.close());
    const ok = row.createEl("button", { cls: "mod-cta", text: this.opts.confirm || "OK" });
    ok.addEventListener("click", () => { this.close(); this.opts.onConfirm(); });
  }

  onClose() { this.contentEl.empty(); }
}

class TextModal extends Modal {
  constructor(app, opts) { super(app); this.opts = opts; }

  onOpen() {
    const { contentEl } = this;
    this.modalEl.addClass("pd-modal");
    this.setTitle(this.opts.title);
    if (this.opts.label) contentEl.createEl("p", { text: this.opts.label });
    const input = contentEl.createEl("textarea", { cls: "pd-textarea", attr: { rows: 3, placeholder: this.opts.placeholder || "" } });
    const row = contentEl.createDiv({ cls: "pd-modal-actions" });
    row.createEl("button", { text: "Cancel" }).addEventListener("click", () => this.close());
    const ok = row.createEl("button", { cls: "mod-cta", text: this.opts.confirm || "OK" });
    ok.addEventListener("click", () => { const v = input.value.trim(); this.close(); this.opts.onSubmit(v); });
    if (!Platform.isMobile) input.focus();
  }

  onClose() { this.contentEl.empty(); }
}

class CategoryPickerModal extends Modal {
  constructor(app, plugin, file) { super(app); this.plugin = plugin; this.file = file; }

  onOpen() {
    const { contentEl } = this;
    this.modalEl.addClass("pd-modal");
    const fm = (this.app.metadataCache.getFileCache(this.file) || {}).frontmatter || {};
    const cats = this.plugin.catalog();
    this.setTitle(`Categories: ${String(fm.title || this.file.basename)}`);
    const current = new Set(noteCategories(fm, cats).map((c) => c.path));
    const unresolved = asList(fm.categories).filter((ref) => !resolveCategory(cats, ref));
    contentEl.createEl("p", { cls: "pd-muted pd-small-text", text: "Ticked categories are Zotero collections for this paper. A removal waits 10 minutes before Zotero follows, so you can undo it." });
    const list = contentEl.createDiv({ cls: "pd-picker" });
    const boxes = [];
    for (const c of flattenTree(cats)) {
      if (c.status === "deleted") continue;
      const label = list.createEl("label", { cls: `pd-pick pd-depth-${Math.min(c.depth - 1, 3)}` });
      const box = label.createEl("input", { attr: { type: "checkbox" } });
      box.checked = current.has(c.path);
      label.createSpan({ text: c.name });
      if (c.status === "proposed") label.createSpan({ cls: "pd-chip pd-chip-warn", text: "proposed" });
      boxes.push([c, box]);
    }
    if (!boxes.length) list.createDiv({ cls: "pd-empty", text: "No categories yet." });
    if (unresolved.length) contentEl.createEl("p", { cls: "pd-warn", text: `Kept as they are (no category matches): ${unresolved.join(", ")}` });
    const row = contentEl.createDiv({ cls: "pd-modal-actions" });
    row.createEl("button", { text: "Cancel" }).addEventListener("click", () => this.close());
    const ok = row.createEl("button", { cls: "mod-cta", text: "Save" });
    ok.addEventListener("click", async () => {
      const picked = boxes.filter(([, b]) => b.checked).map(([c]) => c);
      this.close();
      try { await this.plugin.saveCategories(this.file, picked, unresolved); } catch (e) { new Notice(`Paper Desk: ${e.message}`, 8000); }
    });
  }

  onClose() { this.contentEl.empty(); }
}

class NewCategoryModal extends Modal {
  constructor(app, plugin, parentPath) { super(app); this.plugin = plugin; this.parentPath = parentPath || ""; }

  onOpen() {
    const { contentEl } = this;
    this.modalEl.addClass("pd-modal");
    this.setTitle("New category");
    const cats = this.plugin.catalog();
    const field = (label) => { const w = contentEl.createDiv({ cls: "pd-field" }); w.createEl("label", { cls: "pd-label", text: label }); return w; };
    const name = field("Name (one to four words)").createEl("input", { cls: "pd-input", attr: { type: "text", placeholder: "e.g. Graph rewiring" } });
    const parent = field("Parent").createEl("select", { cls: "dropdown pd-select" });
    parent.createEl("option", { text: "(top level)", value: "" });
    for (const c of flattenTree(cats)) {
      if (c.depth < 3 && c.status !== "deleted") parent.createEl("option", { text: `${"  ".repeat(c.depth - 1)}${c.name}`, value: c.path });
    }
    parent.value = this.parentPath;
    const cw = field("When does a paper belong here? One or two sentences for the classifier").createEl("textarea", { cls: "pd-textarea", attr: { rows: 3 } });
    const msg = contentEl.createDiv({ cls: "pd-reply-line is-bad" });
    const row = contentEl.createDiv({ cls: "pd-modal-actions" });
    row.createEl("button", { text: "Cancel" }).addEventListener("click", () => this.close());
    const ok = row.createEl("button", { cls: "mod-cta", text: "Create" });
    ok.addEventListener("click", async () => {
      try {
        const made = await this.plugin.createCategory(name.value, parent.value, cw.value);
        this.close();
        new Notice(`Paper Desk: made ${made.name}. The hub creates its Zotero collection at its next run.`, 8000);
      } catch (e) {
        msg.setText(String((e && e.message) || e));
      }
    });
    if (!Platform.isMobile) name.focus();
  }

  onClose() { this.contentEl.empty(); }
}

class JobCard extends Component {
  constructor(view, jobId, opts) {
    super();
    this.view = view;
    this.plugin = view.plugin;
    this.app = view.app;
    this.jobId = jobId;
    this.opts = opts || {};
    this.resultKey = null;
    this.stepsKey = null;
    this.replyOpen = false;
  }

  mount(container) {
    this.container = container;
    const el = container.createDiv({ cls: "pd-card pd-job" });
    this.el = el;
    const head = el.createDiv({ cls: "pd-row pd-job-head" });
    this.kindEl = head.createSpan({ cls: "pd-chip pd-kind" });
    this.argEl = head.createSpan({ cls: "pd-job-arg" });
    this.statusEl = head.createSpan({ cls: "pd-chip pd-status" });
    this.whenEl = el.createDiv({ cls: "pd-muted pd-small-text" });
    this.noticeEl = el.createDiv({ cls: "pd-notice" });
    this.stepsEl = el.createEl("ol", { cls: "pd-steps" });
    this.detailsEl = el.createEl("details", { cls: "pd-stream" });
    this.detailsEl.createEl("summary", { text: "Streamed text" });
    this.streamEl = this.detailsEl.createEl("pre", { cls: "pd-pre" });
    this.detailsEl.open = !!this.view.vm.open[this.jobId];
    this.detailsEl.addEventListener("toggle", () => { this.view.vm.open[this.jobId] = this.detailsEl.open; });
    this.resultEl = el.createDiv({ cls: "pd-result markdown-rendered" });
    this.view.wireLinks(this.resultEl, "");
    this.metaEl = el.createDiv({ cls: "pd-muted pd-small-text" });
    this.errorEl = el.createDiv({ cls: "pd-error" });
    this.replyWrap = el.createDiv({ cls: "pd-reply" });
    this.replyInput = this.replyWrap.createEl("textarea", { cls: "pd-textarea", attr: { rows: 2, placeholder: "Your answer" } });
    this.replyInput.value = this.view.vm.drafts[this.jobId] || "";
    this.replyInput.addEventListener("input", () => { this.view.vm.drafts[this.jobId] = this.replyInput.value; });
    this.sendBtn = this.view.netButton(this.replyWrap, "Send reply", () => this.sendReply(), { cls: "mod-cta" });
    const actions = el.createDiv({ cls: "pd-row pd-actions" });
    this.cancelBtn = this.view.netButton(actions, "Cancel job", () => this.cancel(), { cls: "mod-warning" });
    this.noteBtn = actions.createEl("button", { text: "Open note" });
    this.noteBtn.addEventListener("click", () => this.openNote());
    this.replyToggle = actions.createEl("button", { text: "Reply…" });
    this.replyToggle.addEventListener("click", () => { this.replyOpen = !this.replyOpen; this.update(); });
    if (this.opts.compact) {
      this.openBtn = actions.createEl("button", { text: "Details" });
      this.openBtn.addEventListener("click", () => this.view.openPanel({ type: "job", id: this.jobId }));
    }
    this.update();
    const j = this.job();
    if (j && !j.loaded) this.plugin.ensureDetail(this.jobId);
    return this;
  }

  job() { return this.plugin.jobs.get(this.jobId); }

  update() {
    const j = this.job();
    if (!j || !this.el) return;
    const status = j.status || "running";
    this.kindEl.setText(KIND_LABEL[j.kind] || j.kind || "job");
    this.argEl.setText(j.kind === "lit" && j.arg === "inbox" ? "Sort inbox" : (j.kind === "lens" ? lensArgLabel(j.arg) : (j.kind === "probe" ? `Probe: ${lensArgLabel(j.arg)}` : (j.arg || ""))));
    this.statusEl.setText(j.cancelling && status === "running" ? "Cancelling…" : (STATUS_LABEL[status] || status));
    for (const s of Object.keys(STATUS_LABEL)) this.statusEl.toggleClass(`pd-status-${s}`, s === status);
    const when = [];
    if (j.started) when.push(`started ${fmtEpoch(j.started)}`);
    if (j.finished && status !== "running") when.push(`finished ${fmtEpoch(j.finished)}`);
    if (j.model) when.push(j.model);
    this.whenEl.setText(when.join(" · "));
    this.renderNotice(j, status);
    const { steps, current } = stepsOf(j.events, j.kind === "lit" && j.arg !== "inbox" ? j.arg : "");
    const stepsKey = `${steps.join("|")}>${current}:${status}`;
    if (stepsKey !== this.stepsKey) {
      this.stepsKey = stepsKey;
      this.stepsEl.empty();
      for (const s of steps) {
        const li = this.stepsEl.createEl("li", { text: s });
        li.toggleClass("is-current", status === "running" && s === current);
      }
      this.stepsEl.toggle(steps.length > 0);
    }
    const text = transcriptOf(j.events);
    if (this.streamEl.textContent !== text) this.streamEl.setText(text || "(nothing yet)");
    this.detailsEl.toggle(!!text || status === "running");
    if (!j.loaded && j.live !== false) this.detailsEl.toggle(false);
    this.renderResult(j, status);
    const meta = [];
    if (j.cost_usd) meta.push(fmtCost(j.cost_usd));
    if (j.duration_ms && status !== "running") meta.push(`last turn ${fmtDuration(j.duration_ms)}`);
    if (j.started && j.finished && status !== "running") meta.push(`total ${fmtDuration((j.finished - j.started) * 1000)}`);
    if (j.live === false) meta.push(j.result ? "steps were lost in a bridge restart; the result is kept" : "steps were lost in a bridge restart");
    this.metaEl.setText(meta.join(" · "));
    this.errorEl.setText(j.error ? String(j.error) : "");
    this.errorEl.toggle(!!j.error);
    const showReply = status === "waiting_reply" || (status === "done" && this.replyOpen);
    this.replyWrap.toggle(showReply);
    this.cancelBtn.toggle(status === "running" || status === "waiting_reply");
    this.cancelBtn.setText(status === "waiting_reply" ? "Close job" : (j.cancelling ? "Cancelling…" : "Cancel job"));
    this.cancelBtn.dataset.reason = j.cancelling ? "cancelling" : "";
    this.noteBtn.toggle(j.kind === "lit" && !!j.arg && j.arg !== "inbox");
    this.replyToggle.toggle(status === "done");
    this.replyToggle.setText(this.replyOpen ? "Hide reply" : "Reply…");
    this.view.applyOnline(this.el);
  }

  renderNotice(j, status) {
    let text = "";
    let cls = "";
    const limit = status === "running" ? rateLimitOf(j.events) : null;
    if (limit) {
      text = `Usage limit reached; Claude continues after ${fmtEpoch(limit.resetsAt) || "the reset"}`;
      cls = "is-wait";
    } else if (j.kind === "lit" && j.arg !== "inbox") {
      if (status === "running") { text = "Writing the card; avoid editing this note"; cls = "is-busy"; }
      else if (status === "waiting_reply") { text = "Waiting for your reply"; cls = "is-ask"; }
      else if (status === "done") {
        const note = this.plugin.noteFor(j.arg);
        const fm = note && (this.app.metadataCache.getFileCache(note) || {}).frontmatter;
        if (fm && String(fm.status).toLowerCase() === "summarized") { text = "Done: the note has its card"; cls = "is-ok"; }
        else { text = "Waiting for sync"; cls = "is-wait"; }
      }
    } else if (j.kind === "lens" && status === "done") {
      text = "Done: the lens file is updated";
      cls = "is-ok";
    } else if (status === "waiting_reply") { text = "Waiting for your reply"; cls = "is-ask"; }
    this.noticeEl.setText(text);
    this.noticeEl.className = `pd-notice ${cls}`;
    this.noticeEl.toggle(!!text);
  }

  renderResult(j, status) {
    const res = j.result && j.result.result ? String(j.result.result) : "";
    const key = `${res.length}:${res.slice(0, 64)}:${status}`;
    if (key === this.resultKey) return;
    this.resultKey = key;
    this.resultEl.empty();
    if (this.mdChild) { this.removeChild(this.mdChild); this.mdChild = null; }
    if (!res || status === "running") { this.resultEl.toggle(false); return; }
    this.resultEl.toggle(true);
    this.mdChild = this.addChild(new Component());
    MarkdownRenderer.render(this.app, res, this.resultEl, "", this.mdChild).catch((e) => {
      this.resultEl.setText(res);
      this.plugin.log(`render failed: ${e.message}`);
    });
  }

  async sendReply() {
    const text = this.replyInput.value.trim();
    if (!text) { new Notice("Paper Desk: type an answer first"); return; }
    try {
      await this.plugin.bridge.reply(this.jobId, text);
      this.view.vm.drafts[this.jobId] = "";
      this.replyInput.value = "";
      this.replyOpen = false;
      const j = this.job();
      if (j) { j.status = "running"; j.detailStatus = "running"; j.result = null; j.error = null; }
      this.plugin.kick();
    } catch (e) {
      new Notice(`Paper Desk: ${explainError(e, this.plugin.settings.bridgeUrl)}`, 8000);
    }
    this.plugin.refreshViews("job", this.jobId);
  }

  async cancel() {
    try {
      const r = await this.plugin.bridge.cancelJob(this.jobId);
      const j = this.job();
      if (j && r) { j.status = r.status || j.status; j.cancelling = !!r.cancelling; }
      this.plugin.kick();
    } catch (e) {
      new Notice(`Paper Desk: ${explainError(e, this.plugin.settings.bridgeUrl)}`, 8000);
    }
    this.plugin.refreshViews("job", this.jobId);
  }

  openNote() {
    const j = this.job();
    if (!j) return;
    const file = this.plugin.noteFor(j.arg);
    if (!file) { new Notice("Paper Desk: the note isn't on this device yet; waiting for sync"); return; }
    this.view.openFile(file);
  }
}

class LitTab {
  constructor(view) { this.view = view; this.plugin = view.plugin; this.app = view.app; }

  alive() { return this.view.current === this; }

  mount(el) {
    this.noteEl = el.createDiv({ cls: "pd-section" });
    this.jobsHead = el.createEl("h4", { cls: "pd-h", text: "LIT jobs" });
    this.jobsEl = el.createDiv({ cls: "pd-cards" });
    const head = el.createDiv({ cls: "pd-row pd-section-head" });
    this.countEl = head.createEl("h4", { cls: "pd-h", text: "Reading queue" });
    this.view.netButton(head, "Sort inbox", () => this.plugin.confirmLit("inbox", "the clipped notes in your inbox"), { cls: "pd-small" });
    const filter = el.createEl("input", { cls: "pd-input", attr: { type: "search", placeholder: "Filter by title or citekey" } });
    filter.value = this.view.vm.filter;
    filter.addEventListener("input", () => { this.view.vm.filter = filter.value; this.renderQueue(true); });
    const row = el.createDiv({ cls: "pd-row pd-filters" });
    this.catSelect = row.createEl("select", { cls: "dropdown pd-select" });
    this.catSelect.addEventListener("change", () => { this.view.vm.catFilter = this.catSelect.value; this.renderQueue(true); });
    this.pdfToggle = row.createEl("button", { cls: "pd-small", text: "Needs PDF" });
    this.pdfToggle.addEventListener("click", () => { this.view.vm.needsPdf = !this.view.vm.needsPdf; this.renderQueue(true); });
    this.queueEl = el.createDiv({ cls: "pd-list" });
    this.update();
    this.reloadLens();
  }

  reloadLens() {
    if (this.plugin.lens && !this.plugin.lensDirty) return;
    this.plugin.loadLens().then(() => { if (this.alive()) { this.noteSig = null; this.renderNote(); this.renderQueue(true); } })
      .catch((e) => this.plugin.log(`lens data failed: ${e.message}`));
  }

  update(kind) {
    if (kind === "vault") this.reloadLens();
    this.renderNote();
    this.renderJobs();
    this.renderQueue(false);
  }

  jobFor(citekey) { return this.plugin.latestJob("lit", citekey); }

  jobLine(job) {
    if (!job) return "";
    if (job.status === "running") return job.cancelling ? "Cancelling…" : "Writing the card; avoid editing this note";
    if (job.status === "waiting_reply") return "Waiting for your reply (see LIT jobs above)";
    if (job.status === "done") return "Carded on the desktop; waiting for sync";
    return "";
  }

  summarizeReason(row, job) {
    if (!row.citekey) return "No citekey";
    if (!row.pdf) return "No PDF yet";
    if (job && job.status === "running") return "Already summarizing";
    if (job && job.status === "waiting_reply") return "Waiting for your reply";
    return "";
  }

  attachLine(parent, citekey) {
    const a = citekey ? this.plugin.attachState[citekey] : null;
    if (a) parent.createDiv({ cls: `pd-notice ${a.cls || ""}`, text: a.text });
  }

  renderNote() {
    const file = this.app.workspace.getActiveFile();
    const fm = file && (this.app.metadataCache.getFileCache(file) || {}).frontmatter;
    const citekey = fm && fm.citekey ? String(fm.citekey) : "";
    const job = citekey ? this.jobFor(citekey) : null;
    const managed = !!(fm && fm.type === "literature" && fm["zotero-key"]);
    const cats = managed ? noteCategories(fm, this.plugin.catalog()).map((c) => c.name) : [];
    const card = managed && this.plugin.lens ? this.plugin.lens.cards.get(file.path) : null;
    const att = citekey ? this.plugin.attachState[citekey] : null;
    const row = citekey ? { citekey, pdf: hasPdf(fm), title: String(fm.title || file.basename), status: String(fm.status || "") } : null;
    const sig = JSON.stringify([file && file.path, row, cats, card && [card.stale, card.lens.hash], att, job && [job.id, job.status, job.cancelling], this.plugin.online]);
    if (sig === this.noteSig) return;
    this.noteSig = sig;
    this.noteEl.empty();
    this.noteEl.toggle(!!row);
    if (!row) return;
    const box = this.noteEl.createDiv({ cls: "pd-card pd-this-note" });
    box.createDiv({ cls: "pd-eyebrow", text: "This note" });
    box.createDiv({ cls: "pd-title", text: row.title });
    const chips = box.createDiv({ cls: "pd-chips" });
    chips.createSpan({ cls: "pd-chip", text: citekey });
    if (row.status) chips.createSpan({ cls: `pd-chip pd-note-${row.status.toLowerCase()}`, text: row.status });
    chips.createSpan({ cls: row.pdf ? "pd-chip pd-chip-ok" : "pd-chip pd-chip-warn", text: row.pdf ? "PDF" : "No PDF yet" });
    for (const n of cats) chips.createSpan({ cls: "pd-chip pd-cat-chip", text: n });
    if (card && card.stale) chips.createSpan({ cls: "pd-chip pd-chip-warn", text: "card stale" });
    const line = this.jobLine(job);
    if (line) box.createDiv({ cls: "pd-notice is-busy", text: line });
    this.attachLine(box, citekey);
    const actions = box.createDiv({ cls: "pd-row pd-actions" });
    const reason = this.summarizeReason(row, job);
    this.view.netButton(actions, "Summarize", () => this.plugin.confirmLit(citekey, row.title), { cls: "mod-cta", reason });
    if (managed) actions.createEl("button", { text: "Edit categories" }).addEventListener("click", () => this.plugin.editCategories(file));
    if (managed && !row.pdf) actions.createEl("button", { text: "Add PDF" }).addEventListener("click", () => this.plugin.pickPdf(citekey));
    if (reason) actions.createSpan({ cls: "pd-muted pd-small-text", text: reason });
    if (row.pdf) this.probeBox(box, citekey);
  }

  probeBox(parent, citekey) {
    const vm = this.view.vm;
    vm.probeDrafts = vm.probeDrafts || {};
    const box = parent.createDiv({ cls: "pd-refine" });
    const ta = box.createEl("textarea", { cls: "pd-textarea", attr: { rows: 2, placeholder: "Your question or guess about this paper (or leave empty)" } });
    ta.value = vm.probeDrafts[citekey] || "";
    ta.addEventListener("input", () => { vm.probeDrafts[citekey] = ta.value; });
    const acts = box.createDiv({ cls: "pd-row pd-actions" });
    this.view.netButton(acts, "Probe", async () => {
      const q = ta.value.replace(/\r\n/g, "\n").trim();
      const id = await this.plugin.startJob("probe", q ? `${citekey}\n${q}` : citekey);
      if (id) { vm.probeDrafts[citekey] = ""; ta.value = ""; this.renderJobs(); }
    });
  }

  renderJobs() {
    const day = Date.now() / 1000 - 86400;
    const ids = this.plugin.sortedJobs()
      .filter((j) => (j.kind === "lit" || j.kind === "probe") && (j.status === "running" || j.status === "waiting_reply" || (j.started || 0) > day))
      .slice(0, 6).map((j) => j.id);
    this.jobsHead.toggle(ids.length > 0);
    this.view.syncCards(this.jobsEl, ids, { compact: true });
  }

  renderCatOptions(cats) {
    const sig = cats.list.map((c) => `${c.path}|${c.name}|${c.depth}`).join(";");
    const vm = this.view.vm;
    if (sig !== this.catOptSig) {
      this.catOptSig = sig;
      this.catSelect.empty();
      this.catSelect.createEl("option", { text: "All categories", value: "" });
      for (const c of flattenTree(cats)) this.catSelect.createEl("option", { text: `${"  ".repeat(c.depth - 1)}${c.name}`, value: c.path });
    }
    if (vm.catFilter && !cats.list.some((c) => c.path === vm.catFilter)) vm.catFilter = "";
    this.catSelect.value = vm.catFilter || "";
  }

  renderQueue(force) {
    const vm = this.view.vm;
    const filter = vm.filter.trim().toLowerCase();
    const cats = this.plugin.catalog();
    this.renderCatOptions(cats);
    const sel = vm.catFilter ? cats.list.find((c) => c.path === vm.catFilter) : null;
    const want = sel ? new Set(descendants(sel).map((c) => c.path)) : null;
    const lens = this.plugin.lens;
    const queue = this.plugin.readingQueue();
    const rows = queue
      .filter((r) => !filter || r.title.toLowerCase().includes(filter) || r.citekey.toLowerCase().includes(filter))
      .filter((r) => !vm.needsPdf || !r.pdf)
      .map((r) => {
        const file = this.app.vault.getFileByPath(r.path);
        const fm = file ? ((this.app.metadataCache.getFileCache(file) || {}).frontmatter || {}) : {};
        const cs = noteCategories(fm, cats);
        const card = lens ? lens.cards.get(r.path) : null;
        return Object.assign({}, r, { cats: cs.map((c) => c.name), catPaths: cs.map((c) => c.path), stale: !!(card && card.stale), managed: !!fm["zotero-key"] });
      })
      .filter((r) => !want || r.catPaths.some((p) => want.has(p)));
    const jobs = rows.map((r) => { const j = r.citekey ? this.jobFor(r.citekey) : null; return j ? [j.id, j.status, j.cancelling] : null; });
    const att = rows.map((r) => this.plugin.attachState[r.citekey] || null);
    const sig = JSON.stringify([rows, jobs, att, vm.needsPdf, vm.catFilter, this.plugin.online]);
    if (!force && sig === this.queueSig) return;
    this.queueSig = sig;
    const missing = queue.filter((r) => !r.pdf).length;
    this.pdfToggle.toggleClass("is-active", !!vm.needsPdf);
    this.pdfToggle.setText(missing ? `Needs PDF (${missing})` : "Needs PDF");
    this.countEl.setText(`Reading queue (${rows.length})`);
    this.queueEl.empty();
    if (!rows.length) {
      this.queueEl.createDiv({ cls: "pd-empty", text: filter || sel ? "Nothing matches the filter." : (vm.needsPdf ? "Every paper in the queue has its PDF." : "Nothing unread or in progress.") });
      return;
    }
    for (const row of rows) {
      const job = row.citekey ? this.jobFor(row.citekey) : null;
      const item = this.queueEl.createDiv({ cls: "pd-item" });
      const main = item.createDiv({ cls: "pd-item-main" });
      const title = main.createEl("a", { cls: "pd-title pd-link", text: row.title, href: "#" });
      title.addEventListener("click", (ev) => { ev.preventDefault(); this.view.openPath(row.path); });
      main.createDiv({ cls: "pd-sub", text: [row.citekey, row.topic].filter(Boolean).join(" · ") });
      const chips = main.createDiv({ cls: "pd-chips" });
      chips.createSpan({ cls: `pd-chip pd-note-${row.status}`, text: row.status });
      if (row.feed) chips.createSpan({ cls: "pd-chip", text: `feed ${row.feed}` });
      else if (row.added) chips.createSpan({ cls: "pd-chip", text: `added ${row.added}` });
      chips.createSpan({ cls: row.pdf ? "pd-chip pd-chip-ok" : "pd-chip pd-chip-warn", text: row.pdf ? "PDF" : "No PDF yet" });
      for (const n of row.cats) chips.createSpan({ cls: "pd-chip pd-cat-chip", text: n });
      if (row.stale) chips.createSpan({ cls: "pd-chip pd-chip-warn", text: "card stale" });
      const line = this.jobLine(job);
      if (line) main.createDiv({ cls: "pd-notice is-busy", text: line });
      this.attachLine(main, row.citekey);
      const actions = item.createDiv({ cls: "pd-item-actions" });
      const reason = this.summarizeReason(row, job);
      this.view.netButton(actions, "Summarize", () => this.plugin.confirmLit(row.citekey, row.title), { reason });
      if (row.managed) {
        const f = this.app.vault.getFileByPath(row.path);
        actions.createEl("button", { text: "Edit categories" }).addEventListener("click", () => { if (f) this.plugin.editCategories(f); });
      }
      if (!row.pdf && row.citekey && row.managed) actions.createEl("button", { text: "Add PDF" }).addEventListener("click", () => this.plugin.pickPdf(row.citekey));
      if (reason && reason !== "Already summarizing" && reason !== "No PDF yet") actions.createSpan({ cls: "pd-muted pd-small-text", text: reason });
    }
  }
}

class LensTab {
  constructor(view) { this.view = view; this.plugin = view.plugin; this.app = view.app; }

  alive() { return this.view.current === this; }

  mount(el) {
    this.hubEl = el.createDiv({ cls: "pd-section pd-hub" });
    this.actionsEl = el.createDiv({ cls: "pd-row pd-actions" });
    this.treeHead = el.createEl("h4", { cls: "pd-h", text: "Categories" });
    this.treeEl = el.createDiv({ cls: "pd-tree" });
    this.rulesHead = el.createEl("h4", { cls: "pd-h", text: "Card and classifier rules" });
    this.rulesEl = el.createDiv({ cls: "pd-tree" });
    this.jobsHead = el.createEl("h4", { cls: "pd-h", text: "LENS jobs" });
    this.jobsEl = el.createDiv({ cls: "pd-cards" });
    this.render();
    this.load();
  }

  async load() {
    try { await this.plugin.loadLens(); } catch (e) { this.plugin.log(`lens data failed: ${e.message}`); }
    if (this.alive()) this.render();
  }

  update(kind) {
    if (kind === "vault") { this.load(); return; }
    if (kind === "jobs" || kind === "job") this.renderJobs();
    if (kind === "health") this.renderActions();
  }

  render() {
    this.renderHub();
    this.renderActions();
    this.renderTree();
    this.renderRules();
    this.renderJobs();
  }

  staleCards() {
    const L = this.plugin.lens;
    return L ? Array.from(L.cards.values()).filter((c) => c.stale && c.citekey) : [];
  }

  renderHub() {
    const L = this.plugin.lens;
    this.hubEl.empty();
    if (!L) { this.hubEl.createDiv({ cls: "pd-empty", text: "Loading…" }); return; }
    const card = this.hubEl.createDiv({ cls: "pd-card" });
    card.createDiv({ cls: "pd-eyebrow", text: "Hub" });
    card.createDiv({ text: holderLine(L.lock) });
    for (const s of L.hub.status.slice(1, 3)) card.createDiv({ cls: "pd-muted pd-small-text", text: s.replace(/\*\*/g, "") });
    if (L.campaign) {
      const c = card.createDiv({ cls: "pd-small-text" });
      c.createSpan({ cls: "pd-strong", text: "Campaign: " });
      renderLinked(c, L.campaign.replace(/\*\*/g, ""), (t) => this.view.openPath(`${CATS_DIR}/${t}.md`));
    }
    if (L.hub.needs.length) {
      const d = card.createEl("details", { cls: "pd-fold" });
      d.open = !!this.view.vm.open.hubNeeds;
      d.addEventListener("toggle", () => { this.view.vm.open.hubNeeds = d.open; });
      d.createEl("summary", { text: `The hub needs you (${L.hub.needs.length})` });
      const body = d.createDiv();
      for (const n of L.hub.needs) body.createDiv({ cls: "pd-item-sub pd-small-text", text: n });
      const open = body.createEl("button", { cls: "pd-small", text: "Open _Hub" });
      open.addEventListener("click", () => this.view.openPath(HUB_PAGE));
    }
    if (L.suggestions.length) {
      const d = card.createEl("details", { cls: "pd-fold" });
      d.open = this.view.vm.open.hubSugg !== false;
      d.addEventListener("toggle", () => { this.view.vm.open.hubSugg = d.open; });
      d.createEl("summary", { text: `Removal suggestions (${L.suggestions.length})` });
      const body = d.createDiv();
      for (const s of L.suggestions) {
        const row = body.createDiv({ cls: "pd-item-sub" });
        row.createDiv({ cls: "pd-small-text", text: `${s.citekey}: remove “${s.category.name}”${s.why ? ` (${s.why})` : ""}` });
        const acts = row.createDiv({ cls: "pd-row pd-actions" });
        acts.createEl("button", { cls: "pd-small", text: "Open note" }).addEventListener("click", () => this.view.openPath(s.path));
        acts.createEl("button", { cls: "pd-small mod-warning", text: "Remove it" }).addEventListener("click", () => this.removeSuggested(s));
      }
    }
  }

  renderActions() {
    const L = this.plugin.lens;
    this.actionsEl.empty();
    this.actionsEl.createEl("button", { text: "New category" }).addEventListener("click", () => new NewCategoryModal(this.app, this.plugin, "").open());
    const stale = this.staleCards();
    this.view.netButton(this.actionsEl, stale.length ? `Re-run stale (${stale.length})` : "Re-run stale", () => this.rerunStale(),
      { reason: stale.length ? "" : "No stale cards" });
    this.view.netButton(this.actionsEl, "Sync now", () => this.plugin.syncNow(false));
    const breaker = L && [...L.hub.status, ...L.hub.needs].some((s) => /circuit breaker/i.test(s));
    if (breaker) this.view.netButton(this.actionsEl, "Sync now, allow deletes", () => this.confirmDeletes(), { cls: "mod-warning" });
    const q = this.plugin.staleQueue.length + (this.plugin.staleCurrent ? 1 : 0);
    if (q) this.actionsEl.createSpan({ cls: "pd-muted pd-small-text", text: `Re-running ${q} stale card${q === 1 ? "" : "s"}, one at a time` });
  }

  renderTree() {
    const L = this.plugin.lens;
    this.treeEl.empty();
    if (!L) return;
    const staleBy = new Map();
    for (const c of L.cards.values()) {
      if (!c.stale) continue;
      const cat = resolveCategory(L.cats, `[[${c.lens.categoryPath}]]`);
      if (cat) staleBy.set(cat.path, (staleBy.get(cat.path) || 0) + 1);
    }
    const sugBy = new Map();
    for (const s of L.suggestions) sugBy.set(s.category.path, (sugBy.get(s.category.path) || 0) + 1);
    for (const c of flattenTree(L.cats)) this.catRow(c, staleBy.get(c.path) || 0, sugBy.get(c.path) || 0);
    if (!L.cats.list.length) this.treeEl.createDiv({ cls: "pd-empty", text: "No categories yet. Make one with New category." });
  }

  catRow(c, stale, sugg) {
    const L = this.plugin.lens;
    const vm = this.view.vm;
    const open = !!vm.lensOpen[c.path];
    const row = this.treeEl.createDiv({ cls: `pd-cat pd-depth-${Math.min(c.depth - 1, 3)}` });
    const head = row.createEl("button", { cls: "pd-cat-head" });
    head.createSpan({ cls: "pd-cat-arrow", text: open ? "▾" : "▸" });
    head.createSpan({ cls: "pd-cat-name", text: c.name });
    const n = L.members.get(c.path) || 0;
    head.createSpan({ cls: "pd-chip", text: `${n} paper${n === 1 ? "" : "s"}` });
    if (c.status === "proposed") head.createSpan({ cls: "pd-chip pd-chip-warn", text: "proposed" });
    if (c.status === "deleted") head.createSpan({ cls: "pd-chip pd-chip-bad", text: "being deleted" });
    if (!c.key && c.status !== "deleted") head.createSpan({ cls: "pd-chip", text: "no collection yet" });
    if (stale) head.createSpan({ cls: "pd-chip pd-chip-warn", text: `${stale} stale` });
    if (sugg) head.createSpan({ cls: "pd-chip pd-chip-warn", text: `${sugg} suggestion${sugg === 1 ? "" : "s"}` });
    head.addEventListener("click", () => { vm.lensOpen[c.path] = !open; this.renderTree(); });
    if (!open) return;
    const body = row.createDiv({ cls: "pd-cat-body" });
    const det = L.details.get(c.path) || { rows: [], classifyWhen: "" };
    if (det.classifyWhen) body.createDiv({ cls: "pd-muted pd-small-text", text: det.classifyWhen });
    if (det.rows.length) {
      const ol = body.createEl("ol", { cls: "pd-rows" });
      for (const r of det.rows) {
        const li = ol.createEl("li");
        li.createSpan({ cls: "pd-strong", text: `${r.label}: ` });
        li.createSpan({ text: r.question });
      }
    } else {
      body.createDiv({ cls: "pd-muted pd-small-text", text: c.parent ? "No questions of its own; cards use its parent's questions." : "No questions of its own; cards use the default questions." });
    }
    const actions = body.createDiv({ cls: "pd-row pd-actions" });
    actions.createEl("button", { text: "Open file" }).addEventListener("click", () => this.view.openPath(c.path));
    if (c.status === "proposed") {
      actions.createEl("button", { cls: "mod-cta", text: "Accept" }).addEventListener("click", () => this.setStatus(c, "active"));
      actions.createEl("button", { cls: "mod-warning", text: "Reject" }).addEventListener("click", () => this.confirmTombstone(c, "Reject"));
    }
    if (c.status !== "deleted") actions.createEl("button", { cls: "mod-warning", text: "Delete" }).addEventListener("click", () => this.confirmTombstone(c, "Delete"));
    if (c.depth < 3 && c.status !== "deleted") actions.createEl("button", { text: "New sub-category" }).addEventListener("click", () => new NewCategoryModal(this.app, this.plugin, c.path).open());
    this.refineBox(body, c.path, c.basename, `Tell Claude how to change the ${c.name} lens, e.g. “ask for the energy per inference”, or “new sub-category Spin waves: …”`);
  }

  renderRules() {
    this.rulesEl.empty();
    for (const [base, label] of [["_Base", "Card format and shared rules"], ["_Classifier", "How papers are classified"]]) {
      const path = `${CATS_DIR}/${base}.md`;
      if (!this.app.vault.getFileByPath(path)) continue;
      const vm = this.view.vm;
      const open = !!vm.lensOpen[path];
      const row = this.rulesEl.createDiv({ cls: "pd-cat" });
      const head = row.createEl("button", { cls: "pd-cat-head" });
      head.createSpan({ cls: "pd-cat-arrow", text: open ? "▾" : "▸" });
      head.createSpan({ cls: "pd-cat-name", text: label });
      head.addEventListener("click", () => { vm.lensOpen[path] = !open; this.renderRules(); });
      if (!open) continue;
      const body = row.createDiv({ cls: "pd-cat-body" });
      const actions = body.createDiv({ cls: "pd-row pd-actions" });
      actions.createEl("button", { text: "Open file" }).addEventListener("click", () => this.view.openPath(path));
      this.refineBox(body, path, base, base === "_Base" ? "e.g. “allow ≈ for rounded numbers”" : "e.g. “prefer the platform over the application for primary”");
    }
  }

  refineBox(parent, key, basename, placeholder) {
    const vm = this.view.vm;
    const box = parent.createDiv({ cls: "pd-refine" });
    const ta = box.createEl("textarea", { cls: "pd-textarea", attr: { rows: 3, placeholder } });
    ta.value = vm.lensDrafts[key] || "";
    ta.addEventListener("input", () => { vm.lensDrafts[key] = ta.value; });
    const acts = box.createDiv({ cls: "pd-row pd-actions" });
    this.view.netButton(acts, "Refine with Claude", async () => {
      const text = ta.value.replace(/\r\n/g, "\n").trim();
      if (!text) { new Notice("Paper Desk: tell Claude what to change first"); return; }
      const arg = `${basename}\n${text}`;
      if (arg.length > 4000) { new Notice("Paper Desk: keep the instruction under 4000 characters"); return; }
      const id = await this.plugin.startJob("lens", arg);
      if (id) { vm.lensDrafts[key] = ""; ta.value = ""; this.renderJobs(); }
    }, { cls: "mod-cta" });
  }

  renderJobs() {
    if (!this.jobsEl) return;
    const ids = this.plugin.sortedJobs().filter((j) => j.kind === "lens").slice(0, 4).map((j) => j.id);
    this.jobsHead.toggle(ids.length > 0);
    this.view.syncCards(this.jobsEl, ids, { compact: true });
  }

  async setStatus(c, status) {
    const f = this.app.vault.getFileByPath(c.path);
    if (!f) { new Notice(`Paper Desk: ${c.name}'s file is gone`); return; }
    await this.app.fileManager.processFrontMatter(f, (fm) => { fm.status = status; });
    this.plugin.invalidateLens();
    new Notice(status === "deleted"
      ? `Paper Desk: ${c.name} is marked deleted; the hub carries it out at its next run`
      : `Paper Desk: ${c.name} is now ${status}`, 6000);
  }

  confirmTombstone(c, verb) {
    new ConfirmModal(this.app, {
      title: `${verb} “${c.name}”?`,
      body: [
        "This sets status: deleted in the category file.",
        "At its next run the hub moves the category's papers up to its parent, puts the Zotero collection in the trash and files the category under _Deleted. A category with sub-categories is refused until they're gone.",
      ],
      confirm: verb,
      onConfirm: () => this.setStatus(c, "deleted").catch((e) => new Notice(`Paper Desk: ${e.message}`, 8000)),
    }).open();
  }

  rerunStale() {
    const cards = this.staleCards();
    if (!cards.length) { new Notice("Paper Desk: no stale cards"); return; }
    const model = this.plugin.settings.litModel || DEFAULTS.litModel;
    new ConfirmModal(this.app, {
      title: `Re-run ${cards.length} stale card${cards.length === 1 ? "" : "s"}?`,
      body: [`Each runs /lit with ${model} on the desktop, one at a time.`, cards.map((c) => c.citekey).join(", ")],
      confirm: "Re-run",
      onConfirm: () => { this.plugin.rerunStale(cards.map((c) => c.citekey)); this.renderActions(); },
    }).open();
  }

  confirmDeletes() {
    new ConfirmModal(this.app, {
      title: "Sync and allow deletes?",
      body: ["The hub held back more than three removals or deletions this run (its circuit breaker). Allowing deletes carries all of them out now.",
        "Check _Hub first if you didn't mean to remove that many."],
      confirm: "Allow deletes",
      onConfirm: () => this.plugin.syncNow(true).catch((e) => new Notice(`Paper Desk: ${explainError(e, this.plugin.settings.bridgeUrl)}`, 8000)),
    }).open();
  }

  removeSuggested(s) {
    new ConfirmModal(this.app, {
      title: `Remove “${s.category.name}” from ${s.citekey}?`,
      body: [s.why ? `Suggested because: ${s.why}` : "Suggested by the classifier.", "Zotero follows after 10 minutes, so you can still undo it."],
      confirm: "Remove",
      onConfirm: async () => {
        const f = this.app.vault.getFileByPath(s.path);
        if (!f) return;
        const fm = (this.app.metadataCache.getFileCache(f) || {}).frontmatter || {};
        const cats = this.plugin.catalog();
        const keep = noteCategories(fm, cats).filter((c) => c !== s.category);
        const unresolved = asList(fm.categories).filter((ref) => !resolveCategory(cats, ref));
        await this.plugin.saveCategories(f, keep, unresolved);
      },
    }).open();
  }
}

class FeedTab {
  constructor(view) {
    this.view = view;
    this.plugin = view.plugin;
    this.app = view.app;
    this.cache = view.feedCache;
  }

  get today() { return (this.cache.status && this.cache.status.today) || isoDay(new Date()); }

  alive() { return this.view.current === this; }

  mount(el) {
    const vm = this.view.vm;
    if (!vm.day) vm.day = this.today;
    this.lastOnline = this.plugin.online;
    this.daysEl = el.createDiv({ cls: "pd-days" });
    this.dayHead = el.createDiv({ cls: "pd-row pd-section-head" });
    this.previewEl = el.createDiv({ cls: "pd-cards" });
    this.requestsEl = el.createDiv({ cls: "pd-section" });
    this.formEl = el.createEl("details", { cls: "pd-section pd-fold" });
    this.formEl.open = !!vm.open.form;
    this.formEl.addEventListener("toggle", () => { vm.open.form = this.formEl.open; });
    this.formEl.createEl("summary", { text: "Shape this day" });
    this.formBody = this.formEl.createDiv();
    this.askEl = el.createDiv({ cls: "pd-section" });
    this.statusEl = el.createEl("details", { cls: "pd-section pd-fold" });
    this.statusEl.open = !!vm.open.status;
    this.statusEl.addEventListener("toggle", () => { vm.open.status = this.statusEl.open; });
    this.statusSummary = this.statusEl.createEl("summary", { text: "Status" });
    this.statusBody = this.statusEl.createDiv();
    this.historyEl = el.createDiv({ cls: "pd-section" });
    this.renderDays();
    this.renderDayHead();
    this.renderPreview();
    this.renderRequests();
    this.renderForm();
    this.renderAsk();
    this.renderStatus();
    this.renderHistory();
    this.load();
  }

  update(kind) {
    if (kind === "health") {
      const online = this.plugin.online;
      if (online === this.lastOnline) return;
      const was = this.lastOnline;
      this.lastOnline = online;
      if (online && was === false) this.load();
      else { this.renderPreview(); this.renderHistory(); }
      return;
    }
    if (kind === "vault") {
      this.renderDays();
      if (!this.plugin.online) this.renderPreview();
      return;
    }
    if (kind === "jobs" || kind === "job") this.renderAskJobs();
  }

  async load() {
    if (!this.plugin.online) { this.renderPreview(); return; }
    await this.loadStatus();
    await Promise.all([this.loadPreview(this.view.vm.day), this.loadHistory()]);
  }

  async loadStatus() {
    try {
      this.cache.status = (await this.plugin.bridge.pf("status")).data;
      this.cache.statusError = "";
    } catch (e) {
      this.cache.statusError = explainError(e, this.plugin.settings.bridgeUrl);
    }
    if (!this.alive()) return;
    if (!this.view.vm.day || this.view.vm.day < this.today) this.view.vm.day = this.today;
    this.renderDays();
    this.renderStatus();
    this.renderRequests();
  }

  async loadPreview(day) {
    try {
      const r = await this.plugin.bridge.pf("preview", { query: { date: day } });
      this.cache.preview[day] = { data: r.data, at: Date.now() };
    } catch (e) {
      this.cache.preview[day] = { error: explainError(e, this.plugin.settings.bridgeUrl), at: Date.now() };
    }
    if (this.alive() && this.view.vm.day === day) { this.renderPreview(); this.renderDayHead(); }
  }

  async loadHistory() {
    const days = this.view.vm.historyDays;
    try {
      this.cache.history[days] = { rows: (await this.plugin.bridge.pf("history", { query: { days } })).data || [] };
    } catch (e) {
      this.cache.history[days] = { error: explainError(e, this.plugin.settings.bridgeUrl) };
    }
    if (this.alive()) this.renderHistory();
  }

  selectDay(day) {
    this.view.vm.day = day;
    this.view.vm.form.date = "";
    this.renderDays();
    this.renderDayHead();
    this.renderPreview();
    this.renderRequests();
    this.renderForm();
    if (this.plugin.online) this.loadPreview(day);
  }

  hasDigest(day) { return !!this.app.vault.getFileByPath(normalizePath(`${FEED_DIR}/${day}.md`)); }

  renderDays() {
    const today = this.today;
    this.daysEl.empty();
    for (let i = 0; i < 7; i++) {
      const day = addDays(today, i);
      const c = dayChip(day, today);
      const b = this.daysEl.createEl("button", { cls: "pd-day" });
      b.createSpan({ cls: "pd-day-top", text: c.top });
      b.createSpan({ cls: "pd-day-num", text: c.bottom });
      if (this.hasDigest(day)) b.createSpan({ cls: "pd-day-mark", attr: { "aria-label": "digest exists" } });
      b.toggleClass("is-active", day === this.view.vm.day);
      b.addEventListener("click", () => this.selectDay(day));
    }
  }

  renderDayHead() {
    const day = this.view.vm.day;
    this.dayHead.empty();
    const title = this.dayHead.createDiv({ cls: "pd-grow" });
    title.createEl("h4", { cls: "pd-h", text: longDay(day) });
    const entry = this.cache.preview[day];
    const kind = entry && entry.data ? entry.data.kind : "";
    if (kind === "built") title.createSpan({ cls: "pd-chip pd-chip-ok", text: "built" });
    if (kind === "dry-run") title.createSpan({ cls: "pd-chip pd-chip-warn", text: "preview, not built yet" });
    const bs = this.cache.buildState;
    if (bs && bs.day === day) title.createSpan({ cls: "pd-chip", text: bs.text });
    this.view.netButton(this.dayHead, "Refresh", () => Promise.all([this.loadStatus(), this.loadPreview(day)]), { cls: "pd-small" });
    this.view.netButton(this.dayHead, "Build now", () => this.confirmBuild(day), { cls: "pd-small" });
  }

  renderPreview() {
    const day = this.view.vm.day;
    const entry = this.cache.preview[day];
    this.previewToken = (this.previewToken || 0) + 1;
    this.previewEl.empty();
    if (!this.plugin.online || (entry && entry.error)) { this.renderDigest(day, entry && entry.error); return; }
    if (!entry) { this.previewEl.createDiv({ cls: "pd-empty", text: "Loading…" }); return; }
    const pv = entry.data || {};
    if (pv.kind === "built") {
      const papers = (pv.papers || []).slice().sort((a, b) => a.rank - b.rank);
      if (!papers.length) this.previewEl.createDiv({ cls: "pd-empty", text: "The digest is empty." });
      for (const p of papers) this.paperCard(p, false);
      return;
    }
    if (pv.kind === "dry-run") {
      const info = this.previewEl.createDiv({ cls: "pd-card pd-muted" });
      info.createDiv({ text: `Preview from ${fmtWhen(utcDate(pv.created)) || "an earlier dry run"}: ${pv.need || 0} new of ${pv.count || 0}, ${pv.existing || 0} already picked.` });
      for (const w of pv.warnings || []) info.createDiv({ cls: "pd-warn", text: `⚠ ${w}` });
      for (const p of (pv.picks || []).slice().sort((a, b) => a.rank - b.rank)) this.paperCard(p, true);
      return;
    }
    this.previewEl.createDiv({ cls: "pd-empty", text: `Nothing built or previewed for ${longDay(day)} yet. It builds at 21:30 the evening before; Build now or Shape this day below.` });
  }

  async renderDigest(day, err) {
    const token = this.previewToken;
    const head = this.previewEl.createDiv({ cls: "pd-row" });
    head.createSpan({ cls: "pd-chip pd-chip-warn", text: "offline" });
    if (err) head.createSpan({ cls: "pd-muted pd-small-text", text: err });
    const file = this.app.vault.getFileByPath(normalizePath(`${FEED_DIR}/${day}.md`));
    if (!file) { this.previewEl.createDiv({ cls: "pd-empty", text: `No local digest for ${longDay(day)}.` }); return; }
    const box = this.previewEl.createDiv({ cls: "pd-digest markdown-rendered" });
    this.view.wireLinks(box, file.path);
    if (this.digestChild) this.view.removeChild(this.digestChild);
    this.digestChild = this.view.addChild(new Component());
    try {
      const md = (await this.app.vault.cachedRead(file)).replace(/^---\r?\n[\s\S]*?\r?\n---\r?\n?/, "");
      if (token !== this.previewToken) return;
      await MarkdownRenderer.render(this.app, md, box, file.path, this.digestChild);
    } catch (e) {
      box.setText(`Could not render ${file.path}: ${e.message}`);
    }
  }

  paperCard(p, dry) {
    const card = this.previewEl.createDiv({ cls: "pd-card pd-paper" });
    const top = card.createDiv({ cls: "pd-row" });
    top.createSpan({ cls: "pd-rank", text: `#${p.rank}` });
    if (p.slot) top.createSpan({ cls: "pd-chip", text: p.slot });
    if (!dry && p.state) top.createSpan({ cls: `pd-chip pd-state-${p.state}`, text: p.state });
    card.createDiv({ cls: "pd-title", text: p.title || "(untitled)" });
    const sub = authorsLine(p);
    if (sub) card.createDiv({ cls: "pd-sub", text: sub });
    const why = card.createDiv({ cls: "pd-why" });
    why.createSpan({ cls: "pd-strong", text: `${p.collection || "uncategorized"} · ` });
    renderLinked(why, p.rationale || "", (t) => this.view.openNote(t));
    if (!dry) this.pdfLine(card, p);
    for (const w of p.warnings || []) card.createDiv({ cls: "pd-warn", text: `⚠ ${w}` });
    const out = card.createDiv({ cls: "pd-reply-line" });
    const actions = card.createDiv({ cls: "pd-row pd-actions" });
    if (p.citekey) {
      const open = actions.createEl("button", { text: this.plugin.noteFor(p.citekey) ? "Open note" : "Open note (not on this device yet)" });
      open.addEventListener("click", () => this.view.openNote(p.citekey));
    }
    if (!dry) {
      for (const [kind, label] of [["liked", "Liked"], ["disliked", "Disliked"], ["read", "Read"]]) {
        this.view.netButton(actions, label, () => this.feedback(p, kind, out), { cls: "pd-small" });
      }
    }
    this.view.netButton(actions, "Dismiss", () => this.dismiss(p, out), { cls: "pd-small mod-warning" });
  }

  pdfLine(card, p) {
    const st = pdfState(p);
    const line = card.createDiv({ cls: "pd-pdf" });
    if (st.kind === "filed") {
      line.createSpan({ cls: "pd-chip pd-chip-ok", text: "PDF filed" });
      line.createSpan({ cls: "pd-muted pd-small-text", text: [st.file, st.source].filter(Boolean).join(" · ") });
    } else if (st.kind === "manual") {
      line.createSpan({ cls: "pd-chip pd-chip-warn", text: "PDF manual" });
      st.links.forEach((href) => externalLink(line, linkLabel(href), href));
    } else {
      line.createSpan({ cls: "pd-chip", text: "pending Zotero" });
      if (st.detail) line.createSpan({ cls: "pd-muted pd-small-text", text: st.detail });
    }
  }

  async feedback(p, kind, out) {
    try {
      const d = (await this.plugin.bridge.pf("feedback", { body: { paper: paperIdent(p), kind } })).data || {};
      out.setText(d.ok ? `Recorded ${d.recorded} for “${d.title}”: ${d.effect}.` : `Not recorded: ${d.error}`);
      out.className = d.ok ? "pd-reply-line is-ok" : "pd-reply-line is-bad";
      this.loadHistory();
    } catch (e) {
      out.setText(explainError(e, this.plugin.settings.bridgeUrl));
      out.className = "pd-reply-line is-bad";
    }
  }

  dismiss(p, out) {
    new TextModal(this.app, {
      title: "Dismiss this paper",
      label: `“${p.title}” will never be recommended again. Why? (it helps the ranking)`,
      placeholder: "off-topic, not my field, already read elsewhere…",
      confirm: "Dismiss",
      onSubmit: async (reason) => {
        try {
          const d = (await this.plugin.bridge.pf("dismiss", { body: { paper: paperIdent(p), reason } })).data || {};
          const dropped = (d.dropped_from || []).length ? ` Removed from ${d.dropped_from.join(", ")}.` : "";
          out.setText(d.ok ? `Dismissed “${d.title}”: ${d.note}.${dropped}` : `Not dismissed: ${d.error}`);
          out.className = d.ok ? "pd-reply-line is-ok" : "pd-reply-line is-bad";
          if (d.ok && (d.dropped_from || []).length) this.loadPreview(this.view.vm.day);
        } catch (e) {
          out.setText(explainError(e, this.plugin.settings.bridgeUrl));
          out.className = "pd-reply-line is-bad";
        }
      },
    }).open();
  }

  renderRequests() {
    const day = this.view.vm.day;
    const s = this.cache.status;
    this.requestsEl.empty();
    const reqs = s ? (s.upcoming_requests || []).filter((r) => r.date === day) : [];
    if (!reqs.length) { this.requestsEl.toggle(false); return; }
    this.requestsEl.toggle(true);
    this.requestsEl.createEl("h4", { cls: "pd-h", text: `Requests for ${longDay(day)} (they stack)` });
    for (const r of reqs) {
      const parts = [];
      if (r.count) parts.push(`${r.count} papers`);
      if ((r.topics || []).length) parts.push(`${r.topic_count || "all"} on ${r.topics.join(" / ")}`);
      const row = this.requestsEl.createDiv({ cls: "pd-item-sub" });
      row.createDiv({ text: parts.join(" · ") || "request" });
      if (r.text) row.createDiv({ cls: "pd-muted pd-small-text", text: `“${r.text}”` });
    }
    const actions = this.requestsEl.createDiv({ cls: "pd-row pd-actions" });
    this.view.netButton(actions, "Cancel requests for this day", () => this.confirmCancel(day), { cls: "pd-small mod-warning" });
  }

  confirmCancel(day) {
    new ConfirmModal(this.app, {
      title: `Cancel requests for ${longDay(day)}?`,
      body: "Every pending request for that day is switched off; the default count applies again.",
      confirm: "Cancel requests",
      onConfirm: async () => {
        try {
          const d = (await this.plugin.bridge.pf("cancel", { body: { date: day } })).data || {};
          new Notice(`Paper Desk: cancelled ${d.cancelled} request${d.cancelled === 1 ? "" : "s"} for ${d.date}`, 6000);
          this.showEcho([`Cancelled ${d.cancelled} request${d.cancelled === 1 ? "" : "s"} for ${longDay(d.date || day)}.`], "Cancelled");
        } catch (e) {
          new Notice(`Paper Desk: ${explainError(e, this.plugin.settings.bridgeUrl)}`, 8000);
        }
        this.loadStatus();
      },
    }).open();
  }

  renderForm() {
    const f = this.view.vm.form;
    const el = this.formBody;
    el.empty();
    const day = this.view.vm.day;
    const field = (label) => { const w = el.createDiv({ cls: "pd-field" }); w.createEl("label", { cls: "pd-label", text: label }); return w; };
    const date = field("Date").createEl("input", { cls: "pd-input", attr: { type: "date" } });
    date.value = f.date || day;
    date.addEventListener("change", () => { f.date = date.value; });
    const count = field("Total papers that day (1–10, optional)").createEl("input", { cls: "pd-input", attr: { type: "number", min: 1, max: 10, inputmode: "numeric" } });
    count.value = f.count;
    count.addEventListener("input", () => { f.count = count.value; });
    this.chipField(el, "Topics", f.topics);
    const tc = field("How many must match the topics (optional; default all)").createEl("input", { cls: "pd-input", attr: { type: "number", min: 1, max: 10, inputmode: "numeric" } });
    tc.value = f.topicCount;
    tc.addEventListener("input", () => { f.topicCount = tc.value; });
    const inc = field("arXiv ids or DOIs to include (one per line)").createEl("textarea", { cls: "pd-textarea", attr: { rows: 2 } });
    inc.value = f.includes;
    inc.addEventListener("input", () => { f.includes = inc.value; });
    this.chipField(el, "Topics to exclude", f.excludes);
    const note = field("Note (optional)").createEl("textarea", { cls: "pd-textarea", attr: { rows: 2 } });
    note.value = f.note;
    note.addEventListener("input", () => { f.note = note.value; });
    el.createDiv({ cls: "pd-muted pd-small-text", text: "Requests for the same day stack. The day's count is the total." });
    const actions = el.createDiv({ cls: "pd-row pd-actions" });
    this.view.netButton(actions, "Schedule", () => this.submitRequest(), { cls: "mod-cta" });
    this.view.netButton(actions, "Cancel requests for this date", () => this.confirmCancel(f.date || this.view.vm.day), { cls: "mod-warning" });
    this.formMsg = el.createDiv({ cls: "pd-reply-line" });
    this.echoEl = el.createDiv({ cls: "pd-echo" });
    if (this.cache.lastEcho) this.showEcho(this.cache.lastEcho.lines, this.cache.lastEcho.title);
  }

  chipField(parent, label, list) {
    const wrap = parent.createDiv({ cls: "pd-field" });
    wrap.createEl("label", { cls: "pd-label", text: label });
    const chips = wrap.createDiv({ cls: "pd-chips" });
    const row = wrap.createDiv({ cls: "pd-row" });
    const input = row.createEl("input", { cls: "pd-input pd-grow", attr: { type: "text", placeholder: "type, then Add" } });
    const add = row.createEl("button", { text: "Add" });
    const draw = () => {
      chips.empty();
      list.forEach((t, i) => {
        const c = chips.createSpan({ cls: "pd-chip pd-chip-x" });
        c.createSpan({ text: t });
        const x = c.createEl("button", { cls: "pd-chip-remove", text: "×", attr: { "aria-label": `Remove ${t}` } });
        x.addEventListener("click", () => { list.splice(i, 1); draw(); });
      });
    };
    const push = () => {
      const v = input.value.trim();
      if (v && !list.includes(v)) list.push(v);
      input.value = "";
      draw();
    };
    input.addEventListener("keydown", (ev) => { if (ev.key === "Enter") { ev.preventDefault(); push(); } });
    add.addEventListener("click", push);
    draw();
  }

  async submitRequest() {
    const f = this.view.vm.form;
    const say = (t) => { this.formMsg.setText(t); this.formMsg.className = "pd-reply-line is-bad"; };
    const body = { date: f.date || this.view.vm.day };
    if (String(f.count).trim() !== "") {
      const n = Number(f.count);
      if (!Number.isInteger(n) || n < 1 || n > 10) return say("The count must be a whole number from 1 to 10.");
      body.count = n;
    }
    if (f.topics.length) body.topics = f.topics.slice();
    if (String(f.topicCount).trim() !== "") {
      const n = Number(f.topicCount);
      if (!f.topics.length) return say("Add a topic before saying how many must match it.");
      if (!Number.isInteger(n) || n < 1 || (body.count && n > body.count)) return say("How many must match: a whole number, at most the count.");
      body.topic_count = n;
    }
    const inc = f.includes.split(/\n+/).map((s) => s.trim()).filter(Boolean);
    if (inc.length) body.include_ids = inc;
    if (f.excludes.length) body.exclude_topics = f.excludes.slice();
    if (f.note.trim()) body.note = f.note.trim();
    if (!body.count && !body.topics && !body.include_ids && !body.exclude_topics) {
      return say("Set a count, a topic, an id to include or a topic to exclude.");
    }
    this.formMsg.setText("");
    try {
      const d = (await this.plugin.bridge.pf("request", { body })).data || {};
      this.showEcho(echoLines(d), "Scheduled");
      Object.assign(f, { count: "", topics: [], topicCount: "", includes: "", excludes: [], note: "" });
      this.renderForm();
      this.loadStatus();
      if (d.date === this.view.vm.day) this.loadPreview(d.date);
    } catch (e) {
      say(explainError(e, this.plugin.settings.bridgeUrl));
    }
  }

  showEcho(lines, title) {
    this.cache.lastEcho = { lines, title };
    if (!this.echoEl) return;
    this.echoEl.empty();
    this.echoEl.createDiv({ cls: "pd-eyebrow", text: title });
    for (const l of lines) this.echoEl.createDiv({ text: l });
  }

  confirmBuild(day) {
    const s = this.cache.status;
    const llm = s && s.llm_today ? s.llm_today : null;
    const budget = llm && llm.budget ? llm.budget.calls : 2;
    const used = llm ? `${llm.calls} used today` : "usage unknown";
    new ConfirmModal(this.app, {
      title: `Build ${longDay(day)} now?`,
      body: [
        "A build picks papers, prefetches PDFs and files them in Zotero (Zotero must be open on the desktop).",
        `It spends part of the daily LLM budget: at most ${budget} small calls a day (${used}).`,
      ],
      confirm: "Build now",
      onConfirm: () => this.build(day),
    }).open();
  }

  async build(day) {
    let keys = new Set();
    try { keys = new Set(((await this.plugin.bridge.pf("status")).data.recent_runs || []).map(runKey)); } catch { keys = new Set(); }
    try {
      await this.plugin.bridge.pf("build", { body: { date: day } });
    } catch (e) {
      new Notice(`Paper Desk: ${explainError(e, this.plugin.settings.bridgeUrl)}`, 8000);
      return;
    }
    this.cache.buildState = { day, text: "building…" };
    if (this.alive()) this.renderDayHead();
    const deadline = Date.now() + 10 * 60000;
    let run = null;
    while (Date.now() < deadline && !run) {
      await sleep(3000);
      let s;
      try { s = (await this.plugin.bridge.pf("status")).data; } catch { continue; }
      this.cache.status = s;
      run = (s.recent_runs || []).find((x) => x.kind === "build" && x.date === day && x.finished && !keys.has(runKey(x))) || null;
    }
    this.cache.buildState = { day, text: run ? (run.ok ? "build finished" : "build failed") : "still building; check back later" };
    if (!this.alive()) return;
    this.renderDayHead();
    this.renderStatus();
    await this.loadPreview(day);
  }

  renderAsk() {
    this.askEl.empty();
    this.askEl.createEl("h4", { cls: "pd-h", text: "Ask about the feed" });
    const input = this.askEl.createEl("textarea", { cls: "pd-textarea", attr: { rows: 2, placeholder: "Anything the form can't express, e.g. “swap tomorrow's foundational pick for something on graph neural networks”" } });
    input.value = this.view.vm.askFeed;
    input.addEventListener("input", () => { this.view.vm.askFeed = input.value; });
    const actions = this.askEl.createDiv({ cls: "pd-row pd-actions" });
    this.view.netButton(actions, "Ask Claude", async () => {
      const text = input.value.trim();
      if (!text) { new Notice("Paper Desk: type a request first"); return; }
      const id = await this.plugin.startJob("feed", text);
      if (id) { this.view.vm.askFeed = ""; input.value = ""; this.renderAskJobs(); }
    }, { cls: "mod-cta" });
    this.askJobsEl = this.askEl.createDiv({ cls: "pd-cards" });
    this.renderAskJobs();
  }

  renderAskJobs() {
    if (!this.askJobsEl) return;
    const ids = this.plugin.sortedJobs().filter((j) => j.kind === "feed").slice(0, 3).map((j) => j.id);
    this.view.syncCards(this.askJobsEl, ids, { compact: true });
  }

  renderStatus() {
    const s = this.cache.status;
    this.statusBody.empty();
    if (!s) {
      this.statusSummary.setText(`Status${this.cache.statusError ? `: ${this.cache.statusError}` : ""}`);
      return;
    }
    const llm = s.llm_today || {};
    const budget = llm.budget || {};
    this.statusSummary.setText(`Status · Zotero ${s.zotero_running ? "running" : "not running"} · LLM ${llm.calls || 0}/${budget.calls || "?"} today${s.build_running ? " · build running" : ""}`);
    const kv = (k, v) => { const r = this.statusBody.createDiv({ cls: "pd-kv" }); r.createSpan({ cls: "pd-k", text: k }); r.createSpan({ text: v }); };
    kv("Zotero", s.zotero_running ? "running" : "not running (filing waits for it)");
    kv("Build", s.build_running ? "running" : "idle");
    kv("LLM today", `${llm.calls || 0} of ${budget.calls || "?"} calls · ${llm.tokens || 0} of ${budget.tokens || "?"} tokens · $${Number(llm.usd || 0).toFixed(4)}`);
    const pend = s.pending_jobs || [];
    kv("Pending filing", pend.length ? pend.map((p) => `${p.date} ${p.state}/${p.step} ×${p.n}`).join(", ") : "none");
    if ((s.unconverted_stored_attachments || []).length) kv("Attachments", `${s.unconverted_stored_attachments.length} not moved by ZotMoov yet`);
    const runs = s.recent_runs || [];
    kv("Recent runs", runs.length ? "" : "none");
    for (const r of runs) {
      this.statusBody.createDiv({ cls: "pd-item-sub pd-small-text", text: `${r.kind} ${r.date} · ${fmtWhen(utcDate(r.started))}${r.finished ? "" : " · running"} · ${r.ok ? "ok" : (r.finished ? "failed" : "")}` });
    }
    const reqs = s.upcoming_requests || [];
    kv("Upcoming requests", reqs.length ? "" : "none");
    for (const r of reqs) {
      this.statusBody.createDiv({ cls: "pd-item-sub pd-small-text", text: `${r.date}: ${r.count ? `${r.count} papers` : "default count"}${(r.topics || []).length ? ` · ${r.topics.join(" / ")}` : ""}` });
    }
    if (s.schedule) this.statusBody.createDiv({ cls: "pd-muted pd-small-text", text: s.schedule });
  }

  renderHistory() {
    const vm = this.view.vm;
    this.historyEl.empty();
    const head = this.historyEl.createDiv({ cls: "pd-row pd-section-head" });
    head.createEl("h4", { cls: "pd-h pd-grow", text: "History" });
    for (const days of [7, 30]) {
      const b = head.createEl("button", { cls: "pd-small", text: `${days} days` });
      b.toggleClass("is-active", vm.historyDays === days);
      b.addEventListener("click", () => { vm.historyDays = days; this.renderHistory(); if (this.plugin.online) this.loadHistory(); });
    }
    const entry = this.cache.history[vm.historyDays];
    if (!entry) { this.historyEl.createDiv({ cls: "pd-empty", text: this.plugin.online ? "Loading…" : "Can't reach the desktop" }); return; }
    if (entry.error) { this.historyEl.createDiv({ cls: "pd-empty", text: entry.error }); return; }
    if (!entry.rows.length) { this.historyEl.createDiv({ cls: "pd-empty", text: "No papers in that window." }); return; }
    let lastDate = "";
    for (const r of entry.rows) {
      if (r.date !== lastDate) { lastDate = r.date; this.historyEl.createDiv({ cls: "pd-eyebrow", text: longDay(r.date) }); }
      const row = this.historyEl.createDiv({ cls: "pd-item-sub" });
      const line = row.createDiv();
      line.createSpan({ cls: "pd-muted", text: `${r.slot === "adhoc" ? "added" : `#${r.rank}`} ` });
      const t = line.createEl("a", { cls: "pd-link", text: r.title || r.citekey || "(untitled)", href: "#" });
      t.addEventListener("click", (ev) => { ev.preventDefault(); if (r.citekey) this.view.openNote(r.citekey); });
      const chips = row.createDiv({ cls: "pd-chips" });
      chips.createSpan({ cls: `pd-chip pd-state-${r.state}`, text: r.state });
      if (r.citekey) chips.createSpan({ cls: "pd-chip", text: r.citekey });
      if (r.feedback) chips.createSpan({ cls: "pd-chip pd-chip-ok", text: r.feedback });
    }
  }
}

class PaperTab {
  constructor(view) { this.view = view; this.plugin = view.plugin; this.app = view.app; this.cache = view.paperCache; }

  alive() { return this.view.current === this; }

  mount(el) {
    const vm = this.view.vm;
    const box = el.createDiv({ cls: "pd-section" });
    box.createEl("h4", { cls: "pd-h", text: "Add a paper" });
    const input = box.createEl("input", { cls: "pd-input", attr: { type: "text", placeholder: "DOI, arXiv id or URL, or an exact title", autocapitalize: "off", autocorrect: "off", spellcheck: "false" } });
    input.value = vm.paperInput;
    this.hintEl = box.createDiv({ cls: "pd-muted pd-small-text" });
    input.addEventListener("input", () => { vm.paperInput = input.value; this.renderHint(); });
    const colRow = box.createDiv({ cls: "pd-field" });
    colRow.createEl("label", { cls: "pd-label", text: "Collection" });
    this.select = colRow.createEl("select", { cls: "dropdown pd-select" });
    this.select.addEventListener("change", () => { vm.collection = this.select.value; });
    this.renderCollections();
    const actions = box.createDiv({ cls: "pd-row pd-actions" });
    this.view.netButton(actions, "Add", () => this.add(), { cls: "mod-cta" });
    this.view.netButton(actions, "Ask Claude", () => this.ask());
    box.createDiv({ cls: "pd-muted pd-small-text", text: "Add files a DOI, arXiv id or exact title straight away, with no LLM. Ask Claude takes a description like “that big survey of diffusion models from 2022” and runs /paper." });
    this.resultEl = el.createDiv({ cls: "pd-section" });
    this.jobsHead = el.createEl("h4", { cls: "pd-h", text: "PAPER jobs" });
    this.jobsEl = el.createDiv({ cls: "pd-cards" });
    this.recentEl = el.createDiv({ cls: "pd-section" });
    this.renderHint();
    this.renderResult();
    this.renderJobs();
    this.renderRecent();
    if (this.plugin.online) { this.loadCollections(); this.loadRecent(); }
  }

  update(kind) {
    if (kind === "health" && this.plugin.online && !this.cache.collections) { this.loadCollections(); this.loadRecent(); }
    if (kind === "vault") this.renderResult();
    if (kind === "jobs" || kind === "job") this.renderJobs();
  }

  renderHint() {
    const k = classifyIdentifier(this.view.vm.paperInput);
    this.hintEl.setText({ empty: "", doi: "Looks like a DOI: Add files it directly.", arxiv: "Looks like an arXiv id: Add files it directly.", text: "Text: Add treats it as an exact title; Ask Claude searches for a description." }[k]);
  }

  async loadCollections() {
    try {
      this.cache.collections = ((await this.plugin.bridge.pf("collections")).data || {}).collections || [];
    } catch (e) {
      this.plugin.log(`collections failed: ${explainError(e, this.plugin.settings.bridgeUrl)}`);
    }
    if (this.alive()) this.renderCollections();
  }

  renderCollections() {
    const vm = this.view.vm;
    this.select.empty();
    this.select.createEl("option", { text: "Auto (paper-feed picks)", value: "" });
    for (const c of this.cache.collections || []) this.select.createEl("option", { text: c.path || c.name, value: c.key });
    this.select.value = vm.collection && (this.cache.collections || []).some((c) => c.key === vm.collection) ? vm.collection : "";
  }

  async loadRecent() {
    try {
      this.cache.recent = { rows: ((await this.plugin.bridge.pf("history", { query: { days: 30 } })).data || []).filter((r) => r.slot === "adhoc") };
    } catch (e) {
      this.cache.recent = { error: explainError(e, this.plugin.settings.bridgeUrl) };
    }
    if (this.alive()) this.renderRecent();
  }

  async ask() {
    const text = this.view.vm.paperInput.trim();
    if (!text) { new Notice("Paper Desk: describe the paper first"); return; }
    const id = await this.plugin.startJob("paper", text);
    if (id) this.renderJobs();
  }

  async add() {
    const vm = this.view.vm;
    const ident = vm.paperInput.trim();
    if (!ident) { new Notice("Paper Desk: enter a DOI, arXiv id or exact title"); return; }
    const body = { identifier: ident };
    if (vm.collection) body.collection = vm.collection;
    this.cache.result = { state: "adding", ident };
    this.renderResult();
    let before = new Set();
    try {
      before = new Set(((await this.plugin.bridge.pf("history", { query: { days: 1 } })).data || [])
        .filter((r) => r.slot === "adhoc").map((r) => `${r.paper_id}|${r.date}`));
    } catch { before = new Set(); }
    let r;
    try {
      r = await this.plugin.bridge.pf("add", { body, ms: 200000 });
    } catch (e) {
      if (!e.timeout && !NET_ERROR.test(String(e.message))) {
        this.cache.result = { state: "error", ident, text: explainError(e, this.plugin.settings.bridgeUrl) };
        if (this.alive()) this.renderResult();
        return;
      }
      r = { status: 202, data: { running: true } };
    }
    if (r.status === 202) {
      this.cache.result = { state: "filing", ident };
      if (this.alive()) this.renderResult();
      await this.waitFiling(ident, before);
      return;
    }
    this.cache.result = { state: "done", ident, data: r.data || {} };
    if (this.alive()) { this.renderResult(); this.loadRecent(); }
  }

  async waitFiling(ident, before) {
    const deadline = Date.now() + 8 * 60000;
    while (Date.now() < deadline) {
      await sleep(5000);
      let s;
      try { s = (await this.plugin.bridge.pf("status")).data; } catch { continue; }
      if (!s.build_running) break;
    }
    let rows = [];
    try { rows = (await this.plugin.bridge.pf("history", { query: { days: 1 } })).data || []; } catch { rows = []; }
    const fresh = rows.filter((x) => x.slot === "adhoc" && !before.has(`${x.paper_id}|${x.date}`));
    this.cache.result = fresh.length
      ? { state: "filed-later", ident, row: fresh[0] }
      : { state: "nothing", ident, text: "Finished, nothing new filed; it may already be in Zotero. Tap Add again to check." };
    if (this.alive()) { this.renderResult(); this.loadRecent(); }
  }

  renderResult() {
    const res = this.cache.result;
    this.resultEl.empty();
    if (!res) { this.resultEl.toggle(false); return; }
    this.resultEl.toggle(true);
    const card = this.resultEl.createDiv({ cls: "pd-card" });
    if (res.state === "adding") { card.createDiv({ cls: "pd-notice is-busy", text: `Adding ${res.ident}… (up to 3 minutes)` }); return; }
    if (res.state === "filing") { card.createDiv({ cls: "pd-notice is-busy", text: `Still filing ${res.ident}: waiting for the PDF or ZotMoov. This updates by itself.` }); return; }
    if (res.state === "error" || res.state === "nothing") { card.createDiv({ cls: res.state === "error" ? "pd-error" : "pd-notice", text: res.text }); return; }
    const d = res.state === "filed-later"
      ? { ok: true, status: res.row.state, title: res.row.title, citekey: res.row.citekey, collection: res.row.collection, pdf: res.row.pdf_status, doi: res.row.doi }
      : res.data;
    if (!d.ok) { card.createDiv({ cls: "pd-error", text: d.error || "paper-feed could not add it" }); return; }
    const already = d.status === "already-in-zotero";
    card.createDiv({ cls: "pd-eyebrow", text: already ? "Already in Zotero, nothing changed" : `Filed (${d.status})` });
    card.createDiv({ cls: "pd-title", text: d.title || res.ident });
    const chips = card.createDiv({ cls: "pd-chips" });
    if (d.collection) chips.createSpan({ cls: "pd-chip", text: d.collection });
    if (d.citekey) chips.createSpan({ cls: "pd-chip", text: d.citekey });
    if (!already) {
      const st = pdfState({ pdf_status: d.pdf === "manual" ? "manual" : (/\.pdf$/i.test(String(d.pdf || "")) ? "filed" : d.pdf), pdf: d.pdf, pdf_source: d.pdf_source, doi: d.doi, state: d.status });
      const line = card.createDiv({ cls: "pd-pdf" });
      if (st.kind === "filed") {
        line.createSpan({ cls: "pd-chip pd-chip-ok", text: "PDF" });
        line.createSpan({ cls: "pd-muted pd-small-text", text: [st.file, st.source].filter(Boolean).join(" · ") });
      } else if (st.kind === "manual") {
        line.createSpan({ cls: "pd-chip pd-chip-warn", text: "PDF manual" });
        st.links.forEach((href) => externalLink(line, linkLabel(href), href));
      } else {
        line.createSpan({ cls: "pd-chip", text: `PDF ${st.detail || "pending"}` });
      }
    }
    for (const w of d.warnings || []) card.createDiv({ cls: "pd-warn", text: `⚠ ${w}` });
    if (d.note) card.createDiv({ cls: "pd-muted pd-small-text", text: d.note });
    if (d.citekey) {
      const actions = card.createDiv({ cls: "pd-row pd-actions" });
      const note = this.plugin.noteFor(d.citekey);
      const open = actions.createEl("button", { text: note ? "Open note" : "Open note (not on this device yet)" });
      open.addEventListener("click", () => this.view.openNote(d.citekey));
      this.view.netButton(actions, "Summarize now", () => this.plugin.confirmLit(d.citekey, d.title || d.citekey), { cls: "mod-cta" });
    }
  }

  renderJobs() {
    const ids = this.plugin.sortedJobs().filter((j) => j.kind === "paper").slice(0, 3).map((j) => j.id);
    this.jobsHead.toggle(ids.length > 0);
    this.view.syncCards(this.jobsEl, ids, { compact: true });
  }

  renderRecent() {
    this.recentEl.empty();
    this.recentEl.createEl("h4", { cls: "pd-h", text: "Recent adds (30 days)" });
    const entry = this.cache.recent;
    if (!entry) { this.recentEl.createDiv({ cls: "pd-empty", text: this.plugin.online ? "Loading…" : "Can't reach the desktop" }); return; }
    if (entry.error) { this.recentEl.createDiv({ cls: "pd-empty", text: entry.error }); return; }
    if (!entry.rows.length) { this.recentEl.createDiv({ cls: "pd-empty", text: "Nothing added in the last 30 days." }); return; }
    for (const r of entry.rows) {
      const row = this.recentEl.createDiv({ cls: "pd-item-sub" });
      const t = row.createEl("a", { cls: "pd-link", text: r.title || r.citekey || "(untitled)", href: "#" });
      t.addEventListener("click", (ev) => { ev.preventDefault(); if (r.citekey) this.view.openNote(r.citekey); });
      const chips = row.createDiv({ cls: "pd-chips" });
      chips.createSpan({ cls: "pd-chip", text: r.date });
      chips.createSpan({ cls: `pd-chip pd-state-${r.state}`, text: r.state });
      if (r.citekey) chips.createSpan({ cls: "pd-chip", text: r.citekey });
      if (r.collection) chips.createSpan({ cls: "pd-chip", text: r.collection });
    }
  }
}

class JobsPanel {
  constructor(view) { this.view = view; this.plugin = view.plugin; }

  mount(el) {
    const head = el.createDiv({ cls: "pd-row pd-section-head" });
    head.createEl("h4", { cls: "pd-h pd-grow", text: "Jobs" });
    head.createEl("button", { cls: "pd-small", text: "Back" }).addEventListener("click", () => this.view.openPanel(null));
    this.listEl = el.createDiv({ cls: "pd-list" });
    this.update();
    this.plugin.kick();
  }

  update() {
    const jobs = this.plugin.sortedJobs();
    const sig = JSON.stringify(jobs.map((j) => [j.id, j.status, j.cancelling, j.cost_usd]));
    if (sig === this.sig) return;
    this.sig = sig;
    this.listEl.empty();
    if (!jobs.length) { this.listEl.createDiv({ cls: "pd-empty", text: this.plugin.online ? "No jobs yet." : "Can't reach the desktop" }); return; }
    for (const j of jobs) {
      const row = this.listEl.createEl("button", { cls: "pd-job-row" });
      row.createSpan({ cls: "pd-chip pd-kind", text: KIND_LABEL[j.kind] || j.kind });
      row.createSpan({ cls: "pd-job-arg", text: j.kind === "lit" && j.arg === "inbox" ? "Sort inbox" : (j.kind === "lens" ? lensArgLabel(j.arg) : (j.kind === "probe" ? `Probe: ${lensArgLabel(j.arg)}` : (j.arg || ""))) });
      const st = row.createSpan({ cls: `pd-chip pd-status pd-status-${j.status}`, text: STATUS_LABEL[j.status] || j.status });
      if (j.cancelling) st.setText("Cancelling…");
      row.createSpan({ cls: "pd-muted pd-small-text", text: [fmtEpoch(j.started), fmtCost(j.cost_usd)].filter(Boolean).join(" · ") });
      row.addEventListener("click", () => this.view.openPanel({ type: "job", id: j.id }));
    }
  }
}

class JobDetailPanel {
  constructor(view) { this.view = view; this.plugin = view.plugin; }

  mount(el) {
    const id = this.view.panel.id;
    const head = el.createDiv({ cls: "pd-row pd-section-head" });
    head.createEl("h4", { cls: "pd-h pd-grow", text: "Job" });
    head.createEl("button", { cls: "pd-small", text: "All jobs" }).addEventListener("click", () => this.view.openPanel({ type: "jobs" }));
    head.createEl("button", { cls: "pd-small", text: "Close" }).addEventListener("click", () => this.view.openPanel(null));
    this.cardsEl = el.createDiv({ cls: "pd-cards" });
    const job = this.plugin.jobs.get(id);
    if (!(id in this.view.vm.open)) this.view.vm.open[id] = !!job && job.status === "running";
    this.view.syncCards(this.cardsEl, [id], {});
    this.plugin.ensureDetail(id);
  }

  update() {}
}

class PaperDeskView extends ItemView {
  constructor(leaf, plugin) {
    super(leaf);
    this.plugin = plugin;
    this.tab = "lit";
    this.panel = null;
    this.current = null;
    this.cards = new Map();
    this.feedCache = { preview: {}, history: {}, status: null, statusError: "" };
    this.paperCache = { collections: null, recent: null, result: null };
    this.vm = {
      filter: "", day: null, historyDays: 7, paperInput: "", collection: "", askFeed: "", drafts: {}, open: {},
      catFilter: "", needsPdf: false, lensOpen: {}, lensDrafts: {},
      showStatusText: false,
      form: { date: "", count: "", topics: [], topicCount: "", includes: "", excludes: [], note: "" },
    };
  }

  getViewType() { return VIEW_TYPE; }

  getDisplayText() { return "Paper Desk"; }

  getIcon() { return "library"; }

  async onOpen() {
    const root = this.contentEl;
    root.empty();
    root.addClass("pd-root");
    root.toggleClass("pd-mobile", Platform.isMobile);
    const head = root.createDiv({ cls: "pd-head" });
    this.tabsEl = head.createDiv({ cls: "pd-tabs" });
    for (const [id, label] of Object.entries(TABS)) {
      const b = this.tabsEl.createEl("button", { cls: "pd-tab", text: label });
      b.dataset.tab = id;
      b.addEventListener("click", () => this.setTab(id));
    }
    this.dotsEl = head.createEl("button", { cls: "pd-dots", attr: { "aria-label": "Connection status. Tap for details and to re-check" } });
    this.dots = {};
    for (const [key, label] of [["bridge", "bridge"], ["paper_feed", "feed"], ["zotero", "Zotero"], ["obsidian", "desktop"]]) {
      const wrap = this.dotsEl.createSpan({ cls: "pd-dot-wrap" });
      this.dots[key] = wrap.createSpan({ cls: "pd-dot is-unknown" });
      wrap.createSpan({ cls: "pd-dot-label", text: label });
    }
    this.dotsEl.addEventListener("click", () => {
      this.vm.showStatusText = !this.vm.showStatusText;
      this.renderStatus();
      this.plugin.checkHealth();
    });
    this.statusTextEl = root.createDiv({ cls: "pd-status-text" });
    this.bannerEl = root.createEl("button", { cls: "pd-banner" });
    this.bannerEl.addEventListener("click", () => this.plugin.checkHealth());
    this.bodyEl = root.createDiv({ cls: "pd-body" });
    this.stripEl = root.createEl("button", { cls: "pd-strip" });
    this.stripEl.addEventListener("click", () => this.openPanel(this.panel ? null : { type: "jobs" }));
    this.renderStatus();
    this.renderBody();
    this.onResize();
    window.requestAnimationFrame(() => this.onResize());
    this.plugin.kick();
  }

  async onClose() {
    this.dropCards();
    if (this.current) this.current = null;
  }

  onResize() {
    const w = this.contentEl.clientWidth;
    this.contentEl.toggleClass("pd-narrow", w > 0 && w < 520);
  }

  setTab(tab) {
    if (!TABS[tab]) return;
    this.tab = tab;
    this.panel = null;
    this.renderBody();
  }

  openPanel(panel) {
    this.panel = panel;
    this.renderBody();
  }

  dropCards() {
    for (const card of this.cards.values()) { card.el && card.el.detach(); this.removeChild(card); }
    this.cards.clear();
  }

  renderBody() {
    if (!this.bodyEl) return;
    for (const b of Array.from(this.tabsEl.querySelectorAll(".pd-tab"))) b.toggleClass("is-active", b.dataset.tab === this.tab && !this.panel);
    this.dropCards();
    this.bodyEl.empty();
    let Tab;
    if (this.panel && this.panel.type === "job") Tab = JobDetailPanel;
    else if (this.panel) Tab = JobsPanel;
    else Tab = { lit: LitTab, lens: LensTab, feed: FeedTab, paper: PaperTab }[this.tab];
    this.current = new Tab(this);
    this.current.mount(this.bodyEl);
    this.renderStrip();
    this.applyOnline();
  }

  syncCards(container, ids, opts) {
    const keep = new Set(ids);
    for (const [id, card] of Array.from(this.cards.entries())) {
      if (card.container === container && !keep.has(id)) { card.el.detach(); this.removeChild(card); this.cards.delete(id); }
    }
    let prev = null;
    for (const id of ids) {
      let card = this.cards.get(id);
      if (!card) {
        card = this.addChild(new JobCard(this, id, opts));
        card.mount(container);
        this.cards.set(id, card);
      }
      const expected = prev ? prev.nextSibling : container.firstChild;
      if (card.el !== expected) container.insertBefore(card.el, expected);
      prev = card.el;
    }
  }

  refresh(kind, jobId) {
    if (!this.bodyEl) return;
    this.renderStatus();
    this.renderStrip();
    this.applyOnline();
    if (jobId) { const c = this.cards.get(jobId); if (c) c.update(); }
    else for (const c of this.cards.values()) c.update();
    if (this.current && this.current.update) this.current.update(kind, jobId);
  }

  renderStatus() {
    if (!this.dots) return;
    const p = this.plugin;
    const h = p.health;
    const pf = h && h.paper_feed ? h.paper_feed : null;
    const state = (ok) => (!p.online || !h ? "unknown" : (ok ? "ok" : "bad"));
    const states = {
      bridge: !p.online ? "bad" : (h ? "ok" : "unknown"),
      paper_feed: state(!!(pf && pf.ok)),
      zotero: state(!!(pf && pf.zotero)),
      obsidian: state(!!(h && h.obsidian)),
    };
    for (const [k, el] of Object.entries(this.dots)) {
      for (const s of ["ok", "bad", "unknown"]) el.toggleClass(`is-${s}`, states[k] === s);
    }
    this.statusTextEl.toggleClass("is-shown", this.vm.showStatusText);
    if (this.vm.showStatusText) this.statusTextEl.setText(p.statusSentence());
  }

  renderStrip() {
    if (!this.stripEl) return;
    const jobs = Array.from(this.plugin.jobs.values());
    const running = jobs.filter((j) => j.status === "running").length;
    const waiting = jobs.filter((j) => j.status === "waiting_reply").length;
    const parts = [running ? `${running} running` : "none running"];
    if (waiting) parts.push(`${waiting} waiting for you`);
    this.stripEl.empty();
    this.stripEl.createSpan({ cls: "pd-grow", text: `Jobs: ${parts.join(" · ")}` });
    this.stripEl.createSpan({ cls: "pd-strip-arrow", text: this.panel ? "▾" : "▸" });
    this.stripEl.toggleClass("is-active", running > 0 || waiting > 0);
  }

  applyOnline(scope) {
    const online = this.plugin.online;
    if (!scope && this.bannerEl) {
      this.bannerEl.toggleClass("is-shown", !online);
      this.bannerEl.empty();
      if (!online) {
        this.bannerEl.createDiv({ cls: "pd-banner-title", text: "Can't reach the desktop" });
        this.bannerEl.createDiv({ cls: "pd-small-text", text: `${this.plugin.healthError || ""} Tap to retry.`.trim() });
      }
    }
    for (const b of Array.from((scope || this.contentEl).querySelectorAll("button.pd-net"))) {
      b.disabled = !online || !!b.dataset.reason || b.dataset.busy === "1";
    }
  }

  netButton(parent, text, onClick, opts) {
    const o = opts || {};
    const b = parent.createEl("button", { cls: `pd-net ${o.cls || ""}`.trim(), text });
    if (o.reason) { b.dataset.reason = o.reason; b.setAttr("aria-label", o.reason); }
    b.addEventListener("click", async () => {
      if (b.disabled) return;
      b.dataset.busy = "1";
      b.disabled = true;
      try { await onClick(b); } catch (e) {
        new Notice(`Paper Desk: ${explainError(e, this.plugin.settings.bridgeUrl)}`, 8000);
      } finally {
        b.dataset.busy = "";
        b.disabled = !this.plugin.online || !!b.dataset.reason;
      }
    });
    b.disabled = !this.plugin.online || !!o.reason;
    return b;
  }

  wireLinks(el, sourcePath) {
    el.addEventListener("click", (ev) => {
      const a = ev.target && ev.target.closest ? ev.target.closest("a") : null;
      if (!a || !a.classList.contains("internal-link")) return;
      ev.preventDefault();
      const href = a.getAttribute("data-href") || a.getAttribute("href") || "";
      if (href) this.app.workspace.openLinkText(href, sourcePath, Platform.isPhone ? "tab" : false);
    });
  }

  openFile(file) { this.app.workspace.openLinkText(file.path, "", Platform.isPhone ? "tab" : false); }

  openPath(path) { this.app.workspace.openLinkText(path, "", Platform.isPhone ? "tab" : false); }

  openNote(citekey) {
    const file = this.plugin.noteFor(citekey);
    if (file) { this.openFile(file); return; }
    const byName = this.app.metadataCache.getFirstLinkpathDest(citekey, "");
    if (byName) { this.openFile(byName); return; }
    new Notice(`Paper Desk: no note for ${citekey} on this device yet. If it was just filed or summarized on the desktop, Obsidian Sync brings it while desktop Obsidian is open.`, 8000);
  }
}

class SettingsTab extends PluginSettingTab {
  constructor(app, plugin) { super(app, plugin); this.plugin = plugin; }

  display() {
    const { containerEl } = this;
    const p = this.plugin;
    const s = p.settings;
    containerEl.empty();

    let urlText;
    new Setting(containerEl).setName("Bridge URL")
      .setDesc("Where claude-bridge listens: http://127.0.0.1:8765 on the computer that runs it, or that computer's private address (for example its Tailscale HTTPS name) from a phone or tablet.")
      .addText((t) => {
        urlText = t;
        t.setPlaceholder("http://127.0.0.1:8765").setValue(s.bridgeUrl).onChange(async (v) => {
          s.bridgeUrl = v.trim();
          p.bridge.token = null;
          await p.save();
        });
      })
      .addButton((b) => b.setButtonText("Copy from Claude Canvas").onClick(async () => {
        const path = normalizePath(`${this.app.vault.configDir}/plugins/claude-bridge/data.json`);
        try {
          const data = JSON.parse(await this.app.vault.adapter.read(path));
          if (!data.bridgeUrl) throw new Error("it has no bridgeUrl");
          s.bridgeUrl = String(data.bridgeUrl).trim();
          p.bridge.token = null;
          await p.save();
          if (urlText) urlText.setValue(s.bridgeUrl);
          p.log(`bridge URL copied from Claude Canvas: ${s.bridgeUrl}`);
          new Notice(`Paper Desk: bridge URL set to ${s.bridgeUrl}`);
        } catch (e) {
          new Notice(`Paper Desk: couldn't read Claude Canvas settings at ${path}: ${e.message}`, 8000);
        }
      }));

    new Setting(containerEl).setName("LIT model")
      .setDesc("Model for /lit jobs. Opus gives the best summaries of whole papers; every job shows its cost.")
      .addDropdown((d) => d.addOptions(LIT_MODELS).setValue(s.litModel in LIT_MODELS ? s.litModel : DEFAULTS.litModel)
        .onChange(async (v) => { s.litModel = v; await p.save(); }));

    new Setting(containerEl).setName("Library proxy")
      .setDesc("Optional. Your library's login prefix, such as https://proxy.example.edu/login?url= . When set, a paper without a PDF also gets a proxied doi.org link.")
      .addText((t) => t.setPlaceholder("https://proxy.example.edu/login?url=").setValue(s.proxyPrefix || "").onChange(async (v) => {
        s.proxyPrefix = v.trim();
        await p.save();
        p.layoutChanged();
      }));

    new Setting(containerEl).setName("Folders").setHeading();
    containerEl.createDiv({ cls: "setting-item-description", text: "Relative to the vault root. They must match zotero-hub's [layout] table and paper-feed's PAPER_FEED_* folders; an empty field means the default." });
    const folders = {
      litDir: ["Literature notes", "ZotFlow writes one note per Zotero item here."],
      feedDir: ["Feed digests", "paper-feed writes one digest note per day here."],
      catsDir: ["Categories", "One file per Zotero collection, plus _Classifier, _Base and the hub's status pages."],
      intakeDir: ["PDF intake", "PDFs added while the bridge is unreachable wait here for the hub."],
      hubDir: ["Hub folder", "Where zotero-hub keeps hub.lock and queue/ inside the vault."],
    };
    for (const [key, [name, desc]] of Object.entries(folders)) {
      new Setting(containerEl).setName(name).setDesc(desc)
        .addText((t) => t.setPlaceholder(FOLDER_DEFAULTS[key]).setValue(s[key] || "").onChange(async (v) => {
          s[key] = v.trim();
          await p.save();
          p.layoutChanged();
        }));
    }

    new Setting(containerEl).setName("Test connection")
      .setDesc("health → token → /paper-feed/api/status. The result also lands in the debug log below.")
      .addButton((b) => b.setButtonText("Test").onClick(async () => {
        b.setDisabled(true);
        try {
          const r = await p.bridge.testConnection();
          p.log(`test: ${r}`);
          new Notice(`Paper Desk: ${r}`, 8000);
          p.checkHealth();
        } catch (e) {
          const msg = explainError(e, s.bridgeUrl);
          p.log(`test: FAILED: ${msg}`);
          new Notice(`Paper Desk: ${msg}`, 10000);
        } finally {
          b.setDisabled(false);
          this.display();
        }
      }));

    new Setting(containerEl).setName("Debug log").setHeading();
    containerEl.createDiv({ cls: "setting-item-description", text: "Requests, failures and job events. On a phone or tablet this is the console." });
    const pre = containerEl.createEl("pre", { cls: "pd-log", text: p.debugLines.join("\n") || "(empty)" });
    const row = containerEl.createDiv({ cls: "pd-log-actions" });
    row.createEl("button", { text: "Copy" }).addEventListener("click", async () => {
      try { await navigator.clipboard.writeText(p.debugLines.join("\n")); new Notice("copied"); } catch (e) { new Notice(`copy failed: ${e.message}`); }
    });
    row.createEl("button", { text: "Clear" }).addEventListener("click", () => { p.debugLines.length = 0; pre.setText("(empty)"); });
    row.createEl("button", { text: "Refresh" }).addEventListener("click", () => { pre.setText(p.debugLines.join("\n") || "(empty)"); });
  }
}

module.exports = class PaperDeskPlugin extends Plugin {
  async onload() {
    this.settings = Object.assign({}, DEFAULTS, await this.loadData());
    applyLayout(this.settings);
    this.bridge = new Bridge(this);
    this.debugLines = [];
    this.jobs = new Map();
    this.health = null;
    this.healthAt = 0;
    this.healthFails = 0;
    this.healthError = "";
    this.online = true;
    this.listAt = 0;
    this.ticking = false;
    this.noteIndex = null;
    this.queueCache = null;
    this.catCache = null;
    this.lens = null;
    this.lensDirty = true;
    this.lensLoading = null;
    this.attachState = {};
    this.staleQueue = [];
    this.staleCurrent = null;
    this.staleBusy = false;
    this.pdfInput = null;

    this.registerView(VIEW_TYPE, (leaf) => new PaperDeskView(leaf, this));
    this.addRibbonIcon("library", "Open Paper Desk", () => this.activate());
    this.addCommand({ id: "open", name: "Open Paper Desk", callback: () => this.activate() });
    this.addCommand({ id: "open-lit", name: "Open LIT", callback: () => this.activate("lit") });
    this.addCommand({ id: "open-lens", name: "Open LENS", callback: () => this.activate("lens") });
    this.addCommand({ id: "open-feed", name: "Open FEED", callback: () => this.activate("feed") });
    this.addCommand({ id: "open-paper", name: "Open PAPER", callback: () => this.activate("paper") });
    this.addCommand({ id: "summarize-note", name: "Summarize this note", callback: () => this.summarizeActive() });
    this.addSettingTab(new SettingsTab(this.app, this));

    this.registerInterval(window.setInterval(() => this.tick(false), TICK_MS));
    this.registerInterval(window.setInterval(() => { this.advanceStale().catch((e) => this.log(`stale re-run: ${e.message}`)); }, 15000));
    this.registerDomEvent(document, "visibilitychange", () => { if (!document.hidden) { this.healthAt = 0; this.kick(); } });
    this.registerEvent(this.app.workspace.on("active-leaf-change", (leaf) => {
      if (leaf && leaf.view instanceof PaperDeskView) this.kick();
      this.refreshViews("file");
    }));
    this.registerEvent(this.app.workspace.on("file-open", () => this.refreshViews("file")));
    let vaultTimer = null;
    const vaultChanged = () => {
      this.noteIndex = null;
      this.queueCache = null;
      this.catCache = null;
      this.lensDirty = true;
      if (vaultTimer) window.clearTimeout(vaultTimer);
      vaultTimer = window.setTimeout(() => { vaultTimer = null; this.refreshViews("vault"); }, 400);
    };
    this.register(() => { if (vaultTimer) window.clearTimeout(vaultTimer); });
    this.registerEvent(this.app.metadataCache.on("changed", vaultChanged));
    this.registerEvent(this.app.vault.on("create", vaultChanged));
    this.registerEvent(this.app.vault.on("delete", vaultChanged));
    this.registerEvent(this.app.vault.on("rename", vaultChanged));
    this.log(`loaded on ${Platform.isMobile ? (Platform.isPhone ? "phone" : "tablet") : "desktop"}, bridge ${this.settings.bridgeUrl}`);
  }

  async save() { await this.saveData(this.settings); }

  layoutChanged() {
    applyLayout(this.settings);
    this.noteIndex = null;
    this.queueCache = null;
    this.catCache = null;
    this.lensDirty = true;
    this.refreshViews("vault");
  }

  log(msg) {
    this.debugLines.push(`${new Date().toLocaleTimeString()} ${msg}`);
    if (this.debugLines.length > LOG_MAX) this.debugLines.splice(0, this.debugLines.length - LOG_MAX);
    console.log(`Paper Desk: ${msg}`);
  }

  views() {
    return this.app.workspace.getLeavesOfType(VIEW_TYPE).map((l) => l.view).filter((v) => v instanceof PaperDeskView);
  }

  refreshViews(kind, jobId) { for (const v of this.views()) v.refresh(kind, jobId); }

  async activate(tab) {
    const ws = this.app.workspace;
    let leaf = ws.getLeavesOfType(VIEW_TYPE)[0];
    if (!leaf) {
      if (Platform.isPhone) {
        leaf = ws.getLeaf("tab");
        await leaf.setViewState({ type: VIEW_TYPE, active: true });
      } else {
        leaf = await ws.ensureSideLeaf(VIEW_TYPE, "right", { active: true, reveal: true });
      }
    }
    await ws.revealLeaf(leaf);
    if (leaf.isDeferred) await leaf.loadIfDeferred();
    const view = leaf.view instanceof PaperDeskView ? leaf.view : null;
    if (view && tab) view.setTab(tab);
    this.kick();
    return view;
  }

  async summarizeActive() {
    const file = this.app.workspace.getActiveFile();
    const fm = file && (this.app.metadataCache.getFileCache(file) || {}).frontmatter;
    if (!fm || !fm.citekey) { new Notice("Paper Desk: open a literature note that has a citekey first"); return; }
    await this.activate("lit");
    if (!hasPdf(fm)) { new Notice("Paper Desk: this note has no PDF yet, so /lit has nothing to read"); return; }
    this.confirmLit(String(fm.citekey), String(fm.title || file.basename));
  }

  confirmLit(arg, title) {
    if (!this.online) { new Notice("Paper Desk: Can't reach the desktop"); return; }
    const inbox = arg === "inbox";
    const model = this.settings.litModel || DEFAULTS.litModel;
    new ConfirmModal(this.app, {
      title: inbox ? "Sort the literature inbox?" : `Summarize ${arg}?`,
      body: inbox
        ? [`Runs /lit inbox with ${model} on the desktop. It lists what it would do and asks before writing anything; answer in the job's reply box.`]
        : [`“${title}”`, `Runs /lit ${arg} with ${model} on the desktop. It sorts the paper into categories and writes a short card into the note, so avoid editing the note until the job is done.`],
      confirm: inbox ? "Sort inbox" : "Summarize",
      onConfirm: () => this.startJob("lit", arg, model),
    }).open();
  }

  async startJob(kind, arg, model) {
    try {
      const r = await this.bridge.startJob(kind, arg, model);
      const st = this.jobState(r.job_id);
      Object.assign(st, { kind, arg, model: model || null, status: "running", detailStatus: "running", started: Date.now() / 1000, session_id: r.session_id });
      this.log(`job ${r.job_id} started: ${kind} ${arg}`);
      this.refreshViews("jobs");
      this.kick();
      return r.job_id;
    } catch (e) {
      const msg = explainError(e, this.settings.bridgeUrl);
      this.log(`start ${kind} failed: ${msg}`);
      new Notice(`Paper Desk: ${msg}`, 8000);
      return null;
    }
  }

  jobState(id) {
    let st = this.jobs.get(id);
    if (!st) { st = { id, events: [], cursor: 0, status: "running", loaded: false, live: true }; this.jobs.set(id, st); }
    return st;
  }

  sortedJobs() { return Array.from(this.jobs.values()).sort((a, b) => (b.started || 0) - (a.started || 0)); }

  latestJob(kind, arg) {
    return this.sortedJobs().find((j) => j.kind === kind && j.arg === arg) || null;
  }

  noteFor(citekey) {
    if (!citekey) return null;
    const direct = this.app.vault.getFileByPath(normalizePath(`${LIT_DIR}/${citekey}.md`));
    if (direct) return direct;
    if (!this.noteIndex) {
      this.noteIndex = new Map();
      for (const f of this.app.vault.getMarkdownFiles()) {
        const fm = (this.app.metadataCache.getFileCache(f) || {}).frontmatter;
        if (fm && fm.citekey) this.noteIndex.set(String(fm.citekey), f.path);
      }
    }
    const path = this.noteIndex.get(String(citekey));
    return path ? this.app.vault.getFileByPath(path) : null;
  }

  readingQueue() {
    if (this.queueCache) return this.queueCache;
    const entries = [];
    for (const f of this.app.vault.getMarkdownFiles()) {
      const fm = (this.app.metadataCache.getFileCache(f) || {}).frontmatter;
      if (fm && fm.type === "literature") entries.push({ path: f.path, basename: f.basename, fm });
    }
    this.queueCache = buildQueue(entries);
    return this.queueCache;
  }

  catalog() {
    if (this.catCache) return this.catCache;
    const entries = [];
    for (const f of this.app.vault.getMarkdownFiles()) {
      const parent = f.parent ? f.parent.path : "";
      if (parent !== CATS_DIR && parent !== DELETED_DIR) continue;
      const fm = (this.app.metadataCache.getFileCache(f) || {}).frontmatter;
      entries.push({ path: f.path, basename: f.basename, fm: fm || {}, deleted: parent === DELETED_DIR });
    }
    this.catCache = buildCategories(entries);
    return this.catCache;
  }

  invalidateLens() { this.catCache = null; this.lensDirty = true; }

  async loadLens() {
    if (this.lensLoading) return this.lensLoading;
    this.lensLoading = (async () => {
      this.lensDirty = false;
      const cats = this.catalog();
      const cards = new Map();
      const members = new Map();
      const byCitekey = new Map();
      for (const f of this.app.vault.getMarkdownFiles()) {
        if (!f.path.startsWith(`${LIT_DIR}/`) || f.path.startsWith(`${CATS_DIR}/`) || f.path.startsWith(`${FEED_DIR}/`)) continue;
        const fm = (this.app.metadataCache.getFileCache(f) || {}).frontmatter;
        if (!fm || fm.type !== "literature") continue;
        const ck = fm.citekey ? String(fm.citekey) : "";
        if (ck) byCitekey.set(ck, { path: f.path, fm });
        for (const c of noteCategories(fm, cats)) members.set(c.path, (members.get(c.path) || 0) + 1);
        let text = "";
        try { text = await this.app.vault.cachedRead(f); } catch { text = ""; }
        const lens = parseLensLine(text);
        if (lens) cards.set(f.path, { lens, citekey: ck, stale: cardStale(lens, cats), title: String(fm.title || f.basename) });
      }
      const details = new Map();
      for (const c of cats.list) {
        const f = this.app.vault.getFileByPath(c.path);
        let body = "";
        try { body = f ? stripFrontmatter(await this.app.vault.cachedRead(f)) : ""; } catch { body = ""; }
        const s = parseSections(body);
        details.set(c.path, { rows: askRows(s.ask || ""), classifyWhen: s["classify when"] || "" });
      }
      const adapter = this.app.vault.adapter;
      const lines = [];
      try {
        const listed = await adapter.list(normalizePath(QUEUE_DIR));
        for (const p of listed.files.filter((x) => x.endsWith(".jsonl"))) lines.push(...(await adapter.read(p)).split("\n").filter(Boolean));
      } catch (e) {
        lines.length = 0;
      }
      const suggestions = openSuggestions(lines, byCitekey, cats);
      let lock = null;
      try { lock = JSON.parse(await adapter.read(normalizePath(LOCK_PATH))); } catch { lock = null; }
      let hub = { status: [], needs: [], suggestions: [] };
      try { hub = hubSummary(await adapter.read(normalizePath(HUB_PAGE))); } catch { hub = { status: [], needs: [], suggestions: [] }; }
      let campaign = "";
      try { campaign = campaignLine(await adapter.read(normalizePath(CAMPAIGN_PAGE))); } catch { campaign = ""; }
      this.lens = { cats, cards, members, details, suggestions, lock, hub, campaign, at: Date.now() };
      return this.lens;
    })();
    try { return await this.lensLoading; } finally { this.lensLoading = null; }
  }

  editCategories(file) { new CategoryPickerModal(this.app, this, file).open(); }

  async saveCategories(file, picked, keep) {
    const links = picked.slice().sort((a, b) => a.path.toLowerCase().localeCompare(b.path.toLowerCase()))
      .map((c) => catLink(c.basename, c.name)).concat(keep || []);
    await this.app.fileManager.processFrontMatter(file, (fm) => { fm.categories = links; });
    const fm = (this.app.metadataCache.getFileCache(file) || {}).frontmatter || {};
    const ck = fm.citekey ? String(fm.citekey) : "";
    this.invalidateLens();
    new Notice(`Paper Desk: categories saved. ${this.online ? "Zotero follows in a few minutes." : "Zotero follows once the desktop syncs this note."}`, 6000);
    if (ck) this.scheduleTaxonomySync(ck);
  }

  scheduleTaxonomySync(citekey) {
    if (!this.online) return;
    if (!this.taxTimers) {
      const timers = new Map();
      this.taxTimers = timers;
      this.register(() => { for (const t of timers.values()) window.clearTimeout(t); timers.clear(); });
    }
    window.clearTimeout(this.taxTimers.get(citekey));
    this.taxTimers.set(citekey, window.setTimeout(() => {
      this.taxTimers.delete(citekey);
      this.bridge.pf("taxonomy-sync", { body: { citekey } })
        .then(() => this.log(`taxonomy-sync ${citekey} started`))
        .catch((e) => this.log(`taxonomy-sync ${citekey} failed: ${explainError(e, this.settings.bridgeUrl)}`));
    }, TAXONOMY_DELAY_MS));
  }

  async createCategory(rawName, parentPath, classifyWhen) {
    const name = String(rawName || "").replace(/\s+/g, " ").trim();
    const err = validateCategoryName(name);
    if (err) throw new Error(err);
    const cats = this.catalog();
    const parent = parentPath ? cats.list.find((c) => c.path === parentPath) : null;
    if (parentPath && !parent) throw new Error("That parent category no longer exists");
    if (parent && parent.depth >= 3) throw new Error("Categories go at most three levels deep");
    const base = sanitizeBasename(name);
    const taken = new Set(this.app.vault.getMarkdownFiles().map((f) => f.basename.toLowerCase()));
    if (taken.has(base.toLowerCase())) throw new Error(`A note called “${base}” already exists; pick another name`);
    const path = normalizePath(`${CATS_DIR}/${base}.md`);
    const text = categoryFileText({ name, parentLink: parent ? catLink(parent.basename, parent.name) : "", classifyWhen, status: "active", createdBy: "user", day: isoDay(new Date()) });
    await this.app.vault.create(path, text);
    this.invalidateLens();
    this.log(`category ${name} created at ${path}`);
    return { name, path };
  }

  async syncNow(allowDeletes) {
    const cmds = this.app.commands;
    const ran = !!(cmds && typeof cmds.executeCommandById === "function" && cmds.executeCommandById("zotflow:sync-all-libraries"));
    if (this.online) await this.bridge.pf("taxonomy-sync", { body: allowDeletes ? { allow_deletes: true } : {} });
    new Notice(`Paper Desk: ${ran ? "ZotFlow is pulling Zotero" : "ZotFlow isn't set up on this device"}${this.online ? `; the hub runs now${allowDeletes ? " with deletes allowed" : ""}` : ""}.`, 6000);
  }

  rerunStale(citekeys) {
    for (const ck of citekeys) if (!this.staleQueue.includes(ck)) this.staleQueue.push(ck);
    this.log(`stale re-run queued: ${citekeys.join(", ")}`);
    this.advanceStale().catch((e) => this.log(`stale re-run: ${e.message}`));
  }

  async advanceStale() {
    if (this.staleBusy || (!this.staleQueue.length && !this.staleCurrent) || !this.online) return;
    this.staleBusy = true;
    try {
      if (this.staleCurrent) {
        const list = await this.bridge.jobs(30);
        const j = list.find((x) => x.id === this.staleCurrent);
        if (j && j.status === "running") return;
        this.staleCurrent = null;
      }
      if (!this.staleQueue.length) { this.refreshViews("jobs"); return; }
      const ck = this.staleQueue[0];
      const model = this.settings.litModel || DEFAULTS.litModel;
      try {
        const r = await this.bridge.startJob("lit", ck, model);
        this.staleQueue.shift();
        this.staleCurrent = r.job_id;
        Object.assign(this.jobState(r.job_id), { kind: "lit", arg: ck, model, status: "running", detailStatus: "running", started: Date.now() / 1000, session_id: r.session_id });
        this.log(`stale re-run: ${ck} started (${this.staleQueue.length} left)`);
        this.kick();
      } catch (e) {
        if ([409, 429, 503].includes(e.status)) return;
        this.staleQueue.shift();
        this.log(`stale re-run of ${ck} failed: ${explainError(e, this.settings.bridgeUrl)}`);
      }
      this.refreshViews("jobs");
    } finally {
      this.staleBusy = false;
    }
  }

  setAttach(citekey, text, cls) {
    this.attachState[citekey] = { text, cls };
    this.refreshViews("attach");
  }

  pickPdf(citekey) {
    if (this.pdfInput) this.pdfInput.remove();
    const input = document.body.createEl("input", { cls: "pd-hidden", attr: { type: "file", accept: "application/pdf" } });
    this.pdfInput = input;
    input.addEventListener("change", async () => {
      const file = input.files && input.files[0];
      input.remove();
      if (this.pdfInput === input) this.pdfInput = null;
      if (!file) return;
      try { await this.handlePdf(citekey, file); } catch (e) { this.setAttach(citekey, explainError(e, this.settings.bridgeUrl), "is-bad"); }
    });
    input.click();
  }

  async handlePdf(citekey, file) {
    if (file.size > ATTACH_MAX) { this.setAttach(citekey, "That PDF is larger than 50 MB", "is-bad"); return; }
    const buf = await file.arrayBuffer();
    if (!isPdfBuffer(buf)) { this.setAttach(citekey, "That file is not a PDF", "is-bad"); return; }
    if (this.online) await this.uploadPdf(citekey, buf);
    else await this.savePdfOffline(citekey, buf);
  }

  async uploadPdf(citekey, buf) {
    this.setAttach(citekey, "Uploading… 0%", "is-busy");
    let r;
    try {
      r = await this.bridge.upload(citekey, buf, (f) => this.setAttach(citekey, `Uploading… ${Math.round(f * 100)}%`, "is-busy"));
    } catch (e) {
      if (NET_ERROR.test(String(e && e.message))) { await this.savePdfOffline(citekey, buf); return; }
      this.setAttach(citekey, explainError(e, this.settings.bridgeUrl), "is-bad");
      return;
    }
    const d = r.data || {};
    this.setAttach(citekey, d.note ? `Uploaded: ${d.note}` : `Uploaded; waiting for ${d.holder || "the hub"}`, "is-wait");
    await this.pollAttach(citekey);
  }

  async pollAttach(citekey) {
    const deadline = Date.now() + 15 * 60000;
    while (Date.now() < deadline) {
      await sleep(5000);
      let d;
      try { d = (await this.bridge.pf("attach-status", { query: { id: citekey } })).data || {}; } catch { continue; }
      const s = String(d.status || "");
      if (s === "filed") { this.setAttach(citekey, `PDF filed${d.pdf ? `: ${d.pdf}` : ""}`, "is-ok"); return; }
      if (s.startsWith("failed")) { this.setAttach(citekey, s, "is-bad"); return; }
      this.setAttach(citekey, s || "waiting for the hub", "is-wait");
    }
    this.setAttach(citekey, "Still waiting for the hub; it shows up in _Needs PDF if it can't file it", "is-wait");
  }

  async savePdfOffline(citekey, buf) {
    const dir = normalizePath(INTAKE_DIR);
    if (!this.app.vault.getFolderByPath(dir)) {
      try { await this.app.vault.createFolder(dir); } catch (e) { if (!/exist/i.test(String(e && e.message))) throw e; }
    }
    const path = normalizePath(`${INTAKE_DIR}/${citekey}.pdf`);
    const existing = this.app.vault.getFileByPath(path);
    if (existing) await this.app.vault.modifyBinary(existing, buf);
    else await this.app.vault.createBinary(path, buf);
    this.log(`PDF for ${citekey} saved to ${path}`);
    this.setAttach(citekey, "Saved to the intake folder; the hub files it once this device syncs", "is-wait");
  }

  statusSentence() {
    const h = this.health;
    const when = this.healthAt ? new Date(this.healthAt).toLocaleTimeString() : "never";
    if (!this.online) return `Bridge unreachable: ${this.healthError} (checked ${when})`;
    if (!h) return "Checking…";
    const pf = h.paper_feed || {};
    return [
      "bridge reachable",
      pf.ok ? "paper-feed up" : `paper-feed down${pf.error ? ` (${pf.error})` : ""}`,
      pf.ok ? (pf.zotero ? "Zotero running" : "Zotero not running (filing waits)") : "Zotero unknown",
      h.obsidian ? "desktop Obsidian open (Sync delivers results)" : "desktop Obsidian closed (results won't sync until it opens)",
      `checked ${when}`,
    ].join(" · ");
  }

  noteFailure() { this.healthAt = Math.min(this.healthAt, Date.now() - HEALTH_MS + HEALTH_RETRY_MS); }

  kick() { window.setTimeout(() => this.tick(true), 0); }

  visible() { return !document.hidden && this.views().some((v) => v.containerEl.isShown()); }

  async checkHealth() {
    try {
      this.health = await this.bridge.health();
      if (!this.online) this.log("bridge reachable again");
      this.healthFails = 0;
      this.healthError = "";
      this.online = true;
      this.healthAt = Date.now();
    } catch (e) {
      this.healthFails += 1;
      this.healthError = explainError(e, this.settings.bridgeUrl);
      this.healthAt = Date.now() - HEALTH_MS + HEALTH_RETRY_MS;
      if (this.healthFails >= 2 && this.online) { this.online = false; this.log(`offline: ${this.healthError}`); }
      else if (this.healthFails === 1) this.log(`health check failed: ${this.healthError}`);
    }
    this.refreshViews("health");
  }

  async tick(force) {
    if (this.ticking || !this.visible()) return;
    this.ticking = true;
    try {
      const now = Date.now();
      if (force || now - this.healthAt > HEALTH_MS) await this.checkHealth();
      if (!this.online) return;
      const active = () => Array.from(this.jobs.values()).filter((j) => j.status === "running" || j.detailStatus === "running");
      if (force || active().length || now - this.listAt > LIST_IDLE_MS) await this.refreshJobList();
      for (const j of active()) await this.pollJob(j);
    } catch (e) {
      this.log(`poll failed: ${explainError(e, this.settings.bridgeUrl)}`);
    } finally {
      this.ticking = false;
    }
  }

  async refreshJobList() {
    const list = await this.bridge.jobs(30);
    this.listAt = Date.now();
    for (const r of list) {
      const st = this.jobState(r.id);
      const tracking = st.loaded && st.detailStatus === "running";
      for (const k of ["kind", "arg", "model", "started", "cost_usd", "duration_ms", "session_id"]) st[k] = r[k];
      if (!tracking) {
        st.status = r.status;
        st.cancelling = r.cancelling;
        st.finished = r.finished;
        st.error = r.error;
        if (r.status === "running") st.detailStatus = "running";
      } else if (r.status === "running") {
        st.cancelling = r.cancelling;
      }
    }
    this.refreshViews("jobs");
  }

  async pollJob(st) {
    const after = st.cursor;
    const d = await this.bridge.job(st.id, after);
    if (!d || !applyJobDetail(st, d, after)) return;
    if (st.status !== "running") this.log(`job ${st.id} ${st.status}`);
    this.refreshViews("job", st.id);
  }

  async ensureDetail(id) {
    const st = this.jobState(id);
    if (st.loaded || !this.online) return;
    try { await this.pollJob(st); } catch (e) { this.log(`job ${id} detail failed: ${explainError(e, this.settings.bridgeUrl)}`); }
  }
};

module.exports.__test = {
  applyLayout, linkLabel, inDir, isoDay, parseDay, addDays, dayChip, longDay, utcDate, fmtDuration, fmtCost, parseLinks, classifyIdentifier, stepFor,
  stepsOf, transcriptOf, fmDay, hasPdf, isArchived, buildQueue, applyJobDetail, paperIdent, authorsLine, pdfState,
  echoLines, explainError, runKey, asList, sanitizeBasename, linkAlias, catLink, parseWikilink, parseSections, askRows,
  buildCategories, resolveCategory, flattenTree, descendants, noteCategories, parseLensLine, cardStale, openSuggestions,
  categoryFileText, validateCategoryName, hubSummary, campaignLine, holderLine, isPdfBuffer, rateLimitOf, lensArgLabel,
};
