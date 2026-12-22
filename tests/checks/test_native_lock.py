"""The native-lock remote command resolves the data folder on the terminal itself."""

import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hermes_kubernetes.checks import native_lock


def resolved_command(home):
    """Run the remote ``sh -c`` string with python3 replaced by echo; return what it prints."""
    argv = [
        "native_lock",
        "--terminal", "host", "--terminal-user", "u", "--terminal-home", str(home),
        "--identity", "id", "--known-hosts", "kh", "--output", str(Path(home).parent / "out.json"),
    ]  # fmt: skip
    seen = {}

    def run(command, **kwargs):
        seen["command"] = command
        return subprocess.CompletedProcess(command, 0)

    with (
        mock.patch.object(sys, "argv", argv),
        mock.patch.object(native_lock.subprocess, "run", run),
        mock.patch.object(Path, "read_text", return_value=""),
    ):
        native_lock.main()
    remote = shlex.split(seen["command"][-1])
    script = remote[remote.index("-c") + 1]
    assert "exec python3 " in script
    out = subprocess.run(
        ["sh", "-c", script.replace("exec python3 ", "exec echo ")],
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


class NativeLockRemoteCommandTests(unittest.TestCase):
    def check(self, name, dirs, expected):
        with tempfile.TemporaryDirectory() as t:
            home = Path(t) / name
            home.mkdir()
            for item in dirs:
                (home / item).mkdir()
            tail = "hermes_kubernetes/operations/client.py task native-lock --timeout 540"
            self.assertEqual(resolved_command(home), f"{home}/{expected}/{tail}")

    def test_empty_home_uses_nyra(self):
        self.check("h", [], ".nyra")

    def test_only_hermes_uses_hermes(self):
        self.check("h", [".hermes"], ".hermes")

    def test_both_prefers_nyra(self):
        self.check("h", [".nyra", ".hermes"], ".nyra")

    def test_home_with_space_and_quote(self):
        self.check("a b'c", [".hermes"], ".hermes")
        self.check("a b'c", [".nyra", ".hermes"], ".nyra")


if __name__ == "__main__":
    unittest.main()
