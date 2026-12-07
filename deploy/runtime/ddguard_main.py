"""One ddguard process for paper and live. It does not read config.json."""

import json
import os
import sys
import time
from datetime import datetime
from datetime import timezone
from pathlib import Path

import b60runtime


def _require(name: str) -> str:
  value = os.environ.get(name, "")
  if not value:
    raise SystemExit(f"missing {name}")
  return value


def _alert_and_stop(outcome: dict, notify: dict, container: str, sock_path: str) -> None:
  alert = outcome["alert"]
  print(alert["title"], flush=True)
  print(alert["message"], flush=True)
  request = b60runtime.ntfy_request(alert, notify.get("server", ""), notify.get("topic", ""))
  if request is not None:
    b60runtime.deliver_ntfy(request)
  b60runtime.request_container_stop(container, sock_path)


def main(argv: list[str] | None = None) -> int:
  args = list(sys.argv if argv is None else argv)
  once = "--once" in args
  mode = Path(_require("B60_MODE_FILE")).read_text(encoding="utf-8").strip()
  db_path = Path(_require("B60_DB"))
  notify = json.loads(Path(_require("B60_NOTIFY_FILE")).read_text(encoding="utf-8"))
  container = _require("B60_CONTAINER")
  sock_path = _require("B60_DOCKER_SOCK")
  while True:
    outcome = b60runtime.run_once(db_path, mode, datetime.now(timezone.utc))
    if outcome["stop"]:
      _alert_and_stop(outcome, notify, container, sock_path)
    if once:
      return 0
    time.sleep(300)


if __name__ == "__main__":
  raise SystemExit(main())
