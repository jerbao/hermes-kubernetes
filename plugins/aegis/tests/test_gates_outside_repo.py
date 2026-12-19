"""Gates outside a repo, the CodeGraph index root, read_file and the "isn't indexed" refusal.

Each test says what it covers and what breaks it.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
import aegis as plugin  # noqa: E402
from aegis.gates import evidence, gate  # noqa: E402
from aegis.fundamentum import probe  # noqa: E402
from .test_plugin import Env  # noqa: E402
from .test_plugin_codegraph import EXPLORED, UNINDEXED  # noqa: E402


def git_init(path):
    subprocess.run(["git", "init", "-q", str(path)], check=True)


def outside_any_repo(case):
    """A tempdir with no ancestor git repo and outside /tmp (which is scratch and would pass for another reason)."""
    for base in (os.path.expanduser("~"), "/dev/shm"):
        if not os.path.isdir(base) or gate._scratch(base):
            continue
        t = tempfile.TemporaryDirectory(dir=base, prefix=".aegis-out-")
        case.addCleanup(t.cleanup)
        d = os.path.realpath(t.name)
        if subprocess.run(["git", "-C", d, "rev-parse", "--show-toplevel"],
                          capture_output=True).returncode != 0:
            return Path(d)
    case.skipTest("no directory outside a git repo and outside scratch on this machine")


class CodegraphRoot(Env):
    def roots(self, path):
        return probe.inspect({"roots": [str(path)]})["roots"][str(path)]

    def test_a_subdirectory_of_an_indexed_repo_resolves_to_the_repo_root(self):
        # Covers: projectPath in a subdirectory; CodeGraph walks up to .codegraph/ at the repo root.
        # Breaks: requiring .codegraph/ in projectPath itself (codegraph=None, evidence lost).
        git_init(self.repo)
        (self.repo / ".codegraph").mkdir()
        sub = self.repo / "pkg" / "inner"
        sub.mkdir(parents=True)
        self.assertEqual(self.roots(sub)["codegraph"], str(self.repo))

    def test_a_nested_unindexed_repo_does_not_borrow_the_outer_index(self):
        # Covers: nested git repo without an index inside a folder with .codegraph/ -> codegraph=None.
        # Breaks: walking up without stopping at .git (the outer index does not contain the inner repo's code).
        (self.repo / ".codegraph").mkdir()
        inner = self.repo / "vendor" / "lib"
        inner.mkdir(parents=True)
        git_init(inner)
        self.assertIsNone(self.roots(inner)["codegraph"])
        self.assertEqual(self.roots(inner)["search"], str(inner))


class OutsideRepo(Env):
    def check(self, tool, args):
        return gate.check(tool, args, "s", "t")

    def outside_file(self):
        d = outside_any_repo(self)
        (d / "tool.py").write_text("x = 1\n")
        return d, d / "tool.py"

    def test_edits_of_a_py_file_outside_any_repo_pass(self):
        # Covers: write_file and patch on a .py without a git repo pass (neither CodeGraph nor search covers that).
        # Breaks: blocking every existing .py without evidence, even outside a repo.
        _, f = self.outside_file()
        for tool, args in (("write_file", {"path": str(f), "content": "y"}),
                           ("patch", {"path": str(f), "old_string": "x", "new_string": "y"})):
            with self.subTest(tool=tool):
                self.assertIsNone(plugin.pre_tool_call(tool, args, "s", "t"))

    def test_rm_of_a_py_file_outside_any_repo_passes(self):
        # Covers: `rm -f file.py` via the terminal outside a repo passes.
        # Breaks: the shell gate without the repo check in _uncovered.
        d, f = self.outside_file()
        v = self.check("terminal", {"command": f"rm -f {f}", "workdir": str(d)})
        self.assertTrue(v.allow, v)

    def test_rm_rf_of_a_dir_outside_any_repo_holding_a_repo_is_blocked(self):
        # Covers: a tree outside a repo has NO exemption: it may hold repos with tracked code.
        # Breaks: giving the "outside a repo" exemption back to trees (rm -rf would delete code unread).
        d = outside_any_repo(self)
        inner = d / "box" / "proj"
        inner.mkdir(parents=True)
        git_init(inner)
        (inner / "a.py").write_text("x = 1\n")
        subprocess.run(["git", "-C", str(inner), "add", "a.py"], check=True)
        v = self.check("terminal", {"command": f"rm -rf {d / 'box'}", "workdir": str(d)})
        self.assertFalse(v.allow)
        self.assertEqual(v.reason, "uncovered")

    def test_the_same_file_inside_a_git_repo_stays_blocked(self):
        # Covers: with a git repo and no evidence, edit and rm stay blocked (reason uncovered).
        # Breaks: the exemption turning into "allow everything" (e.g. ignoring the repos result).
        git_init(self.repo)
        f = self.repo / "m.py"
        for tool, args in (("write_file", {"path": str(f), "content": "y"}),
                           ("terminal", {"command": f"rm -f {f}", "workdir": str(self.repo)})):
            with self.subTest(tool=tool):
                v = self.check(tool, args)
                self.assertFalse(v.allow)
                self.assertEqual(v.reason, "uncovered")


class BlindTarget(Env):
    """rm -r, mv and cp whose target path cannot be resolved block even outside a repo."""

    def setUp(self):
        super().setUp()
        self.out = outside_any_repo(self)
        (self.out / "sc").mkdir()
        (self.out / "sc" / "f.txt").write_text("x")
        git_init(self.repo)
        (self.repo / "tree").mkdir()
        (self.repo / "tree" / "m.py").write_text("x = 1\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "."], check=True)
        p = mock.patch.object(gate, "disambiguate_unresolved", return_value=(True, 1.0))
        p.start()
        self.addCleanup(p.stop)

    def verdict(self, command):
        return gate.check("terminal", {"command": command, "workdir": str(self.out)}, "s", "t")

    def test_an_unresolvable_recursive_rm_mv_or_cp_blocks_outside_a_repo(self):
        P = self.repo
        for cmd in ("cd $UNSET; rm -rf tree", "cd `pwd`; rm -rf tree", f"cd {P}; cd $UNSET; rm -rf tree",
                    "rm -rf $X", 'rm -r "$(ls)"', "mv a $DEST", "cp -r a $DEST", "mv $SRC b",
                    "bash -c 'rm -rf $X'"):
            with self.subTest(cmd=cmd):
                v = self.verdict(cmd)
                self.assertFalse(v.allow)
                self.assertEqual(v.reason, "unresolved")
                self.assertIn("literal absolute path", v.message)

    def test_a_variable_cd_into_a_repo_blocks_as_uncovered(self):
        v = self.verdict(f"D={self.repo}; cd $D; rm -rf tree")
        self.assertFalse(v.allow)
        self.assertEqual(v.reason, "uncovered")

    def test_unresolved_writes_that_cannot_reach_a_tree_keep_passing_outside_a_repo(self):
        for cmd in ("rm -f $X", "echo hi > $OUT", "touch $X", "rm -rf sc", f"rm -rf {self.out / 'sc'}",
                    "cp a b", "ls $X", "ln -s a $L", "rsync -a a/ $DEST"):
            with self.subTest(cmd=cmd):
                self.assertTrue(self.verdict(cmd).allow)

    def test_blind_wins_over_codegraph_coverage_inside_a_repo(self):
        evidence.record("s", "t", "codegraph", str(self.repo))
        v = gate.check("terminal", {"command": "rm -rf $X", "workdir": str(self.repo)}, "s", "t")
        self.assertFalse(v.allow)
        self.assertEqual(v.reason, "unresolved")


class RmTreeMessage(Env):
    check = OutsideRepo.check

    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("AEGIS_SCRATCH_DIRS", None)

    def rm_rf(self, d):
        return self.check("terminal", {"command": f"rm -rf {d}", "workdir": str(d.parent)})

    def outside_tree(self):
        d = outside_any_repo(self) / "app"
        d.mkdir()
        (d / "main.py").write_text("x = 1\n")
        return d

    def test_rm_rf_outside_repo_says_so_and_does_not_point_to_codegraph(self):
        # Covers: tree outside a repo: blocked with the message "outside any git repository", without the RECIPE.
        # Breaks: _tree_message always returning RECIPE (the agent loops on a path that does not release).
        v = self.rm_rf(self.outside_tree())
        self.assertFalse(v.allow)
        self.assertEqual(v.reason, "uncovered")
        self.assertIn("outside any git repository", v.message)
        self.assertNotIn("codegraph_explore", v.message)
        self.assertIn("none (AEGIS_SCRATCH_DIRS is empty)", v.message)

    def test_rm_rf_outside_repo_names_the_scratch_dir(self):
        # Covers: the message lists the AEGIS_SCRATCH_DIRS folder.
        # Breaks: the scratch list disappearing from the message (the agent does not know where to create disposables).
        d = self.outside_tree()
        scratch = d.parent / "rascunho"
        scratch.mkdir()
        os.environ["AEGIS_SCRATCH_DIRS"] = str(scratch)
        v = self.rm_rf(d)
        self.assertFalse(v.allow)
        self.assertIn(str(scratch), v.message)
        self.assertNotIn("none (", v.message)

    def test_rm_rf_inside_a_git_repo_keeps_the_recipe(self):
        # Covers: tree inside a repo without evidence stays with the RECIPE (CodeGraph/search releases).
        # Breaks: the outside-a-repo message applying to any tree.
        repo = outside_any_repo(self) / "repo"
        repo.mkdir()
        git_init(repo)
        sub = repo / "pkg"
        sub.mkdir()
        (sub / "a.py").write_text("x = 1\n")
        subprocess.run(["git", "-C", str(repo), "add", "pkg/a.py"], check=True)
        v = self.rm_rf(sub)
        self.assertFalse(v.allow)
        self.assertEqual(v.reason, "uncovered")
        self.assertIn("codegraph_explore", v.message)
        self.assertNotIn("outside any git repository", v.message)

    def test_rm_rf_inside_the_scratch_dir_is_allowed(self):
        # Covers: regression, the scratch folder stays allowed.
        # Breaks: the message change blocking scratch trees.
        d = self.outside_tree()
        os.environ["AEGIS_SCRATCH_DIRS"] = str(d.parent)
        self.assertTrue(self.rm_rf(d).allow)


class ReadFileCoversOnlyThatFile(Env):
    def setUp(self):
        super().setUp()
        self.mode(gates="on", verify="on")
        # outside this repo (without .codegraph/): otherwise "search" walks up to it and covers the outer root
        self.repo = outside_any_repo(self) / "repo"
        self.repo.mkdir()
        git_init(self.repo)
        (self.repo / ".codegraph").mkdir()
        for name, body in (("m.py", "x = 1\n"), ("other.py", "z = 1\n")):
            (self.repo / name).write_text(body)

    def patch_of(self, name):
        return plugin.pre_tool_call("patch", {"path": str(self.repo / name), "old_string": "1",
                                              "new_string": "2"}, "s", "t")

    def test_read_file_in_an_indexed_repo_covers_only_the_file_read(self):
        # Covers: read_file of m.py in a repo with .codegraph/ releases the patch of m.py and only of it.
        # Breaks: without the "read" branch (patch on m.py blocked) or covering the root (other.py would pass).
        plugin.post_tool_call("read_file", {"path": str(self.repo / "m.py")}, "s", "t", "ok", result="x = 1\n")
        self.assertIsNone(self.patch_of("m.py"))
        blocked = self.patch_of("other.py")
        self.assertEqual(blocked["action"], "block")


class UnindexedRefusal(Env):
    def setUp(self):
        super().setUp()
        self.mode(gates="on", verify="on")
        git_init(self.repo)
        (self.repo / ".codegraph").mkdir()

    def covered(self):
        return evidence.covers(evidence.seen("s", "t"), "codegraph", str(self.repo / "m.py"))

    def explore(self, result):
        plugin.post_tool_call("mcp__codegraph__codegraph_explore",
                              {"projectPath": str(self.repo), "query": "m"}, "s", "t", "ok", result=result)

    def test_the_refusal_in_any_wrapper_is_not_evidence(self):
        # Covers: the refusal as a string, {"result"}, MCP blocks {"content":[{"type":"text"}]} and a JSON list.
        # Breaks: the matcher missing a wrapper (the refusal would become evidence and release the edit).
        refusal = UNINDEXED.format(path=self.repo)
        block = {"type": "text", "text": refusal}
        for result in (refusal, json.dumps({"result": refusal}), json.dumps({"content": [block]}),
                       json.dumps([block]), {"content": [block]}):
            with self.subTest(result=str(result)[:30]):
                evidence.forget_all()
                self.assertTrue(plugin._unindexed(result))
                self.explore(result)
                self.assertFalse(self.covered())

    def test_code_that_only_quotes_the_refusal_is_evidence(self):
        # Covers: a result with code that QUOTES the phrase after the "**Exploration" header (this plugin's source).
        # Breaks: going back to `"isn't indexed" in text` or accepting the quote at any position.
        quoting = EXPLORED + "    pass\n" * 30 + "# The project at /x isn't indexed with codegraph (sample)\n"
        block = {"type": "text", "text": quoting}
        for result in (quoting, json.dumps({"result": quoting}), json.dumps({"content": [block]}),
                       json.dumps([block])):
            with self.subTest(result=str(result)[:30]):
                evidence.forget_all()
                self.assertFalse(plugin._unindexed(result))
                self.explore(result)
                self.assertTrue(self.covered())


if __name__ == "__main__":
    unittest.main()
