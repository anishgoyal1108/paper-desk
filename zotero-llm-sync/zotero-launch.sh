#!/usr/bin/env bash
# Zotero with the LLM chat sync around it: import the other machines' chats before Zotero locks its database,
# export this machine's after it exits. Installed as ~/.local/share/applications/zotero.desktop's Exec.
SYNC="$HOME/.local/bin/zotero-llm-sync"
ZOTERO_BIN=${ZOTERO_BIN:-/usr/bin/zotero}
pgrep -x zotero >/dev/null || "$SYNC" import || true
"$ZOTERO_BIN" "$@"
pgrep -x zotero >/dev/null || "$SYNC" export || true
