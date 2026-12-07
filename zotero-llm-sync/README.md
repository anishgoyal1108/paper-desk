# zotero-llm-sync

Keeps the **LLM for Zotero** chats (Claude Code and Codex conversations, their agent runs, and the Claude session files that let a chat resume) the same on every machine. Zotero sync never carries them: they live in extra tables in `zotero.sqlite`.

- Each machine exports its chats to `store/<machine>/` (one gzipped file per chat plus `manifest.json`), only rewriting a chat that changed. The store lives in the vault (`Scripts/zotero-llm-sync/store/` unless you set `ZLS_STORE`), so Obsidian Sync carries it. Keep it out of any git history of the vault: it holds your conversations. Nobody writes another machine's folder.
- Each machine imports the other folders into its own `zotero.sqlite`, **only while Zotero is closed** (Zotero locks the database while it runs). So a chat from the other machine shows up the next time Zotero starts here.
- Chats are matched by the plugin's instance id, papers by Zotero item key (itemIDs differ between machines). Import is a union: messages, runs, run events, session and scope files are added, never removed, so running it again changes nothing.
- A chat deleted on one machine stays on the other; it is just never imported back to the machine that deleted it. Upstream (API-key provider) chats aren't synced. A chat on a paper that hasn't reached this Zotero library yet waits until it has.

## Install (each machine)
`VAULT="$HOME/path/to/vault" ./install.sh` from this folder: records the vault in `~/.config/zotero-llm-sync/env`, links `~/.local/bin/zotero-llm-sync`, points the Zotero menu entry at `zotero-launch.sh` (import before Zotero starts, export after it quits; set `ZOTERO_BIN` if Zotero isn't `/usr/bin/zotero`) and enables `zotero-llm-sync.timer` (every 10 min: export; import if Zotero is closed). It does not run `setup`.

Import writes straight into `zotero.sqlite`, the database of a program it doesn't belong to. It only does so while Zotero is closed and keeps a backup first (below), but read the code before you trust it with your library.

## Commands
- `zotero-llm-sync status`: chats per machine, and how many are waiting to be imported here.
- `zotero-llm-sync export` / `import` / `auto` (export, then import if Zotero is closed).
- `zotero-llm-sync setup` (optional, and only if you want it): makes the plugin's Claude Code run with `bypassPermissions` (its bridge then passes `allowDangerouslySkipPermissions`), so it never asks before running tools. Needs Zotero closed, since Zotero rewrites `prefs.js` on exit.

Before each import that has work to do, `zotero.sqlite` is copied to `~/.local/state/zotero-llm-sync/backup/` (last 3 kept). To undo: quit Zotero and copy one back.

Obsidian Sync must sync "other file types" (`.json`, `.gz`). A chat file over 200 MB (the Plus plan's per-file limit) is flagged in the log.
