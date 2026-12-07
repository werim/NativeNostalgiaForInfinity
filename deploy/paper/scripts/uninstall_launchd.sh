#!/bin/bash
# Remove NFI-B60 launchd agents from this macOS user account.
set -euo pipefail
UID_NUM="$(id -u)"
DOMAIN="gui/${UID_NUM}"
DEST="$HOME/Library/LaunchAgents"
if ! command -v launchctl >/dev/null 2>&1; then
  echo "launchctl not found (Linux?). Nothing to uninstall here." >&2
  exit 2
fi
for label in com.nfib60.ddguard com.nfib60.snapshot; do
  launchctl bootout "$DOMAIN/$label" 2>/dev/null && echo "unloaded $label" || echo "not loaded: $label"
  rm -f "$DEST/${label}.plist"
done
echo "Uninstalled launchd agents. Compose stack and user_data were left in place."
