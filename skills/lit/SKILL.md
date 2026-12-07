---
name: lit
description: >
  Turn a paper in the user's Zotero library into a tiny lens card in its Obsidian literature note: classify it
  into categories, then answer that category's questions. Trigger on "/lit", "lit note", "summarize this paper
  into my vault", "/lit inbox", or when they name a citekey / DOI / arXiv ID / paper title they want carded.
  Uses zotero-hub (Zotero Web API and the category files), the paper-classifier and lens-reader agents, and the
  PDF in the vault.
---

# /lit: paper → categories → lens card

- **Vault:** Paths are relative to the vault, which is the job's working folder (claude-bridge runs jobs there), and use the default layout (`Research/...`). If you changed zotero-hub's `[layout]`, change them here too. ZotFlow makes one note per Zotero item at `Research/Literature/<citekey>.md`; never create a note yourself.
- **Categories:** one file per Zotero collection in `Research/_Categories/`. `_Classifier.md` holds the classification rules; the lens chain holds the card's questions and rules.
- **Tools:** `zotero-hub` (on PATH), `pdftotext`, the agents `paper-classifier` and `lens-reader`. Work files go in `~/.local/share/lens/text/`.
- **Cards are tiny:** at most 8 rows of 15 words, 120 words in all. The reader wants them short.

## Arguments
- `<citekey|DOI|arXiv id|title>`: card that paper (steps below).
- `inbox`: see "/lit inbox".
- nothing: list the Reading queue (notes with `status: unread` or `reading`, not archived) and ask which one. In a job, list it and stop.
- Flags for scripted evaluation runs that compare classifiers, readers or lens rules (Paper Desk jobs can't pass flags):

| Flags | Do |
|---|---|
| `--classify-only` | steps 1–4 (classify and apply), no card |
| `--classify-only --dry-run --out <file> [--classifier <agent>]` | steps 1–3; apply nothing; save the classifier JSON with `zotero-hub card record <citekey> --classify-only --classifier-json <file> --out <file>` |
| `--dry-run --category <name> --out <file> [--lens-root <dir>] [--reader <agent> --reader-file <file>]` | steps 1–2 and 5–7 with the given category; instead of `card write`, run `zotero-hub card record … --mode dry --out <file>` |

`--classifier`/`--reader` name the agent to use instead of `paper-classifier`/`lens-reader`; `--lens-root` goes to `lens-chain --root` and `card record --lens-root`; `--reader-file` replaces the reader prompt file below.

## Steps for one paper
1. **Resolve.** Run `zotero-hub resolve "<argument>" --json`. It gives the citekey, the note, the PDF path, the current categories and the state of the text file.
   - If `note_exists` is false, run `zotero-hub zotflow-sync --wait --note <citekey>` and resolve again. Still missing: stop with "Note not created yet; ZotFlow needs desktop Obsidian open".
   - Without flags you may also use the `zotero` MCP tools to find the item from a DOI, arXiv id or title. Flagged runs use only the vault and `zotero-hub`.
2. **Text.** If `pdf` is empty, stop with "No PDF yet: it is listed in `_Categories/_Needs PDF.md`". If `text.fresh` is false, run `pdftotext -layout "<pdf>" "<text.path>"` and resolve again. Pages are separated by form feeds; over 60 pages, the reader covers the abstract, introduction, results and conclusion and says so in Catch.
3. **Classify.** Run `zotero-hub categories --json --members 5`. Then call the classifier agent (`paper-classifier`, or `--classifier`) with a prompt that gives:
   - `text`: the text path;
   - `rules`: the absolute path of `Research/_Categories/_Classifier.md`;
   - `tree`: the categories JSON;
   - `current`: the note's current categories.

   Save its JSON reply with Write to `~/.local/share/lens/text/<citekey>.<run>.classifier.json` (`<run>` is `real` or `dry`). If the reply is not valid JSON, ask the agent once more for the JSON alone.
4. **Apply** (not in dry runs):
   - For each `new` entry: `zotero-hub new-category --name "<name>" --parent "<parent>" --classify-when "<text>" --created-by classifier`. If it answers `reused`, use that category instead.
   - `zotero-hub assign <citekey> "<primary>" "<also>"…`. It only adds; never remove a category yourself.
   - For each `remove_suggestions` entry: `zotero-hub suggest <citekey> --remove "<name>" --why "<why>"`.
5. **Chain.** `zotero-hub lens-chain "<primary>" --json` (with `--root <dir>` when given). Keep `text`, `rows` and `hash`.
6. **Read.** Call the reader agent (`lens-reader`, or `--reader`) with a prompt that gives `chain` (the chain text, in full), `text` (the text path) and `pdf` (the PDF file name). Save its JSON reply to `~/.local/share/lens/text/<citekey>.<run>.card.json`.
7. **Check and write.**
   - `zotero-hub card check <card file> --category "<primary>"` (add `--root <dir>` when given). If it fails, send the reader its errors once and ask for a shorter card; check again. A second failure ends the run: write nothing and report the errors.
   - Real run: `zotero-hub card write <citekey> <card file> --category "<primary>" --classifier-json <classifier file> --reader-file ~/.claude/agents/lens-reader.md`. It saves the run record, writes the card into the note's `lens` region with `status: summarized`, and verifies the note.
   - Dry run: `zotero-hub card record <citekey> <card file> --category "<primary>" --mode dry --classifier-json <classifier file> --reader-file <reader file> --out <out file>` (plus `--lens-root <dir>` when given). With `--category` and no classification, make the classifier file yourself: `{"primary": "<category>", "given": true}`.
8. **Report** in one line: the note, the primary category, and any new category.

## /lit inbox
Notes in `Research/Literature/_Inbox/` come from the Web Clipper *Paper* template or llm-for-zotero (`status: inbox`, no citekey; frontmatter `title, authors, year, venue, doi, arxiv, url, pdf_url, topic, added`; `%% begin summary/highlights/notes %%` blocks). For each:
- **topic:** if empty, propose one of the category names from `zotero-hub categories` (never the archive collection, if one is configured). Show all proposals in one list and ask before writing them; in a job, only list them.
- Look it up in Zotero by `doi`, then `arxiv` (stored as DOI `10.48550/arXiv.<id>`), then title.
- **In Zotero:** make sure ZotFlow has made the citekey note (step 1), then append the text of the inbox note's summary / highlights / notes blocks to the note's `summary` / `legacy-highlights` / `notes` persist regions (between their `ZF_PERSIST` markers). List the inbox notes that are now redundant; delete them only after the user confirms.
- **Not in Zotero:** list them with title, topic and URL so the user can save them with the Zotero Connector or `/paper`.

## Rules
- Never web-search for paper content or metadata; the PDF on disk and Zotero are the sources.
- Write only through `zotero-hub` (categories, the card, `status`) and the `ZF_PERSIST` regions named above. Never edit other text in a note, the category files' hub-owned keys, or the ZotFlow template.
- Never rename or move PDFs; ZotMoov and Zotero own the file names.
- In a job (no one to answer), never ask a question; use the defaults above.
- A note without ZotFlow's persist markers is hand-written, not a ZotFlow note: leave it alone.
