#!/usr/bin/env bash
# Link the Paper Desk skills and agents into ~/.claude so the claude CLI (and so claude-bridge's jobs) can use them.
# Idempotent. A real file already in the way is kept as <name>.bak-<date>.
set -euo pipefail
ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
mkdir -p "$HOME/.claude/skills" "$HOME/.claude/agents"
link() {
  local src=$1 dst=$2
  [ -e "$dst" ] && [ ! -L "$dst" ] && mv "$dst" "$dst.bak-$(date +%Y%m%d)"
  ln -sfn "$src" "$dst"
}
for n in lit paper feed lens probe; do
  mkdir -p "$HOME/.claude/skills/$n"
  for f in "$ROOT/skills/$n"/*; do link "$f" "$HOME/.claude/skills/$n/$(basename "$f")"; done
done
for a in paper-classifier lens-reader; do link "$ROOT/agents/$a.md" "$HOME/.claude/agents/$a.md"; done
echo "linked /lit /paper /feed /lens /probe and the paper-classifier and lens-reader agents"
