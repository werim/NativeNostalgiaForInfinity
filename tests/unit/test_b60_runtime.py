"""Paper and live share one B60 base. Host FreqUI publish is loopback only."""

import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path

import pytest

from deploy.runtime.b60runtime import DRAWDOWN_STOP
from deploy.runtime.b60runtime import StartupRefused
from deploy.runtime.b60runtime import build_alert
from deploy.runtime.b60runtime import deliver_ntfy
from deploy.runtime.b60runtime import host_port_binding
from deploy.runtime.b60runtime import load_jsonc
from deploy.runtime.b60runtime import load_secrets
from deploy.runtime.b60runtime import ntfy_request
from deploy.runtime.b60runtime import prepare
from deploy.runtime.b60runtime import render_ui_compose
from deploy.runtime.b60runtime import request_container_stop
from deploy.runtime.b60runtime import run_once


REPO_ROOT = Path(__file__).resolve().parents[2]
RUNTIME = REPO_ROOT / "deploy" / "runtime"
PRESET = REPO_ROOT / "configs" / "exampleconfig-binance-futures-b60.json"
COMPOSE = RUNTIME / "docker-compose.yml"
EXAMPLE_SECRETS = RUNTIME / "secrets.env.example"
SCRIPT = RUNTIME / "b60runtime.py"
DDGUARD = RUNTIME / "ddguard_main.py"

KEY = "test-binance-key"
SECRET = "test-binance-secret"
UI_USER = "test-ui-user"
UI_PASSWORD = "test-ui-password"
JWT = "test-jwt-secret-value"
PORT_LINE = re.compile(r'^\s*-\s*"([^"]+)"\s*$', re.M)
MODE_DIFF = {"dry_run", "exchange.key", "exchange.secret"}


def diff_paths(left, right, prefix=""):
  if isinstance(left, dict) and isinstance(right, dict):
    found = set()
    for key in set(left) | set(right):
      path = f"{prefix}.{key}" if prefix else str(key)
      if key not in left or key not in right:
        found.add(path)
      else:
        found |= diff_paths(left[key], right[key], path)
    return found
  if left != right:
    return {prefix}
  return set()


def write_secrets(path: Path, **values) -> None:
  lines = [f"{name}={value}" for name, value in values.items()]
  path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def ui_secrets(path: Path, **extra) -> None:
  write_secrets(path, FREQUI_USERNAME=UI_USER, FREQUI_PASSWORD=UI_PASSWORD, FREQUI_JWT_SECRET=JWT, **extra)


def tracked_text() -> str:
  parts = []
  for path in (
    PRESET,
    COMPOSE,
    EXAMPLE_SECRETS,
    SCRIPT,
    DDGUARD,
    RUNTIME / "README.md",
    REPO_ROOT / "docs" / "b60.md",
  ):
    parts.append(path.read_text(encoding="utf-8"))
  return "\n".join(parts)


def assert_secrets_stay_untracked():
  text = tracked_text()
  for secret in (KEY, SECRET, UI_USER, UI_PASSWORD, JWT):
    assert secret not in text


def write_wallet(path: Path, rows: list[tuple]) -> None:
  connection = sqlite3.connect(path)
  connection.execute(
    "CREATE TABLE wallet_history (timestamp text, currency text, total_quote real, bot_managed integer)"
  )
  connection.executemany("INSERT INTO wallet_history VALUES (?, ?, ?, ?)", rows)
  connection.commit()
  connection.close()


def day(hours_ago: float) -> str:
  moment = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
  return moment.strftime("%Y-%m-%d %H:%M:%S")


def paper_env(**extra) -> dict:
  env = {"MODE": "paper"}
  env.update(extra)
  return env


def live_env(**extra) -> dict:
  env = {
    "MODE": "live",
    "LIVE_CONFIRM": "I_UNDERSTAND_REAL_FUNDS",
    "BINANCE_KEY": KEY,
    "BINANCE_SECRET": SECRET,
  }
  env.update(extra)
  return env


