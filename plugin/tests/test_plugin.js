"use strict";
const Module = require("module");
const path = require("path");

class Stub { constructor() {} }
const obsidianStub = {
  Plugin: Stub, ItemView: Stub, Modal: Stub, PluginSettingTab: Stub, Setting: Stub, Notice: Stub, Component: Stub,
  MarkdownRenderer: { render: async () => {} }, Platform: { isMobile: false, isPhone: false },
  normalizePath: (p) => p.replace(/\/+/g, "/").replace(/^\/|\/$/g, ""),
};
const origLoad = Module._load;
Module._load = function (request, parent, isMain) {
  if (request === "obsidian") return obsidianStub;
  return origLoad.apply(this, arguments);
};
global.window = { setTimeout, clearTimeout, setInterval, clearInterval };

const main = require(path.resolve(process.argv[2]));
const t = main.__test;
let fails = 0;
function check(label, cond, extra) {
  console.log(`${cond ? "PASS" : "FAIL"} ${label}${!cond && extra !== undefined ? `  [${JSON.stringify(extra)}]` : ""}`);
  if (!cond) fails++;
}

check("addDays across month end", t.addDays("2026-10-31", 1) === "2026-11-01", t.addDays("2026-10-31", 1));
check("addDays across DST end (Nov 1 2026)", t.addDays("2026-10-31", 2) === "2026-11-02" && t.addDays("2026-11-01", 1) === "2026-11-02");
check("addDays across year end", t.addDays("2026-12-31", 1) === "2027-01-01");
const today = "2026-10-24";
check("dayChip today/tmrw/weekday", t.dayChip(today, today).top === "Today" && t.dayChip("2026-10-25", today).top === "Tmrw"
  && t.dayChip("2026-10-26", today).top === "Mon" && t.dayChip("2026-10-26", today).bottom === "26");
check("longDay has weekday", t.longDay("2026-10-26") === "Monday, October 26, 2026", t.longDay("2026-10-26"));
const u = t.utcDate("2026-10-24 18:46:36");
check("utcDate parses SQLite UTC timestamp", u && u.getTime() === Date.UTC(2026, 9, 24, 18, 46, 36), u && u.toISOString());
check("utcDate rejects junk", t.utcDate("nope") === null && t.utcDate(null) === null);
check("fmtDuration", t.fmtDuration(65000) === "1 min 05 s" && t.fmtDuration(4000) === "4 s" && t.fmtDuration(null) === "");
check("fmtCost", t.fmtCost(0) === "" && t.fmtCost(0.4878) === "≈ $0.49 list price" && t.fmtCost(null) === "");
check("parseLinks from JSON string", JSON.stringify(t.parseLinks("[\"https://doi.org/x\", \"https://proxy/x\"]")) === JSON.stringify(["https://doi.org/x", "https://proxy/x"]));
check("parseLinks null/garbage", t.parseLinks(null).length === 0 && t.parseLinks("[oops").length === 0 && t.parseLinks(["a", 1]).length === 1);

const cls = {
  "10.1234/EXAMPLE.578687": "doi", "https://doi.org/10.5555/abc2368": "doi", "doi:10.1000/xyz.2014.2345652": "doi",
  "2401.12345": "arxiv", "2401.12345v2": "arxiv", "arXiv:2401.12345": "arxiv", "https://arxiv.org/abs/2401.12345v2": "arxiv",
  "https://arxiv.org/pdf/2401.12345": "arxiv", "hep-th/9901001": "arxiv",
  "that sparse attention survey from 2018": "text", "A Synthetic Title For Testing Identifier Classification": "text",
  "": "empty", "   ": "empty",
};
for (const [k, v] of Object.entries(cls)) check(`classify ${JSON.stringify(k).slice(0, 50)} -> ${v}`, t.classifyIdentifier(k) === v, t.classifyIdentifier(k));

