#!/usr/bin/env bash
# Chromium with the extension. The profile (Facebook login, extension state) is a docker volume.
set -euo pipefail

# Wait for the virtual screen.
for _ in $(seq 1 30); do
  [[ -e /tmp/.X11-unix/X99 ]] && break
  sleep 1
done
rm -f /home/app/profile/Singleton*

# --no-sandbox: Chrome's own sandbox does not work inside docker; the container is the sandbox.
# --disable-*-throttling / backgrounding: keep the monitor tab fast even when nobody looks at it.
exec chromium \
  --user-data-dir=/home/app/profile \
  --load-extension=/app/extension \
  --disable-features=DisableLoadExtensionCommandLineSwitch,Translate \
  --no-sandbox \
  --disable-dev-shm-usage \
  --no-first-run \
  --no-default-browser-check \
  --password-store=basic \
  --disable-background-timer-throttling \
  --disable-backgrounding-occluded-windows \
  --disable-renderer-backgrounding \
  --hide-crash-restore-bubble \
  --lang=en-GB \
  --window-position=0,0 \
  --window-size=1366,900 \
  https://www.facebook.com/
