#!/usr/bin/env bash
# Restarts Chromium every night at NIGHTLY_RESTART_HOUR (default 4, container time zone TZ).
# The monitor resumes by itself after the restart.
set -uo pipefail
hour="${NIGHTLY_RESTART_HOUR:-4}"

while true; do
  now=$(date +%s)
  next=$(date -d "today ${hour}:00" +%s)
  (( next <= now )) && next=$(date -d "tomorrow ${hour}:00" +%s)
  sleep $(( next - now ))
  echo "Nightly Chromium restart"
  supervisorctl -c /app/deploy/supervisord.conf restart chromium
  sleep 120
done