def test_default_mode_is_paper_and_live_diff_is_only_dry_run_and_keys(tmp_path):
  secrets = tmp_path / "secrets.env"
  write_secrets(secrets)
  paper = prepare({}, PRESET, secrets, tmp_path / "paper")
  live = prepare(live_env(), PRESET, secrets, tmp_path / "live")

  assert paper["mode"] == "paper"
  assert paper["config"]["dry_run"] is True
  assert paper["config"]["exchange"]["key"] == ""
  assert paper["config"]["exchange"]["secret"] == ""
  assert live["config"]["dry_run"] is False
  assert live["config"]["exchange"]["key"] == KEY
  assert live["config"]["exchange"]["secret"] == SECRET
  assert diff_paths(paper["config"], live["config"]) == MODE_DIFF
  assert "api_server" not in paper["config"]
  assert "api_server" not in live["config"]
  assert paper["config"]["native_hard_stop_enable"] is True
  assert paper["config"]["native_hard_stop"] == live["config"]["native_hard_stop"] == -0.60
  assert paper["config"]["margin_mode"] == live["config"]["margin_mode"] == "isolated"
  assert paper["config"]["exchange"]["pair_whitelist"] == live["config"]["exchange"]["pair_whitelist"]
  assert len(paper["config"]["exchange"]["pair_whitelist"]) == 36
  assert "futures_mode_leverage" not in paper["config"]
  assert "futures_mode_leverage" not in live["config"]
  assert_secrets_stay_untracked()


def test_ui_on_keeps_the_same_mode_diff_and_publishes_loopback_only(tmp_path):
  secrets = tmp_path / "secrets.env"
  ui_secrets(secrets)
  paper = prepare(paper_env(UI="on", FREQUI_PORT="9090"), PRESET, secrets, tmp_path / "paper")
  live = prepare(live_env(UI="on", FREQUI_PORT="9090"), PRESET, secrets, tmp_path / "live")

  assert diff_paths(paper["config"], live["config"]) == MODE_DIFF
  assert paper["config"]["api_server"] == live["config"]["api_server"]
  api = paper["config"]["api_server"]
  assert api["enabled"] is True
  assert api["listen_port"] == 8080
  assert api["CORS_origins"] == ["http://localhost:9090"]
  assert api["username"] == UI_USER
  assert api["password"] == UI_PASSWORD
  assert api["jwt_secret_key"] == JWT
  assert paper["compose_overlay"] == live["compose_overlay"]
  bindings = PORT_LINE.findall(paper["compose_overlay"])
  assert bindings == ["127.0.0.1:9090:8080"]
  assert "0.0.0.0" not in paper["compose_overlay"]
  for out in (tmp_path / "paper", tmp_path / "live"):
    overlay = (out / "docker-compose.ui.yml").read_text(encoding="utf-8")
    assert PORT_LINE.findall(overlay) == ["127.0.0.1:9090:8080"]
    assert "0.0.0.0" not in overlay
  assert_secrets_stay_untracked()


def test_committed_compose_publishes_no_port_and_tracked_config_has_no_credentials():
  compose = COMPOSE.read_text(encoding="utf-8")
  assert PORT_LINE.findall(compose) == []
  assert "0.0.0.0" not in compose
  assert "8080:8080" not in compose
  ddguard = compose.split("ddguard:", 1)[1]
  assert "config.json" not in ddguard
  assert "generated/mode:/b60/mode:ro" in ddguard
  assert "generated/notify.json:/b60/notify.json:ro" in ddguard
  preset = load_jsonc(PRESET)
  assert preset["dry_run"] is True
  assert preset["exchange"]["key"] == ""
  assert preset["exchange"]["secret"] == ""
  assert "api_server" not in preset
  assert "jwt_secret_key" not in PRESET.read_text(encoding="utf-8")
  example = load_secrets(EXAMPLE_SECRETS)
  for name in (
    "BINANCE_KEY",
    "BINANCE_SECRET",
    "FREQUI_USERNAME",
    "FREQUI_PASSWORD",
    "FREQUI_JWT_SECRET",
    "NTFY_TOPIC",
  ):
    assert example[name] == ""
  readme = (RUNTIME / "README.md").read_text(encoding="utf-8")
  assert "ssh -L <port>:127.0.0.1:<port> alphamini" in readme
  assert "Sencer's manual step on the host" in readme
  assert host_port_binding(8080) == "127.0.0.1:8080:8080"
  assert "0.0.0.0" not in render_ui_compose(8080)


