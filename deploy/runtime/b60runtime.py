"""Prepare one B60 config for paper or live, and evaluate the shared kill switch.

Paper and live copy configs/exampleconfig-binance-futures-b60.json. The copies
differ by dry_run and the exchange key and secret. This module does not start
Freqtrade and does not log secret values.
"""

import copy
import json
import os
import re
import socket
import sqlite3
import sys
import urllib.parse
import urllib.request
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path


RUNTIME_DIR = Path(__file__).resolve().parent
REPO_ROOT = RUNTIME_DIR.parents[1]
DEFAULT_BASE = REPO_ROOT / "configs" / "exampleconfig-binance-futures-b60.json"
DEFAULT_SECRETS = RUNTIME_DIR / "secrets.env"
DEFAULT_OUT = RUNTIME_DIR / "generated"

LIVE_CONFIRM_VALUE = "I_UNDERSTAND_REAL_FUNDS"
DRAWDOWN_STOP = 0.36
STALE_AFTER = timedelta(hours=36)
CONTAINER_NAME = "nfi-b60"
CONTAINER_LISTEN_PORT = 8080
PAPER_DISCLAIMER = "emir verilmedi"
SECRET_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
CONTAINER_NAME_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
EXCHANGE_SECRET_FIELDS = ("key", "secret", "password", "privateKey", "walletAddress")
UI_SECRET_FIELDS = ("FREQUI_USERNAME", "FREQUI_PASSWORD", "FREQUI_JWT_SECRET")


class StartupRefused(Exception):
  """Prepare refused to write a config. The message has no secret values."""


class KillSwitchError(Exception):
  """Wallet history cannot be trusted. reason is safe to alert."""

  def __init__(self, reason: str) -> None:
    super().__init__(reason)
    self.reason = reason


def load_jsonc(path: Path) -> dict:
  """Load a JSON file whose comments are whole lines starting with //."""
  kept = []
  for line in path.read_text(encoding="utf-8").splitlines():
    if line.lstrip().startswith("//"):
      continue
    kept.append(line)
  data = json.loads("\n".join(kept))
  if not isinstance(data, dict):
    raise StartupRefused("base config must be a JSON object")
  return data


def load_secrets(path: Path) -> dict[str, str]:
  values: dict[str, str] = {}
  for raw in path.read_text(encoding="utf-8").splitlines():
    line = raw.strip()
    if not line or line.startswith("#"):
      continue
    if line.startswith("export "):
      line = line[len("export ") :].strip()
    if "=" not in line:
      raise StartupRefused("secrets file has a line without a value separator")
    name, value = line.split("=", 1)
    name = name.strip()
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
      value = value[1:-1]
    if not SECRET_NAME.fullmatch(name):
      raise StartupRefused("secrets file has an invalid name")
    values[name] = value
  return values


def _nonempty(value: object) -> bool:
  return isinstance(value, str) and value.strip() != ""


def resolve_mode(env: dict) -> str:
  mode = env.get("MODE", "paper")
  if mode not in ("paper", "live"):
    raise StartupRefused("MODE must be paper or live")
  return mode


def resolve_ui(env: dict) -> str:
  ui = env.get("UI", "off")
  if ui not in ("on", "off"):
    raise StartupRefused("UI must be on or off")
  return ui


def resolve_port(env: dict) -> int:
  raw = env.get("FREQUI_PORT", "8080")
  if not isinstance(raw, str) or not raw.isdigit():
    raise StartupRefused("FREQUI_PORT must be an integer from 1 to 65535")
  port = int(raw)
  if port < 1 or port > 65535:
    raise StartupRefused("FREQUI_PORT must be an integer from 1 to 65535")
  return port


def host_port_binding(port: int) -> str:
  """Host publish for FreqUI. Always loopback, always container port 8080."""
  binding = f"127.0.0.1:{port}:{CONTAINER_LISTEN_PORT}"
  if not binding.startswith("127.0.0.1:") or "0.0.0.0" in binding:
    raise StartupRefused("refusing a port bind that is not loopback")
  return binding


def render_ui_compose(port: int) -> str:
  binding = host_port_binding(port)
  return "services:\n  freqtrade:\n    ports:\n" + f'      - "{binding}"\n'