const V = "/srv/vault";
const tool = (name, input) => ({ event: "tool", data: { name, input } });
const evs = [
  { event: "session", data: { session_id: "x" } },
  tool("ToolSearch", { query: "select:mcp__zotero__zotero_search_items" }),
  tool("Skill", { skill: "lit" }),
  tool("mcp__zotero__zotero_search_items", { query: "doe2019graphs" }),
  tool("mcp__zotero__zotero_get_annotations", { item_key: "ABCD1234" }),
  tool("Read", { file_path: `${V}/Research/Papers/Graph Learning/Doe et al. - 2019.pdf` }),
  tool("Read", { file_path: `${V}/Research/Papers/Graph Learning/Doe et al. - 2019.pdf`, offset: 10 }),
  tool("Bash", { command: "pdftotext -f 1 -l 5 x.pdf -" }),
  { event: "delta", data: { text: "Writing" } },
  tool("Edit", { file_path: `${V}/Research/Literature/doe2019graphs.md` }),
  tool("Write", { file_path: `${V}/Notes/Fleeting/doe2019graphs.md` }),
  tool("Edit", { file_path: `${V}/Home.md` }),
  tool("mcp__paper-feed__feed_preview", { date: "tomorrow" }),
  tool("TodoWrite", {}),
  tool("Glob", { pattern: "*.md" }),
  tool("mcp__other-server__do_thing", {}),
];
const r = t.stepsOf(evs, "doe2019graphs");
check("steps mapping, global dedupe, current", JSON.stringify(r.steps) === JSON.stringify([
  "Loading the lit skill", "Looking it up in Zotero", "Reading the PDF", "Writing the summary", "Asking paper-feed",
  "Searching the vault", "Using do_thing"]) && r.current === "Using do_thing", r);
const real = [
  tool("Bash", { command: `cd "${V}"; grep -rl --include=*.md "^citekey: doe2019graphs$" . 2>/dev/null; find "Research/Papers" -iname "*Doe*" | head` }),
  tool("Bash", { command: "cat ~/.claude/skills/lit/SKILL.md; echo ----; cat x" }),
  tool("Bash", { command: `cd "${V}"; cat "Research/Literature/doe2019graphs.md"; echo ----; pdfinfo "x.pdf" | head` }),
  tool("Read", { file_path: "/tmp/claude-1000/x/scratchpad/doe.txt" }),
  tool("Read", { file_path: "/tmp/claude-1000/x/scratchpad/p-10.png" }),
  tool("Write", { file_path: "/tmp/claude-1000/x/scratchpad/summary.md" }),
  tool("Bash", { command: "S=/tmp/x\npython3 -I - \"$S/summary.md\" <<'EOF'\nimport sys" }),
];
const rr = t.stepsOf(real, "doe2019graphs");
check("real /lit commands map to plain steps", JSON.stringify(rr.steps) === JSON.stringify(["Searching the vault", "Reading the skill", "Reading the PDF", "Writing the summary"]) && rr.current === "Writing the summary", rr);
check("feed job keeps generic labels", JSON.stringify(t.stepsOf([tool("Write", { file_path: "/x/notes.md" }), tool("Bash", { command: "date" })], "").steps) === JSON.stringify(["Editing notes.md", "Running a command"]));
check("stepFor ignores non-tool", t.stepFor({ event: "delta", data: { text: "x" } }) === null);

const tr = t.transcriptOf([{ event: "delta", data: { text: "Hello " } }, { event: "delta", data: { text: "world?" } },
  { event: "result", data: {} }, { event: "reply", data: { text: "chapters 1-3" } }, { event: "delta", data: { text: "Done." } }]);
check("transcript joins turns and replies", tr === "Hello world?\n\n> You: chapters 1-3\n\nDone.", tr);

check("hasPdf wikilink", t.hasPdf({ pdf: "[[Doe et al. - 2019 - Graphs.pdf]]" }) === true);
check("hasPdf empty", t.hasPdf({ pdf: "" }) === false && t.hasPdf({}) === false && t.hasPdf({ pdf: "[[]]" }) === false);
check("fmDay string/Date", t.fmDay("2026-10-24") === "2026-10-24" && t.fmDay(new Date(2026, 9, 26)) === "2026-10-26" && t.fmDay(undefined) === "");
check("isArchived", t.isArchived(true) && t.isArchived("true") && !t.isArchived(false) && !t.isArchived(undefined));

