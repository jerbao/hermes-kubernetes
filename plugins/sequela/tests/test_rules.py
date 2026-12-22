import subprocess
import tempfile
import unittest
from pathlib import Path

from sequela import rules
from sequela.rows import Row

BANCADA = "~/mesh-worktrees/bancada"


def row(resource, role, component="c", kind="path", what="", notes="", line=1):
    return Row(resource, kind, component, role, what, notes, "couplings.md", line)


def scan(comp="c", env=(), path=(), disposable=()):
    return {
        comp: {
            "env": {n: "f.py:1" for n in env},
            "path": {n: "f.py:1" for n in path},
            "disposable": {n: "f.py:1" for n in disposable},
        }
    }


class DisposableTests(unittest.TestCase):
    gen = row(BANCADA, "generates-disposable", "sysone", what="any")

    def test_parent_cleaner_covers_child(self):
        child = row(BANCADA + "/x", "generates-disposable", "sysone", what="any")
        self.assertEqual(
            rules.disposable_needs_cleaner(
                [child, row("~/mesh-worktrees", "cleans", what="any")], {}
            ),
            [],
        )

    def test_build_output_does_not_cover_any(self):
        got = rules.disposable_needs_cleaner(
            [self.gen, row("~/mesh-worktrees", "cleans", what="build-output")], {}
        )
        self.assertEqual([v.message for v in got], [f"no cleaner for {BANCADA} (any)"])

    def test_via_env_needs_scan_to_show_the_read(self):
        clean = row(
            BANCADA,
            "cleans",
            "disk-guard",
            what="any, idle > 3 days",
            notes="via SYSONE_SCRATCH_DIRS",
        )
        self.assertEqual(
            len(rules.disposable_needs_cleaner([self.gen, clean], scan("disk-guard"))), 1
        )
        self.assertEqual(
            rules.disposable_needs_cleaner(
                [self.gen, clean], scan("disk-guard", env=["SYSONE_SCRATCH_DIRS"])
            ),
            [],
        )

    def test_unread_via(self):
        clean = row(BANCADA, "cleans", "disk-guard", notes="via SYSONE_SCRATCH_DIRS")
        got = rules.unread_via([clean], scan("disk-guard"))
        self.assertEqual(
            [v.message for v in got],
            ["disk-guard does not read SYSONE_SCRATCH_DIRS; this row cleans nothing"],
        )


class StaleUndocumentedTests(unittest.TestCase):
    def test_stale(self):
        r = row("~/.cache", "writes", "a")
        got = rules.stale([r], scan("a", path=["~/other"]))
        self.assertEqual([v.message for v in got], ["stale: a no longer uses ~/.cache"])
        self.assertEqual(rules.stale([r], scan("a", path=["~/.cache"])), [])

    def test_undocumented_shared_resource(self):
        found = {**scan("a", env=["X_Y"]), **scan("b", env=["X_Y"])}
        got = rules.undocumented([], found)
        self.assertEqual([v.message for v in got], ["undocumented: X_Y used by a, b"])
        self.assertEqual(rules.undocumented([row("X_Y", "reads", kind="env")], found), [])

    def test_undocumented_disposable(self):
        got = rules.undocumented([], scan("a", disposable=["~/.cache"]))
        self.assertEqual([v.message for v in got], ["~/.cache looks disposable: declare its role"])


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class DocumentsTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path(tempfile.mkdtemp())
        git(self.repo, "init", "-q")
        (self.repo / "src").mkdir()
        (self.repo / "src/x.py").write_text("a = 1\n")
        (self.repo / "page.md").write_text("page\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "page")
        (self.repo / "src/x.py").write_text("a = 2\n")
        git(self.repo, "commit", "-qam", "code")
        self.rows = [row("src/x.py", "documents", "page.md")]

    def test_old_page_fails(self):
        got = rules.documents(self.rows, self.repo)
        self.assertEqual(len(got), 1)
        self.assertIn("page.md is stale: src/x.py changed in", got[0].message)

    def test_updated_page_passes(self):
        (self.repo / "page.md").write_text("page 2\n")
        git(self.repo, "commit", "-qam", "page again")
        self.assertEqual(rules.documents(self.rows, self.repo), [])

    def test_reviewed_newer_commit_passes(self):
        (self.repo / "page.md").write_text(
            f"reviewed: {git(self.repo, 'rev-parse', 'HEAD')}\npage\n"
        )
        self.assertEqual(rules.documents(self.rows, self.repo), [])


class SizeTests(unittest.TestCase):
    def test_index_over_2000_fails_and_other_page_passes(self):
        repo = Path(tempfile.mkdtemp())
        (repo / "docs").mkdir()
        (repo / "docs/index.md").write_text("word " * 2500)
        (repo / "docs/other.md").write_text("word " * 2500)
        got = rules.size(repo)
        self.assertEqual([v.file for v in got], ["docs/index.md"])
        self.assertIn("cap 2000", got[0].message)


if __name__ == "__main__":
    unittest.main()
