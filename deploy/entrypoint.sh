#!/usr/bin/env bash
# Container start: write the extension settings from .env, clean leftovers, start supervisor.
set -euo pipefail

if [[ -z "${EXTENSION_TOKEN:-}" || -z "${TELEGRAM_BOT_TOKEN:-}" ]]; then
  echo "ERROR: fill TELEGRAM_BOT_TOKEN and EXTENSION_TOKEN in .env" >&2
  exit 1
fi
if [[ -z "${VNC_PASSWORD:-}" ]]; then
  echo "ERROR: fill VNC_PASSWORD in .env (password for the remote screen)" >&2
  exit 1
fi

# Extension settings: token, port, groups (MONITOR_GROUPS, separated by spaces or commas).
python - <<'EOF'
import json, os, re
groups = [g for g in re.split(r"[\s,]+", os.environ.get("MONITOR_GROUPS", "")) if g]
config = {
    "token": os.environ["EXTENSION_TOKEN"],
    "port": int(os.environ.get("EXTENSION_PORT", "8765")),
    "groups": groups,
    "autostart": True,
}
with open("/app/extension/server_config.json", "w", encoding="utf-8") as f:
    json.dump(config, f)
print(f"Extension settings written: {len(groups)} group link(s) from MONITOR_GROUPS")
EOF

# Password for the remote screen.
mkdir -p "$HOME/.vnc"
x11vnc -storepasswd "$VNC_PASSWORD" "$HOME/.vnc/passwd" >/dev/null

# After a hard stop Chromium leaves lock files and refuses to start with the same profile.
rm -f /home/app/profile/Singleton* /tmp/.X99-lock

exec supervisord -n -c /app/deploy/supervisord.conf