def _reject_committed_exchange_secrets(base: dict) -> None:
  exchange = base.get("exchange")
  if not isinstance(exchange, dict):
    raise StartupRefused("base config has no exchange object")
  for field in EXCHANGE_SECRET_FIELDS:
    if _nonempty(exchange.get(field, "")):
      raise StartupRefused("base config contains an exchange credential; refusing to start")


def _field_from_sources(env: dict, file_values: dict, name: str) -> str:
  from_env = env.get(name, "")
  from_file = file_values.get(name, "")
  env_set = _nonempty(from_env)
  file_set = _nonempty(from_file)
  if env_set and file_set and str(from_env).strip() != str(from_file).strip():
    raise StartupRefused(f"{name} is set in both the environment and the secrets file and they differ")
  if env_set:
    return str(from_env).strip()
  if file_set:
    return str(from_file).strip()
  return ""


def resolve_exchange_keys(env: dict, file_values: dict) -> tuple[str, str]:
  key = _field_from_sources(env, file_values, "BINANCE_KEY")
  secret = _field_from_sources(env, file_values, "BINANCE_SECRET")
  return key, secret


def resolve_ui_credentials(env: dict, file_values: dict) -> dict[str, str]:
  for name in UI_SECRET_FIELDS:
    if _nonempty(env.get(name, "")):
      raise StartupRefused("FreqUI credentials must be set in the secrets file, not the environment")
  missing = [name for name in UI_SECRET_FIELDS if not _nonempty(file_values.get(name, ""))]
  if missing:
    raise StartupRefused("FreqUI requires username, password, and jwt_secret_key in the secrets file")
  return {name: file_values[name].strip() for name in UI_SECRET_FIELDS}


def build_api_server(creds: dict[str, str], port: int) -> dict:
  return {
    "enabled": True,
    "listen_ip_address": "0.0.0.0",
    "listen_port": CONTAINER_LISTEN_PORT,
    "verbosity": "error",
    "enable_openapi": False,
    "jwt_secret_key": creds["FREQUI_JWT_SECRET"],
    "CORS_origins": [f"http://localhost:{port}"],
    "username": creds["FREQUI_USERNAME"],
    "password": creds["FREQUI_PASSWORD"],
  }


def _notify_settings(env: dict, file_values: dict) -> dict:
  topic = _field_from_sources(env, file_values, "NTFY_TOPIC")
  server = _field_from_sources(env, file_values, "NTFY_SERVER") or "https://ntfy.sh"
  if topic and not server.startswith("https://"):
    raise StartupRefused("ntfy server must be https")
  return {"server": server, "topic": topic}


def public_summary(mode: str, ui: str, dry_run: bool, keys_present: bool, ui_ready: bool) -> str:
  keys = "set" if keys_present else "absent"
  frequi = "on" if ui_ready else "off"
  return f"mode={mode} dry_run={str(dry_run).lower()} ui={ui} exchange_keys={keys} frequi={frequi}"