const q = t.buildQueue([
  { path: "a.md", basename: "a", fm: { type: "literature", citekey: "a2020", title: "A", status: "unread", added: "2026-09-01", pdf: "[[a.pdf]]" } },
  { path: "b.md", basename: "b", fm: { type: "literature", citekey: "b2021", title: "B", status: "reading", feed: "2026-10-26", added: "2026-10-24", pdf: "" } },
  { path: "c.md", basename: "c", fm: { type: "literature", citekey: "c2022", title: "C", status: "summarized", feed: "2026-10-27" } },
  { path: "d.md", basename: "d", fm: { type: "literature", citekey: "d2023", title: "D", status: "unread", archive: true } },
  { path: "e.md", basename: "e", fm: { type: "literature", citekey: "e2024", title: "E", status: "Unread", archive: "false", feed: "2026-10-25" } },
]);
check("queue filter (unread/reading, not archived) and order (feed/added desc)", JSON.stringify(q.map((r) => r.citekey)) === JSON.stringify(["b2021", "e2024", "a2020"]), q.map((r) => r.citekey));
check("queue row fields", q[0].pdf === false && q[0].status === "reading" && q[2].pdf === true && q[1].feed === "2026-10-25");

const st = { events: [], cursor: 0 };
check("applyJobDetail appends at cursor", t.applyJobDetail(st, { events: [{ event: "session" }, { event: "delta", data: { text: "a" } }], next: 2, status: "running", live: true }, 0)
  && st.events.length === 2 && st.cursor === 2 && st.detailStatus === "running");
check("applyJobDetail rejects stale cursor", t.applyJobDetail(st, { events: [{ event: "x" }], next: 3, status: "running" }, 0) === false && st.events.length === 2);
check("applyJobDetail reset replaces", t.applyJobDetail(st, { events: [{ event: "reply" }], next: 1, reset: true, status: "running", live: true }, 2)
  && st.events.length === 1 && st.cursor === 1);
check("applyJobDetail disk-only keeps events, cursor 0, result kept", t.applyJobDetail(st, { events: [], next: 0, live: false, status: "done", result: { result: "ok" } }, 1)
  && st.events.length === 1 && st.cursor === 0 && st.live === false && st.result.result === "ok" && st.status === "done");

const filed = t.pdfState({ pdf_status: "filed", pdf_file: "Doe.pdf", pdf_source: "publisher", state: "filed" });
check("pdfState filed", filed.kind === "filed" && filed.file === "Doe.pdf" && filed.source === "publisher");
const manual = t.pdfState({ pdf_status: "manual", state: "manual", pdf_links: "[\"https://doi.org/10.1234/example.5678\", \"https://proxy.example.edu/login?url=https://doi.org/10.1234/example.5678\"]" });
check("pdfState manual from JSON-string links", manual.kind === "manual" && manual.links.length === 2);
const manual2 = t.pdfState({ pdf: "manual", doi: "10.1/x" });
check("pdfState manual without a proxy: doi.org only", manual2.kind === "manual" && manual2.links.length === 1 && manual2.links[0] === "https://doi.org/10.1/x", manual2);
t.applyLayout({ proxyPrefix: "https://proxy.example.edu/login?url=" });
const manual3 = t.pdfState({ pdf: "manual", doi: "10.1/x" });
check("pdfState manual with a proxy: doi.org + proxied", manual3.links.length === 2 && manual3.links[1] === "https://proxy.example.edu/login?url=https://doi.org/10.1/x", manual3);
check("linkLabel", t.linkLabel("https://doi.org/10.1/x") === "doi.org" && t.linkLabel(manual3.links[1]) === "library proxy"
  && t.linkLabel("https://arxiv.org/abs/2401.12345") === "arxiv.org");
