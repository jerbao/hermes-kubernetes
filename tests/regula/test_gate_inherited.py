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
import json, re, sys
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
        data = gate._remote(self.run_gate, found, "pr", "gh pr create --fill")
        added = data["inherited"]["added"]
        self.assertEqual(added, [mark])

    def cross_fork(self, head):
        gh = Path(self.env["PATH"].split(":")[0]) / "gh"
        log = gh.with_name("gh.log")
        log.unlink(missing_ok=True)
        gh.write_text(FORK_GH.replace("LOG_PATH", str(log)))
        if not (self.root / "a.txt").exists():
            self.commit({"a.txt": "a\n"})
        found = project.Project(str(self.root), ".nyra", {}, False)
        data = gate._remote(self.run_gate, found, "pr", f"gh pr create --fill --head {head}")
        return data, log.read_text() if log.exists() else ""

    def test_renamed_fork_is_found_among_the_owner_forks(self):
        for head, who in (("alice:feat", "alice"), ("ALICE:feat", "ALICE")):
            with self.subTest(head):
                data, log = self.cross_fork(head)
                self.assertNotIn("error", data)
                self.assertIn(f"forks of {who}\n", log)
                self.assertIn("o=alice n=renamed-fork", log)

    def test_head_owned_by_the_base_owner_reads_the_base_repo_and_skips_forks(self):
        data, log = self.cross_fork("ACME:feat")
        self.assertNotIn("error", data)
        self.assertNotIn("forks", log)
        self.assertIn("graphql o={owner} n={repo}", log)

    def test_head_owner_without_a_fork_of_this_repo_is_an_error(self):
        data, log = self.cross_fork("bob:feat")
        self.assertEqual(data["error"], "no fork of this repo owned by bob")
        self.assertNotIn("graphql o=", log)


FORK_GH = f"""#!{sys.executable}
import json, re, sys
argv = sys.argv[1:]
log = open("LOG_PATH", "a")
flags = dict(t.split("=", 1) for t in argv if t[:2] in ("o=", "n=", "w="))
q = next((t for t in argv if t.startswith("query=")), "")
if argv == ["api", "repos/{{owner}}/{{repo}}", "--jq", ".full_name"]:
    print("Acme/Widget")
elif "repositoryOwner(login:$w)" in q and "isFork:true" in q and "--paginate" in argv:
    log.write("forks of %s\\n" % flags["w"])
    who = flags["w"].lower()
    print("other/thing\\t%s/thing" % who)
    if who == "alice":
        print("acme/WIDGET\\talice/renamed-fork")
else:
    log.write("graphql o=%s n=%s\\n" % (flags["o"], flags["n"]))
    oids = re.findall(r'c(\\d+):object', q)
    print(json.dumps({{"data": {{"repository": {{"c%s" % i: {{"status": {{"contexts": []}}}} for i in oids}}}}}}))
"""


if __name__ == "__main__":
    unittest.main()
