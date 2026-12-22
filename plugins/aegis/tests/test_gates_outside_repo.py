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
        if (
            subprocess.run(
                ["git", "-C", d, "rev-parse", "--show-toplevel"], capture_output=True
            ).returncode
            != 0
        ):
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
        for tool, args in (
            ("write_file", {"path": str(f), "content": "y"}),
            ("patch", {"path": str(f), "old_string": "x", "new_string": "y"}),
        ):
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
        for tool, args in (
            ("write_file", {"path": str(f), "content": "y"}),
            ("terminal", {"command": f"rm -f {f}", "workdir": str(self.repo)}),
        ):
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
        for cmd in (
            "cd $UNSET; rm -rf tree",
            "cd `pwd`; rm -rf tree",
            f"cd {P}; cd $UNSET; rm -rf tree",
            "rm -rf $X",
            'rm -r "$(ls)"',
            "mv a $DEST",
            "cp -r a $DEST",
            "mv $SRC b",
            "bash -c 'rm -rf $X'",
        ):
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
        for cmd in (
            "rm -f $X",
            "echo hi > $OUT",
            "touch $X",
            "rm -rf sc",
            f"rm -rf {self.out / 'sc'}",
            "cp a b",
            "ls $X",
            "ln -s a $L",
            "rsync -a a/ $DEST",
        ):
            with self.subTest(cmd=cmd):
                self.assertTrue(self.verdict(cmd).allow)

    def test_blind_wins_over_codegraph_coverage_inside_a_repo(self):
        evidence.record("s", "t", "codegraph", str(self.repo))
        v = gate.check("terminal", {"command": "rm -rf $X", "workdir": str(self.repo)}, "s", "t")
        self.assertFalse(v.allow)
        self.assertEqual(v.reason, "unresolved")

    def shell(self, command, workdir=None):
        tmp = self.out / "tmp"
        tmp.mkdir(exist_ok=True)
        with mock.patch.dict(os.environ, {"TMPDIR": str(tmp)}):
            return gate._check_shell(
                {"command": command, "workdir": str(workdir or self.out)}, set()
            )

    def test_find_xargs_and_rsync_delete_with_an_unknown_target_block(self):
        for cmd in (
            "cd $U && find . -name tree -exec rm -rf {} +",
            "cd $U && echo tree | xargs rm -rf",
            "cd $U && find tree -delete",
            "find $X -delete",
            "echo a | xargs mv -t /x",
            "rsync -a --delete sc/ $D/",
            'rm -rf "$TMPDIR"/../x',
            'rm -rf "$TMPDIR$X"',
            'TMP=$(mktemp -d); TMP=$Y; rm -rf "$TMP"',
            'cd $U; rm -rf "$PWD/build"',
            "cp -at $D a",
            "cd $U; xargs rm -rf < list",
            "echo a | xargs -I% cp % $D",
            "echo a | xargs cp /tmp/x",
        ):
            with self.subTest(cmd=cmd):
                v = self.shell(cmd)
                self.assertFalse(v.allow)
                self.assertEqual(v.reason, "unresolved")
                self.assertTrue(
                    v.message.startswith(
                        "A recursive delete (rm -r, mv, cp, find -delete or -exec, xargs, rsync --delete)"
                    )
                )
                self.assertIn("literal absolute path", v.message)

    def test_find_xargs_and_rsync_that_resolve_pass(self):
        for cmd in (
            "find . -name '*.pyc' -delete",
            "find sc -delete",
            "find . -name '*.pyc' -exec rm -f {} +",
            "echo a | xargs rm -f",
            "rsync -a --delete sc/ Q2/",
            "rsync -a sc/ $D/",
            "echo a | xargs -I{} cp {} /tmp/x",
            "echo a | xargs -i cp {} /tmp/x",
            "echo a | xargs cp -t /tmp/x",
        ):
            with self.subTest(cmd=cmd):
                self.assertTrue(self.shell(cmd).allow)

    def test_pwd_tmpdir_and_mktemp_as_a_delete_path_block(self):
        for cmd in (
            'rm -rf -- "$PWD/sc"',
            'TMP=$(mktemp -d); rm -rf "$TMP"',
            'rm -rf "$TMPDIR"/x',
            'rm -rf "$(mktemp -d)"',
            'find "$TMPDIR" -name x -delete',
        ):
            with self.subTest(cmd=cmd):
                v = self.shell(cmd)
                self.assertFalse(v.allow)
                self.assertEqual(v.reason, "unresolved")

    def test_a_literal_assignment_resolves_to_its_path(self):
        for cmd in ('X=/a; rm -rf "$X/t"', 'TMPDIR=/x; cp a "$TMPDIR"'):
            with self.subTest(cmd=cmd):
                self.assertTrue(self.shell(cmd).allow)

    def test_a_recursive_delete_through_a_reassigned_pwd_tmpdir_or_mktemp_var_or_a_nested_shell_blocks(
        self,
    ):
        for cmd in (
            'T=$(mktemp -d); read T; rm -rf "$T"',
            'T=$(mktemp -d); unset T; rm -rf "$T/tree"',
            'T=$(mktemp -d); T+=/../../@P; rm -rf "$T"',
            'T=$(mktemp -d); for T in @P; do :; done; rm -rf "$T/tree"',
            'T=$(mktemp -d); printf -v T %s @P; rm -rf "$T/tree"',
            'T=$(mktemp -d); mapfile T < f; rm -rf "$T/tree"',
            'TMPDIR=$(echo @P); rm -rf "$TMPDIR/tree"',
            'read TMPDIR; rm -rf "$TMPDIR/tree"',
            'PWD=$(echo @P); rm -rf "$PWD/tree"',
            'export PWD=$X; rm -rf "$PWD/tree"',
            'read PWD; rm -rf "$PWD/tree"',
            'cd /tmp; PWD=$(echo @P); rm -rf "$PWD/tree"',
            'f() { rm -rf "$PWD/tree"; }; cd @P; f',
            'find "$X" -exec sh -c \'rm -rf "$1"\' _ {} \\;',
            'find "$X" -exec bash -c "rm -rf {}" \\;',
            'rsync -a --remove-source-files "$X"/ Q2/',
        ):
            cmd = cmd.replace("@P", str(self.repo))
            with self.subTest(cmd=cmd):
                v = self.shell(cmd)
                self.assertFalse(v.allow)
                self.assertEqual(v.reason, "unresolved")

    def test_sourcing_evaluating_or_defaulting_drops_trust_in_pwd_tmpdir_and_mktemp_vars(self):
        for cmd in (
            'T=$(mktemp -d); source ./env.sh; rm -rf "$T"',
            'T=$(mktemp -d); . ./env.sh; rm -rf "$T"',
            'T=$(mktemp -d); eval "$CMD"; rm -rf "$T"',
            'source ./env.sh; rm -rf "$TMPDIR/tree"',
            ': ${TMPDIR:=@P}; rm -rf "$TMPDIR/tree"',
            'T=$(mktemp -d); IFS= read -r T; rm -rf "$T"',
        ):
            cmd = cmd.replace("@P", str(self.repo))
            with self.subTest(cmd=cmd):
                v = self.shell(cmd)
                self.assertFalse(v.allow)
                self.assertEqual(v.reason, "unresolved")

    MENTIONED = (
        'tmp=$(mktemp -d -t tmp.XXXX); rm -rf "$tmp"',
        'TMP=$(mktemp -d); echo "TMP is $TMP"; rm -rf "$TMP"',
        'out=$(mktemp -d); echo out; rm -rf "$out"',
        'tmp=$(mktemp -d); ls tmp; rm -rf "$tmp"',
        'T=$(mktemp -d); rm -rf "$T"; echo T done',
        'echo PWD; rm -rf "$PWD/sc"',
        'ls TMPDIR; rm -rf "$TMPDIR"/x',
        'grep -r TMPDIR .; rm -rf "$TMPDIR"/x',
        'echo "read T"; T=$(mktemp -d); rm -rf "$T"',
        'git commit -m "for T in x"; T=$(mktemp -d); rm -rf "$T"',
    )
    BLOCKS_PROBE33 = (
        'T=$(mktemp -d); while IFS= read -r T; do break; done < f; rm -rf "$T"',
        'T=$(mktemp -d); if IFS= read -r T < f; then :; fi; rm -rf "$T"',
        'T=$(mktemp -d); ! IFS= read T < f; rm -rf "$T"',
        'T=$(mktemp -d); until IFS= read T; do :; done < f; rm -rf "$T"',
        'T=$(mktemp -d); \\read T < f; rm -rf "$T"',
        'T=$(mktemp -d); "read" T < f; rm -rf "$T"',
        "T=$(mktemp -d); 'read' T < f; rm -rf \"$T\"",
        'T=$(mktemp -d); r\\ead T < f; rm -rf "$T"',
        'T=$(mktemp -d); exec {T}<f; rm -rf "$T/tree"',
        'T=$(mktemp -d); (( T = 1 )); rm -rf "$T/tree"',
        'T=$(mktemp -d); : $(( T = 1 )); rm -rf "$T/tree"',
        'T=$(mktemp -d); (( T++ )); rm -rf "$T/tree"',
        'T=$(mktemp -d); trap "read T < f" DEBUG; rm -rf "$T"',
        'T=$(mktemp -d); "source" f; rm -rf "$T"',
        'T=$(mktemp -d); \\eval "$C"; rm -rf "$T"',
        'while IFS= read -r PWD; do break; done < f; rm -rf "$PWD/tree"',
        '\\read TMPDIR < f; rm -rf "$TMPDIR/tree"',
    )

    def test_a_name_mentioned_twice_is_not_trusted_even_as_plain_text(self):
        # accepted false blocks: `read "T"` rebinds too, so quoting cannot exempt a mention (same as 2211233)
        for cmd in self.MENTIONED:
            with self.subTest(cmd=cmd):
                v = self.shell(cmd)
                self.assertFalse(v.allow)
                self.assertEqual(v.reason, "unresolved")

    def test_quoted_escaped_or_compound_rebinding_forms_block(self):
        for cmd in self.BLOCKS_PROBE33:
            with self.subTest(cmd=cmd):
                v = self.shell(cmd)
                self.assertFalse(v.allow)
                self.assertEqual(v.reason, "unresolved")

    def test_a_name_built_by_a_parameter_expansion_or_glob_in_read_blocks(self):
        rm_td, rm_pwd = (
            'TD=$(mktemp -d); %s; rm -rf "$TD"/tree',
            'read %s <<< @P; rm -rf "$PWD"/tree',
        )
        cmds = [
            rm_td % f"read {w} <<< @P"
            for w in ("${X-TD}", "${X:-TD}", '"${X-TD}"', "T?", "T*", "T[D]")
        ]
        cmds += [rm_pwd % w for w in ("${X-PWD}", "${X:-PWD}")]
        for cmd in cmds:
            cmd = cmd.replace("@P", str(self.repo))
            with self.subTest(cmd=cmd):
                v = self.shell(cmd)
                self.assertFalse(v.allow)
                self.assertEqual(v.reason, "unresolved")

    def test_backslash_newline_inside_cd_declare_or_read_names_still_blocks(self):
        cmds = (
            'HOME=@P; c\\\nd; rm -rf "$PWD"/tree',
            'HOME=@P; pu\\\nshd ~; rm -rf "$PWD"/tree',
            "TD=$(mktemp -d); printf '\\124\\104' > n; read R < n; de\\\nclare -n R; read R <<< @P; rm -rf \"$TD\"/tree",
            'TD=$(mktemp -d); read T\\\nD <<< @P; rm -rf "$TD"/tree',
            'read PW\\\nD <<< @P; rm -rf "$PWD"/tree',
        )
        for cmd in cmds:
            cmd = cmd.replace("@P", str(self.repo))
            with self.subTest(cmd=cmd):
                v = self.shell(cmd)
                self.assertFalse(v.allow)
                self.assertEqual(v.reason, "unresolved")

    def test_pwd_and_mktemp_var_used_plainly_block(self):
        for cmd in (
            'rm -rf "$PWD/x"',
            'T=$(mktemp -d); rm -rf "$T"',
            'T=$(mktemp -d); cp a "$T"/; rm -rf "$T"',
            'export T=$(mktemp -d); rm -rf "$T"',
        ):
            with self.subTest(cmd=cmd):
                v = self.shell(cmd)
                self.assertFalse(v.allow)
                self.assertEqual(v.reason, "unresolved")

    def test_a_find_exec_shell_that_only_echoes_passes(self):
        self.assertTrue(self.shell('find . -name x -exec sh -c "echo {}" \\;').allow)

    def test_pwd_inside_a_protected_repo_blocks_as_unresolved(self):
        for cmd, wd in (
            ('rm -rf "$PWD/tree"', self.repo),
            (f'cd {self.repo}; rm -rf "$PWD/tree"', self.out),
        ):
            with self.subTest(cmd=cmd):
                v = self.shell(cmd, wd)
                self.assertFalse(v.allow)
                self.assertEqual(v.reason, "unresolved")

    def test_find_delete_and_rsync_delete_with_a_literal_root_in_a_protected_repo_block(self):
        P = self.repo
        for cmd in (
            f"cd {P} && find . -delete",
            f"cd {P} && find tree -delete",
            f"find {P}/tree -delete",
            f"rsync -a --delete src/ {P}/tree/",
            f"cd {P} && find . -name '*.pyc' -delete",
        ):
            with self.subTest(cmd=cmd):
                v = self.shell(cmd)
                self.assertFalse(v.allow)
                self.assertEqual(v.reason, "uncovered")

    def test_find_delete_and_rsync_delete_with_a_literal_root_outside_a_repo_pass(self):
        for cmd in (
            "find . -name '*.pyc' -delete",
            "find sc -delete",
            "rsync -a --delete src/ sc/",
            "find . -name '*.pyc' -exec rm -f {} +",
        ):
            with self.subTest(cmd=cmd):
                self.assertTrue(self.shell(cmd).allow)

    def test_cp_into_a_mktemp_dir_blocks_outside_and_inside_a_repo(self):
        for wd in (self.out, self.repo):
            for cmd in (
                'T=$(mktemp -d); cp sc/notes.txt "$T"; rm -rf "$T"',
                'T=$(mktemp -d); command cp sc/notes.txt "$T"; rm -rf "$T"',
                'T=$(mktemp -d); for f in sc/*; do cp "$f" "$T"/; done; rm -rf "$T"',
                'T=$(mktemp -d); cp a "$T/" && cat "$T/a"',
            ):
                with self.subTest(cmd=cmd, wd=str(wd)):
                    v = self.shell(cmd, wd)
                    self.assertFalse(v.allow)
                    self.assertEqual(v.reason, "unresolved")

    def test_cp_or_rm_through_a_rebound_or_unknown_dest_still_blocks(self):
        for wd in (self.out, self.repo):
            for cmd in (
                'T=$(mktemp -d); read T < f; cp a "$T"',
                'cp a "$X"',
                'T=$(mktemp -d); T=$Y; rm -rf "$T"',
                'T=$(mktemp -d); cp a "$T/../x"',
            ):
                with self.subTest(cmd=cmd, wd=str(wd)):
                    self.assertFalse(self.shell(cmd, wd).allow)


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
        return plugin.pre_tool_call(
            "patch", {"path": str(self.repo / name), "old_string": "1", "new_string": "2"}, "s", "t"
        )

    def test_read_file_in_an_indexed_repo_covers_only_the_file_read(self):
        # Covers: read_file of m.py in a repo with .codegraph/ releases the patch of m.py and only of it.
        # Breaks: without the "read" branch (patch on m.py blocked) or covering the root (other.py would pass).
        plugin.post_tool_call(
            "read_file", {"path": str(self.repo / "m.py")}, "s", "t", "ok", result="x = 1\n"
        )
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
        plugin.post_tool_call(
            "mcp__codegraph__codegraph_explore",
            {"projectPath": str(self.repo), "query": "m"},
            "s",
            "t",
            "ok",
            result=result,
        )

    def test_the_refusal_in_any_wrapper_is_not_evidence(self):
        # Covers: the refusal as a string, {"result"}, MCP blocks {"content":[{"type":"text"}]} and a JSON list.
        # Breaks: the matcher missing a wrapper (the refusal would become evidence and release the edit).
        refusal = UNINDEXED.format(path=self.repo)
        block = {"type": "text", "text": refusal}
        for result in (
            refusal,
            json.dumps({"result": refusal}),
            json.dumps({"content": [block]}),
            json.dumps([block]),
            {"content": [block]},
        ):
            with self.subTest(result=str(result)[:30]):
                evidence.forget_all()
                self.assertTrue(plugin._unindexed(result))
                self.explore(result)
                self.assertFalse(self.covered())

    def test_code_that_only_quotes_the_refusal_is_evidence(self):
        # Covers: a result with code that QUOTES the phrase after the "**Exploration" header (this plugin's source).
        # Breaks: going back to `"isn't indexed" in text` or accepting the quote at any position.
        quoting = (
            EXPLORED
            + "    pass\n" * 30
            + "# The project at /x isn't indexed with codegraph (sample)\n"
        )
        block = {"type": "text", "text": quoting}
        for result in (
            quoting,
            json.dumps({"result": quoting}),
            json.dumps({"content": [block]}),
            json.dumps([block]),
        ):
            with self.subTest(result=str(result)[:30]):
                evidence.forget_all()
                self.assertFalse(plugin._unindexed(result))
                self.explore(result)
                self.assertTrue(self.covered())


