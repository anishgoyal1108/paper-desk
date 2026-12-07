---
name: lens
description: >
  Edit one lens category file (its Classify when, Ask rows, Answer rules or Lessons) from a short instruction, or
  make a new sub-category. Trigger on "/lens <category>" followed by an instruction on the next line, as sent by
  Paper Desk's "Refine with Claude".
---

# /lens: change how a category's cards are written

**Input:** the first line names a file in the vault's `Research/_Categories/` (or wherever zotero-hub's `[layout]` puts categories) by its basename (`_Base` and `_Classifier` work too). The rest is the user's instruction.

## Edit the file
1. Read the file and keep its exact text: you need it to revert.
2. Change only what the instruction asks, and only these sections:
   - a category: `## Classify when`, `## Ask`, `## Answer rules`, `## Lessons`;
   - `_Base`: Card format, Default rows, Last row, Rules, Lessons;
   - `_Classifier`: How to classify, Output, Lessons.

   Never change the hub-owned frontmatter (`zotero_key`, `parent_key`, `synced_name`, `synced_file`, `synced_at`, `aliases`, `lens_hash`).
3. Keep the forms and caps:
   - Ask rows read `1. **Label**: question`; a row with a parent's label replaces the parent's row.
   - Answer rules: at most 750 words. Lessons: at most 10 bullets of at most 25 words, general (no paper, number or finding).
   - The merged chain stays within 8 rows and 2000 words.
   - Sharpen a rule rather than add a row.
4. Append to `## Changelog`: `- <YYYY-MM-DD> /lens: <what changed> (<why, 15 words at most>)`.
5. Run `zotero-hub lint "<full path of the file>"`. If it fails, write the original text back exactly and reply with the lint error.
6. Reply with one line saying what changed.

## Make a sub-category
If the instruction is `new sub-category <name>: <description>`, run

`zotero-hub new-category --name "<name>" --parent "<this category's name>" --classify-when "<description>" --created-by user --status active`

and reply with one line: created, or reused (with the existing category's name).

## Rules
- Never edit the ZotFlow template (`Templates/ZotFlow/` or zotero-hub's `zotflow-template/`), a literature note, or another category file.
- Never ask a question. If the instruction is unclear, make the smallest edit that fits and say what you assumed.
