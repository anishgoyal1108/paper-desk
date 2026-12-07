---
name: paper
description: >
  Add one paper to the user's Zotero library properly: dedupe, the right collection, the publisher PDF linked into the
  vault by ZotMoov, a Better BibTeX citekey, and its literature note from ZotFlow. Trigger on "/paper", "add this paper",
  "save <DOI / arXiv id / title> to Zotero", "file this paper".
---

# /paper: add one paper properly

## Normal path (the paper-feed service)
1. Get a DOI, an arXiv id or URL, or the exact title from what the user gave you. Don't web-search for metadata; the service resolves it through Semantic Scholar, Crossref and arXiv.
2. **Choose the category yourself**; don't leave it to `feed_add`'s auto-categorizer, which only knows top-level collections and picks a poor fit when none matches.
   - Run `zotero-hub categories --json --members 5` and read the rules in `Research/_Categories/_Classifier.md` (in the vault). Judge from the title and abstract (what the user gave, or the paper's arXiv or doi.org abstract page when you only have an id).
   - Pick the deepest category whose *Classify when* fits the paper's main contribution.
   - **When none fits, create it.** As shipped, `/paper` creates top-level categories and sub-categories without asking; delete this sentence if you want to be asked first. Use a sub-category when the paper fits a parent but none of its children; create the parent first when it is missing too:
     `zotero-hub new-category --name "<1-4 words>" [--parent "<parent>"] --classify-when "<1-2 sentences: when a paper belongs here>" --created-by user`
     It writes the category file and the Zotero collection at once. If it answers `reused`, use that category instead. Style names like their siblings (Title Case), keep depth at most 3, and never put anything under the archive collection, if one is configured.
   - Note up to 2 more categories the paper clearly belongs to (`also`) for step 4.
3. Call `feed_add(identifier=..., collection=<the category name>)`, one paper at a time: parallel calls trip Semantic Scholar's rate limit (HTTP 429) and come back `null`.
   - Any collection name or key from `zotero-hub categories` works, sub-collections included.
   - A collection made a moment ago reaches the local Zotero within a couple of minutes; if `feed_add` answers `no collection`, wait a minute and call it again.
4. Make the literature note now: `zotero-hub zotflow-sync --wait --note <citekey>` (Obsidian open on this machine). A plain ZotFlow sync no longer writes notes ("Auto-update source notes after sync" is off); the hub would also make it within a few minutes, but this asks ZotFlow for that one note right away. If it says the citekey isn't in the hub's snapshot yet, run it again after the next hub run (2 min). The hub fills in `pdf` and `categories` a minute later. Then add the `also` categories: `zotero-hub assign <citekey> "<also>"…` (it only adds).
5. Report back:
   - title, collection (and any `also`) and citekey;
   - any category you created, with its parent;
   - the PDF file and its source (publisher / open access / preprint), or "manual" with the doi.org link (and the library-proxy link, if one is configured);
   - any warnings.

   `already-in-zotero` means nothing changed: give the existing citekey.
6. If the result says "still filing", call `feed_status()` a minute later.

## Fallback when paper-feed is unreachable (the manual recipe)
1. **Dedupe.** Search Zotero by DOI, then arXiv id (stored as DOI `10.48550/arXiv.<id>` or `arXiv:<id>` in Extra), then title.
2. **Add.**
   - Call `zotero_add_item(source=<doi or https://arxiv.org/abs/<id>>, collections=[<key>], if_exists="file", attach_mode="none")`.
   - Books and blog posts go in as BibTeX or CSL JSON.
3. **PDF.**
   - **On a campus or library network:** run curl as the user (never as root) with a browser User-Agent and a cookie jar, into a mode-700 staging dir.

     | Publisher | Recipe |
     |---|---|
     | Nature family | `https://www.nature.com/articles/<doi-suffix>.pdf` |
     | APS | `https://journals.aps.org/<prl\|pra\|…>/pdf/<DOI with original case>` |
     | IEEE | `https://ieeexplore.ieee.org/stampPDF/getPDF.jsp?tp=&arnumber=<n>`, with `n` from the doi.org redirect to `/document/<n>/` |
     | Optica | `viewmedia.cfm?uri=<uri>&seq=0` → `/checkjs.cfm?...` → the `window.location.replace(...)` target (abstract page as Referer) → the PDF or a `/directpdfaccess/...pdf` link |
     | Everything else | the landing page's `citation_pdf_url` |

     Wiley and Science return 403 (Cloudflare).
   - **Off campus:** use `zotero_add_item(..., attach_mode="auto")`, which tries Unpaywall, OpenAlex and arXiv. Or give the user the doi.org link through their library proxy, if they use one.
4. **Attach.**
   1. `zotero_attach_file(item_key, file_path=<staged pdf>)`. ZotMoov turns it into a linked file in `Research/Papers/<collection>/` within about 5 s.
   2. Re-query `zotero_get_item_children`, because the attachment key changes.
   3. Title preprint attachments `arXiv preprint (<id>)`.
5. **Verify.**
   - The attachment is linkMode `linked_file` with path `attachments:<Collection>/…`.
   - The file belongs to the user, mode 644.
   - Better BibTeX returns a citekey.
   - Fix Crossref online-date years with `zotero_update_item(fields={"date": <issue date>})`.
6. Notes come from ZotFlow: run `zotero-hub zotflow-sync --wait --note <citekey>` (Ctrl+Alt+Z only syncs; it doesn't write new notes). Then delete the staging dir.

## Rules
- Never rename or move PDFs; ZotMoov and Zotero own the file names.
- Never leave stored (non-linked) attachments behind; Zotero file sync is off on purpose.
- Never change Better BibTeX auto-export, ZotMoov prefs or the ZotFlow template (`Templates/ZotFlow/Source Note.md`, pinned in the paper-desk checkout's `zotero-hub/zotflow-template/`).