class BlindMoveOutsideRepo(Env):
    def setUp(self):
        super().setUp()
        root = outside_any_repo(self)
        self.p, self.q = root / "p", root / "q"
        (self.p / "tree").mkdir(parents=True)
        self.q.mkdir()
        git_init(self.p)
        (self.p / "tree" / "m.py").write_text("x = 1\n")
        subprocess.run(["git", "-C", str(self.p), "add", "."], check=True)

    def run_in_q(self, command):
        return gate.check("terminal", {"command": command, "workdir": str(self.q)}, "s", "t")

    def test_recursive_rm_mv_cp_with_an_unresolved_path_outside_a_repo_is_blocked(self):
        # Covers: cd/arg that only the shell resolves can land in a repo; with no repo in the workdir the gate refuses (unresolved).
        # Breaks if: _blind_move is removed from _check_shell (the `if not top` branch would return ALLOW).
        for cmd in (
            "cd $UNSET; rm -rf tree",
            "cd `pwd`; rm -rf tree",
            f"cd {self.p}; cd $UNSET; rm -rf tree",
            "cd $U; mv a b",
            "cd $U; cp a b",
            "rm -rf $X",
        ):
            with self.subTest(cmd=cmd):
                v = self.run_in_q(cmd)
                self.assertEqual((v.allow, v.reason), (False, "unresolved"))

    def test_xargs_rm_r_and_unresolved_target_directory_are_blocked_but_literal_forms_allowed(self):
        # Covers: rm -r without a path (xargs stdin) and cp/mv -t/--target-directory with a blind destination block; -S value and rm -f pass.
        # Breaks if: `not paths` leaves the True return; -t/--target-directory leaves the _path check; -S/--suffix leaves the options-with-value set.
        blocked = (
            "echo tree | xargs rm -rf",
            "cd $U; xargs rm -rf < list",
            "cp --target-directory=$D a",
            "mv --target-directory=$D a",
        )
        allowed = (
            f"cp --target-directory={self.q}/d a",
            f"echo hi > $Y; cp -S $SUF {self.q}/a /tmp/b",
            "echo tree | xargs rm -f",
        )
        for cmd in blocked:
            with self.subTest(cmd=cmd):
                v = self.run_in_q(cmd)
                self.assertEqual((v.allow, v.reason), (False, "unresolved"))
        for cmd in allowed:
            with self.subTest(cmd=cmd):
                self.assertTrue(self.run_in_q(cmd).allow)

    def test_grouped_short_options_and_xargs_replace_are_blocked_but_literal_forms_allowed(self):
        # Covers: grouped -t (-rt/-vt/-ft/-t$D) and xargs -I/-i/--replace[=X]/-0I with a blind destination block; literal -vt, rsync -t, echo and rm -f pass.
        # Breaks if: _short_group/_options(grouped) leaves _copy/_blind_move; _xargs_replace leaves the gate; --replace returns to _WRAPPERS.
        blocked = (
            "cp -rt $D a",
            "cp -vt $D a",
            "cp -ft $D a",
            "cp -t$D a",
            "mv -ft $D a",
            "echo $P/tree | xargs -I{} rm -rf {}",
            "cat list | xargs -I % rm -rf %",
            "cat l | xargs -i rm -rf {}",
            "cat l | xargs --replace=X rm -rf X",
            "cat l | xargs --replace rm -rf {}",
            "cat l | xargs -0I {} rm -rf {}",
            "cat l | xargs -I{} mv {} /tmp/x",
        )
        allowed = (
            f"cp -vt {self.q}/d a",
            "rsync -avt a b",
            "cat l | xargs -I{} echo {}",
            "cat l | xargs -I{} rm -f {}",
            "cp -avS .bak a /tmp/b",
        )
        for cmd in blocked:
            with self.subTest(cmd=cmd):
                v = self.run_in_q(cmd)
                self.assertEqual((v.allow, v.reason), (False, "unresolved"))
        for cmd in allowed:
            with self.subTest(cmd=cmd):
                self.assertTrue(self.run_in_q(cmd).allow)

    def test_xargs_replace_blind_only_where_written_and_mktemp_under_scratch(self):
        # Covers: -I only blocks when the placeholder lands in a written path (cp/mv/rm); mktemp -p/--tmpdir only counts with a literal base under scratch and a template without ../ or an extra -t -p.
        # Breaks if: every xargs -I placeholder is treated as blind (or none); _mktemp ignores -p/--tmpdir or accepts a $U/relative/outside-scratch base.
        S = self.q.parent / "scr"
        S.mkdir()
        s = str(S)
        blocked = (
            "xargs -I{} cp a {}",
            "xargs -I{} cp -t {} a",
            "xargs -I{} mv {} /tmp/x",
            "xargs -I{} rm -rf {}",
            "xargs -I% cp a %",
            f"D=$(mktemp -d -p {s} ../x.XXX); rm -rf $D",
            f"D=$(mktemp -d -p {s} -t x.XXX); rm -rf $D",
            "D=$(mktemp -d -p $U); rm -rf $D",
            "D=$(mktemp -d -p rel); rm -rf $D",
            f"D=$(mktemp -d -p {s} -p /etc); rm -rf $D",
            "rm -rf $X",
            f"rm -rf {s}/x/$U",
            f"D=$(mktemp -d -p {s}); rm -rf $D",
            f'D=$(mktemp -d --tmpdir={s} x.XXXX); rm -rf "$D"',
        )
        allowed = (
            "cat l | xargs -I{} cp {} /tmp/lit",
            "find . -name '*.o' | xargs -I{} cp {} ./out/",
            "xargs -I{} cp -t out {}",
            "xargs -iX cp X /tmp/o",
        )
        with mock.patch.object(gate, "SCRATCH_DIRS", (s,)):
            for cmd in blocked:
                with self.subTest(cmd=cmd):
                    v = self.run_in_q(cmd)
                    self.assertEqual((v.allow, v.reason), (False, "unresolved"))
            for cmd in allowed:
                with self.subTest(cmd=cmd):
                    self.assertTrue(self.run_in_q(cmd).allow)

    def test_mktemp_var_resolves_only_as_whole_rm_word(self):
        # Covers: mktemp's $D under scratch only counts as a whole rm word; "$D"/x, "$D"/*, cd/pushd, cp/mv and a base outside scratch block.
        # Breaks if: _assign resolves <mktemp> in a path suffix, cd/pushd, cp/mv, or with a base outside scratch.
        S = self.q.parent / "scr"
        S.mkdir()
        s = str(S)
        mk = f"D=$(mktemp -d -p {s}); "
        blocked = (
            f'D=$(mktemp -d -p {s}/nope); rm -rf "$D"/home/x',
            f'D=$(mktemp -d -p {s} x.XX); rm -rf "$D"/*',
            mk + "rm -rf $D/x",
            mk + 'rm -rf "$D"/x',
            mk + "cd $D; rm -rf code-repos",
            mk + 'cd "$D"; rm -rf code-repos',
            mk + "pushd $D; rm -rf code-repos",
            f"D=$(mktemp -d -p {s}/nope); cd $D; rm -rf code-repos",
            mk + "cp a $D",
            mk + "cp -t $D a",
            mk + "mv $D /tmp/x",
            mk + "rm -rf $D",
            mk + 'rm -rf "$D"',
        )
        allowed = ()
        with mock.patch.object(gate, "SCRATCH_DIRS", (s,)):
            for cmd in blocked:
                with self.subTest(cmd=cmd):
                    v = self.run_in_q(cmd)
                    self.assertEqual((v.allow, v.reason), (False, "unresolved"))
            for cmd in allowed:
                with self.subTest(cmd=cmd):
                    self.assertTrue(self.run_in_q(cmd).allow)

    def test_non_recursive_rm_literal_paths_and_non_move_writes_stay_allowed(self):
        # Covers: only rm -r/mv/cp with a blind path block; plain rm, redirect, sed -i and a literal path pass.
        # Breaks if: every unresolved path outside a repo is blocked (or rm without -r).
        for cmd in (
            "cd $U; rm a",
            "echo hi > $X",
            "cd $U; sed -i s/a/b/ f",
            "cd $U; rm -rf /tmp/abs",
            f"rm -rf {self.q}/zz",
        ):
            with self.subTest(cmd=cmd):
                self.assertTrue(self.run_in_q(cmd).allow)


