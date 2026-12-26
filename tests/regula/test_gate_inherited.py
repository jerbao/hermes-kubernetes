"""regula gate: `inherited["added"]` keeps every added MARK line of a large diff."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from plugins.regula import gate, project

FAKE_GH = f"""#!{sys.executable}
import json, re, subprocess, sys
if sys.argv[1:3] == ["pr", "view"]:
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    print(json.dumps({{"headRefOid": head, "baseRefName": "main"}}))
    sys.exit()
q = next(t for t in sys.argv[1:] if t.startswith("query="))
oids = re.findall(r'c(\\d+):object\\(oid:"([0-9a-f]{{40}})"\\)', q)
ok = [{{"context": c, "state": "SUCCESS"}} for c in ("regula/review", "regula/acceptance")]
repo = {{"c%s" % i: {{"status": {{"contexts": ok if i == "1" else []}}}} for i, _ in oids}}
print(json.dumps({{"data": {{"repository": repo}}}}))
"""


class InheritedAddedTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (base / "bin").mkdir()
        gh = base / "bin/gh"
        gh.write_text(FAKE_GH)
        gh.chmod(0o755)
        self.env = {
            **os.environ,
            "PATH": f"{base / 'bin'}:{os.environ['PATH']}",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
        }
        self.root = base / "work"
        self.root.mkdir()
        origin = base / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        self.git("init", "-q", "-b", "main")
        self.commit({"README.md": "x\n"})
        self.git("remote", "add", "origin", str(origin))
        self.git("push", "-q", "-u", "origin", "main")
        self.git("remote", "set-head", "origin", "main")
        self.git("checkout", "-q", "-b", "feat")

    def git(self, *args):
        done = subprocess.run(
            ["git", "-C", str(self.root), *args],
            check=True,
            capture_output=True,
            text=True,
            env=self.env,
        )
        return done.stdout.strip()

    def commit(self, files):
        for name, text in files.items():
            (self.root / name).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-qm", "c")

    def run_gate(self, command, timeout):
        done = subprocess.run(
            command,
            shell=True,
            cwd=self.root,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return done.returncode, done.stdout

    def test_mark_line_past_5000_added_lines_is_inherited(self):
        self.commit({"a.txt": "a\n"})
        lines = [f"line {i}" for i in range(1, 6501)]
        mark = "x = 1  # short" + "cut: no cache, measure first"
        lines[5999] = mark
        self.commit({"big.txt": "\n".join(lines) + "\n"})
        found = project.Project(str(self.root), ".nyra", {}, False)
        data = gate._remote(self.run_gate, found, "pr", "gh pr merge 5")
        added = data["inherited"]["added"]
        self.assertEqual(added, [mark])


if __name__ == "__main__":
    unittest.main()
