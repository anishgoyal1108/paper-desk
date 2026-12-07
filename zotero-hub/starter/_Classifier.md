---
type: lens-classifier
---
# Classifier

Rules for the paper-classifier agent. It reads this file in full on every run; this file overrides its prompt.

## How to classify
- Decide what the paper's main contribution is: what was built, simulated, measured or proved, and on what system or data.
- `primary` is the deepest category whose *Classify when* fits that contribution. When two fit equally, prefer one the note already has.
- `also`: at most two more categories the paper clearly belongs to; never the primary again.
- Propose a `new` category only when no existing category fits the main contribution, at least one paper you can name from the tree's member titles would join it too, and no category or proposed category is a near-duplicate. Give its parent by exact name, keep names to one to four words in the style of their siblings, and keep depth at most three.
- `remove_suggestions` only for a current category that is clearly wrong, with a reason.

## Output
One JSON object, no prose and no code fences:
{"primary": "<category name>", "also": ["<name>"], "new": [{"name": "<1-4 words>", "parent": "<existing name or empty>", "classify_when": "<1-2 sentences>"}], "remove_suggestions": [{"name": "<current category>", "why": "<15 words at most>"}], "confidence": 0.0}

## Lessons

## Changelog
- starter file from paper-desk