t.applyLayout({});
check("pdfState cached -> pending", t.pdfState({ pdf_status: "cached", state: "pending", pdf_source: "oa" }).kind === "pending");
check("pdfState add result with filename", t.pdfState({ pdf: "Roe et al. - 2013.pdf", pdf_source: "preprint" }).kind === "filed");

const echo = t.echoLines({ request_id: 9, date: "2026-12-20", date_long: "Sunday, December 20th, 2026", count: 4,
  topics: [{ topics: ["graph rewiring"], count: 2 }, { topics: ["offline RL"], count: "all" }], includes: ["10.1/x"], excludes: ["vision"],
  collection_hint: null, already_picked: 0, action: "scheduled for the 21:30 2026-12-19 build" });
check("echo lines carry date+weekday, count, topics, action", echo[0] === "Sunday, December 20th, 2026" && echo[1] === "4 papers in total"
  && echo[2] === "2 on graph rewiring" && echo[3] === "all of them on offline RL" && echo[echo.length - 1].startsWith("Action: scheduled"), echo);

const url = "http://127.0.0.1:8765";
check("explain network", t.explainError(new TypeError("Load failed"), url).startsWith("can't reach"));
const pf401 = Object.assign(new Error("401: bad or missing bearer token"), { status: 401, paperFeed: true });
check("explain paper-feed 401", t.explainError(pf401, url).startsWith("paper-feed refused the bridge"));
check("explain bridge 401", t.explainError(Object.assign(new Error("401: bad or missing token"), { status: 401 }), url).startsWith("bad token"));
check("explain 404 job", t.explainError(Object.assign(new Error("404: no such job"), { status: 404 }), url) === "no such job");
check("explain 404 routes", t.explainError(Object.assign(new Error("404: Not Found"), { status: 404 }), url).includes("no Paper Desk routes"));
check("explain 404 paper-feed", t.explainError(Object.assign(new Error("404: zz2020x is not in Zotero"), { status: 404, paperFeed: true }), url) === "zz2020x is not in Zotero");
{
  const timers = new Map();
  let seq = 0;
  const calls = [];
  const realWin = global.window;
  global.window = Object.assign({}, realWin, {
    setTimeout: (fn, ms) => { seq += 1; timers.set(seq, { fn, ms }); return seq; },
    clearTimeout: (id) => { timers.delete(id); },
  });
  const fake = { online: true, settings: { bridgeUrl: "" }, log() {}, register() {},
    bridge: { pf: async (route, o) => { calls.push(`${route}:${o.body.citekey}`); return { data: {} }; } } };
  main.prototype.scheduleTaxonomySync.call(fake, "a2020x");
  main.prototype.scheduleTaxonomySync.call(fake, "a2020x");
  main.prototype.scheduleTaxonomySync.call(fake, "b2020y");
  const pending = [...timers.values()];
  check("taxonomy-sync coalesces per citekey, waits >= 90 s", pending.length === 2 && pending.every((x) => x.ms >= 90000), pending.length);
  for (const x of pending) x.fn();
  check("taxonomy-sync fires once per citekey", calls.join(",") === "taxonomy-sync:a2020x,taxonomy-sync:b2020y" && fake.taxTimers.size === 0, calls);
  fake.online = false;
  main.prototype.scheduleTaxonomySync.call(fake, "c2020z");
  check("taxonomy-sync skipped offline", timers.size === 2, timers.size);
  global.window = realWin;
}
check("explain 409 detail", t.explainError(Object.assign(new Error("409: a LIT job for x is already running (abc)"), { status: 409 }), url) === "a LIT job for x is already running (abc)");
check("explain timeout", t.explainError(Object.assign(new Error("timed out after 35 s"), { timeout: true }), url) === "timed out after 35 s");
check("authorsLine", t.authorsLine({ authors: ["A", "B", "C", "D"], venue: "J. Examples", year: 2024 }) === "A, B, C et al. · J. Examples · 2024");
check("paperIdent prefers citekey", t.paperIdent({ citekey: "k", doi: "d", title: "t" }) === "k" && t.paperIdent({ doi: "d", title: "t" }) === "d");

