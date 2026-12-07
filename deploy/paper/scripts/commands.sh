#!/bin/bash
# Launch / stop / status helpers for the NFI-B60 PAPER compose stack.
# Usage: ./scripts/commands.sh {up|stop|down|down-v|ps|logs|status}
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
# docker-compose 1.29 reads the project name from -p. No .env file is committed.
export COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-nfi-b60-dryrun}"
COMPOSE=(docker-compose -p "$COMPOSE_PROJECT_NAME" -f "$ROOT/docker-compose.yml")

cmd="${1:-status}"
case "$cmd" in
  up|start)
    python3 "$ROOT/scripts/ddguard.py" --root "$ROOT" --check-paper
    "${COMPOSE[@]}" up -d
    ;;
  stop)
    docker stop nfi-b60-dryrun
    ;;
  down)
    "${COMPOSE[@]}" down
    ;;
  down-v|rollback)
    # Rollback: stop and remove this stack's containers and named volumes only.
    # Archive logs/ and user_data/alerts/ BEFORE this; they are deleted here.
    echo "WARNING: down-v deletes sqlite, logs and alerts. Archive them first." >&2
    "${COMPOSE[@]}" down
    # Bind-mounted user_data is not a docker volume; remove only runtime state.
    rm -f "$ROOT/user_data/nfi-b60-dryrun.sqlite" "$ROOT/user_data/nfi-b60-dryrun.sqlite-journal" "$ROOT/user_data/nfi-b60-dryrun.sqlite-wal" "$ROOT/user_data/nfi-b60-dryrun.sqlite-shm"
    rm -f "$ROOT/user_data/logs"/* "$ROOT/user_data/alerts"/*
    echo "Rollback complete. Strategies and config were left in place."
    ;;
  ps|status)
    "${COMPOSE[@]}" ps
    docker inspect -f 'dry_run_env={{range .Config.Env}}{{println .}}{{end}}' nfi-b60-dryrun 2>/dev/null | grep -E 'FREQTRADE__DRY_RUN|State' || true
    ;;
  logs)
    "${COMPOSE[@]}" logs --tail=200 -f freqtrade
    ;;
  *)
    echo "usage: $0 {up|stop|down|down-v|ps|logs}" >&2
    exit 2
    ;;
esac
