# zotero-hub

Keeps the category files in the vault and the notes' `categories` in step with Zotero collections, files PDFs dropped into the intake folder, asks ZotFlow for missing literature notes, and gives the `/lit`, `/paper` and `/lens` skills one command (`zotero-hub`) for everything that touches Zotero or the category files.

- It runs every 2 minutes (`zotero-hub.timer`) on whichever computer currently holds the lease, a lock file (`hub.lock`) kept in the vault so every computer sees it. The lease goes to a computer that has the vault open in Obsidian; `_Categories/_Hub.md` says who holds it and what needs you.
- Make a category: a new file in the categories folder (or Paper Desk → LENS → New category). Delete one: set `status: deleted`.
- Rename or move a category in Obsidian or in Zotero; the other side follows. Removing a category from a note waits 10 minutes, so you can undo it.
- New Zotero items from the last 30 days get their literature note automatically: the holder asks ZotFlow for each missing one, once per item on each machine. More than 10 missing at once is treated as a scan problem and only reported on `_Hub`. `zotero-hub zotflow-sync --wait --note <citekey>` does one immediately.
- The ZotFlow note template is pinned in `zotflow-template/` (with its `.sha256`). The hub holds ZotFlow syncs while the live template in the vault differs from it, and `zotero-hub doctor --fix` restores it. If you change the template, change it here and update the hash. As shipped it marks a note `archive: true` when its PDF sits under a collection folder named `Archive`; rename that in the template if yours is called something else.
- Never edit the hub-owned keys (`zotero_key`, `synced_*`, `parent_key`, `lens_hash`, `categories-synced`, `categories-pending*`, `pdf`).

## What it needs

Python 3.11+ with PyYAML, poppler (`pdfinfo`, `pdftotext`), a systemd user session, Zotero with Better BibTeX, ZotMoov (linked PDFs under the papers folder) and the ZotFlow Obsidian plugin, and the Obsidian command-line interface (Settings → General → Command line interface) linked at `~/.local/bin/obsidian`. It also uses Obsidian Sync: it waits for Sync to settle before acting and reads Sync's deletion log and file history. I have only run it with Sync and don't know how it behaves without it.

A Zotero Web API key with library, notes and write access goes in `~/.config/zotero-hub/zotero-api-key` (mode 600).

## Install

On each computer:

```sh
VAULT="$HOME/path/to/vault" ./install.sh
```

It checks the above, writes `~/.config/zotero-hub/config.toml`, links `~/.local/bin/zotero-hub` to this checkout and enables the timer. On the first computer only, run `zotero-hub lease takeover --init`. Then copy `starter/_Base.md` and `starter/_Classifier.md` into the categories folder; they hold the card format and the classifier's rules, and `/lens` edits them from there.

Folders come from the `[layout]` table at the end of the config file:

```toml
[layout]
research = "Research"
literature = "Research/Literature"
categories = "Research/_Categories"
intake = "Research/_PDF intake"
papers = "Research/Papers"
hub = "Scripts/zotero-hub"
zotflow_templates = "Templates/ZotFlow"
```

They must match Paper Desk's folder settings and paper-feed's `PAPER_FEED_*` folders. Other optional keys: `archive_key` (a Zotero collection the hub never files into or deletes from), `proxy_prefix` (your library proxy, for links on `_Needs PDF`), `paper_feed_db` (set by the installer when paper-feed is installed), and `campaign_list` (a Markdown table of DOIs to put first on `_Needs PDF`).

Check: `zotero-hub status`. Pause: `systemctl --user disable --now zotero-hub.timer`, then `zotero-hub lease release`.

## Tests

`python3 tests/test_offline.py` builds a synthetic vault with a custom layout and runs the commands that only read the vault (`lint`, `lens-chain`, `card check`). Nothing in it talks to Zotero.