const CD = "Research/_Categories";
check("applyLayout defaults and trimming", (t.applyLayout({ catsDir: " /Papers/Cats/ " }), t.catLink("X", "X") === "[[Papers/Cats/X|X]]")
  && (t.applyLayout({ catsDir: "" }), t.catLink("X", "X") === `[[${CD}/X|X]]`));
check("inDir", t.inDir(`/srv/vault/${CD}/A.md`, CD) && t.inDir(`${CD}/A.md`, CD) && !t.inDir(`/srv/vault/Other/${CD.split("/")[1]}x/A.md`, CD));
check("sanitizeBasename", t.sanitizeBasename("A/B: C?  D") === "A-B- C- D", t.sanitizeBasename("A/B: C?  D"));
check("linkAlias", t.linkAlias('a|b[c]"d\\') === "a-b-c--d-");
check("catLink", t.catLink("Graphs & networks", "Graphs & networks") === `[[${CD}/Graphs & networks|Graphs & networks]]`);
check("parseWikilink", JSON.stringify(t.parseWikilink(`[[${CD}/X.md#h|Y]]`)) === JSON.stringify({ target: `${CD}/X`, alias: "Y" }) && t.parseWikilink("plain") === null);
const sec = t.parseSections("# T\n\n## Classify when\nx y\n\n## Ask\n1. **Input**: what?\n2. **Useful?**: really?\n### sub\nkeep\n## Answer Rules.\nrules\n");
check("parseSections (level-3 kept, case and punctuation ignored)", sec["classify when"] === "x y" && sec["answer rules"] === "rules" && sec.ask.includes("### sub"), sec);
check("askRows", JSON.stringify(t.askRows(sec.ask)) === JSON.stringify([{ label: "Input", question: "what?" }, { label: "Useful?", question: "really?" }]));
const entries = [
  { path: `${CD}/Machine Learning.md`, basename: "Machine Learning", fm: { type: "category", name: "Machine Learning", parent: "", status: "active", zotero_key: "K1", lens_hash: "aaaaaaaa" } },
  { path: `${CD}/Graphs & networks.md`, basename: "Graphs & networks", fm: { type: "category", name: "Graphs & networks", parent: `[[${CD}/Machine Learning|Machine Learning]]`, status: "active", zotero_key: "K2", lens_hash: "bbbbbbbb", aliases: ["GNNs"] } },
  { path: `${CD}/Spectral.md`, basename: "Spectral", fm: { type: "category", name: "Spectral", parent: "[[Graphs & networks]]", status: "proposed", created_by: "classifier", zotero_key: "", lens_hash: "" } },
  { path: `${CD}/_Base.md`, basename: "_Base", fm: { type: "lens-base" } },
  { path: `${CD}/_Deleted/Old.md`, basename: "Old", fm: { type: "category", name: "Old", status: "trashed", zotero_key: "K9" }, deleted: true },
];
const cats = t.buildCategories(entries);
check("buildCategories: tree, depth, underscore and deleted excluded", cats.roots.length === 1 && cats.roots[0].children[0].name === "Graphs & networks"
  && cats.list.find((c) => c.name === "Spectral").depth === 3 && cats.list.length === 3 && cats.all.length === 4);
check("resolveCategory: full path, bare name, alias, miss", t.resolveCategory(cats, `[[${CD}/Graphs & networks|x]]`).name === "Graphs & networks"
  && t.resolveCategory(cats, "[[Spectral]]").name === "Spectral" && t.resolveCategory(cats, "[[GNNs]]").name === "Graphs & networks"
  && t.resolveCategory(cats, "[[Nope]]") === null && t.resolveCategory(cats, "[[Old]]") === null && t.resolveCategory(cats, "[[Old]]", true).name === "Old");
