"""A git commit rewrites no file content, so it is not a code change; a revert or an edit is."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from aegis.gates import verify
from .test_gates import git_baseline
from .test_plugin import StaleTestClaim

GIT = ["git", "-c", "safe.directory=*", "-c", "user.email=t@t", "-c", "user.name=t"]


class SnapshotTrack(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.r = str(Path(t.name).resolve())
        (Path(self.r) / "a.py").write_text("x=1\n")
        git_baseline(self.r)
        self.a = Path(self.r) / "a.py"

    def git(self, *args):
        subprocess.run(GIT + ["-C", self.r, *args], check=True, capture_output=True)

    def moved(self, before):
        return [Path(p).name for p in verify.changed(before, verify.snapshot(self.r, track=before))]

    def test_commit_of_a_modified_file_is_no_change(self):
        self.a.write_text("x=12\n")
        before = verify.snapshot(self.r)
        self.git("commit", "-qam", "c")
        self.assertEqual(self.moved(before), [])

    def test_revert_of_a_modified_file_is_a_change(self):
        self.a.write_text("x=13\n")
        before = verify.snapshot(self.r)
        self.git("checkout", "-q", "--", "a.py")
        self.assertEqual(self.moved(before), ["a.py"])

    def test_edit_of_a_modified_file_is_a_change(self):
        self.a.write_text("x=14\n")
        before = verify.snapshot(self.r)
        self.a.write_text("x=15\n")
        self.assertEqual(self.moved(before), ["a.py"])


if __name__ == "__main__":
    unittest.main()
