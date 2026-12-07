"""Run the paper deploy package tests from the unit-test path CI collects."""

import unittest
from pathlib import Path


PACKAGE_TESTS = Path(__file__).resolve().parents[2] / "deploy" / "paper" / "tests"


def test_paper_package_unittests():
  suite = unittest.defaultTestLoader.discover(
    str(PACKAGE_TESTS),
    pattern="test_*.py",
    top_level_dir=str(PACKAGE_TESTS),
  )
  result = unittest.TextTestRunner(verbosity=1).run(suite)
  assert result.wasSuccessful()
