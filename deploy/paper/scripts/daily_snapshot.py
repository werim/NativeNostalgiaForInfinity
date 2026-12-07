#!/usr/bin/env python3
"""Daily 00:15 UTC wallet snapshot for the NFI-B60 PAPER futures dry-run.

Read-only on the Freqtrade DB. Writes one JSON line to
user_data/alerts/wallet_snapshot.jsonl and a heartbeat line so ddguard
can require a snapshot newer than 36 hours.

Does not start or stop the bot and does not need exchange keys.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# Allow running as a script next to ddguard.py
sys.path.insert(0, str(Path(__file__).resolve().parent))
import ddguard  # noqa: E402

# wallet_history rows are day-floored to 00:00 UTC; a 00:15 snapshot sees ~0.25h.
MAX_WALLET_AGE_H = 30.0


def main() -> int:
  p = argparse.ArgumentParser(description="NFI-B60 PAPER daily wallet snapshot")
  p.add_argument("--root", default=str(Path(__file__).resolve().parents[1]))
  p.add_argument("--user-data")
  p.add_argument("--db")
  p.add_argument("--config")
  args = p.parse_args()
  # Build a namespace compatible with resolve_paths
  ns = argparse.Namespace(
    root=args.root,
    user_data=args.user_data,
    db=args.db,
    config=args.config,
    logfile=None,
  )
  paths = ddguard.resolve_paths(ns)
  cfg = ddguard.load_config(paths["config"]) if paths["config"].exists() else {}
  source = "none"
  equity = None
  wallet_ts = None
  try:
    curve, wallet_ts = ddguard.wallet_curve_from_db(paths["db"])
    if curve:
      equity = curve[-1][1]
      source = "wallet_history"
  except ddguard.GuardError as exc:
    # Fail closed: never substitute the fallback for an unreadable or
    # incomplete futures wallet_history. No snapshot is written, so the
    # guard's 36h freshness check will fail closed.
    ddguard.append_alert(paths, "SNAPSHOT_DB", f"{exc.code} {exc.message}")
    print(json.dumps({"error": exc.code, "message": exc.message}), flush=True)
    return 1
  if curve and wallet_ts is not None:
    age_h = (ddguard.utcnow() - wallet_ts).total_seconds() / 3600.0
    if age_h > MAX_WALLET_AGE_H:
      ddguard.append_alert(
        paths,
        "SNAPSHOT_STALE_WALLET",
        f"latest wallet_history row {ddguard.iso(wallet_ts)} is {age_h:.1f}h old "
        f"(> {MAX_WALLET_AGE_H}h); 00:07 UTC record missed, not snapshotting",
      )
      return 1
  if equity is None:
    fb = ddguard.fallback_equity(paths["db"], cfg, paths["user_data"] / "data" / "binance")
    if fb is not None:
      equity = fb
      source = "fallback"
  rec = {
    "ts": ddguard.iso(),
    "equity": equity,
    "source": source,
    "wallet_history_ts": ddguard.iso(wallet_ts) if wallet_ts else None,
    "n_points": len(curve) if source == "wallet_history" else 0,
  }
  paths["snapshot"].parent.mkdir(parents=True, exist_ok=True)
  with paths["snapshot"].open("a") as fh:
    fh.write(json.dumps(rec) + "\n")
  with paths["heartbeat"].open("a") as fh:
    fh.write(f"{ddguard.iso()} SNAPSHOT source={source} equity={equity}\n")
  print(json.dumps(rec), flush=True)
  if equity is None:
    ddguard.append_alert(paths, "SNAPSHOT_FAIL", "no equity available")
    return 1
  ddguard.mark_snapshot_seen(paths)
  ddguard.append_alert(paths, "SNAPSHOT_OK", f"source={source} equity={equity}")
  return 0


if __name__ == "__main__":
  sys.exit(main())