class FindRsyncRoots(Env):
    """find/rsync --delete judged by their literal roots; find -exec cp and xargs -0I cp are copies."""

    def setUp(self):
        super().setUp()
        self.mode(gates="on", verify="on")
        base = outside_any_repo(self)
        self.o, self.sc = base / "o", base / "sc"
        self.o.mkdir()
        self.sc.mkdir()
        (self.o / "a.py").write_text("x = 1\n")
        git_init(self.repo)
        (self.repo / "plugins").mkdir()
        (self.repo / "plugins" / "b.py").write_text("x = 1\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "."], check=True)
        p = mock.patch.object(gate, "SCRATCH_DIRS", (str(self.sc),))
        p.start()
        self.addCleanup(p.stop)

    def verdict(self, command):
        return gate.check("terminal", {"command": command, "workdir": str(self.o)}, "s", "t")

    def test_xargs_0I_and_find_exec_cp_into_scratch_are_allowed(self):
        # Covers: ungrouped `xargs -0I {}` / `-0 -I{}` and `find -exec cp` (copy, not delete) with a destination in scratch.
        # Breaks if: -0I is treated as an opaque flag (blind destination) or find -exec cp is counted as a delete of O.
        sc, o = self.sc, self.o
        for cmd in (
            f"find {sc} -print0 | xargs -0I {{}} cp {{}} {sc}/",
            f"find {sc} -print0 | xargs -0 -I{{}} cp {{}} {sc}/",
            f"find {o} -name '*.x' -exec cp {{}} {sc}/ \\;",
        ):
            with self.subTest(cmd=cmd):
                v = self.verdict(cmd)
                self.assertTrue(v.allow, v)

    def test_find_and_rsync_delete_of_a_folder_outside_a_repo_are_allowed(self):
        # Covers: a literal root outside a repo (with .py inside) allows find -delete, find -name -delete and rsync --delete.
        # Breaks if: delete_root is empty/ignored (root with .py blocked as uncovered).
        sc, o = self.sc, self.o
        for cmd in (
            f"find {o} -delete",
            f"rsync -a --delete {sc}/ {o}/",
            f"find {o} -name '*.pyc' -delete",
        ):
            with self.subTest(cmd=cmd):
                v = self.verdict(cmd)
                self.assertTrue(v.allow, v)

    def test_find_and_rsync_delete_inside_a_repo_block_without_codegraph_evidence(self):
        # Covers: a literal root inside a repo without evidence -> uncovered; with the repo's codegraph explored -> allow.
        # Breaks if: the gate ignores Plan.roots (allow without evidence) or ignores the evidence (always block).
        sc, plugins = self.sc, self.repo / "plugins"
        cmds = (f"find {plugins} -delete", f"rsync -a --delete {sc}/ {plugins}/")
        for cmd in cmds:
            with self.subTest(cmd=cmd):
                v = self.verdict(cmd)
                self.assertEqual((v.allow, v.reason), (False, "uncovered"))
        (self.repo / ".codegraph").mkdir()
        plugin.post_tool_call(
            "mcp__codegraph__codegraph_explore",
            {"projectPath": str(self.repo), "query": "b"},
            "s",
            "t",
            "ok",
            result=EXPLORED,
        )
        for cmd in cmds:
            with self.subTest(cmd=cmd, evidence=True):
                v = self.verdict(cmd)
                self.assertTrue(v.allow, v)

    def test_find_exec_mv_and_rm_r_through_a_variable_still_block(self):
        # Covers: -exec mv over a root inside a repo without evidence (uncovered) and rm -r $X (unresolved) still block.
        # Breaks if: exec is loosened to allow everything that is not rm.
        for cmd, reason in (
            (f"find {self.repo / 'plugins'} -exec mv {{}} {self.sc}/ \\;", "uncovered"),
            ("rm -r $X", "unresolved"),
        ):
            with self.subTest(cmd=cmd):
                v = self.verdict(cmd)
                self.assertEqual((v.allow, v.reason), (False, reason))

    def test_rsync_delete_into_repo_blocks_whatever_the_flags_or_source(self):
        # Covers: a repo destination without evidence is blocked with grouped flags (-at, -aS), an option with a value after the destination, an unknown option and a remote source.
        # Breaks if: the rsync parser loses the destination (-T/--timeout/--zl/--nosuch) or treats a host:/rsync:// source as a root.
        sc, pl = self.sc, self.repo / "plugins"
        for cmd in (
            f"rsync -at --delete {sc}/ {pl}/",
            f"rsync -aS --delete {sc}/ {pl}/",
            f"rsync -a --delete {sc}/ {pl}/ --timeout 5",
            f"rsync -a --delete {sc}/ {pl}/ -T /tmp",
            f"rsync -a --delete {sc}/ {pl}/ --zl 1",
            f"rsync -a --delete {sc}/ {pl}/ --nosuch v",
            f"rsync -a --delete host:x/ {pl}/",
            f"rsync -a --delete user@host:x/ {pl}/",
            f"rsync -a --delete rsync://h/m/ {pl}/",
        ):
            with self.subTest(cmd=cmd):
                v = self.verdict(cmd)
                self.assertEqual((v.allow, v.reason), (False, "uncovered"))

    def test_rsync_without_a_delete_into_a_repo_or_with_other_roots_is_allowed(self):
        # Covers: --delay-updates is not --delete; unknown option or remote source with a destination outside a repo; repo source -> scratch/remote; remote without delete.
        # Breaks if: a --de* prefix is treated as delete, or a wrong root (source/remote) is counted as the delete destination.
        sc, o, pl = self.sc, self.o, self.repo / "plugins"
        for cmd in (
            f"rsync -a --delay-updates {sc}/ {pl}/",
            f"rsync -a --delete {sc}/ {o}/ --nosuch v",
            f"rsync -a --delete host:x/ {o}/",
            f"rsync -a --delete {pl}/ host:x/",
            f"rsync -a host:x/ {pl}/",
            f"rsync -at --delete {pl}/ {sc}/x/",
        ):
            with self.subTest(cmd=cmd):
                v = self.verdict(cmd)
                self.assertTrue(v.allow, v)


if __name__ == "__main__":
    unittest.main()
