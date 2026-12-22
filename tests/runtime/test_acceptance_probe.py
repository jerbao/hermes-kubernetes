"""The terminal acceptance probe resolves the data folder: ~/.nyra, else ~/.hermes, else ~/.nyra."""

import ast
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[2] / "hermes_kubernetes/runtime/acceptance.py"


def probe_snippet():
    for node in ast.walk(ast.parse(SOURCE.read_text())):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if "hermes-agent/.git" in node.value:
                return node.value
    raise AssertionError("probe snippet not found")


def passes(home):
    return (
        subprocess.run(
            [sys.executable, "-c", probe_snippet()],
            env={"HOME": str(home)},
            capture_output=True,
        ).returncode
        == 0
    )


def make_home(root, *dirs):
    home = Path(root)
    for item in dirs:
        (home / item).mkdir(parents=True)
    (home / ".hermes-workspace-id").write_text("id")
    return home


class AcceptanceProbeTests(unittest.TestCase):
    def test_nyra_checkout_passes(self):
        with tempfile.TemporaryDirectory() as t:
            self.assertTrue(passes(make_home(t, ".nyra/hermes-agent/.git")))

    def test_legacy_hermes_checkout_passes(self):
        with tempfile.TemporaryDirectory() as t:
            self.assertTrue(passes(make_home(t, ".hermes/hermes-agent/.git")))

    def test_nyra_wins_when_git_is_only_under_hermes(self):
        with tempfile.TemporaryDirectory() as t:
            home = make_home(t, ".nyra", ".hermes/hermes-agent/.git")
            self.assertFalse(passes(home))

    def test_empty_home_fails_without_checkout(self):
        with tempfile.TemporaryDirectory() as t:
            self.assertFalse(passes(make_home(t)))


if __name__ == "__main__":
    unittest.main()
