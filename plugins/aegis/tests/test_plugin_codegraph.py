"""CodeGraph on a root without an index is not evidence: "isn't indexed" brings no code.

The CodeGraph MCP server answers a project without an index with SUCCESS text
("The project at <path> isn't indexed with codegraph ...") and Hermes marks that call
with status "ok". Before the fix the adapter treated this as "the agent looked at the repo"
and released the edit gate without a single line of code having been read.
"""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
import aegis as plugin  # noqa: E402
from aegis.gates import evidence  # noqa: E402
from .test_plugin import Env  # noqa: E402

# The real CodeGraph response (codegraph 1.6.0, mcp/tools.js) for a root without an index:
# it comes as success text (no isError), so Hermes delivers status "ok".
UNINDEXED = (
    "The project at {path} isn't indexed with codegraph (no .codegraph/ directory found "
    "walking up from it), so codegraph cannot query it. Use your built-in tools "
    "(Read/Grep/Glob) for that codebase instead, and don't call codegraph for it again "
    "this session. Indexing is the user's decision — they can run 'codegraph init' in "
    "that project to enable it."
)

# A response with code: then the evidence counts.
EXPLORED = "**Exploration: m** Found 3 symbols\nm.py:1\tdef m():\n"


class CodeGraphUnindexedEvidence(Env):
    """The CodeGraph response decides whether the root counts as seen."""

    def setUp(self):
        super().setUp()
        self.mode(gates="on", verify="on")
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)

    def explore(self, result):
        """The CodeGraph call that Hermes marks with status "ok"."""
        plugin.post_tool_call(
            "mcp__codegraph__codegraph_explore",
            {"projectPath": str(self.repo), "query": "m"},
            "s",
            "t",
            "ok",
            result=result,
        )

    def covered(self):
        return evidence.covers(evidence.seen("s", "t"), "codegraph", str(self.repo / "m.py"))

    def test_an_unindexed_answer_is_not_evidence(self):
        # Covers: CodeGraph answered "isn't indexed" (status "ok", no code read).
        # Breaks: the gate releasing the edit of a file nobody read.
        (self.repo / ".codegraph").mkdir()
        self.explore(json.dumps({"result": UNINDEXED.format(path=self.repo)}))
        self.assertFalse(self.covered())
        self.assertEqual(self.edit()["action"], "block")

    def test_a_real_answer_is_evidence(self):
        # Covers: the same call with code in the result still counts as evidence.
        # Breaks: the fix swallowing every CodeGraph response (the gate never opens).
        (self.repo / ".codegraph").mkdir()
        self.explore(json.dumps({"result": EXPLORED}))
        self.assertTrue(self.covered())
        self.assertIsNone(self.edit())

    def test_a_search_counts_whatever_the_result_says(self):
        # Covers: the search path (repo without .codegraph/) still counts, whatever the result is.
        # Breaks: the "isn't indexed" check leaking into the search path.
        for result in (
            None,
            json.dumps({"result": "m.py:1\tdef m():\n"}),
            json.dumps({"result": UNINDEXED.format(path=self.repo)}),
        ):
            with self.subTest(result=result):
                evidence.forget_all()
                plugin.post_tool_call(
                    "search_files",
                    {"path": str(self.repo), "pattern": "x"},
                    "s",
                    "t",
                    "ok",
                    result=result,
                )
                self.assertTrue(self.covered())
                self.assertIsNone(self.edit())

    def test_read_file_on_unindexed_repo_is_evidence(self):
        # Covers: reading a file with read_file in a repo without .codegraph/ covers the repo for editing
        evidence.forget_all()
        plugin.post_tool_call(
            "read_file", {"path": str(self.repo / "m.py")}, "s", "t", "ok", result="x = 1\n"
        )
        self.assertTrue(self.covered())
        self.assertIsNone(self.edit())


if __name__ == "__main__":
    unittest.main()
