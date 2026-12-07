"""FORK.md is the day-to-day workflow note for this fork."""

from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
FORK = REPO_ROOT / "FORK.md"

NATIVE_ONLY_ON_MAIN = (
  "NostalgiaForInfinityX8Native.py",
  "user_data/strategies/NostalgiaForInfinityX8Native.py",
  "configs/exampleconfig-binance-futures-native.json",
  "tests/unit/test_NFIX8_native_hard_stop.py",
  "FORK.md",
)


def test_fork_doc_covers_workflow_and_native_only_paths():
  text = FORK.read_text(encoding="utf-8")
  assert "iterativv/NostalgiaForInfinity" in text
  assert "werim/NativeNostalgiaForInfinity" in text
  assert "Do not push commits onto `main`" in text
  assert "git merge upstream/main" in text
  assert "git rebase origin/main" in text
  assert "Do not rebase published `main`" in text
  assert "There is no `upstream` remote until you add one" in text
  assert "protected` is false" in text
  for path in NATIVE_ONLY_ON_MAIN:
    assert path in text
    assert (REPO_ROOT / path).exists()
  assert "deploy/" in text
  assert "configs/exampleconfig-binance-futures-b60.json" in text
  assert "NostalgiaForInfinityX8Native` subclasses X8" in text
  assert "Require a pull request before merging" in text
  assert "Sencer or a designated Audit reviewer" in text
