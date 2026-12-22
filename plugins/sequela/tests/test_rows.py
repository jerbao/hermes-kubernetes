import tempfile
import unittest
from pathlib import Path

from sequela import rows

HEADER = "| resource | kind | component | role | what | notes |\n|---|---|---|---|---|---|\n"


def write(text: str) -> Path:
    d = Path(tempfile.mkdtemp())
    p = d / "couplings.md"
    p.write_text(text)
    return p


class ParseTests(unittest.TestCase):
    def test_valid_table(self):
        p = write(
            HEADER
            + "| `~/mesh-worktrees/bancada` | path | sysone | generates-disposable | any | n |\n"
            "| FOO_BAR | env | x | reads | | |\n"
        )
        got, bad = rows.parse(p, "c.md")
        self.assertEqual(bad, [])
        self.assertEqual(
            [(r.resource, r.kind, r.component, r.role, r.what, r.line) for r in got],
            [
                ("~/mesh-worktrees/bancada", "path", "sysone", "generates-disposable", "any", 3),
                ("FOO_BAR", "env", "x", "reads", "", 4),
            ],
        )

    def test_unknown_role(self):
        _, bad = rows.parse(write(HEADER + "| FOO_BAR | env | x | frobnicates | | |\n"), "c.md")
        self.assertEqual([(v.line, v.message) for v in bad], [(3, "unknown role 'frobnicates'")])

    def test_five_columns(self):
        got, bad = rows.parse(write(HEADER + "| FOO_BAR | env | x | reads | |\n"), "c.md")
        self.assertEqual(got, [])
        self.assertEqual([v.message for v in bad], ["5 columns, expected 6"])

    def test_header_only(self):
        self.assertEqual(rows.parse(write(HEADER)), ([], []))

    def test_missing_file(self):
        self.assertEqual(rows.parse(Path("/nonexistent/couplings.md")), ([], []))


class LessonsTests(unittest.TestCase):
    def test_source_line_lists_each_path(self):
        p = write("# Lessons\nsource: plugins/a/x.py, `plugins/b/y.py:10`\n")
        got = rows.lessons(p, "docs/lessons.md")
        self.assertEqual(
            [(r.resource, r.component, r.role, r.line) for r in got],
            [
                ("plugins/a/x.py", "docs/lessons.md", "documents", 2),
                ("plugins/b/y.py", "docs/lessons.md", "documents", 2),
            ],
        )


if __name__ == "__main__":
    unittest.main()