def test_paper_refuses_keys_and_live_requires_confirm_and_untracked_keys(tmp_path):
  secrets = tmp_path / "secrets.env"
  write_secrets(secrets, BINANCE_KEY=KEY, BINANCE_SECRET=SECRET)
  out = tmp_path / "out"
  with pytest.raises(StartupRefused) as refused:
    prepare(paper_env(), PRESET, secrets, out)
  assert KEY not in str(refused.value)
  assert SECRET not in str(refused.value)
  assert not (out / "config.json").exists()

  with pytest.raises(StartupRefused) as refused:
    prepare(paper_env(BINANCE_KEY=KEY, BINANCE_SECRET=SECRET), PRESET, None, out)
  assert KEY not in str(refused.value)

  with pytest.raises(StartupRefused) as refused:
    prepare({"MODE": "live", "BINANCE_KEY": KEY, "BINANCE_SECRET": SECRET}, PRESET, None, out)
  assert "LIVE_CONFIRM" in str(refused.value)
  assert KEY not in str(refused.value)

  with pytest.raises(StartupRefused):
    prepare({"MODE": "live", "LIVE_CONFIRM": "yes", "BINANCE_KEY": KEY, "BINANCE_SECRET": SECRET}, PRESET, None, out)

  with pytest.raises(StartupRefused) as refused:
    prepare({"MODE": "live", "LIVE_CONFIRM": "I_UNDERSTAND_REAL_FUNDS"}, PRESET, None, out)
  assert "key and secret" in str(refused.value)

  tainted = load_jsonc(PRESET)
  tainted["exchange"]["key"] = KEY
  tainted_path = tmp_path / "tainted.json"
  tainted_path.write_text(json.dumps(tainted), encoding="utf-8")
  with pytest.raises(StartupRefused) as refused:
    prepare(live_env(), tainted_path, None, out)
  assert KEY not in str(refused.value)
  assert "base config" in str(refused.value)


def test_ui_credentials_come_from_the_secrets_file_only(tmp_path):
  secrets = tmp_path / "secrets.env"
  write_secrets(secrets)
  with pytest.raises(StartupRefused) as refused:
    prepare(paper_env(UI="on", FREQUI_PASSWORD=UI_PASSWORD), PRESET, secrets, tmp_path / "out")
  assert UI_PASSWORD not in str(refused.value)

  ui_secrets(secrets)
  prepared = prepare(paper_env(UI="on"), PRESET, secrets, tmp_path / "paper")
  assert prepared["config"]["api_server"]["CORS_origins"] == ["http://localhost:8080"]
  assert (tmp_path / "paper" / "config.json").stat().st_mode & 0o777 == 0o600
  text = (tmp_path / "paper" / "docker-compose.ui.yml").read_text(encoding="utf-8")
  assert UI_PASSWORD not in text
  assert JWT not in text


