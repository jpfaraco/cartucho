#!/usr/bin/env bash
# Renews the webOS Developer Mode session, so apps installed with ares-install keep working.
# Reads the session token from the TV (it never leaves your machine except to LG) and calls LG's
# renewal endpoint. Run it from cron while the TV is usually on, e.g. daily at 20:30.
# Usage: renew-devmode.sh [device] [check]     (device = name from ares-setup-device, default "tv")
set -uo pipefail
dev=${1:-tv}
tok=$(timeout 60 ares-novacom -d "$dev" --run "cat /var/luna/preferences/devmode_enabled" 2>/dev/null \
  | grep -v "^\[" | tail -n1 | tr -cd 'A-Za-z0-9')
[[ -z "$tok" ]] && { echo "$(date '+%F %T') TV did not answer (off, or Developer Mode inactive)"; exit 2; }
ep=ResetDevModeSession; [[ "${2:-}" == check ]] && ep=CheckDevModeSession
out=$(curl -s -m 30 "https://developer.lge.com/secure/${ep}.dev?sessionToken=${tok}")
unset tok
echo "$(date '+%F %T') $ep: $out"
grep -q '"result" *: *"success"' <<<"$out"