def prepare(env: dict, base_path: Path, secrets_path: Path | None, out_dir: Path) -> dict:
  """Validate mode gates and write generated files. Does not start the bot."""
  mode = resolve_mode(env)
  ui = resolve_ui(env)
  base = load_jsonc(base_path)
  _reject_committed_exchange_secrets(base)
  file_values = load_secrets(secrets_path) if secrets_path is not None and secrets_path.is_file() else {}
  key, secret = resolve_exchange_keys(env, file_values)

  if mode == "paper":
    if key or secret:
      raise StartupRefused("paper mode refuses to start when an exchange key or secret is set")
    dry_run = True
    key = ""
    secret = ""
  else:
    if env.get("LIVE_CONFIRM") != LIVE_CONFIRM_VALUE:
      raise StartupRefused("live mode requires LIVE_CONFIRM=I_UNDERSTAND_REAL_FUNDS")
    if not key or not secret:
      raise StartupRefused("live mode requires an exchange key and secret from the environment or the secrets file")
    dry_run = False

  config = copy.deepcopy(base)
  config["dry_run"] = dry_run
  exchange = config["exchange"]
  exchange["key"] = key
  exchange["secret"] = secret
  config.pop("api_server", None)

  overlay = None
  ui_ready = False
  if ui == "on":
    port = resolve_port(env)
    creds = resolve_ui_credentials(env, file_values)
    config["api_server"] = build_api_server(creds, port)
    overlay = render_ui_compose(port)
    ui_ready = True

  notify = _notify_settings(env, file_values)
  summary = public_summary(mode, ui, dry_run, bool(key), ui_ready)
  for hidden in (key, secret):
    if hidden and hidden in summary:
      raise StartupRefused("refusing to log a secret")

  out_dir.mkdir(parents=True, exist_ok=True)
  config_path = out_dir / "config.json"
  config_path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
  config_path.chmod(0o600)
  (out_dir / "mode").write_text(mode + "\n", encoding="utf-8")
  notify_path = out_dir / "notify.json"
  notify_path.write_text(json.dumps(notify) + "\n", encoding="utf-8")
  notify_path.chmod(0o600)
  overlay_path = out_dir / "docker-compose.ui.yml"
  if overlay is None:
    if overlay_path.exists():
      overlay_path.unlink()
  else:
    overlay_path.write_text(overlay, encoding="utf-8")

  return {
    "mode": mode,
    "ui": ui,
    "config": config,
    "compose_overlay": overlay,
    "summary": summary,
    "out_dir": out_dir,
  }


def build_alert(mode: str, event: str, detail: str) -> dict[str, str]:
  if mode not in ("paper", "live"):
    raise StartupRefused("alert mode must be paper or live")
  label = "LIVE" if mode == "live" else "PAPER"
  title = f"NFIB60 {label} {event}"
  if mode == "live" and "live" not in title.lower():
    raise StartupRefused("live alert must say LIVE")
  if mode == "live" and PAPER_DISCLAIMER in f"{title}\n{detail}".lower():
    raise StartupRefused("live alert must not use the paper disclaimer")
  return {"title": title, "message": detail}


def ntfy_request(alert: dict[str, str], server: str, topic: str) -> dict | None:
  if not topic:
    return None
  if not server.startswith("https://"):
    raise StartupRefused("ntfy server must be https")
  quoted = urllib.parse.quote(topic)
  return {
    "url": server.rstrip("/") + "/" + quoted,
    "headers": {"Title": alert["title"], "Content-Type": "text/plain; charset=utf-8"},
    "body": alert["message"],
  }


def deliver_ntfy(request: dict, opener=urllib.request.urlopen) -> None:
  req = urllib.request.Request(
    request["url"],
    data=request["body"].encode("utf-8"),
    headers=request["headers"],
    method="POST",
  )
  with opener(req, timeout=10) as response:
    response.read()


def drawdown_from_peak(values: list[float]) -> float:
  if not values:
    return 0.0
  peak = values[0]
  worst = 0.0
  for value in values:
    if value < 0:
      raise KillSwitchError("equity is negative")
    peak = max(peak, value)
    if peak == 0:
      continue
    worst = max(worst, (peak - value) / peak)
  return worst


def _parse_timestamp(value: object) -> datetime:
  if not isinstance(value, str) or not value.strip():
    raise KillSwitchError("wallet history has an unreadable timestamp")
  text = value.strip().replace(" ", "T")
  try:
    parsed = datetime.fromisoformat(text)
  except ValueError as exc:
    raise KillSwitchError("wallet history has an unreadable timestamp") from exc
  if parsed.tzinfo is None:
    parsed = parsed.replace(tzinfo=timezone.utc)
  return parsed.astimezone(timezone.utc)


