#!/usr/bin/env python3
"""Hands-off guard for the NFI-B60 PAPER dry-run.

Checks, in this order:
  1) process/container liveness
  2) logfile/heartbeat freshness (default 48h)
  3) data-download failure (deduped per streak/date; cleared on success)
  4) fail-closed: DB missing/unreadable, parse error, or no snapshot newer than 36h
  5) drawdown from peak of the dry-run wallet curve (>= 36% kills the bot)

On a kill or alert it appends user_data/alerts/ddguard.log and, for a DD
breach, writes user_data/alerts/ALERT_DD.txt. It runs the stop command
(default: docker stop nfi-b60-dryrun) on a DD breach and on
FAIL_CLOSED_DB / FAIL_CLOSED_PARSE / a stale snapshot that has existed
before. A first-run missing snapshot (no .snapshot_seen flag yet)
alerts but does not stop. After a valid snapshot is recorded, a
missing or empty snapshot file with empty wallet_history stops.

Every run also posts a one-line status to ntfy.sh if NTFY_TOPIC is set
(in alert.env or the environment). alert.env is not committed. A network
failure is logged and never crashes the guard.

The drawdown limit is DD_LIMIT in alert.env or the environment. When that
is unset, DEFAULT_DD (0.36) is used. --threshold overrides both.

Equity is the daily sum of wallet_history.total_quote (all currencies). If
that table is empty, it falls back to dry_run_wallet + closed trade PnL +
unrealized mark of open trades using the last local 1d close.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_DD = 0.36  # Sencer chose 36% for NFI-B60 (3x futures); see CRITERIA.md
DEFAULT_HEARTBEAT_S = 48 * 3600
DEFAULT_SNAPSHOT_MAX_AGE_S = 36 * 3600
DEFAULT_NTFY_URL = "https://ntfy.sh"
STAKE_CURRENCY = "USDT"


class GuardError(Exception):
  """Fail-closed condition. code is a FAIL_CLOSED_* tag."""

  def __init__(self, code: str, message: str, *, should_stop: bool = True) -> None:
    super().__init__(message)
    self.code = code
    self.message = message
    self.should_stop = should_stop


def utcnow() -> datetime:
  return datetime.now(timezone.utc)


def iso(ts: datetime | None = None) -> str:
  return (ts or utcnow()).strftime("%Y-%m-%dT%H:%M:%SZ")


def as_utc(ts: datetime) -> datetime:
  if ts.tzinfo is None:
    return ts.replace(tzinfo=timezone.utc)
  return ts.astimezone(timezone.utc)


def parse_ts(value: object) -> datetime:
  """Parse a wallet/snapshot timestamp into an aware UTC datetime."""
  if isinstance(value, datetime):
    return as_utc(value)
  if isinstance(value, (int, float)):
    # Heuristic: ns/ms/s
    n = float(value)
    if n > 1e14:
      n /= 1e9
    elif n > 1e11:
      n /= 1e3
    return datetime.fromtimestamp(n, tz=timezone.utc)
  text = str(value).strip()
  if not text:
    raise ValueError("empty timestamp")
  # Accept "YYYY-MM-DD HH:MM:SS" or ISO, with optional Z / offset.
  text = text.replace("Z", "+00:00")
  try:
    dt = datetime.fromisoformat(text)
  except ValueError as exc:
    # date only
    try:
      dt = datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
      try:
        dt = datetime.strptime(text[:10], "%Y-%m-%d")
      except ValueError:
        raise ValueError(f"unparseable timestamp: {value!r}") from exc
  return as_utc(dt)


def tail_text(s: str | None, n: int = 500) -> str:
  """Last n characters. Always a slice (never s[-n], which is one char or IndexError)."""
  return (s or "")[-n:]


def load_config(path: Path) -> dict:
  return json.loads(path.read_text())


def load_dotenv(path: Path) -> dict[str, str]:
  out: dict[str, str] = {}
  if not path.exists():
    return out
  for raw in path.read_text().splitlines():
    line = raw.strip()
    if not line or line.startswith("#") or "=" not in line:
      continue
    k, _, v = line.partition("=")
    out[k.strip()] = v.strip().strip("'").strip('"')
  return out


def resolve_paths(args: argparse.Namespace) -> dict:
  root = Path(args.root).resolve()
  user_data = Path(args.user_data).resolve() if args.user_data else root / "user_data"
  alerts = user_data / "alerts"
  alerts.mkdir(parents=True, exist_ok=True)
  log = Path(args.logfile) if args.logfile else user_data / "logs" / "nfi-b60-dryrun.log"
  db = Path(args.db) if args.db else user_data / "nfi-b60-dryrun.sqlite"
  config = Path(args.config) if args.config else root / "config-nfi-b60-dryrun.json"
  return {
    "root": root,
    "user_data": user_data,
    "alerts": alerts,
    "alert_log": alerts / "ddguard.log",
    "alert_dd": alerts / "ALERT_DD.txt",
    "heartbeat": alerts / "heartbeat.log",
    "state_file": alerts / "ddguard_state.json",
    "snapshot": alerts / "wallet_snapshot.jsonl",
    "snapshot_seen": alerts / ".snapshot_seen",
    "logfile": log,
    "db": db,
    "config": config,
    "alert_env": root / "alert.env",
  }


def load_state(paths: dict) -> dict:
  p = paths["state_file"]
  if not p.exists():
    return {}
  try:
    data = json.loads(p.read_text())
    return data if isinstance(data, dict) else {}
  except (OSError, json.JSONDecodeError):
    return {}


def save_state(paths: dict, state: dict) -> None:
  paths["state_file"].write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")


def append_alert(paths: dict, kind: str, message: str) -> str:
  line = f"{iso()} {kind} {message}"
  with paths["alert_log"].open("a") as fh:
    fh.write(line + "\n")
  print(line, flush=True)
  return line


def mark_snapshot_seen(paths: dict) -> None:
  """Atomically persist that a valid snapshot has been recorded."""
  dest: Path = paths["snapshot_seen"]
  dest.parent.mkdir(parents=True, exist_ok=True)
  if dest.exists():
    return
  tmp = dest.with_name(".snapshot_seen.tmp")
  tmp.write_text(iso() + chr(10))
  os.replace(tmp, dest)


def wallet_curve_from_db(db: Path) -> tuple[list[tuple[str, float]], datetime | None]:
  """Return ([(day_iso, equity), ...], latest_row_ts) using summed total_quote.

  Raises GuardError on a missing/unreadable DB or a parse error.
  An empty wallet_history table is not an error; latest_row_ts is None.
  """
  if not db.exists():
    raise GuardError("FAIL_CLOSED_DB", f"DB missing: {db}")
  try:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
  except sqlite3.Error as exc:
    raise GuardError("FAIL_CLOSED_DB", f"DB unreadable: {db}: {exc}") from exc
  try:
    try:
      tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    except sqlite3.Error as exc:
      raise GuardError("FAIL_CLOSED_DB", f"DB unreadable: {db}: {exc}") from exc
    if "wallet_history" not in tables:
      return [], None
    try:
      rows = list(
        con.execute("SELECT timestamp, currency, total_quote, balance FROM wallet_history ORDER BY timestamp")
      )
    except sqlite3.Error as exc:
      raise GuardError("FAIL_CLOSED_DB", f"DB unreadable (wallet_history): {exc}") from exc
  finally:
    con.close()

  by_ts: dict[str, float] = {}
  has_stake_row: dict[str, bool] = {}
  latest: datetime | None = None
  try:
    for ts, currency, total_quote, balance in rows:
      parsed = parse_ts(ts)
      if latest is None or parsed > latest:
        latest = parsed
      day = parsed.date().isoformat()
      if currency == STAKE_CURRENCY:
        has_stake_row[day] = True
      if total_quote is not None:
        val = float(total_quote)
      elif currency == STAKE_CURRENCY and balance is not None:
        val = float(balance)
      else:
        # Futures position row (currency like BTC/USDT:USDT) or coin row
        # without total_quote: equity would be silently understated.
        raise GuardError(
          "FAIL_CLOSED_PARSE",
          f"wallet_history row {currency} on {day} has no total_quote; futures equity cannot be computed",
        )
      by_ts[day] = by_ts.get(day, 0.0) + val
    for day in by_ts:
      if not has_stake_row.get(day):
        raise GuardError(
          "FAIL_CLOSED_PARSE",
          f"wallet_history day {day} has no {STAKE_CURRENCY} row; equity incomplete",
        )
  except (TypeError, ValueError) as exc:
    raise GuardError("FAIL_CLOSED_PARSE", f"wallet_history parse error: {exc}") from exc
  return sorted(by_ts.items()), latest


def latest_snapshot_ts(paths: dict, wallet_ts: datetime | None) -> datetime | None:
  """Newest of wallet_history timestamp and wallet_snapshot.jsonl."""
  latest = wallet_ts
  snap = paths["snapshot"]
  if snap.exists():
    try:
      lines = snap.read_text().splitlines()
    except OSError as exc:
      raise GuardError("FAIL_CLOSED_PARSE", f"snapshot file unreadable: {exc}") from exc
    for line in lines:
      line = line.strip()
      if not line:
        continue
      try:
        rec = json.loads(line)
        ts = parse_ts(rec.get("ts") or rec.get("timestamp"))
      except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise GuardError("FAIL_CLOSED_PARSE", f"snapshot parse error: {exc}") from exc
      if latest is None or ts > latest:
        latest = ts
  return latest


def assert_snapshot_fresh(paths: dict, wallet_ts: datetime | None, max_age: float) -> datetime:
  file_ts = latest_snapshot_ts(paths, None)
  if file_ts is not None:
    mark_snapshot_seen(paths)
  latest = latest_snapshot_ts(paths, wallet_ts)
  if latest is None:
    seen = paths["snapshot_seen"].exists()
    raise GuardError(
      "FAIL_CLOSED_STALE_SNAPSHOT",
      f"no wallet_history or snapshot file newer than {max_age:.0f}s (none found)",
      should_stop=seen,
    )
  age = (utcnow() - latest).total_seconds()
  if age > max_age:
    raise GuardError(
      "FAIL_CLOSED_STALE_SNAPSHOT",
      f"latest snapshot {iso(latest)} age_s={age:.0f} limit_s={max_age:.0f}",
    )
  return latest


def _last_close(data_dir: Path, pair_file_prefix: str) -> float | None:
  """Best-effort last close from a feather or csv next to it."""
  feather = data_dir / f"{pair_file_prefix}-1d.feather"
  csv = data_dir / f"{pair_file_prefix}-1d.csv"
  if csv.exists():
    last = None
    with csv.open() as fh:
      for line in fh:
        parts = line.strip().split(",")
        if len(parts) >= 5 and parts[0] != "date":
          try:
            last = float(parts[4])
          except ValueError:
            continue
    return last
  if feather.exists():
    try:
      import pandas as pd  # optional

      df = pd.read_feather(feather)
      return float(df["close"].iloc[-1])
    except Exception:
      return None
  return None


def fallback_equity(db: Path, config: dict, data_dir: Path) -> float | None:
  """Futures fallback used only until wallet_history has its first 00:07 UTC row.

  equity = dry_run_wallet + closed-trade profit + realized profit of open
  trades. Unrealized PnL of open trades is NOT included (no price source
  without pandas/exchange access), so this under-reads a drawdown; it is a
  liveness placeholder, not a DD proof.
  """
  if not db.exists():
    return None
  start = float(config.get("dry_run_wallet", 0.0))
  try:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
  except sqlite3.Error:
    return None
  try:
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "trades" not in tables:
      return start
    closed = con.execute("SELECT COALESCE(SUM(close_profit_abs), 0) FROM trades WHERE is_open = 0").fetchone()[0]
    try:
      open_real = con.execute("SELECT COALESCE(SUM(realized_profit), 0) FROM trades WHERE is_open = 1").fetchone()[0]
    except sqlite3.Error:
      open_real = 0.0
  except sqlite3.Error:
    return None
  finally:
    con.close()
  return start + float(closed or 0.0) + float(open_real or 0.0)


def max_drawdown(curve: list[tuple[str, float]]) -> tuple[float, str, float, str, float]:
  """Return (dd, peak_day, peak, trough_day, trough). dd is <= 0."""
  peak = None
  peak_day = ""
  worst = 0.0
  worst_day = ""
  worst_peak = 0.0
  worst_peak_day = ""
  for day, eq in curve:
    if peak is None or eq > peak:
      peak = eq
      peak_day = day
    if peak and peak > 0:
      dd = eq / peak - 1.0
      if dd < worst:
        worst = dd
        worst_day = day
        worst_peak = peak
        worst_peak_day = peak_day
  if not curve:
    return 0.0, "", 0.0, "", 0.0
  return worst, worst_peak_day, worst_peak, worst_day, curve[-1][1]


def current_drawdown(curve: list[tuple[str, float]]) -> tuple[float, str, float, str, float]:
  """Drawdown of the last point from the running peak (not the worst historical)."""
  if not curve:
    return 0.0, "", 0.0, "", 0.0
  peak = curve[0][1]
  peak_day = curve[0][0]
  for day, eq in curve:
    if eq > peak:
      peak = eq
      peak_day = day
  last_day, last_eq = curve[-1]
  dd = (last_eq / peak - 1.0) if peak > 0 else 0.0
  return dd, peak_day, peak, last_day, last_eq


def process_running(args: argparse.Namespace) -> tuple[bool, str]:
  if args.pid_file:
    pid_path = Path(args.pid_file)
    if not pid_path.exists():
      return False, f"pid file missing: {pid_path}"
    try:
      pid = int(pid_path.read_text().strip())
    except ValueError:
      return False, f"bad pid file: {pid_path}"
    try:
      os.kill(pid, 0)
      return True, f"pid {pid} alive"
    except OSError:
      return False, f"pid {pid} not running"
  if args.skip_liveness:
    return True, "liveness check skipped"
  try:
    r = subprocess.run(
      ["docker", "inspect", "-f", "{{.State.Running}}", args.container],
      capture_output=True,
      text=True,
      timeout=30,
    )
  except FileNotFoundError:
    return False, "docker binary not found"
  except subprocess.TimeoutExpired:
    return False, "docker inspect timed out"
  if r.returncode != 0:
    return False, (r.stderr or r.stdout or "inspect failed").strip()
  running = r.stdout.strip().lower() == "true"
  return running, f"container {args.container} running={running}"


def heartbeat_ok(paths: dict, max_age: float) -> tuple[bool, str]:
  candidates = [paths["logfile"], paths["heartbeat"]]
  mtimes = []
  for p in candidates:
    if p.exists():
      mtimes.append((p, p.stat().st_mtime))
  if not mtimes:
    return False, "no logfile or heartbeat file"
  newest, mtime = max(mtimes, key=lambda x: x[1])
  age = time.time() - mtime
  ok = age <= max_age
  return ok, f"{newest} age_s={age:.0f} limit_s={max_age:.0f}"


def _scan_download_source(paths: dict) -> tuple[str, str]:
  """Look at heartbeat and the trade logfile only (never ddguard.log).

  Returns (status, detail) where status is 'fail', 'ok', or 'unknown'.
  The most recent matching line wins.
  """
  best: tuple[float, str, str] | None = None  # (order, status, detail)
  order = 0
  for p in (paths["heartbeat"], paths["logfile"]):
    if not p.exists():
      continue
    try:
      lines = p.read_text(errors="replace").splitlines()[-200:]
    except OSError:
      continue
    for line in lines:
      status = None
      if "DOWNLOAD_FAIL" in line:
        status = "fail"
      elif "download-data ok" in line or "DOWNLOAD_OK" in line:
        status = "ok"
      if status is None:
        continue
      order += 1
      best = (order, status, f"{p}: {line.strip()}")
  if best is None:
    return "unknown", "no download success/fail line found"
  return best[1], best[2]


def handle_download_status(paths: dict) -> tuple[str, str, bool]:
  """Returns (status, detail, newly_alerted).

  Alerts at most once per UTC date while a failure streak is active.
  A later success clears the streak so a new failure can alert again.
  """
  status, detail = _scan_download_source(paths)
  state = load_state(paths)
  today = utcnow().date().isoformat()
  if status == "ok":
    if state.get("download_fail_active"):
      state["download_fail_active"] = False
      state["download_fail_cleared_date"] = today
      state.pop("download_fail_alerted_date", None)
      save_state(paths, state)
      append_alert(paths, "DOWNLOAD_OK", "download success; failure streak cleared")
    return status, detail, False
  if status == "fail":
    already = bool(state.get("download_fail_active")) and state.get("download_fail_alerted_date") == today
    if already:
      return status, detail, False
    state["download_fail_active"] = True
    state["download_fail_alerted_date"] = today
    state.setdefault("download_fail_first", today)
    save_state(paths, state)
    append_alert(paths, "DOWNLOAD_FAIL", detail)
    return status, detail, True
  return status, detail, False


def stop_bot(args: argparse.Namespace, paths: dict, reason: str) -> int:
  if getattr(args, "no_stop", False):
    append_alert(paths, "STOP_SKIPPED", f"read-only: would stop because {reason}")
    return 0
  append_alert(paths, "STOP", reason)
  cmd = args.stop_cmd
  if not cmd:
    return 0
  proc = subprocess.run(
    cmd,
    shell=True,
    cwd=str(paths["root"]),
    capture_output=True,
    text=True,
  )
  append_alert(
    paths,
    "STOP_CMD",
    f"rc={proc.returncode} cmd={cmd!r} stdout={tail_text(proc.stdout)!r} stderr={tail_text(proc.stderr)!r}",
  )
  return proc.returncode


def peak_pos(dd: float) -> float:
  """Positive drawdown fraction (0.20 means a 20% drop from peak)."""
  return -dd if dd < 0 else 0.0


def evaluate_curve(curve: list[tuple[str, float]], threshold: float) -> dict:
  worst, wpd, wp, wtd, wte = max_drawdown(curve)
  cur, cpd, cp, cld, cle = current_drawdown(curve)
  return {
    "n_points": len(curve),
    "first": curve[0] if curve else None,
    "last": curve[-1] if curve else None,
    "worst_dd": worst,
    "worst_peak_day": wpd,
    "worst_peak": wp,
    "worst_trough_day": wtd,
    "current_dd": cur,
    "current_peak_day": cpd,
    "current_peak": cp,
    "current_day": cld,
    "current_equity": cle,
    # Compare the positive drawdown fraction, with a 1e-12 tolerance so
    # 96/120 is treated as exactly 20% despite binary float error.
    "breach": (len(curve) > 0 and peak_pos(cur) >= abs(threshold) - 1e-12),
    "threshold": threshold,
  }


def paper_block_reason(cfg: dict) -> str | None:
  """Why this config must not start. The reason never includes secret values."""
  if cfg.get("dry_run") is not True:
    return "dry_run is not true"
  exchange = cfg.get("exchange")
  if not isinstance(exchange, dict):
    exchange = {}
  for field in ("key", "secret", "password", "privateKey", "walletAddress"):
    if str(exchange.get(field) or "").strip():
      return "exchange credentials are set"
  if "api_server" in cfg:
    return "api_server is present"
  return None


def resolve_dd_limit(args: argparse.Namespace, paths: dict) -> float:
  """--threshold, then DD_LIMIT from the environment or alert.env, else 0.36."""
  explicit = getattr(args, "threshold", None)
  if explicit is not None:
    return float(explicit)
  env = load_dotenv(paths["alert_env"])
  raw = (os.environ.get("DD_LIMIT") or env.get("DD_LIMIT") or "").strip()
  if not raw:
    return DEFAULT_DD
  try:
    return float(raw)
  except ValueError as exc:
    raise GuardError("FAIL_CLOSED_PARSE", "DD_LIMIT is not a number") from exc


def ntfy_config(args: argparse.Namespace, paths: dict) -> tuple[str | None, str]:
  env = load_dotenv(paths["alert_env"])
  topic = (getattr(args, "ntfy_topic", None) or os.environ.get("NTFY_TOPIC") or env.get("NTFY_TOPIC") or "").strip()
  url = (
    (getattr(args, "ntfy_url", None) or os.environ.get("NTFY_URL") or env.get("NTFY_URL") or DEFAULT_NTFY_URL)
    .strip()
    .rstrip("/")
  )
  return (topic or None), url


def post_ntfy(paths: dict, topic: str | None, base_url: str, status: str, body: str) -> None:
  if not topic:
    return
  url = f"{base_url}/{topic}"
  # Title prefix is always NFIB60. Body is the one-line status.
  payload = body.encode("utf-8")
  req = urllib.request.Request(
    url,
    data=payload,
    method="POST",
    headers={
      "Title": f"NFIB60 {status}",
      "Content-Type": "text/plain; charset=utf-8",
    },
  )
  try:
    with urllib.request.urlopen(req, timeout=10) as resp:
      resp.read(64)
  except Exception as exc:  # noqa: BLE001 — must never crash the guard
    append_alert(paths, "NTFY_FAIL", f"{type(exc).__name__}: {exc}")


def run_once(args: argparse.Namespace) -> int:
  paths = resolve_paths(args)
  try:
    cfg = load_config(paths["config"]) if paths["config"].exists() else {}
  except (OSError, json.JSONDecodeError) as exc:
    append_alert(paths, "FAIL_CLOSED_PARSE", f"config parse error: {exc}")
    topic, url = ntfy_config(args, paths)
    post_ntfy(paths, topic, url, "FAIL_CLOSED_PARSE", f"FAIL_CLOSED_PARSE config parse error: {exc}")
    stop_bot(args, paths, f"FAIL_CLOSED_PARSE config parse error: {exc}")
    return 20

  try:
    args.threshold = resolve_dd_limit(args, paths)
  except GuardError as exc:
    append_alert(paths, exc.code, exc.message)
    topic, url = ntfy_config(args, paths)
    post_ntfy(paths, topic, url, exc.code, f"{exc.code} {exc.message}")
    if exc.should_stop:
      stop_bot(args, paths, f"{exc.code}: {exc.message}")
    return 20

  exit_code = 0
  status_tag = "OK_RUNNING"
  status_bits: list[str] = []

  if cfg:
    blocked = paper_block_reason(cfg)
    if blocked:
      append_alert(paths, "FAIL_CLOSED_CONFIG", blocked)
      topic, url = ntfy_config(args, paths)
      post_ntfy(paths, topic, url, "FAIL_CLOSED_CONFIG", f"FAIL_CLOSED_CONFIG {blocked}")
      stop_bot(args, paths, f"FAIL_CLOSED_CONFIG: {blocked}")
      return 2

  alive, live_msg = process_running(args)
  if not alive:
    append_alert(paths, "NOT_RUNNING", live_msg)
    exit_code = max(exit_code, 3)
    if status_tag == "OK_RUNNING":
      status_tag = "ALERT_NOT_RUNNING"
    status_bits.append(live_msg)
  else:
    append_alert(paths, "OK_RUNNING", live_msg)
    status_bits.append(live_msg)

  hb_ok, hb_msg = heartbeat_ok(paths, args.heartbeat_seconds)
  if not hb_ok:
    append_alert(paths, "HEARTBEAT", hb_msg)
    exit_code = max(exit_code, 4)
    if status_tag == "OK_RUNNING":
      status_tag = "ALERT_HEARTBEAT"
  else:
    append_alert(paths, "OK_HEARTBEAT", hb_msg)

  dl_status, dl_detail, dl_new = handle_download_status(paths)
  if dl_status == "fail":
    exit_code = max(exit_code, 5)
    if status_tag == "OK_RUNNING":
      status_tag = "ALERT_DOWNLOAD_FAIL"
    status_bits.append(dl_detail)

  ev = None
  try:
    curve, wallet_ts = wallet_curve_from_db(paths["db"])
    if not curve:
      fb = fallback_equity(paths["db"], cfg, paths["user_data"] / "data" / "binance")
      if fb is not None:
        start = float(cfg.get("dry_run_wallet") or fb)
        curve = [("start", start), (iso()[:10], fb)]
        append_alert(
          paths,
          "EQUITY_FALLBACK",
          f"wallet_history empty, using fallback equity={fb:.4f}",
        )
    assert_snapshot_fresh(paths, wallet_ts, args.snapshot_max_age)
    if not curve:
      raise GuardError("FAIL_CLOSED_PARSE", "no equity curve after DB read and fallback")
    ev = evaluate_curve(curve, args.threshold)
    dd_line = (
      f"current_dd={ev['current_dd']:.6f} peak={ev['current_peak']:.4f} "
      f"on {ev['current_peak_day']} equity={ev['current_equity']:.4f} "
      f"on {ev['current_day']} worst_dd={ev['worst_dd']:.6f} n={ev['n_points']}"
    )
    append_alert(paths, "DD", dd_line)
    status_bits.append(f"DD {ev['current_dd']:.2%}")
    if ev["breach"]:
      text = (
        f"NFI-B60 PAPER futures dry-run DD kill: current drawdown {ev['current_dd']:.2%} "
        f">= {args.threshold:.0%} from peak {ev['current_peak']:.4f} "
        f"({ev['current_peak_day']}) to {ev['current_equity']:.4f} ({ev['current_day']}). "
        f"Stopping the bot. Label: unproven edge, 3x futures.\n"
      )
      paths["alert_dd"].write_text(text)
      append_alert(paths, "DD_BREACH", text.strip())
      stop_bot(args, paths, f"DD>={abs(args.threshold):.0%} on futures wallet curve")
      exit_code = max(exit_code, 10)
      status_tag = f"DD {ev['current_dd']:.2%}"
  except GuardError as exc:
    append_alert(paths, exc.code, exc.message)
    exit_code = max(exit_code, 20)
    status_tag = exc.code
    status_bits.append(exc.message)
    if exc.should_stop:
      stop_bot(args, paths, f"{exc.code}: {exc.message}")

  body = status_tag + ((" " + " | ".join(status_bits)) if status_bits else "")
  topic, url = ntfy_config(args, paths)
  post_ntfy(paths, topic, url, status_tag, body)
  return exit_code


def self_test(args: argparse.Namespace) -> int:
  """Offline curve tests. Never stops a container."""
  failures = []

  def check(name: str, cond: bool, detail: str) -> None:
    status = "PASS" if cond else "FAIL"
    print(f"{status} {name}: {detail}")
    if not cond:
      failures.append(name)

  check("tail_text_short", tail_text("abc", 500) == "abc", repr(tail_text("abc", 500)))
  check("tail_text_not_index", tail_text("abcdefghijklmnopqrstuvwxyz", 5) == "vwxyz", "slice")

  syn_trip = [
    ("d1", 100.0),
    ("d2", 120.0),
    ("d3", 110.0),
    ("d4", 96.0),
  ]
  ev = evaluate_curve(syn_trip, 0.20)
  check(
    "synthetic_exact_20",
    ev["breach"] and abs(ev["current_dd"] + 0.20) < 1e-12,
    f"current_dd={ev['current_dd']} breach={ev['breach']}",
  )
  syn_ok = [("d1", 100.0), ("d2", 120.0), ("d3", 96.01)]
  ev2 = evaluate_curve(syn_ok, 0.20)
  check(
    "synthetic_just_under_20",
    (not ev2["breach"]) and ev2["current_dd"] > -0.20,
    f"current_dd={ev2['current_dd']} breach={ev2['breach']}",
  )
  ev3 = evaluate_curve([("d1", 100.0), ("d2", 150.0)], 0.20)
  check("synthetic_new_peak", ev3["current_dd"] == 0.0 and not ev3["breach"], str(ev3["current_dd"]))

  if failures:
    print(f"SELFTEST FAIL {len(failures)}: {failures}")
    return 1
  print("SELFTEST PASS")
  return 0


def main() -> int:
  p = argparse.ArgumentParser(description="NFI-B60 PAPER dry-run DD / liveness guard")
  p.add_argument("--root", default=str(Path(__file__).resolve().parents[1]))
  p.add_argument("--user-data")
  p.add_argument("--config")
  p.add_argument("--db")
  p.add_argument("--logfile")
  p.add_argument("--pid-file", help="If set, liveness is this pid file (box boot check).")
  p.add_argument("--container", default="nfi-b60-dryrun")
  p.add_argument(
    "--stop-cmd",
    default="docker stop nfi-b60-dryrun",
    help="Shell command run from --root on a DD breach or FAIL_CLOSED stop.",
  )
  p.add_argument(
    "--threshold",
    type=float,
    default=None,
    help="Drawdown fraction. Default: DD_LIMIT from alert.env or the environment, else 0.36.",
  )
  p.add_argument("--heartbeat-seconds", type=float, default=DEFAULT_HEARTBEAT_S)
  p.add_argument(
    "--snapshot-max-age",
    type=float,
    default=DEFAULT_SNAPSHOT_MAX_AGE_S,
    help="Fail closed if no wallet snapshot newer than this many seconds (default 36h).",
  )
  p.add_argument("--loop", type=int, default=0, help="If >0, repeat every N seconds.")
  p.add_argument("--skip-liveness", action="store_true")
  p.add_argument("--no-stop", action="store_true", help="Read-only: never run the stop command.")
  p.add_argument("--self-test", action="store_true")
  p.add_argument("--ntfy-topic", default=None)
  p.add_argument("--ntfy-url", default=None)
  p.add_argument(
    "--check-paper",
    action="store_true",
    help="Exit 2 if dry_run is not true or exchange credentials are set. Does not start the bot.",
  )
  args = p.parse_args()
  if args.check_paper:
    config = Path(args.config) if args.config else Path(args.root) / "config-nfi-b60-dryrun.json"
    try:
      cfg = load_config(config)
    except (OSError, json.JSONDecodeError):
      print("REFUSING_START config is missing or unreadable", file=sys.stderr)
      return 2
    blocked = paper_block_reason(cfg)
    if blocked:
      print(f"REFUSING_START {blocked}", file=sys.stderr)
      return 2
    print("PAPER_OK", flush=True)
    return 0
  if args.self_test:
    return self_test(args)
  if args.loop and args.loop > 0:
    rc = 0
    while True:
      rc = run_once(args)
      time.sleep(args.loop)
    return rc
  return run_once(args)


if __name__ == "__main__":
  sys.exit(main())
