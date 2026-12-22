"""The remote probe request travels over stdin, so 1000+ modified files neither grow argv nor lose the snapshot."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from aegis.fundamentum import terminal as workspace
from aegis.gates import verify
from .test_gates import git_baseline

GIT = ["git", "-c", "safe.directory=*", "-c", "user.email=t@t", "-c", "user.name=t"]
FILES = 2000


class RemoteStdin(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.r = Path(t.name).resolve()
        for i in range(FILES):
            (self.r / f"f{i}.py").write_text("x=1\n")
        git_baseline(self.r)
        for i in range(FILES):
            (self.r / f"f{i}.py").write_text("x=2\n")
        self.commands, self.stdins = [], []

        def run(command, timeout, stdin=None):
            self.commands.append(command)
            self.stdins.append(stdin)
            done = subprocess.run(
                ["bash", "-c", command],
                capture_output=True,
                text=True,
                timeout=timeout,
                input=stdin,
            )
            return done.returncode, done.stdout

        self.ws = workspace.RemoteWorkspace(str(self.r), run)

    def names(self, before):
        return [
            Path(p).name
            for p in verify.changed(before, verify.snapshot(str(self.r), self.ws, track=before))
        ]

    def test_1000_modified_files_snapshot_edit_and_commit(self):
        before = verify.snapshot(str(self.r), self.ws)
        self.assertIsNotNone(before)
        self.assertGreaterEqual(len(before), 1000)
        (self.r / "f0.py").write_text("x=3\n")
        self.assertEqual(self.names(before), ["f0.py"])
        before = verify.snapshot(str(self.r), self.ws, track=before)
        subprocess.run(
            GIT + ["-C", str(self.r), "commit", "-qam", "c"], check=True, capture_output=True
        )
        self.assertEqual(self.names(before), [])

    def test_the_command_does_not_grow_with_the_request(self):
        verify.snapshot(str(self.r), self.ws)
        big = {str(self.r / f"f{i}.py"): "h" for i in range(FILES)}
        verify.snapshot(str(self.r), self.ws, track=big)
        self.assertEqual(len(self.commands[0]), len(self.commands[1]))
        self.assertGreater(len(self.stdins[1]), len(self.stdins[0]) + 10000)


if __name__ == "__main__":
    unittest.main()
