# paper-desk

I'm a grad student, and I wanted new papers to show up in my notes every morning without me hunting for them: already in Zotero, filed in the right collection, PDF attached, with a literature note in my Obsidian vault that links back to the Zotero item. Then I wanted one place in Obsidian to work through them, without opening a terminal. This repo is that setup. It is built around my tools (Obsidian with Obsidian Sync, Zotero, systemd on Linux, and the `claude` CLI), so expect to adapt it rather than install it as-is.

<!-- screenshot: Paper Desk's FEED tab in the right sidebar, showing today's digest with three or four papers and their PDF status -->

## How it fits together

Every evening the feed service picks the next day's papers, files them into Zotero and links the PDFs into the vault. zotero-hub notices the new Zotero items and asks ZotFlow for their literature notes, so in the morning each paper has a note with `status: unread`, and the day's digest note lists them. The Obsidian panel, Paper Desk, shows the digest and the reading queue. Its buttons run Claude jobs (`/lit`, `/paper`, `/lens`, `/feed`, `/probe`) on the desktop through [claude-bridge](https://github.com/anishgoyal1108/claude-bridge), and the jobs write back into the vault. Because the bridge does the work on the desktop and Obsidian Sync carries the results, the panel also works from a phone or tablet that can reach the desktop.

The parts:

- `plugin/` is Paper Desk, the Obsidian plugin. It has four tabs. LIT is the reading queue, papers that still need a PDF, and a button that summarizes a paper into a short card. LENS shows the category tree and the questions each category's cards answer, and you can refine them with Claude. FEED shows the daily digests and lets you request, dismiss or rate papers. PAPER adds one paper by DOI, arXiv id or title.
- `feed/` is paper-feed, a small Python service. It picks papers (arXiv listings, Semantic Scholar, OpenAlex and Crossref, ranked against what is already in your library), deduplicates them against Zotero (trash included) and the vault, fetches PDFs, files the papers into Zotero, and writes a digest note per day. It has a JSON API that the bridge proxies for the panel, and an MCP server so Claude can schedule papers ("five papers on X on Monday").
- `zotero-hub/` keeps one category file per Zotero collection in the vault, syncs the notes' `categories` with Zotero collections in both directions, files PDFs dropped in an intake folder, and asks ZotFlow for missing notes. It also provides the `zotero-hub` command the skills use. See its README.
- `skills/` and `agents/` are the Claude skills the panel's buttons run, plus the two agents `/lit` uses (one classifies the paper into categories, one reads it and answers the category's questions). `/probe` is the odd one out: it's for reading a paper with Claude asking me questions, not summarizing it.
- `zotero-llm-sync/` is a side tool. It copies the chats of the LLM for Zotero plugin between my computers through the vault, because Zotero sync doesn't carry them. Nothing else depends on it; skip it unless you use that plugin on more than one computer.

<!-- screenshot: a literature note open in the editor with its lens card filled in, and Paper Desk's LIT tab beside it -->

## What you need

- Obsidian with the ZotFlow plugin, the command-line interface turned on (Settings → General), and Obsidian Sync. zotero-hub reads Sync's status and history, and the panel on other devices relies on Sync to deliver results.
- Zotero 7 with Better BibTeX (citekeys) and ZotMoov (it turns attached PDFs into linked files under the vault's papers folder), a Zotero Web API key with write access for zotero-hub, and [zotero-mcp-server](https://github.com/54yyyu/zotero-mcp) 0.15.1 installed as a uv tool (`uv tool install zotero-mcp-server==0.15.1`) with local writes enabled. paper-feed writes to Zotero through its `zotero-cli`; `paper-feed capabilities` checks the setup.
- claude-bridge, running on the same computer with `CLAUDE_BRIDGE_CWD` set to the vault, and an authenticated `claude` CLI. Jobs cost what Claude costs; every job shows its list-price cost in the panel.
- Python 3.14 and uv for paper-feed (it uses fastembed, which downloads a small embedding model on first run), Python 3.11+ with PyYAML for zotero-hub, poppler (`pdftotext`, `pdfinfo`), and a systemd user session.

The vault layout is opinionated: by default everything lives under `Research/` (`Literature/`, `Papers/`, `_Categories/`, `_Feed/`, `_PDF intake/`), and zotero-hub keeps its lock and queue in `Scripts/zotero-hub/`. You can change these folders, but you have to change them in three places that must agree: Paper Desk's settings, zotero-hub's `[layout]` table, and paper-feed's `PAPER_FEED_*` variables. The skills use the default paths in their text, so edit them too if you move things.

## Install

Clone this somewhere outside the vault. The order below matters, because each part expects the one before it.

1. **zotero-hub.** Put your Zotero API key in `~/.config/zotero-hub/zotero-api-key` (mode 600), open the vault in Obsidian, then run `VAULT="$HOME/path/to/vault" zotero-hub/install.sh`. On the first computer, run `zotero-hub lease takeover --init`. Copy `zotero-hub/starter/_Base.md` and `_Classifier.md` into `Research/_Categories/`. Put `zotero-hub/zotflow-template/Source Note.md` at `Templates/ZotFlow/Source Note.md`, point ZotFlow's source note template at it and its note path at `Research/Literature/{{citationKey | default: key}}`.
2. **paper-feed.**
   ```sh
   cd feed
   uv sync
   mkdir -p ~/.local/bin ~/.local/share/paper-feed ~/.config/paper-feed
   ln -sf "$PWD/.venv/bin/paper-feed" ~/.local/bin/paper-feed
   install -m 600 env.example ~/.config/paper-feed/env          # then fill in the token and the vault
   cp config.example.toml ~/.config/paper-feed/config.toml     # then set your arXiv categories and collections
   cp systemd/paper-feed-* ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now paper-feed-api.service paper-feed-build.timer paper-feed-retry.timer
   paper-feed status
   ```
   The build runs at 21:30 local time for the next day; `paper-feed preview` shows what it would pick.
3. **claude-bridge.** Install it from its repo. It finds paper-feed at `http://127.0.0.1:8510` and reads the token from `~/.config/paper-feed/env`.
4. **Skills and agents.** `skills/install.sh` links them into `~/.claude/skills` and `~/.claude/agents`.
5. **The plugin.** Copy `plugin/main.js`, `manifest.json` and `styles.css` into `<vault>/.obsidian/plugins/paper-desk/`, enable Paper Desk, and in its settings set the Bridge URL (`http://127.0.0.1:8765` on the desktop, or the desktop's private address on other devices). If your library has a proxy, set its prefix there too. Then press Test connection.

`zotero-llm-sync/` installs on its own; see its README.

## Tests

- `node plugin/tests/test_plugin.js plugin/main.js` runs the plugin's pure functions against a stub of the Obsidian API.
- `cd feed && uv run python tests/test_config.py` checks the configuration, the API's auth rules and the empty-by-default settings, with a synthetic home directory.
- `python3 zotero-hub/tests/test_offline.py` runs zotero-hub's read-only commands against a synthetic vault.

None of them need Zotero, Obsidian or the network.

## Rough edges

This is the setup I use every day, not a product. It is written for one Linux desktop that does the work, with other devices as clients of the same vault. zotero-hub and paper-feed both assume Zotero is on the desktop and Obsidian is open there for results to reach other devices. The PDF fetcher has publisher-specific recipes that work best from a campus or library network. `zotero-llm-sync` writes directly into Zotero's database while Zotero is closed (it keeps a backup first).

MIT licensed; see `LICENSE`.
