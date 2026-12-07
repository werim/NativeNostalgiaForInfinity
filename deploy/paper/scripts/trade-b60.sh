#!/bin/bash
# Container entrypoint: dry-run only. Candles come from Binance public futures
# endpoints (no keys) on startup; no separate download step.
set -euo pipefail
cd /freqtrade
CONFIG="${CONFIG:-/freqtrade/user_data/config-nfi-b60-dryrun.json}"
ALERT_DIR="/freqtrade/user_data/alerts"
LOG="${LOGFILE:-/freqtrade/user_data/logs/nfi-b60-dryrun.log}"
mkdir -p /freqtrade/user_data/logs "$ALERT_DIR"

if ! python - "$CONFIG" <<'PY'
import json
import sys

cfg = json.load(open(sys.argv[1]))
if cfg.get("dry_run") is not True:
    print("REFUSING_START dry_run is not true", file=sys.stderr)
    sys.exit(2)
exchange = cfg.get("exchange") if isinstance(cfg.get("exchange"), dict) else {}
for field in ("key", "secret", "password", "privateKey", "walletAddress"):
    if str(exchange.get(field) or "").strip():
        print("REFUSING_START exchange credentials are set", file=sys.stderr)
        sys.exit(2)
if "api_server" in cfg:
    print("REFUSING_START api_server is present", file=sys.stderr)
    sys.exit(2)
PY
then
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) REFUSING_START" | tee -a "$ALERT_DIR/ddguard.log"
  exit 2
fi
echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) trade start" | tee -a "$ALERT_DIR/heartbeat.log"

# --dry-run keeps Freqtrade in paper mode. Credentials are refused above.
exec freqtrade trade \
  -c "$CONFIG" \
  --userdir /freqtrade/user_data \
  --strategy NostalgiaForInfinityX8Native \
  --strategy-path /freqtrade/user_data/strategies \
  --db-url sqlite:////freqtrade/user_data/nfi-b60-dryrun.sqlite \
  --logfile "$LOG" \
  --dry-run