const cyc = t.buildCategories([
  { path: `${CD}/A.md`, basename: "A", fm: { type: "category", name: "A", parent: "[[B]]" } },
  { path: `${CD}/B.md`, basename: "B", fm: { type: "category", name: "B", parent: "[[A]]" } },
]);
check("buildCategories survives a parent cycle", cyc.list.length === 2 && t.flattenTree(cyc).length >= 1);
check("noteCategories dedupes and skips unknown", t.noteCategories({ categories: [`[[${CD}/Spectral|Spectral]]`, "[[Spectral]]", "[[Nope]]"] }, cats).map((c) => c.name).join() === "Spectral");
check("noteCategories: missing, empty, string", t.noteCategories({}, cats).length === 0 && t.noteCategories({ categories: [] }, cats).length === 0 && t.noteCategories({ categories: "[[Spectral]]" }, cats).length === 1);
const noteText = `---\na: 1\n---\n# T\n<!-- ZF_PERSIST_BEG_lens -->\n> [!tldr] x\n\n> [!quote]- Evidence\n> lens: [[${CD}/Graphs & networks|Graphs & networks]] · bbbbbbbb · 2026-10-26 · opus\n<!-- ZF_PERSIST_END_lens -->\n`;
const lens = t.parseLensLine(noteText);
check("parseLensLine", lens && lens.hash === "bbbbbbbb" && lens.categoryPath === `${CD}/Graphs & networks` && lens.model === "opus" && lens.date === "2026-10-26", lens);
check("parseLensLine: no region or no line", t.parseLensLine("no region") === null && t.parseLensLine("<!-- ZF_PERSIST_BEG_lens -->\n\n<!-- ZF_PERSIST_END_lens -->") === null);
check("cardStale: current, changed hash, gone, deleted", t.cardStale(lens, cats) === false && t.cardStale(Object.assign({}, lens, { hash: "cccccccc" }), cats) === true
  && t.cardStale(Object.assign({}, lens, { categoryPath: `${CD}/Gone` }), cats) === true
  && t.cardStale(Object.assign({}, lens, { categoryPath: `${CD}/_Deleted/Old` }), cats) === true);
const noteMap = new Map([["a2020", { path: "a.md", fm: { categories: [`[[${CD}/Spectral|Spectral]]`] } }], ["b2021", { path: "b.md", fm: { categories: [] } }]]);
const sug = t.openSuggestions(['{"op":"suggest","citekey":"a2020","remove":"Spectral","why":"wrong"}', '{"op":"suggest","citekey":"a2020","remove":"Spectral","why":"again"}',
  '{"op":"suggest","citekey":"b2021","remove":"Spectral","why":"x"}', "garbage", '{"op":"handover"}'], noteMap, cats);
check("openSuggestions: only open ones, deduped", sug.length === 1 && sug[0].citekey === "a2020" && sug[0].category.name === "Spectral" && sug[0].why === "wrong", sug);
const ft = t.categoryFileText({ name: "Spectral filters", parentLink: `[[${CD}/Spectral|Spectral]]`, classifyWhen: "  spectral   filters ", status: "active", createdBy: "user", day: "2026-10-26" });
check("categoryFileText matches zotero-hub new-category", ft === `---\ntype: "category"\nname: "Spectral filters"\nparent: "[[${CD}/Spectral|Spectral]]"\nstatus: "active"\ncreated_by: "user"\nzotero_key: ""\nlens_hash: ""\n---\n# Spectral filters\n\n## Classify when\nspectral filters\n\n## Ask\n\n## Answer rules\n\n## Lessons\n\n## Changelog\n- 2026-10-26 created by user\n`, ft);
check("categoryFileText default Classify when", t.categoryFileText({ name: "X", parentLink: "", classifyWhen: "", status: "active", createdBy: "user", day: "d" }).includes("## Classify when\n(describe when a paper belongs here)\n"));
check("validateCategoryName", t.validateCategoryName("Spectral filters") === "" && t.validateCategoryName("a/b") !== "" && t.validateCategoryName("one two three four five") !== "" && t.validateCategoryName("  ") !== "");
const hubText = "---\ntype: hub-status\n---\n**Hub:** desktop holds the lease · renewed 01:24\nLast run x\n3 categories\n\n## Needs you\n- [ ] fix A\n- nothing\n\n## Suggestions\n- [ ] [[a]]: remove **B**\n\n## Log\n- e\n";
const hs = t.hubSummary(hubText);
check("hubSummary", hs.status.length === 3 && hs.needs.join() === "fix A" && hs.suggestions.length === 1, hs);
check("campaignLine", t.campaignLine("---\nx: 1\n---\n\n**Round 1 of 7** · 0/32 cards\nTo pause") === "**Round 1 of 7** · 0/32 cards");
check("holderLine", t.holderLine({ label: "desktop", renewed: "2026-10-26T01:24:27-04:00", released: false }).startsWith("desktop holds the hub lease")
  && t.holderLine(null) === "No hub has run yet" && t.holderLine({ label: "laptop", released: true }).includes("released"));
