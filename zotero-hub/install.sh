#!/usr/bin/env bash
# Install zotero-hub on this computer. Run it on every computer that opens the vault in Obsidian; it is idempotent.
#   VAULT="$HOME/path/to/vault" ./install.sh
# It writes ~/.config/zotero-hub/config.toml, links ~/.local/bin/zotero-hub to this checkout and enables the timer.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
VAULT=${VAULT:?set VAULT to your vault folder, e.g. VAULT=\"\$HOME/Notes\" ./install.sh}
VAULT=$(cd "$VAULT" && pwd)
VAULT_NAME=${VAULT_NAME:-$(basename "$VAULT")}
CONF="$HOME/.config/zotero-hub"
KEY="$CONF/zotero-api-key"
CLI="$HOME/.local/bin/obsidian"
# Flathub's Obsidian keeps its config under ~/.var/app; use whichever config dir the running Obsidian holds
if [ -z "${OBSCONF:-}" ]; then
  OBSCONF="$HOME/.config/obsidian"
  FLATCONF="$HOME/.var/app/md.obsidian.Obsidian/config/obsidian"
  if [ ! -L "$OBSCONF/SingletonLock" ] && [ -L "$FLATCONF/SingletonLock" ]; then OBSCONF=$FLATCONF; fi
fi
LABEL=${LABEL:-$(hostname)}
[ -f "$HERE/zotero_hub.py" ] || { echo "zotero_hub.py not found next to install.sh" >&2; exit 1; }

echo "== 1. checks"
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' || { echo "   ! Python 3.11 or newer is needed" >&2; exit 1; }
python3 -c 'import yaml' 2>/dev/null || { echo "   ! PyYAML is missing (python-yaml / python3-yaml in most distributions)" >&2; exit 1; }
systemctl --user show-environment >/dev/null 2>&1 || { echo "   ! no systemd user session" >&2; exit 1; }
command -v pdfinfo >/dev/null && command -v pdftotext >/dev/null || echo "   ! pdfinfo/pdftotext (poppler) missing: PDF intake needs them"
for src in /opt/Obsidian/obsidian-cli {/var/lib,"$HOME"/.local/share}/flatpak/app/md.obsidian.Obsidian/current/active/files/obsidian-cli; do
  if [ ! -x "$CLI" ] && [ -x "$src" ]; then mkdir -p "$HOME/.local/bin"; ln -sf "$src" "$CLI"; echo "   linked $CLI to $src"; fi
done
[ -x "$CLI" ] || { echo "   ! Obsidian CLI not found at $CLI (link your obsidian-cli there)" >&2; exit 1; }
if ! python3 - "$OBSCONF/obsidian.json" "$VAULT" <<'PY'
import json, os, sys
try:
    d = json.load(open(sys.argv[1]))
except (OSError, ValueError):
    sys.exit(1)
ok = any(os.path.realpath(v.get("path", "")) == os.path.realpath(sys.argv[2]) and v.get("open") for v in d.get("vaults", {}).values())
sys.exit(0 if ok and d.get("cli") else 1)
PY
then
  echo "   ! open the vault in Obsidian and turn on Settings → General → Command line interface, then run this again (read $OBSCONF/obsidian.json)" >&2
  exit 1
fi
"$CLI" "vault=$VAULT_NAME" sync:status | grep -q '^status:' || { echo "   ! the Obsidian CLI did not answer for vault \"$VAULT_NAME\" (set VAULT_NAME=... if Obsidian calls it something else)" >&2; exit 1; }
if [ ! -s "$KEY" ]; then
  echo "   ! no Zotero key yet. Create one at zotero.org → Settings → Security (library, notes and write access), then run:" >&2
  echo "     mkdir -p ~/.config/zotero-hub && (umask 077; cat > ~/.config/zotero-hub/zotero-api-key)" >&2
  exit 1
fi
chmod 600 "$KEY"

echo "== 2. config"
mkdir -p "$CONF" "$HOME/.local/bin" "$HOME/.config/systemd/user" "$HOME/.cache/zotero-hub" "$HOME/.local/state/zotero-hub"
python3 -B - "$CONF/config.toml" "$VAULT" "$VAULT_NAME" "$KEY" "$CLI" "$OBSCONF" "$LABEL" <<'PY'
import json, os, re, sys, tomllib, urllib.request
conf, vault, name, key, cli, obsconf, label = sys.argv[1:]
k = open(key).read().strip()
op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
r = op.open(urllib.request.Request("https://api.zotero.org/keys/current", headers={"Zotero-API-Key": k, "Zotero-API-Version": "3"}), timeout=30)
info = json.loads(r.read())
if not ((info.get("access") or {}).get("user") or {}).get("write"):
    sys.exit("   ! the Zotero key has no write access to the user library")
uid = int(info["userID"])
prev_text = open(conf).read() if os.path.exists(conf) else ""
try:
    prev = tomllib.loads(prev_text)
except tomllib.TOMLDecodeError:
    prev = {}
layout = prev.get("layout") or {}
research = str(layout.get("research") or "Research").strip("/")
rel = lambda key, default: str(layout.get(key) or default).strip("/")
hub_dir = os.path.join(vault, rel("hub", "Scripts/zotero-hub"))
papers = os.path.join(vault, rel("papers", f"{research}/Papers"))
intake = os.path.join(vault, rel("intake", f"{research}/_PDF intake"))
init = os.path.exists(os.path.join(hub_dir, "hub.lock")) or bool(prev.get("initialized"))
q = lambda s: json.dumps(s, ensure_ascii=False)
lines = [f"vault = {q(vault)}", f"vault_name = {q(name)}", f"research_dir = {q(prev.get('research_dir') or papers)}",
         f"obsidian_config_dir = {q(obsconf)}", f"obsidian_cli = {q(cli)}", f"label = {q(label)}", f"key_file = {q(key)}",
         f"user_id = {uid}", f"initialized = {'true' if init else 'false'}",
         f"attachment_title_max = {int(prev.get('attachment_title_max', 150))}",
         # optional: the key of a Zotero collection the hub never files into or deletes from
         f"archive_key = {q(str(prev.get('archive_key', '')))}",
         # optional: your library's proxy prefix, used for links on _Needs PDF
         f"proxy_prefix = {q(str(prev.get('proxy_prefix', '')))}"]
if prev.get("campaign_list"):
    lines.append(f"campaign_list = {q(prev['campaign_list'])}")
db = prev.get("paper_feed_db") or os.path.expanduser("~/.local/share/paper-feed/state.db")
if os.path.exists(db):
    lines.append(f"paper_feed_db = {q(db)}")
lines += ["", "# Vault folders, relative to the vault. Keep them in step with Paper Desk's settings and paper-feed's env.",
          "[layout]"]
defaults = {"research": "Research", "literature": f"{research}/Literature", "categories": f"{research}/_Categories",
            "intake": f"{research}/_PDF intake", "papers": f"{research}/Papers", "hub": "Scripts/zotero-hub",
            "zotflow_templates": "Templates/ZotFlow"}
for key_, default in defaults.items():
    lines.append(f"{key_} = {q(str(layout.get(key_) or default))}")
tmp = conf + ".tmp"
with open(tmp, "w") as f:
    f.write("\n".join(lines) + "\n")
os.chmod(tmp, 0o600)
os.replace(tmp, conf)
for d in (os.path.join(hub_dir, "queue"), intake):
    os.makedirs(d, exist_ok=True)
print(f"   wrote {conf} (user {uid}, label {label}, initialized {init})")
PY

echo "== 3. command + units"
chmod +x "$HERE/zotero_hub.py"
ln -sf "$HERE/zotero_hub.py" "$HOME/.local/bin/zotero-hub"
cp "$HERE/systemd/zotero-hub.service" "$HERE/systemd/zotero-hub.timer" "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable --now zotero-hub.timer
loginctl show-user "$USER" -p Linger 2>/dev/null | grep -q yes || echo "   (optional) loginctl enable-linger $USER, so the timer runs before you log in"

echo "== 4. status"
PYTHONDONTWRITEBYTECODE=1 "$HOME/.local/bin/zotero-hub" status || true
grep -q '^initialized = true' "$CONF/config.toml" || echo "   first machine only: run  zotero-hub lease takeover --init"
