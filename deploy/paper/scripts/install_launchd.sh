#!/bin/bash
# Install NFI-B60 launchd agents on macOS (alphamini). Does nothing useful on Linux.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
if [[ -n "${1:-}" ]]; then
  ROOT="$(cd "$1" && pwd)"
fi
export PATH="/usr/local/bin:/opt/homebrew/bin:/Applications/Docker.app/Contents/Resources/bin:/usr/bin:/bin:/usr/sbin:/sbin:${PATH:-}"

if ! command -v launchctl >/dev/null 2>&1; then
  echo "launchctl not found. This installer is for macOS (alphamini). systemd units under systemd/ are Linux-only." >&2
  exit 2
fi

PYTHON="$(command -v python3)"
mkdir -p "$ROOT/logs" "$ROOT/user_data/alerts" "$HOME/Library/LaunchAgents"

# 00:15 UTC expressed in the host local timezone (launchd uses local time).
# alphamini is Europe/Istanbul, so this is 03:15 local. Avoids racing the
# 00:07 UTC wallet_history write.
SNAP_UTC_HOUR=0
SNAP_UTC_MIN=15
SNAP_HOUR="$(
  "$PYTHON" -c "from datetime import datetime, timezone; target = datetime.now(timezone.utc).replace(hour=$SNAP_UTC_HOUR, minute=$SNAP_UTC_MIN, second=0, microsecond=0); print(target.astimezone().hour)"
)"
SNAP_MINUTE="$(
  "$PYTHON" -c "from datetime import datetime, timezone; target = datetime.now(timezone.utc).replace(hour=$SNAP_UTC_HOUR, minute=$SNAP_UTC_MIN, second=0, microsecond=0); print(target.astimezone().minute)"
)"
echo "Installing into $ROOT"
echo "python=$PYTHON"
echo "00:15 UTC snapshot will fire at local ${SNAP_HOUR}:$(printf '%02d' "$SNAP_MINUTE") (host tz $(date +%Z))"

UID_NUM="$(id -u)"
DOMAIN="gui/${UID_NUM}"
DEST="$HOME/Library/LaunchAgents"

render() {
  local src="$1" dest="$2"
  "$PYTHON" - "$src" "$dest" "$ROOT" "$PYTHON" "$SNAP_HOUR" "$SNAP_MINUTE" <<'PY'
import sys
from pathlib import Path
src, dest, root, py, hour, minute = sys.argv[1:]
text = Path(src).read_text()
text = text.replace("__DEPLOY_ROOT__", root)
text = text.replace("__PYTHON__", py)
text = text.replace("__SNAPSHOT_HOUR__", hour)
text = text.replace("__SNAPSHOT_MINUTE__", minute)
# Plist integer values must not stay as placeholders; already replaced.
Path(dest).write_text(text)
print("wrote", dest)
PY
}

for label in com.nfib60.ddguard com.nfib60.snapshot; do
  src="$ROOT/launchd/${label}.plist"
  dest="$DEST/${label}.plist"
  # Unload if already present so we can replace.
  launchctl bootout "$DOMAIN/$label" 2>/dev/null || true
  render "$src" "$dest"
  launchctl bootstrap "$DOMAIN" "$dest"
  echo "--- launchctl print $DOMAIN/$label ---"
  launchctl print "$DOMAIN/$label" || true
done

echo "Installed. ddguard runs at load and hourly. Snapshot is daily at 00:15 UTC (03:15 Europe/Istanbul)."
echo "A first snapshot is not taken by this installer; run: $PYTHON $ROOT/scripts/daily_snapshot.py --root $ROOT"