check("isPdfBuffer", t.isPdfBuffer(new TextEncoder().encode("%PDF-1.4 x").buffer) && !t.isPdfBuffer(new TextEncoder().encode("hello").buffer) && !t.isPdfBuffer(new ArrayBuffer(2)));
check("rateLimitOf: latest event wins", t.rateLimitOf([{ event: "rate_limit", data: { status: "rejected", resetsAt: 1 } }, { event: "rate_limit", data: { status: "allowed" } }]) === null
  && t.rateLimitOf([{ event: "rate_limit", data: { status: "allowed" } }, { event: "rate_limit", data: { status: "rejected", resetsAt: 1800000000 } }]).resetsAt === 1800000000 && t.rateLimitOf([]) === null);
check("lensArgLabel", t.lensArgLabel("Kernels\nask about bandwidth\nand more") === "Kernels: ask about bandwidth and more" && t.lensArgLabel("x") === "x");
check("flattenTree order and descendants", t.flattenTree(cats).map((c) => c.name).join("|") === "Machine Learning|Graphs & networks|Spectral" && t.descendants(cats.roots[0]).length === 3);
check("asList", JSON.stringify(t.asList(null)) === "[]" && JSON.stringify(t.asList("a")) === '["a"]' && JSON.stringify(t.asList(["a", null, ""])) === '["a"]');
check("stepFor: hub commands, agents, work files, category edits",
  t.stepFor(tool("Bash", { command: "zotero-hub card write x y.json --category Q" }), "x") === "Writing the card"
  && t.stepFor(tool("Bash", { command: "zotero-hub lens-chain \"Kernels\" --json" }), "x") === "Reading the lens"
  && t.stepFor(tool("Bash", { command: "zotero-hub resolve \"x\" --json" }), "x") === "Looking it up"
  && t.stepFor(tool("Bash", { command: "zotero-hub assign x \"Kernels\"" }), "x") === "Filing it in categories"
  && t.stepFor(tool("Bash", { command: "zotero-hub lint \"/v/_Categories/Q.md\"" }), "") === "Checking the lens"
  && t.stepFor(tool("Agent", { subagent_type: "paper-classifier" }), "x") === "Classifying the paper"
  && t.stepFor(tool("Agent", { subagent_type: "lens-reader-seed" }), "x") === "Reading the paper"
  && t.stepFor(tool("Agent", { subagent_type: "general-purpose" }), "x") === "Working with a helper"
  && t.stepFor(tool("Write", { file_path: "/tmp/u/.local/share/lens/text/x.real.card.json" }), "x") === "Saving work files"
  && t.stepFor(tool("Edit", { file_path: `${V}/${CD}/Kernels.md` }), "") === "Editing Kernels");

(async () => {
  console.log(fails ? `\n${fails} FAILED` : "\nALL PASSED");
  process.exit(fails ? 1 : 0);
})();
