#!/usr/bin/env bash
# Install zotero-llm-sync on this computer (run it on every computer that uses LLM for Zotero; idempotent):
#   VAULT="$HOME/path/to/vault" ./install.sh
#   • ~/.config/zotero-llm-sync/env records the vault (and ZLS_STORE if you set it)
#   • ~/.local/bin/zotero-llm-sync → zotero_llm_sync.py (export / import / auto / status / setup)
#   • the Zotero menu entry runs zotero-launch.sh: import before Zotero starts, export after it quits
#   • zotero-llm-sync.timer: every 10 min export, and import when Zotero is closed
# It does not run `setup` (which puts the plugin's Claude Code in bypassPermissions); run that yourself if you want it.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
VAULT=${VAULT:?set VAULT to your vault folder, e.g. VAULT=\"\$HOME/Notes\" ./install.sh}
VAULT=$(cd "$VAULT" && pwd)
STORE=${ZLS_STORE:-"$VAULT/Scripts/zotero-llm-sync/store"}
[ -f "$HERE/zotero_llm_sync.py" ] || { echo "zotero_llm_sync.py not found next to install.sh" >&2; exit 1; }
mkdir -p "$HOME/.config/zotero-llm-sync" "$HOME/.local/bin" "$HOME/.config/systemd/user" "$HOME/.local/share/applications" "$STORE"
{ echo "VAULT=$VAULT"; [ -z "${ZLS_STORE:-}" ] || echo "ZLS_STORE=$ZLS_STORE"; } > "$HOME/.config/zotero-llm-sync/env"
chmod +x "$HERE/zotero_llm_sync.py" "$HERE/zotero-launch.sh"
ln -sfn "$HERE/zotero_llm_sync.py" "$HOME/.local/bin/zotero-llm-sync"
ln -sfn "$HERE/zotero-launch.sh" "$HOME/.local/bin/zotero-llm-launch"
SRC=/usr/share/applications/zotero.desktop
if [ -f "$SRC" ]; then
  sed "s|^Exec=/usr/bin/zotero|Exec=$HOME/.local/bin/zotero-llm-launch|" "$SRC" > "$HOME/.local/share/applications/zotero.desktop"
  update-desktop-database "$HOME/.local/share/applications" 2>/dev/null || true
else
  echo "   ! $SRC not found: start Zotero with ~/.local/bin/zotero-llm-launch to import before it opens"
fi
for u in zotero-llm-sync.service zotero-llm-sync.timer; do ln -sfn "$HERE/systemd/$u" "$HOME/.config/systemd/user/$u"; done
systemctl --user daemon-reload
systemctl --user enable --now zotero-llm-sync.timer
if pgrep -x zotero >/dev/null; then
  echo "   Zotero is running: chats from other computers are imported the next time it starts"
  zotero-llm-sync export
else
  zotero-llm-sync auto
fi
zotero-llm-sync status
