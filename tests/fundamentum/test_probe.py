"""fundamentum.probe._snapshot: which changed source files of a repo it fingerprints."""

import os
import subprocess
import tempfile
import unittest

from fundamentum import probe


def git(root, *args):
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run(["git", "-C", root, *args], check=True, capture_output=True, env=env)


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(self.enterContext(tempfile.TemporaryDirectory()))
        git(self.root, "init", "-q", "-b", "main")
        git(
            self.root,
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "init",
        )

    def snapshot(self):
        return probe._snapshot(self.root, {".py"}, set(), [], 100, 10000)

    def write(self, name):
        path = os.path.join(self.root, name)
        with open(path, "w") as f:
            f.write("x = 1\n")
        return path

    def test_staged_new_file_is_in_the_snapshot(self):
        path = self.write("staged.py")
        git(self.root, "add", "staged.py")
        self.assertIn(path, self.snapshot())

    def test_untracked_file_is_in_the_snapshot(self):
        path = self.write("loose.py")
        self.assertIn(path, self.snapshot())


if __name__ == "__main__":
    unittest.main()