def test_prepare_cli_does_not_print_secrets(tmp_path):
  secrets = tmp_path / "secrets.env"
  ui_secrets(secrets, BINANCE_KEY=KEY, BINANCE_SECRET=SECRET)
  out = tmp_path / "out"
  env = {
    "PATH": os.environ.get("PATH", ""),
    "HOME": os.environ.get("HOME", ""),
    "MODE": "live",
    "LIVE_CONFIRM": "I_UNDERSTAND_REAL_FUNDS",
    "UI": "on",
    "B60_BASE": str(PRESET),
    "B60_SECRETS": str(secrets),
    "B60_OUT": str(out),
  }
  result = subprocess.run(
    [sys.executable, str(SCRIPT), "prepare"], env=env, capture_output=True, text=True, check=False
  )
  assert result.returncode == 0
  combined = result.stdout + result.stderr
  for secret in (KEY, SECRET, UI_USER, UI_PASSWORD, JWT):
    assert secret not in combined
  assert "mode=live" in result.stdout
  assert "dry_run=false" in result.stdout
  rendered = json.loads((out / "config.json").read_text(encoding="utf-8"))
  assert rendered["exchange"]["key"] == KEY
  assert rendered["api_server"]["password"] == UI_PASSWORD
  assert_secrets_stay_untracked()


def test_kill_switch_and_alerts_match_across_modes(tmp_path):
  db = tmp_path / "wallet.sqlite"
  write_wallet(
    db,
    [
      (day(48), "USDT", 100.0, 1),
      (day(20), "USDT", 50.0, 1),
      (day(20), "BTC", 10.0, 1),
    ],
  )
  now = datetime.now(timezone.utc)
  paper = run_once(db, "paper", now)
  live = run_once(db, "live", now)
  assert paper["stop"] is True
  assert live["stop"] is True
  assert paper["drawdown"] == pytest.approx(live["drawdown"])
  assert paper["drawdown"] == pytest.approx(0.40)
  assert paper["alert"]["title"].startswith("NFIB60 PAPER")
  assert live["alert"]["title"].startswith("NFIB60 LIVE")
  blob = f"{live['alert']['title']}\n{live['alert']['message']}".lower()
  assert "emir verilmedi" not in blob
  assert KEY not in blob
  assert paper["reason"] == live["reason"]

  mild = tmp_path / "mild.sqlite"
  write_wallet(mild, [(day(30), "USDT", 100.0, 1), (day(5), "USDT", 70.0, 1)])
  held = [run_once(mild, mode, now) for mode in ("paper", "live")]
  assert [item["stop"] for item in held] == [False, False]
  assert held[0]["drawdown"] == pytest.approx(0.30)
  assert held[0]["drawdown"] < DRAWDOWN_STOP

  with pytest.raises(StartupRefused) as refused:
    build_alert("live", "drawdown kill switch", "emir verilmedi")
  assert "emir verilmedi" not in str(refused.value)


def test_kill_switch_fail_closed_is_the_same_in_both_modes(tmp_path):
  now = datetime.now(timezone.utc)
  missing = tmp_path / "absent.sqlite"
  for mode in ("paper", "live"):
    waiting = run_once(missing, mode, now)
    assert waiting["stop"] is False
    assert waiting["alert"] is None

  empty = tmp_path / "empty.sqlite"
  write_wallet(empty, [])
  for mode in ("paper", "live"):
    waiting = run_once(empty, mode, now)
    assert waiting["stop"] is False

  broken = tmp_path / "broken.sqlite"
  write_wallet(broken, [(day(5), "USDT", None, 1)])
  stale = tmp_path / "stale.sqlite"
  write_wallet(stale, [(day(80), "USDT", 100.0, 1)])
  no_usdt = tmp_path / "no-usdt.sqlite"
  write_wallet(no_usdt, [(day(5), "BTC", 10.0, 1)])
  for path in (broken, stale, no_usdt):
    results = [run_once(path, mode, now) for mode in ("paper", "live")]
    assert results[0]["stop"] is True and results[1]["stop"] is True
    assert results[0]["reason"] == results[1]["reason"]
    assert "LIVE" in results[1]["alert"]["title"]
    assert "emir verilmedi" not in results[1]["alert"]["message"].lower()


