#!/usr/bin/env python3
"""Futures-specific and config-invariant tests for the NFI-B60 PAPER package."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

DEPLOY = Path(__file__).resolve().parents[1]
REPO = DEPLOY.parents[1]
sys.path.insert(0, str(DEPLOY / "scripts"))

import ddguard  # noqa: E402


def _load_ddguard_tests():
  path = Path(__file__).resolve().parent / "test_ddguard.py"
  spec = importlib.util.spec_from_file_location("nfi_paper_ddguard_tests", path)
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


_ddguard_tests = _load_ddguard_tests()
_add_wallet_rows = _ddguard_tests._add_wallet_rows
_fresh_heartbeat = _ddguard_tests._fresh_heartbeat
_ns = _ddguard_tests._ns
_write_config = _ddguard_tests._write_config
_write_snapshot = _ddguard_tests._write_snapshot


def _add_raw_rows(db: Path, rows: list[dict]) -> None:
  from freqtrade.persistence import init_db
  from freqtrade.persistence.wallet_history import WalletHistory

  init_db(f"sqlite:///{db}")
  for r in rows:
    WalletHistory.session.add(
      WalletHistory(
        timestamp=r["ts"].replace(tzinfo=None),
        currency=r["currency"],
        quote_currency="USDT",
        rate=r.get("rate", 1.0),
        balance=r.get("balance", 1.0),
        total_quote=r.get("total_quote"),
        leverage=r.get("leverage", 1.0),
        bot_managed=True,
      )
    )
  WalletHistory.session.commit()


class RealFreqtradeFuturesEquityTest(unittest.TestCase):
  """Run Freqtrade's own Wallets.record_wallet_state in futures dry-run and
  check ddguard reads the right equity (TESTED, synthetic; the live 00:07 UTC
  row is the RUNTIME-VALIDATED proof)."""

  def test_wallet_history_sums_to_futures_equity(self) -> None:
    from freqtrade.enums import RunMode, TradingMode
    from freqtrade.persistence import Trade, init_db
    from freqtrade.wallets import Wallets

    with tempfile.TemporaryDirectory() as tmp:
      db = Path(tmp) / "t.sqlite"
      init_db(f"sqlite:///{db}")
      cfg = {
        "dry_run": True,
        "dry_run_wallet": 980,
        "stake_currency": "USDT",
        "trading_mode": "futures",
        "margin_mode": "isolated",
        "runmode": RunMode.DRY_RUN,
        "exchange": {"name": "binance"},
      }
      ex = MagicMock()
      ex.get_pair_base_currency = lambda p: p.split("/")[0]
      rates = {"BTC": 110.0, "ETH": 90.0}
      ex.get_conversion_rate = lambda b, q: 1.0 if b == "USDT" else rates[b]
      ex.get_proxy_coin = lambda: "USDT"
      now = datetime.now(timezone.utc)

      def trade(pair, amount, stake, short, is_open=True, profit=None):
        kw = dict(
          pair=pair,
          stake_amount=stake,
          amount=amount,
          open_rate=100.0,
          fee_open=0.0,
          fee_close=0.0,
          is_open=is_open,
          exchange="binance",
          is_short=short,
          leverage=3.0,
          trading_mode=TradingMode.FUTURES,
          open_date=now,
          strategy="x",
          timeframe=5,
        )
        if profit is not None:
          kw.update(close_date=now, close_profit_abs=profit, close_profit=0.2, realized_profit=profit)
        Trade.session.add(Trade(**kw))

      trade("SOL/USDT:USDT", 1.0, 100.0, False, is_open=False, profit=20.0)
      trade("BTC/USDT:USDT", 3.0, 100.0, False)  # 3x long, +10% price => +30
      trade("ETH/USDT:USDT", 3.0, 100.0, True)  # 3x short, -10% price => +30
      Trade.session.commit()
      w = Wallets(cfg, ex)
      w.update()
      w.record_wallet_state()
      curve, ts = ddguard.wallet_curve_from_db(db)
      self.assertEqual(len(curve), 1)
      # 980 start + 20 closed + 30 + 30 unrealized
      self.assertAlmostEqual(curve[0][1], 1060.0, places=6)
      self.assertIsNotNone(ts)


class FuturesFailClosedTests(unittest.TestCase):
  def _setup(self, tmp: str):
    root = Path(tmp)
    user = root / "user_data"
    user.mkdir()
    _write_config(root)
    _fresh_heartbeat(user)
    return root, user

  def test_position_row_without_total_quote_fails_closed_and_stops(self) -> None:
    now = datetime.now(timezone.utc)
    with tempfile.TemporaryDirectory() as tmp:
      root, user = self._setup(tmp)
      db = user / "nfi-b60-dryrun.sqlite"
      _add_raw_rows(
        db,
        [
          {"ts": now, "currency": "USDT", "total_quote": 800.0, "balance": 800.0},
          {"ts": now, "currency": "BTC/USDT:USDT", "total_quote": None, "leverage": 3.0},
        ],
      )
      _write_snapshot(user, now, 800.0)
      flag = root / "stopped.txt"
      rc = ddguard.run_once(_ns(root=str(root), stop_cmd=f"echo STOPPED > '{flag}'"))
      self.assertGreaterEqual(rc, 20)
      self.assertTrue(flag.exists())
      self.assertIn("FAIL_CLOSED_PARSE", (user / "alerts" / "ddguard.log").read_text())

  def test_day_without_usdt_row_fails_closed(self) -> None:
    now = datetime.now(timezone.utc)
    with tempfile.TemporaryDirectory() as tmp:
      root, user = self._setup(tmp)
      db = user / "nfi-b60-dryrun.sqlite"
      _add_raw_rows(
        db,
        [
          {"ts": now, "currency": "BTC/USDT:USDT", "total_quote": 130.0, "leverage": 3.0},
        ],
      )
      _write_snapshot(user, now, 130.0)
      flag = root / "stopped.txt"
      rc = ddguard.run_once(_ns(root=str(root), stop_cmd=f"echo STOPPED > '{flag}'"))
      self.assertGreaterEqual(rc, 20)
      self.assertTrue(flag.exists())

  def test_36_percent_default_threshold(self) -> None:
    self.assertEqual(ddguard.DEFAULT_DD, 0.36)
    src = (DEPLOY / "scripts" / "ddguard.py").read_text()
    self.assertIn('default="docker stop nfi-b60-dryrun"', src)
    self.assertIn("def resolve_dd_limit", src)
    self.assertIn('p.add_argument("--container", default="nfi-b60-dryrun")', src)
    example = ddguard.load_dotenv(DEPLOY / "alert.env.example")
    self.assertEqual(example["DD_LIMIT"], "0.36")
    self.assertEqual(example["NTFY_TOPIC"], "")

  def test_35_percent_does_not_stop_but_36_does(self) -> None:
    now = datetime.now(timezone.utc)
    for last, expect_stop in ((81.0, False), (80.0, True)):  # peak 125
      with tempfile.TemporaryDirectory() as tmp:
        root, user = self._setup(tmp)
        db = user / "nfi-b60-dryrun.sqlite"
        _add_wallet_rows(db, [(now - timedelta(days=2), 125.0), (now - timedelta(hours=1), last)])
        _write_snapshot(user, now, last)
        flag = root / "stopped.txt"
        args = _ns(root=str(root), stop_cmd=f"echo STOPPED > '{flag}'")
        args.threshold = ddguard.DEFAULT_DD
        ddguard.run_once(args)
        self.assertEqual(flag.exists(), expect_stop, last)

  def test_dd_limit_in_alert_env_overrides_the_default(self) -> None:
    now = datetime.now(timezone.utc)
    with tempfile.TemporaryDirectory() as tmp:
      root, user = self._setup(tmp)
      (root / "alert.env").write_text("NTFY_TOPIC=\nDD_LIMIT=0.10\n")
      db = user / "nfi-b60-dryrun.sqlite"
      _add_wallet_rows(db, [(now - timedelta(days=1), 100.0), (now - timedelta(hours=1), 85.0)])
      _write_snapshot(user, now, 85.0)
      flag = root / "stopped.txt"
      args = _ns(root=str(root), stop_cmd=f"echo STOPPED > '{flag}'", threshold=None)
      ddguard.run_once(args)
      self.assertTrue(flag.exists())


class SnapshotTests(unittest.TestCase):
  def _run(self, root: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
      [sys.executable, str(DEPLOY / "scripts" / "daily_snapshot.py"), "--root", str(root)],
      capture_output=True,
      text=True,
    )

  def test_stale_wallet_history_is_not_snapshotted(self) -> None:
    old = datetime.now(timezone.utc) - timedelta(hours=60)
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      user = root / "user_data"
      user.mkdir()
      _write_config(root)
      _add_wallet_rows(user / "nfi-b60-dryrun.sqlite", [(old, 900.0)])
      r = self._run(root)
      self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
      self.assertFalse((user / "alerts" / "wallet_snapshot.jsonl").exists())
      self.assertFalse((user / "alerts" / ".snapshot_seen").exists())

  def test_incomplete_futures_rows_do_not_fall_back(self) -> None:
    now = datetime.now(timezone.utc)
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      user = root / "user_data"
      user.mkdir()
      _write_config(root)
      _add_raw_rows(
        user / "nfi-b60-dryrun.sqlite",
        [
          {"ts": now, "currency": "USDT", "total_quote": 800.0},
          {"ts": now, "currency": "BTC/USDT:USDT", "total_quote": None},
        ],
      )
      r = self._run(root)
      self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
      self.assertFalse((user / "alerts" / "wallet_snapshot.jsonl").exists())

  def test_fresh_wallet_history_snapshots_from_wallet_history(self) -> None:
    now = datetime.now(timezone.utc)
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      user = root / "user_data"
      user.mkdir()
      _write_config(root)
      _add_wallet_rows(user / "nfi-b60-dryrun.sqlite", [(now, 950.0)])
      r = self._run(root)
      self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
      rec = json.loads((user / "alerts" / "wallet_snapshot.jsonl").read_text().splitlines()[-1])
      self.assertEqual(rec["source"], "wallet_history")
      self.assertEqual(rec["equity"], 950.0)
      self.assertTrue((user / "alerts" / ".snapshot_seen").exists())

  def test_empty_wallet_history_uses_futures_fallback(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      user = root / "user_data"
      user.mkdir()
      _write_config(root)
      from freqtrade.persistence import init_db

      init_db(f"sqlite:///{user / 'nfi-b60-dryrun.sqlite'}")
      r = self._run(root)
      self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
      rec = json.loads((user / "alerts" / "wallet_snapshot.jsonl").read_text().splitlines()[-1])
      self.assertEqual(rec["source"], "fallback")
      self.assertEqual(rec["equity"], 980.0)


class PackageInvariantTests(unittest.TestCase):
  def test_config_is_paper_futures_b60(self) -> None:
    c = json.loads((DEPLOY / "config-nfi-b60-dryrun.json").read_text())
    self.assertIs(c["dry_run"], True)
    self.assertNotIn("api_server", c)
    self.assertEqual(c["exchange"]["key"], "")
    self.assertEqual(c["exchange"]["secret"], "")
    self.assertEqual(c["trading_mode"], "futures")
    self.assertEqual(c["margin_mode"], "isolated")
    self.assertEqual(c["strategy"], "NostalgiaForInfinityX8Native")
    self.assertEqual(c["native_hard_stop"], -0.6)
    self.assertIs(c["native_hard_stop_enable"], True)
    self.assertEqual(c["max_open_trades"], 6)
    self.assertEqual(c["stake_amount"], "unlimited")
    self.assertEqual(c["tradable_balance_ratio"], 0.99)
    self.assertEqual(len(c["exchange"]["pair_whitelist"]), 36)
    self.assertEqual(c["dry_run_wallet"], 980)
    self.assertIn("nfi-b60-dryrun.sqlite", c["db_url"])

  def test_config_matches_backtest_arm_except_runtime_keys(self) -> None:
    bt = Path("/workspace/nfi-backtest/cfg/L-B60.json")
    if not bt.exists():
      self.skipTest("backtest cfg not on this host")
    b = json.loads(bt.read_text())
    c = json.loads((DEPLOY / "config-nfi-b60-dryrun.json").read_text())
    runtime = {
      "user_data_dir",
      "datadir",
      "strategy_path",
      "bot_name",
      "dry_run_wallet",
      "initial_state",
      "db_url",
      "logfile",
      "dataformat_ohlcv",
    }
    for k in set(b) - runtime:  # dry_run_wallet is in runtime: 10000 backtest vs 980 here
      self.assertEqual(b[k], c[k], k)
    self.assertEqual(set(c) - set(b), runtime - {"user_data_dir", "datadir", "strategy_path", "dry_run_wallet"})
    self.assertEqual(b["dry_run_wallet"], 10000)

  def test_compose_has_no_ports_and_pins_dry_run(self) -> None:
    text = (DEPLOY / "docker-compose.yml").read_text()
    self.assertNotIn("ports:", text)
    self.assertIn('version: "3.8"', text)
    self.assertIn("container_name: nfi-b60-dryrun", text)
    self.assertIn('FREQTRADE__DRY_RUN: "true"', text)
    self.assertIn("@sha256:a12ed0f7fa242f963a55bd3e55bc261f225f9cad9ee6164965ab8d45e3060837", text)
    self.assertIn("NostalgiaForInfinityX8Native.py:ro", text)
    self.assertNotIn("res2", text)
    commands = (DEPLOY / "scripts" / "commands.sh").read_text()
    self.assertIn('COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-nfi-b60-dryrun}"', commands)
    self.assertIn("--check-paper", commands)
    self.assertFalse((DEPLOY / ".env").exists())
    self.assertFalse((DEPLOY / "alert.env").exists())

  def test_strategy_files_match_backtest_sha(self) -> None:
    want = {
      "NostalgiaForInfinityX8.py": "19f59ff9c7ac5ee7d1792aa8c60dc35df18585483136d8b887739a076fe7b3d5",
      "NostalgiaForInfinityX8Native.py": "c983fcd926b15e318271d724affdce548e066046316c5396c55eee2a40bd5b3e",
    }
    for name, sha in want.items():
      got = hashlib.sha256((REPO / name).read_bytes()).hexdigest()
      self.assertEqual(got, sha, name)

  def test_launchd_labels_stop_cmd_and_snapshot_time(self) -> None:
    dd = (DEPLOY / "launchd" / "com.nfib60.ddguard.plist").read_text()
    sn = (DEPLOY / "launchd" / "com.nfib60.snapshot.plist").read_text()
    self.assertIn("<string>com.nfib60.ddguard</string>", dd)
    self.assertIn("<string>docker stop nfi-b60-dryrun</string>", dd)
    self.assertIn("<string>com.nfib60.snapshot</string>", sn)
    self.assertNotIn("res2", dd + sn)
    inst = (DEPLOY / "scripts" / "install_launchd.sh").read_text()
    self.assertIn("SNAP_UTC_HOUR=0", inst)
    self.assertIn("SNAP_UTC_MIN=15", inst)
    self.assertNotIn("monthly", inst)

  def test_ntfy_topic_is_not_committed(self) -> None:
    example = ddguard.load_dotenv(DEPLOY / "alert.env.example")
    self.assertEqual(example["NTFY_TOPIC"], "")
    self.assertNotRegex((DEPLOY / "alert.env.example").read_text(), r"nfib60-[0-9a-f]{24}")
    for path in DEPLOY.rglob("*"):
      if not path.is_file() or path.suffix == ".pyc":
        continue
      text = path.read_text(encoding="utf-8", errors="ignore")
      self.assertNotRegex(text, r"nfib60-[0-9a-f]{24}", path.name)

  def test_check_paper_refuses_live_and_keys(self) -> None:
    secret = "super-secret-key-value"
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      cfg = {
        "dry_run": False,
        "exchange": {"name": "binance", "key": secret, "secret": secret},
      }
      path = root / "config-nfi-b60-dryrun.json"
      path.write_text(json.dumps(cfg))
      proc = subprocess.run(
        [sys.executable, str(DEPLOY / "scripts" / "ddguard.py"), "--root", str(root), "--check-paper"],
        capture_output=True,
        text=True,
        check=False,
      )
      self.assertEqual(proc.returncode, 2)
      self.assertIn("dry_run is not true", proc.stderr)
      self.assertNotIn(secret, proc.stderr + proc.stdout)
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      cfg = {
        "dry_run": True,
        "exchange": {"name": "binance", "key": secret, "secret": ""},
      }
      (root / "config-nfi-b60-dryrun.json").write_text(json.dumps(cfg))
      proc = subprocess.run(
        [sys.executable, str(DEPLOY / "scripts" / "ddguard.py"), "--root", str(root), "--check-paper"],
        capture_output=True,
        text=True,
        check=False,
      )
      self.assertEqual(proc.returncode, 2)
      self.assertIn("exchange credentials are set", proc.stderr)
      self.assertNotIn(secret, proc.stderr + proc.stdout)

  def test_no_res2_leftovers_in_scripts(self) -> None:
    for p in (DEPLOY / "scripts").iterdir():
      if p.is_file():
        self.assertNotIn("res2", p.read_text().lower(), p.name)


if __name__ == "__main__":
  unittest.main()
