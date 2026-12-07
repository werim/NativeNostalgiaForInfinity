#!/bin/bash
# Collect first-boot evidence (a-d) into one text file. Run on alphamini after
# `docker-compose up -d` and `install_launchd.sh`. Does not start LIVE trading.
# Archive this file (and user_data/alerts, logs) before any `down -v`.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
export PATH="/usr/local/bin:/opt/homebrew/bin:/Applications/Docker.app/Contents/Resources/bin:/usr/bin:/bin:/usr/sbin:/sbin:${PATH:-}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUT="${1:-$ROOT/boot-evidence/first_boot_${STAMP}.txt}"
mkdir -p "$(dirname "$OUT")" "$ROOT/logs" "$ROOT/user_data/alerts"

{
  echo "=== NFI-B60 PAPER futures first-boot evidence ==="
  echo "utc=$STAMP"
  echo "root=$ROOT"
  echo "host=$(hostname 2>/dev/null || true)"
  echo

  echo "===== (a) docker-compose ps (expect no published ports) ====="
  docker-compose -f "$ROOT/docker-compose.yml" ps || echo "COMPOSE_PS_FAIL rc=$?"
  echo "----- docker port nfi-b60-dryrun (expect empty / error if no published ports) -----"
  docker port nfi-b60-dryrun 2>&1 || true
  echo "----- HostConfig.PortBindings (expect {}) -----"
  docker inspect -f '{{json .HostConfig.PortBindings}}' nfi-b60-dryrun 2>&1 || true
  echo "----- NetworkSettings.Ports -----"
  docker inspect -f '{{json .NetworkSettings.Ports}}' nfi-b60-dryrun 2>&1 || true
  echo

  echo "===== (b) logs: Dry run is enabled, DB under /freqtrade/user_data ====="
  docker-compose -f "$ROOT/docker-compose.yml" logs --no-color --tail=200 freqtrade 2>&1 | tee /tmp/nfib60_ft_logs.$$ || true
  echo "----- matches -----"
  grep -n "Dry run is enabled\|dry_run\|Using DB:\|sqlite\|trading mode\|trading_mode\|margin\|[Ll]everage\|isolated\|futures" /tmp/nfib60_ft_logs.$$ || echo "NO_LOG_MATCH"
  rm -f /tmp/nfib60_ft_logs.$$
  echo "----- config: futures / isolated / stoploss / wallet / pairs (leverage 3.0 is the strategy default futures_mode_leverage; see the 'Native hard stop armed' log line) -----"
  grep -nE '"(trading_mode|margin_mode|dry_run|dry_run_wallet|max_open_trades|native_hard_stop|stake_amount|tradable_balance_ratio|db_url)"' "$ROOT/config-nfi-b60-dryrun.json"
  echo "pairs_in_whitelist=$(grep -c ':USDT"' "$ROOT/config-nfi-b60-dryrun.json")"
  echo "api_server_in_config=$(grep -c api_server "$ROOT/config-nfi-b60-dryrun.json" || true)"
  echo "----- ntfy reachability (topic value is not printed) -----"
  NTFY_TOPIC_VAL=""
  if [[ -f "$ROOT/alert.env" ]]; then
    NTFY_TOPIC_VAL="$(grep '^NTFY_TOPIC=' "$ROOT/alert.env" | cut -d= -f2- | tr -d '"' | tr -d "'")"
  fi
  if [[ -z "${NTFY_TOPIC_VAL}" ]]; then
    echo "NTFY_TOPIC=unset"
  else
    echo "NTFY_TOPIC=set"
    curl -s -m 15 -o /dev/null "https://ntfy.sh/${NTFY_TOPIC_VAL}/json?poll=1&since=1h" && echo "NTFY_POLL_OK" || echo "NTFY_POLL_FAIL"
  fi
  echo

  echo "===== (c) docker inspect env: FREQTRADE__DRY_RUN=true; no key/secret vars ====="
  docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' nfi-b60-dryrun 2>&1 | tee /tmp/nfib60_env.$$ || echo "INSPECT_FAIL"
  echo "----- FREQTRADE__DRY_RUN -----"
  grep -E '^FREQTRADE__DRY_RUN=' /tmp/nfib60_env.$$ || echo "MISSING_FREQTRADE__DRY_RUN"
  echo "----- key/secret-like env names (expect none) -----"
  if grep -Ei '^(FREQTRADE__EXCHANGE__(KEY|SECRET)|EXCHANGE_KEY|EXCHANGE_SECRET|API_KEY|API_SECRET|BINANCE_.*=.+)' /tmp/nfib60_env.$$ ; then
    echo "UNEXPECTED_CREDS_ENV"
  else
    echo "NO_CREDENTIAL_ENV_VARS"
  fi
  rm -f /tmp/nfib60_env.$$
  echo

  echo "===== (d) launchd status + first ddguard OK_RUNNING ====="
  if command -v launchctl >/dev/null 2>&1; then
    UID_NUM="$(id -u)"
    for label in com.nfib60.ddguard com.nfib60.snapshot; do
      echo "----- launchctl print gui/${UID_NUM}/${label} -----"
      launchctl print "gui/${UID_NUM}/${label}" 2>&1 || echo "NOT_LOADED $label"
    done
  else
    echo "launchctl not found on this host"
  fi
  echo "----- take a snapshot so ddguard is not fail-closed on a missing 36h snapshot -----"
  python3 "$ROOT/scripts/daily_snapshot.py" --root "$ROOT" 2>&1 || echo "SNAPSHOT_RC=$?"
  echo "----- ddguard (live liveness; --no-stop so evidence cannot kill the bot) -----"
  set +e
  python3 "$ROOT/scripts/ddguard.py" --root "$ROOT" --no-stop
  DG_RC=$?
  set -e
  echo "ddguard_exit=$DG_RC"
  echo "----- last 30 lines of user_data/alerts/ddguard.log -----"
  if [[ -f "$ROOT/user_data/alerts/ddguard.log" ]]; then
    tail -n 30 "$ROOT/user_data/alerts/ddguard.log"
    if grep -q "OK_RUNNING" "$ROOT/user_data/alerts/ddguard.log"; then
      echo "OK_RUNNING_PRESENT"
    else
      echo "OK_RUNNING_MISSING"
    fi
    if grep -q " DD " "$ROOT/user_data/alerts/ddguard.log"; then
      echo "DD_LINE_PRESENT"
    else
      echo "DD_LINE_MISSING (a real DD line is expected after the first 00:15 UTC snapshot or the snapshot just taken)"
    fi
  else
    echo "NO_DDGUARD_LOG"
  fi
  echo
  echo "===== done. Archive this file plus user_data/alerts and logs/ before any down -v ====="
} | tee "$OUT"

echo "Wrote $OUT"
