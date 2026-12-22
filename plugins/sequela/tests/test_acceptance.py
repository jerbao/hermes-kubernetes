"""Acceptance: the private instance repo at 1431681b ("bancada") with its real disk-guard files, before and after."""

import io
import os
import subprocess
import tarfile
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from sequela.__main__ import check, main

PERSONAL = Path(os.environ.get("SEQUELA_ACCEPTANCE_REPO", "/nonexistent"))
COMMIT = "1431681b"
FILES = [
    "customizations/default/plugins/disk-guard/__init__.py",
    "customizations/default/plugins/disk-guard/sweep.py",
]
COUPLINGS = """| resource | kind | component | role | what | notes |
|---|---|---|---|---|---|
| `~/mesh-worktrees/bancada` | path | sysone | generates-disposable | any | |
| `~/mesh-worktrees/bancada` | path | disk-guard | cleans | any, idle > 3 days | via SYSONE_SCRATCH_DIRS |
| `~/mesh-worktrees` | path | disk-guard | cleans | build-output | ROOTS |
| `~/.cache` | path | disk-guard | cleans | build-output | ROOTS |
"""
MISSING = "no cleaner for ~/mesh-worktrees/bancada (any)"


def tree(rev: str) -> Path:
    repo = Path(tempfile.mkdtemp())
    data = subprocess.run(
        ["git", "-C", str(PERSONAL), "archive", rev, *FILES], check=True, capture_output=True
    ).stdout
    tarfile.open(fileobj=io.BytesIO(data)).extractall(repo)
    (repo / "docs/architecture").mkdir(parents=True)
    (repo / "docs/architecture/couplings.md").write_text(COUPLINGS)
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    return repo


@unittest.skipUnless(
    (PERSONAL / ".git").exists(),
    "SEQUELA_ACCEPTANCE_REPO unset or not a git checkout of the private instance repo",
)
class BancadaAcceptance(unittest.TestCase):
    def run_main(self, repo):
        out = io.StringIO()
        with redirect_stdout(out):
            code = main(["check", "--repo", str(repo)])
        return code, out.getvalue()

    def test_before_fails_naming_the_missing_cleaner(self):
        repo = tree(COMMIT + "^")
        code, out = self.run_main(repo)
        self.assertEqual(code, 1)
        self.assertEqual(
            out.splitlines(),
            [
                f"docs/architecture/couplings.md:3: {MISSING}",
                "docs/architecture/couplings.md:4: disk-guard does not read SYSONE_SCRATCH_DIRS; this row cleans nothing",
            ],
        )

    def test_build_output_roots_row_does_not_cover_any(self):
        # lines 5 and 6 (build-output, ROOTS) raise nothing and do not satisfy line 3
        bad = check(tree(COMMIT + "^"))
        self.assertEqual([v.line for v in bad], [3, 4])
        self.assertEqual(bad[0].message, MISSING)

    def test_after_passes(self):
        code, out = self.run_main(tree(COMMIT))
        self.assertEqual((code, out.strip()), (0, "sequela ok"))


if __name__ == "__main__":
    unittest.main()
