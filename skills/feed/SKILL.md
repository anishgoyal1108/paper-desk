---
name: feed
description: >
  Schedule and inspect the user's daily paper feed (the paper-feed service on their desktop). Trigger on
  "/feed", "N papers tomorrow", "papers on <topic> on <day>", "what's in my feed", "skip/dismiss this paper",
  "I liked/disliked/read <paper>", "feed status", "feed history". Uses the `paper-feed` MCP tools.
---

# /feed: the daily paper feed

**What runs.** `paper-feed-api.service` runs on the desktop (MCP at `http://127.0.0.1:8510/mcp`; other devices reach it only if the user published it, e.g. with `tailscale serve`).
- **When:** every evening at 21:30 local time (`paper-feed-build.timer`) it builds the *next* day's digest. The default is 3 papers: 1 foundational and 2 recent.
- **Selection:** it dedupes against Zotero (including the trash), the vault and its own history.
- **Filing:** each paper goes into an existing Zotero collection, tagged `feed/<date>` and `source/paper-feed`. The publisher PDF (campus network) is linked into `Research/Papers/<collection>/` by ZotMoov.
- **Notes:** the hub holder's zotero-hub asks ZotFlow for each new paper's literature note `Research/Literature/<citekey>.md` (`status: unread`) within a few minutes of filing (a ZotFlow sync alone no longer writes notes); paper-feed writes no stubs. `zotero-hub zotflow-sync --wait --note <citekey>` makes one right away. It writes a digest `Research/_Feed/<date>.md`, which a daily-note template can embed (`![[Research/_Feed/<date>]]`).
- **Zotero closed:** filing waits and is retried every 15 minutes. The digest shows "pending Zotero" until then.

## Tools
| The user says | Call |
|---|---|
| "5 papers instead of 3 the day after tomorrow" | `feed_request(date="day after tomorrow", count=5)` |
| "tomorrow, papers on graph neural networks for molecules" | `feed_request(date="tomorrow", topics=["graph neural networks for molecules"])` |
| "one of Monday's papers on RL" | `feed_request(date="Monday", topics=["reinforcement learning"], topic_count=1)` |
| "include arXiv 2401.12345 on Friday" | `feed_request(date="Friday", include_ids=["2401.12345"])` |
| "nothing on LLM agents tomorrow" | `feed_request(date="tomorrow", exclude_topics=["LLM agents"])` |
| "forget what I asked for Monday" | `feed_cancel(date="Monday")` |
| "what's in tomorrow's feed?" | `feed_preview(date="tomorrow")` (built digest or stored dry run) |
| "preview it again with my new request" | `feed_preview(date=..., refresh=True)` (runs a dry run, ~1 min) |
| "build it now" / "top it up now" | `feed_build(date=...)`; `force=True` only to re-pick papers not yet filed |
| "is it working?" / "anything stuck?" | `feed_status()` |
| "never show me X again" | `feed_dismiss(paper=..., reason=...)` |
| "I liked / didn't like / read X" | `feed_feedback(paper=..., kind="liked"/"disliked"/"read")` |
| "what did I get this week?" | `feed_history(days=7)` |
| one specific paper to add right now | use the `/paper` skill (`feed_add`) |

Pass the words you can (`date`, `topics`) through to the tool. Put the user's original sentence in `note`.

## Rules
- **Echo every request.** Repeat what the tool returned: the absolute date with its weekday, the total count, the topics and their counts, and the `action` (scheduled for the 21:30 build, or a top-up started now).
- **Requests stack** for the same day:
  - `count` is the day's total.
  - `topics` without `topic_count` means all the day's papers.
  - With `topic_count`, only that many must match.
- **Collections are categories.** Each Zotero collection has a category file in `Research/_Categories/`; `/lit`'s classifier, `/paper` or the user (through zotero-hub) may create them, and the hub mirrors them to Zotero. Take collection names from `zotero-hub categories`. An archive collection, if one is configured, is never used.
  - If a digest footer suggests a new collection and the user agrees, make it with `zotero-hub new-category --name "<name>" --created-by user` (never with the zotero MCP).
  - On the desktop, then add a one-line `[[collections]]` description to `~/.config/paper-feed/config.toml`.
- **Mind the LLM budget.** The service spends at most the daily LLM budget in its `config.toml` (`[llm]`, 2 small calls by default). Don't call `feed_preview(refresh=True)` or `feed_build` without a reason.
- **Literature notes:** new ones have `status: unread` and show up in Paper Desk's LIT tab as the reading queue. Summarize them with `/lit <citekey>`.
- **If the MCP server is unreachable:**
  - On the desktop: `systemctl --user status paper-feed-api` and `journalctl --user -u paper-feed-api -n 50`.
  - On another computer, check first that it can reach the desktop (for example `tailscale status`).
  - The CLI on the desktop does the same things: `paper-feed status|preview|request|build|add|history`.