def test_ntfy_live_alert_says_live_and_stop_request_has_no_secrets(tmp_path):
  alert = build_alert("live", "drawdown kill switch", "drawdown 40.0% reached the 36% kill switch")
  request = ntfy_request(alert, "https://ntfy.sh", "unit-test-topic")
  captured = {}

  def opener(req, timeout):
    captured["title"] = req.get_header("Title")
    captured["body"] = req.data.decode()
    captured["timeout"] = timeout

    class Response:
      def read(self):
        return b"ok"

      def __enter__(self):
        return self

      def __exit__(self, *_args):
        return False

    return Response()

  deliver_ntfy(request, opener)
  assert "LIVE" in captured["title"]
  assert "emir verilmedi" not in (captured["title"] + captured["body"]).lower()
  assert KEY not in captured["body"]
  assert captured["timeout"] == 10

  sock_path = tmp_path / "docker.sock"
  received = []

  def serve():
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(sock_path))
    server.listen(1)
    server.settimeout(5)
    connection, _addr = server.accept()
    data = b""
    while b"\r\n\r\n" not in data:
      data += connection.recv(1024)
    received.append(data)
    connection.sendall(b"HTTP/1.0 204 No Content\r\nContent-Length: 0\r\n\r\n")
    connection.close()
    server.close()

  thread = threading.Thread(target=serve)
  thread.start()
  for _ in range(50):
    if sock_path.exists():
      break
    threading.Event().wait(0.02)
  status = request_container_stop("nfi-b60", str(sock_path))
  thread.join(5)
  assert status.startswith("HTTP/1.0 204")
  payload = received[0]
  assert b"POST /containers/nfi-b60/stop " in payload
  assert b"Content-Length: 0" in payload
  assert KEY.encode() not in payload
  assert b"0.0.0.0" not in payload


def test_ddguard_once_alerts_both_modes_without_reading_keys(tmp_path):
  db = tmp_path / "nfi-b60.sqlite"
  write_wallet(db, [(day(30), "USDT", 100.0, 1), (day(4), "USDT", 50.0, 1)])
  notify = tmp_path / "notify.json"
  notify.write_text(json.dumps({"server": "https://ntfy.sh", "topic": ""}) + "\n", encoding="utf-8")
  for mode in ("paper", "live"):
    mode_file = tmp_path / f"{mode}.mode"
    mode_file.write_text(mode + "\n", encoding="utf-8")
    sock_path = tmp_path / f"{mode}.sock"
    received = []

    def serve(path=sock_path, bucket=received):
      server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
      server.bind(str(path))
      server.listen(1)
      server.settimeout(5)
      connection, _addr = server.accept()
      data = b""
      while b"\r\n\r\n" not in data:
        data += connection.recv(1024)
      bucket.append(data)
      connection.sendall(b"HTTP/1.0 204 No Content\r\nContent-Length: 0\r\n\r\n")
      connection.close()
      server.close()

    thread = threading.Thread(target=serve)
    thread.start()
    for _ in range(50):
      if sock_path.exists():
        break
      threading.Event().wait(0.02)
    env = {
      "PATH": os.environ.get("PATH", ""),
      "HOME": os.environ.get("HOME", ""),
      "BINANCE_KEY": KEY,
      "B60_DB": str(db),
      "B60_MODE_FILE": str(mode_file),
      "B60_NOTIFY_FILE": str(notify),
      "B60_CONTAINER": "nfi-b60",
      "B60_DOCKER_SOCK": str(sock_path),
    }
    result = subprocess.run(
      [sys.executable, str(DDGUARD), "--once"],
      env=env,
      capture_output=True,
      text=True,
      check=False,
    )
    thread.join(5)
    assert result.returncode == 0, result.stderr
    assert KEY not in result.stdout + result.stderr
    assert f"NFIB60 {mode.upper()}" in result.stdout
    assert "emir verilmedi" not in (result.stdout + result.stderr).lower()
    assert b"POST /containers/nfi-b60/stop " in received[0]
    assert KEY.encode() not in received[0]