def read_daily_equity(db_path: Path) -> list[tuple[datetime, float]]:
  """Sum bot-managed total_quote per UTC day. Fail closed on a bad row."""
  try:
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
  except sqlite3.Error as exc:
    raise KillSwitchError("wallet database is unreadable") from exc
  try:
    try:
      rows = connection.execute("SELECT timestamp, currency, total_quote, bot_managed FROM wallet_history").fetchall()
    except sqlite3.OperationalError as exc:
      if "no such table" in str(exc):
        return []
      raise KillSwitchError("wallet database is unreadable") from exc
  finally:
    connection.close()

  managed = []
  for timestamp, currency, total_quote, bot_managed in rows:
    if bot_managed in (0, "0", False, None):
      continue
    if total_quote is None:
      raise KillSwitchError("wallet history has a row without total_quote")
    managed.append((_parse_timestamp(timestamp), str(currency), float(total_quote)))

  by_day: dict[datetime, list[tuple[datetime, str, float]]] = {}
  for timestamp, currency, total_quote in managed:
    day = timestamp.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    by_day.setdefault(day, []).append((timestamp, currency, total_quote))

  series = []
  for day in sorted(by_day):
    entries = by_day[day]
    if not any(currency == "USDT" for _timestamp, currency, _total in entries):
      raise KillSwitchError("wallet history has a day without a USDT row")
    latest = max(timestamp for timestamp, _currency, _total in entries)
    total = sum(value for _timestamp, _currency, value in entries)
    series.append((latest, total))
  return series


def run_once(db_path: Path, mode: str, now: datetime) -> dict:
  """One kill-switch check. The stop decision does not depend on mode."""
  if mode not in ("paper", "live"):
    raise StartupRefused("alert mode must be paper or live")
  if now.tzinfo is None:
    now = now.replace(tzinfo=timezone.utc)

  if not db_path.is_file():
    return {"stop": False, "reason": "waiting for database", "alert": None, "drawdown": None}

  try:
    series = read_daily_equity(db_path)
  except KillSwitchError as exc:
    return _stopping(mode, exc.reason, None)

  if not series:
    return {"stop": False, "reason": "waiting for first wallet point", "alert": None, "drawdown": None}

  latest = series[-1][0]
  if now - latest > STALE_AFTER:
    return _stopping(mode, "wallet history is stale", None)

  drawdown = drawdown_from_peak([value for _day, value in series])
  if drawdown >= DRAWDOWN_STOP:
    percent = f"{drawdown:.1%}"
    return _stopping(mode, f"drawdown {percent} reached the 36% kill switch", drawdown)
  return {"stop": False, "reason": "within limit", "alert": None, "drawdown": drawdown}


def _stopping(mode: str, reason: str, drawdown: float | None) -> dict:
  return {
    "stop": True,
    "reason": reason,
    "alert": build_alert(mode, "drawdown kill switch", reason),
    "drawdown": drawdown,
  }


def request_container_stop(name: str, sock_path: str) -> str:
  """POST an empty stop request. Returns the HTTP status line. Sends no config."""
  if not CONTAINER_NAME_OK.fullmatch(name):
    raise StartupRefused("refusing to stop a container with an unexpected name")
  path = f"/containers/{urllib.request.quote(name)}/stop"
  payload = f"POST {path} HTTP/1.0\r\nHost: localhost\r\nConnection: close\r\nContent-Length: 0\r\n\r\n"
  client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
  try:
    client.settimeout(5)
    client.connect(sock_path)
    client.sendall(payload.encode("ascii"))
    chunks = []
    while True:
      piece = client.recv(256)
      if not piece:
        break
      chunks.append(piece)
      if b"\r\n" in b"".join(chunks):
        break
  finally:
    client.close()
  status = b"".join(chunks).decode("iso-8859-1", errors="replace").split("\r\n", 1)[0]
  if not status:
    raise StartupRefused("container stop request got no status line")
  return status


def prepare_from_environ(env: dict | None = None) -> dict:
  source = os.environ if env is None else env
  base = Path(source.get("B60_BASE", str(DEFAULT_BASE)))
  secrets = Path(source.get("B60_SECRETS", str(DEFAULT_SECRETS)))
  out = Path(source.get("B60_OUT", str(DEFAULT_OUT)))
  return prepare(source, base, secrets, out)


def main(argv: list[str] | None = None, env: dict | None = None) -> int:
  args = list(sys.argv if argv is None else argv)
  if args[1:] != ["prepare"]:
    raise SystemExit("usage: b60runtime.py prepare")
  try:
    prepared = prepare_from_environ(env)
  except StartupRefused as exc:
    print(f"refusing to start: {exc}", flush=True)
    return 2
  print(prepared["summary"], flush=True)
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
