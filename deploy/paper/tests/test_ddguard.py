#!/usr/bin/env python3
"""Focused unit tests for ddguard.py (box only, no Docker, no alphamini)."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

DEPLOY = Path(__file__).resolve().parents[1]
SCRIPTS = DEPLOY / "scripts"
sys.path.insert(0, str(SCRIPTS))

import ddguard  # noqa: E402


FT_PYTHON = "/workspace/nfi-backtest/venv/bin/python"


def _ns(**kwargs) -> argparse.Namespace:
  defaults = dict(
    root=None,
    user_data=None,
    config=None,
    db=None,
    logfile=None,
    pid_file=None,
    container="nfi-b60-dryrun",
    stop_cmd="echo STOPPED",
    threshold=0.36,
    heartbeat_seconds=48 * 3600,
    snapshot_max_age=36 * 3600,
    skip_liveness=True,
    no_stop=False,
    ntfy_topic="",
    ntfy_url="http://127.0.0.1:1",
  )
  defaults.update(kwargs)
  return argparse.Namespace(**defaults)


def _write_config(root: Path, wallet: float = 980.0) -> Path:
  cfg = {
    "bot_name": "nfi-b60-dryrun",
    "trading_mode": "futures",
    "margin_mode": "isolated",
    "dry_run": True,
    "dry_run_wallet": wallet,
    "stake_currency": "USDT",
    "exchange": {"name": "binance", "key": "", "secret": ""},
  }
  path = root / "config-nfi-b60-dryrun.json"
  path.write_text(json.dumps(cfg))
  return path


def _fresh_heartbeat(user: Path) -> None:
  hb = user / "alerts" / "heartbeat.log"
  hb.parent.mkdir(parents=True, exist_ok=True)
  hb.write_text(f"{ddguard.iso()} boot\n")
  (user / "logs").mkdir(parents=True, exist_ok=True)


def _init_db(db: Path) -> None:
  from freqtrade.persistence import init_db

  init_db(f"sqlite:///{db}")


def _add_wallet_rows(db: Path, points: list[tuple[datetime, float]]) -> None:
  from freqtrade.persistence import init_db
  from freqtrade.persistence.wallet_history import WalletHistory

  init_db(f"sqlite:///{db}")
  session = WalletHistory.session
  for ts, equity in points:
    naive = ts.replace(tzinfo=None) if ts.tzinfo else ts
    session.add(
      WalletHistory(
        timestamp=naive,
        currency="USDT",
        quote_currency="USDT",
        rate=1.0,
        balance=equity,
        total_quote=equity,
        leverage=1.0,
        bot_managed=True,
      )
    )
  session.commit()


def _write_snapshot(user: Path, ts: datetime, equity: float) -> None:
  snap = user / "alerts" / "wallet_snapshot.jsonl"
  snap.parent.mkdir(parents=True, exist_ok=True)
  rec = {"ts": ddguard.iso(ts), "equity": equity, "source": "test"}
  with snap.open("a") as fh:
    fh.write(json.dumps(rec) + "\n")


class TailTextTests(unittest.TestCase):
  def test_short_string_is_unchanged(self) -> None:
    self.assertEqual(ddguard.tail_text("abc", 500), "abc")

  def test_index_would_raise_or_truncate_wrong(self) -> None:
    s = "xyz"
    with self.assertRaises(IndexError):
      _ = s[-500]
    self.assertEqual(ddguard.tail_text(s, 500), "xyz")

  def test_long_string_is_sliced_not_indexed(self) -> None:
    s = "abcdefghijklmnopqrstuvwxyz"
    self.assertEqual(s[-5], "v")  # the bug form: one character
    self.assertEqual(ddguard.tail_text(s, 5), "vwxyz")

  def test_none_is_empty(self) -> None:
    self.assertEqual(ddguard.tail_text(None), "")


class DrawdownThresholdTests(unittest.TestCase):
  def test_exact_36_trips(self) -> None:
    ev = ddguard.evaluate_curve([("d1", 100.0), ("d2", 125.0), ("d3", 110.0), ("d4", 80.0)], 0.36)
    self.assertTrue(ev["breach"])
    self.assertAlmostEqual(ev["current_dd"], -0.36, places=12)

  def test_just_under_36_does_not_trip(self) -> None:
    ev = ddguard.evaluate_curve([("d1", 100.0), ("d2", 125.0), ("d3", 80.01)], 0.36)
    self.assertFalse(ev["breach"])
    self.assertGreater(ev["current_dd"], -0.36)

  def test_stop_cmd_runs_only_on_breach(self) -> None:
    now = datetime.now(timezone.utc)
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      user = root / "user_data"
      user.mkdir()
      _write_config(root)
      _fresh_heartbeat(user)
      db = user / "nfi-b60-dryrun.sqlite"
      # Peak 125, last 80 = exactly -36%.
      _add_wallet_rows(
        db,
        [
          (now - timedelta(days=3), 100.0),
          (now - timedelta(days=2), 125.0),
          (now - timedelta(hours=1), 80.0),
        ],
      )
      _write_snapshot(user, now, 80.0)
      stop_flag = root / "stopped.txt"
      args = _ns(
        root=str(root),
        stop_cmd=f"echo STOPPED > '{stop_flag}'",
        ntfy_topic="",
      )
      rc = ddguard.run_once(args)
      self.assertGreaterEqual(rc, 10)
      self.assertTrue(stop_flag.exists())
      self.assertTrue((user / "alerts" / "ALERT_DD.txt").exists())
      log = (user / "alerts" / "ddguard.log").read_text()
      self.assertIn("DD_BREACH", log)
      self.assertIn("STOP_CMD", log)

  def test_no_stop_when_under_threshold(self) -> None:
    now = datetime.now(timezone.utc)
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      user = root / "user_data"
      user.mkdir()
      _write_config(root)
      _fresh_heartbeat(user)
      db = user / "nfi-b60-dryrun.sqlite"
      _add_wallet_rows(
        db,
        [
          (now - timedelta(days=2), 125.0),
          (now - timedelta(hours=1), 80.01),
        ],
      )
      _write_snapshot(user, now, 80.01)
      stop_flag = root / "stopped.txt"
      rc = ddguard.run_once(_ns(root=str(root), stop_cmd=f"echo STOPPED > '{stop_flag}'", ntfy_topic=""))
      self.assertEqual(rc, 0)
      self.assertFalse(stop_flag.exists())
      self.assertFalse((user / "alerts" / "ALERT_DD.txt").exists())


class FailClosedTests(unittest.TestCase):
  def test_missing_db_is_fail_closed_not_ok(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      user = root / "user_data"
      user.mkdir()
      _write_config(root)
      _fresh_heartbeat(user)
      stop_flag = root / "stopped.txt"
      rc = ddguard.run_once(_ns(root=str(root), ntfy_topic="", stop_cmd=f"echo STOPPED > '{stop_flag}'"))
      self.assertNotEqual(rc, 0)
      log = (user / "alerts" / "ddguard.log").read_text()
      self.assertIn("FAIL_CLOSED_DB", log)
      self.assertGreaterEqual(rc, 20)
      self.assertTrue(stop_flag.exists())
      self.assertIn("STOP_CMD", log)

  def test_unreadable_db_is_fail_closed(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      user = root / "user_data"
      user.mkdir()
      _write_config(root)
      _fresh_heartbeat(user)
      db = user / "nfi-b60-dryrun.sqlite"
      db.write_bytes(b"this is not a sqlite database")
      stop_flag = root / "stopped.txt"
      rc = ddguard.run_once(_ns(root=str(root), ntfy_topic="", stop_cmd=f"echo STOPPED > '{stop_flag}'"))
      self.assertGreaterEqual(rc, 20)
      log = (user / "alerts" / "ddguard.log").read_text()
      self.assertIn("FAIL_CLOSED_DB", log)
      self.assertTrue(stop_flag.exists())
      self.assertIn("STOP_CMD", log)

  def test_parse_error_is_fail_closed(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      user = root / "user_data"
      user.mkdir()
      _write_config(root)
      _fresh_heartbeat(user)
      db = user / "nfi-b60-dryrun.sqlite"
      _init_db(db)
      con = sqlite3.connect(db)
      con.execute(
        "INSERT INTO wallet_history "
        "(timestamp, currency, quote_currency, balance, leverage, bot_managed) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        ("not-a-timestamp", "USDT", "USDT", 1.0, 1.0, 1),
      )
      con.commit()
      con.close()
      _write_snapshot(user, datetime.now(timezone.utc), 1.0)
      stop_flag = root / "stopped.txt"
      rc = ddguard.run_once(_ns(root=str(root), ntfy_topic="", stop_cmd=f"echo STOPPED > '{stop_flag}'"))
      self.assertGreaterEqual(rc, 20)
      log = (user / "alerts" / "ddguard.log").read_text()
      self.assertIn("FAIL_CLOSED_PARSE", log)
      self.assertTrue(stop_flag.exists())
      self.assertIn("STOP_CMD", log)

  def test_stale_snapshot_is_fail_closed(self) -> None:
    now = datetime.now(timezone.utc)
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      user = root / "user_data"
      user.mkdir()
      _write_config(root)
      _fresh_heartbeat(user)
      db = user / "nfi-b60-dryrun.sqlite"
      _add_wallet_rows(db, [(now - timedelta(hours=40), 10000.0)])
      _write_snapshot(user, now - timedelta(hours=40), 10000.0)
      stop_flag = root / "stopped.txt"
      rc = ddguard.run_once(_ns(root=str(root), ntfy_topic="", stop_cmd=f"echo STOPPED > '{stop_flag}'"))
      self.assertGreaterEqual(rc, 20)
      log = (user / "alerts" / "ddguard.log").read_text()
      self.assertIn("FAIL_CLOSED_STALE_SNAPSHOT", log)
      self.assertTrue(stop_flag.exists())
      self.assertIn("STOP_CMD", log)

  def test_fresh_snapshot_ok_running(self) -> None:
    now = datetime.now(timezone.utc)
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      user = root / "user_data"
      user.mkdir()
      _write_config(root)
      _fresh_heartbeat(user)
      db = user / "nfi-b60-dryrun.sqlite"
      _add_wallet_rows(
        db,
        [
          (now - timedelta(days=2), 10000.0),
          (now - timedelta(hours=1), 10100.0),
        ],
      )
      _write_snapshot(user, now, 10100.0)
      rc = ddguard.run_once(_ns(root=str(root), ntfy_topic=""))
      self.assertEqual(rc, 0)
      log = (user / "alerts" / "ddguard.log").read_text()
      self.assertIn("OK_RUNNING", log)
      self.assertIn(" DD ", log)
      self.assertNotIn("FAIL_CLOSED_", log)

  def test_first_run_missing_snapshot_alerts_but_does_not_stop(self) -> None:
    now = datetime.now(timezone.utc)
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      user = root / "user_data"
      user.mkdir()
      _write_config(root)
      _fresh_heartbeat(user)
      db = user / "nfi-b60-dryrun.sqlite"
      _init_db(db)
      stop_flag = root / "stopped.txt"
      rc = ddguard.run_once(_ns(root=str(root), ntfy_topic="", stop_cmd=f"echo STOPPED > '{stop_flag}'"))
      self.assertGreaterEqual(rc, 20)
      log = (user / "alerts" / "ddguard.log").read_text()
      self.assertIn("FAIL_CLOSED_STALE_SNAPSHOT", log)
      self.assertFalse(stop_flag.exists())
      self.assertNotIn("STOP_CMD", log)
      self.assertNotIn("STOP ", log)
      self.assertFalse((user / "alerts" / ".snapshot_seen").exists())

  def test_valid_snapshot_creates_seen_flag(self) -> None:
    now = datetime.now(timezone.utc)
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      user = root / "user_data"
      user.mkdir()
      _write_config(root)
      _fresh_heartbeat(user)
      db = user / "nfi-b60-dryrun.sqlite"
      _add_wallet_rows(db, [(now - timedelta(hours=1), 10000.0)])
      _write_snapshot(user, now, 10000.0)
      flag = user / "alerts" / ".snapshot_seen"
      self.assertFalse(flag.exists())
      rc = ddguard.run_once(_ns(root=str(root), ntfy_topic=""))
      self.assertEqual(rc, 0)
      self.assertTrue(flag.exists())
      self.assertTrue(flag.read_text().strip())

  def test_deleted_snapshot_with_seen_flag_stops(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      user = root / "user_data"
      user.mkdir()
      _write_config(root)
      _fresh_heartbeat(user)
      db = user / "nfi-b60-dryrun.sqlite"
      _init_db(db)
      alerts = user / "alerts"
      alerts.mkdir(parents=True, exist_ok=True)
      (alerts / ".snapshot_seen").write_text("2026-12-07T00:00:00Z\n")
      stop_flag = root / "stopped.txt"
      rc = ddguard.run_once(_ns(root=str(root), ntfy_topic="", stop_cmd=f"echo STOPPED > '{stop_flag}'"))
      self.assertGreaterEqual(rc, 20)
      log = (alerts / "ddguard.log").read_text()
      self.assertIn("FAIL_CLOSED_STALE_SNAPSHOT", log)
      self.assertTrue(stop_flag.exists())
      self.assertIn("STOP_CMD", log)

  def test_emptied_snapshot_with_seen_flag_stops(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      user = root / "user_data"
      user.mkdir()
      _write_config(root)
      _fresh_heartbeat(user)
      db = user / "nfi-b60-dryrun.sqlite"
      _init_db(db)
      alerts = user / "alerts"
      alerts.mkdir(parents=True, exist_ok=True)
      (alerts / ".snapshot_seen").write_text("2026-12-07T00:00:00Z\n")
      (alerts / "wallet_snapshot.jsonl").write_text("\n\n")
      stop_flag = root / "stopped.txt"
      rc = ddguard.run_once(_ns(root=str(root), ntfy_topic="", stop_cmd=f"echo STOPPED > '{stop_flag}'"))
      self.assertGreaterEqual(rc, 20)
      log = (alerts / "ddguard.log").read_text()
      self.assertIn("FAIL_CLOSED_STALE_SNAPSHOT", log)
      self.assertTrue(stop_flag.exists())
      self.assertIn("STOP_CMD", log)

  def test_config_parse_error_stops(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      user = root / "user_data"
      user.mkdir()
      _fresh_heartbeat(user)
      (root / "config-nfi-b60-dryrun.json").write_text("{not-json")
      stop_flag = root / "stopped.txt"
      rc = ddguard.run_once(_ns(root=str(root), ntfy_topic="", stop_cmd=f"echo STOPPED > '{stop_flag}'"))
      self.assertGreaterEqual(rc, 20)
      log = (user / "alerts" / "ddguard.log").read_text()
      self.assertIn("FAIL_CLOSED_PARSE", log)
      self.assertTrue(stop_flag.exists())
      self.assertIn("STOP_CMD", log)


def count_kind(log: str, kind: str) -> int:
  """Count alert lines whose kind field is exactly `kind` (not mentions in the message)."""
  n = 0
  for line in log.splitlines():
    parts = line.split(None, 2)
    if len(parts) >= 2 and parts[1] == kind:
      n += 1
  return n


class DownloadFailDedupeTests(unittest.TestCase):
  def test_dedupe_same_day_and_clear_on_success(self) -> None:
    now = datetime.now(timezone.utc)
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      user = root / "user_data"
      user.mkdir()
      _write_config(root)
      db = user / "nfi-b60-dryrun.sqlite"
      _add_wallet_rows(db, [(now - timedelta(hours=1), 10000.0)])
      _write_snapshot(user, now, 10000.0)
      alerts = user / "alerts"
      alerts.mkdir(parents=True, exist_ok=True)
      hb = alerts / "heartbeat.log"
      hb.write_text(f"{ddguard.iso()} DOWNLOAD_FAIL rc=1\n")

      args = _ns(root=str(root), ntfy_topic="")
      rc1 = ddguard.run_once(args)
      self.assertGreaterEqual(rc1, 5)
      log1 = (alerts / "ddguard.log").read_text()
      self.assertEqual(count_kind(log1, "DOWNLOAD_FAIL"), 1)

      rc2 = ddguard.run_once(args)
      self.assertGreaterEqual(rc2, 5)
      log2 = (alerts / "ddguard.log").read_text()
      self.assertEqual(count_kind(log2, "DOWNLOAD_FAIL"), 1, log2)

      with hb.open("a") as fh:
        fh.write(f"{ddguard.iso()} download-data ok\n")
      rc3 = ddguard.run_once(args)
      self.assertEqual(rc3, 0)
      log3 = (alerts / "ddguard.log").read_text()
      self.assertIn("DOWNLOAD_OK", log3)

      with hb.open("a") as fh:
        fh.write(f"{ddguard.iso()} DOWNLOAD_FAIL rc=1\n")
      rc4 = ddguard.run_once(args)
      self.assertGreaterEqual(rc4, 5)
      log4 = (alerts / "ddguard.log").read_text()
      self.assertEqual(count_kind(log4, "DOWNLOAD_FAIL"), 2, log4)


class NtfyFailureTests(unittest.TestCase):
  def test_ntfy_network_failure_is_logged_not_raised(self) -> None:
    now = datetime.now(timezone.utc)
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      user = root / "user_data"
      user.mkdir()
      _write_config(root)
      _fresh_heartbeat(user)
      db = user / "nfi-b60-dryrun.sqlite"
      _add_wallet_rows(db, [(now - timedelta(hours=1), 10000.0)])
      _write_snapshot(user, now, 10000.0)
      rc = ddguard.run_once(
        _ns(
          root=str(root),
          ntfy_topic="res2-test-topic",
          ntfy_url="http://127.0.0.1:1",
        )
      )
      self.assertEqual(rc, 0)
      log = (user / "alerts" / "ddguard.log").read_text()
      self.assertIn("NTFY_FAIL", log)
      self.assertIn("OK_RUNNING", log)

  def test_ntfy_success_posts_one_line(self) -> None:
    now = datetime.now(timezone.utc)
    received: list[tuple[str, bytes]] = []

    class Handler(BaseHTTPRequestHandler):
      def do_POST(self) -> None:  # noqa: N802
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n)
        received.append((self.headers.get("Title", ""), body))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

      def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        return

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    thread = Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
      with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        user = root / "user_data"
        user.mkdir()
        _write_config(root)
        _fresh_heartbeat(user)
        db = user / "nfi-b60-dryrun.sqlite"
        _add_wallet_rows(db, [(now - timedelta(hours=1), 10000.0)])
        _write_snapshot(user, now, 10000.0)
        rc = ddguard.run_once(
          _ns(
            root=str(root),
            ntfy_topic="nfib60-unit",
            ntfy_url=f"http://127.0.0.1:{port}",
          )
        )
        self.assertEqual(rc, 0)
    finally:
      httpd.shutdown()
    self.assertTrue(received)
    title, body = received[0]
    self.assertTrue(title.startswith("NFIB60"), title)
    self.assertIn(b"OK_RUNNING", body)


if __name__ == "__main__":
  unittest.main()
