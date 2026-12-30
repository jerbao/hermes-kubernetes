"""aegis.gates, offline. Real files in temp dirs; System One replies are faked."""

from __future__ import annotations

import json
import os
import pwd
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from aegis.core import client, switches  # noqa: E402
from aegis.gates import audit, evidence, gate, research, verify
from aegis.fundamentum import audit as shared, probe, shell, terminal as workspace  # noqa: E402


def git_baseline(repo):
    """A repo whose files are all tracked and clean, built with plumbing (no commit command)."""

    def run(*args, **kw):
        return subprocess.run(
            ["git", "-c", "safe.directory=*", "-C", str(repo), *args],
            check=True,
            capture_output=True,
            text=True,
            **kw,
        )

    run("init", "-q")
    run("add", "-A")
    tree = run("write-tree").stdout.strip()
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    sha = run("commit-tree", tree, "-m", "init", env=env).stdout.strip()
    run("update-ref", "HEAD", sha)


GONE = (False, "cwd_gone")


class Tmp(unittest.TestCase):
    def setUp(self):
        # /tmp is scratch to the gate, so a project under test must live somewhere else
        t = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent, prefix=".gate-")
        self.addCleanup(t.cleanup)
        self.dir = Path(os.path.realpath(t.name))
        env = {k: v for k, v in os.environ.items() if k != "HERMES_HOME"}
        env["HERMES_HOME"] = env["HOME"] = str(self.dir / "hermes")
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)
        # Without hermes_constants on sys.path, switches.home() falls back to the real
        # ~/.hermes and the audit logs land in the user's real folder: pin it to the
        # temporary HERMES_HOME, the same way test_plugin.Env does.
        for target, name in ((switches, "home"), (shared, "_home")):
            p = mock.patch.object(target, name, lambda: Path(os.environ["HERMES_HOME"]))
            p.start()
            self.addCleanup(p.stop)
        # Without agent.secret_scope importable, setting() answers its default and
        # AEGIS_SCRATCH_DIRS is invisible: read the env vars the way Hermes does.
        scope = types.ModuleType("agent.secret_scope")
        scope.get_secret = lambda name, default=None: os.environ.get(name, default)
        agent = types.ModuleType("agent")
        agent.secret_scope = scope
        p = mock.patch.dict(sys.modules, {"agent": agent, "agent.secret_scope": scope})
        p.start()
        self.addCleanup(p.stop)
        evidence.forget_all()
        self.addCleanup(evidence.forget_all)

    def src(self, name="m.py", text="x = 1\n"):
        path = self.dir / "repo" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path


class ShellScan(Tmp):
    def scan(self, command):
        return shell.scan(command, str(self.dir / "repo"))

    def names(self, command):
        return sorted(os.path.relpath(t, self.dir / "repo") for t in self.scan(command).targets)

    def test_redirect_tee_and_inplace_sed(self):
        self.assertEqual(self.names("echo hi > a.py"), ["a.py"])
        self.assertEqual(self.names("echo hi >> a.py"), ["a.py"])
        self.assertEqual(self.names("echo hi | tee -a b.py"), ["b.py"])
        self.src("c.py")
        self.assertEqual(self.names("sed -i 's/x/y/' c.py"), ["c.py"])
        self.assertEqual(self.names("sed -i.bak -e 's/x/y/' c.py"), ["c.py"])

    def test_stderr_redirects_are_not_targets(self):
        self.assertEqual(self.names("ls 2>&1"), [])
        self.assertEqual(self.names("ls 2>&1 > out.py"), ["out.py"])

    def test_glob_is_expanded_against_the_workdir(self):
        for n in ("a.py", "b.py", "notes.txt"):
            self.src(n)
        self.assertEqual(self.names("sed -i 's/x/y/' *.py"), ["a.py", "b.py"])

    def test_glob_that_matches_nothing_is_unresolved(self):
        self.assertTrue(self.scan("sed -i 's/x/y/' *.py").unresolved)

    def test_cp_and_mv_target_the_destination_only(self):
        self.assertEqual(self.names("cp /tmp/cand.py m.py"), ["m.py"])
        self.assertEqual(self.names("mv -f a.py b.py"), ["b.py"])

    def test_bash_c_is_unwrapped_and_wrappers_are_skipped(self):
        self.assertEqual(self.names("bash -c 'echo hi > w.py'"), ["w.py"])
        self.assertEqual(self.names("sudo -u alice tee t.py"), ["t.py"])
        self.assertEqual(self.names("FOO=1 sed -i s/a/b/ q.py"), ["q.py"])

    def test_inline_python_that_writes(self):
        self.assertEqual(self.names("python3 -c \"open('w.py','w').write('x')\""), ["w.py"])
        self.assertEqual(self.names("python3 -c \"open('w.py','a').write('x')\""), ["w.py"])

    def test_inline_python_that_only_reads_is_not_a_write(self):
        w = self.scan("python3 -c \"print(open('r.py').read())\"")
        self.assertEqual((w.targets, w.unresolved), ([], False))

    def test_heredoc_script_with_an_apostrophe_still_parses(self):
        body = "import pathlib\npathlib.Path('x.py').write_text(\"it's\")\n"
        w = self.scan(f"python3 - <<'EOF'\n{body}EOF")
        self.assertEqual([os.path.basename(t) for t in w.targets], ["x.py"])
        self.assertFalse(w.unresolved)

    def test_cat_heredoc_target_is_the_redirect_not_the_body(self):
        w = self.scan("cat > doc.py <<'EOF'\nprint(\"it's\")\nEOF")
        self.assertEqual([os.path.basename(t) for t in w.targets], ["doc.py"])

    def test_script_that_computes_its_path_is_unresolved(self):
        self.assertTrue(self.scan("python3 -c \"p=input(); open(p,'w').write('x')\"").unresolved)
        self.assertTrue(
            self.scan("python3 - <<'EOF'\nfor f in names: f.write_text('x')\nEOF").unresolved
        )

    def test_variable_target_and_broken_quoting_are_unresolved(self):
        self.assertTrue(self.scan("echo hi > $OUT.py").unresolved)
        self.assertTrue(self.scan("echo 'oops").unresolved)

    def test_read_only_pipelines_write_nothing(self):
        w = self.scan("grep -n foo a.py | head -3 && ls -la")
        self.assertEqual((w.targets, w.unresolved), ([], False))

    def test_nesting_deeper_than_three_is_unresolved(self):
        cmd = "echo hi > deep.py"
        for _ in range(4):
            cmd = "bash -c " + __import__("shlex").quote(cmd)
        self.assertTrue(self.scan(cmd).unresolved)


class Evidence(Tmp):
    def test_covered_root_covers_files_inside_it_only(self):
        evidence.record("s", "t", "codegraph", str(self.dir / "repo"))
        seen = evidence.seen("s")
        self.assertTrue(evidence.covers(seen, "codegraph", str(self.dir / "repo" / "pkg" / "m.py")))
        self.assertFalse(evidence.covers(seen, "codegraph", str(self.dir / "repo2" / "m.py")))
        self.assertFalse(evidence.covers(seen, "helper-bot", str(self.dir / "repo" / "m.py")))

    def test_a_sibling_directory_with_the_same_prefix_is_not_covered(self):
        evidence.record("s", "t", "codegraph", str(self.dir / "repo"))
        self.assertFalse(
            evidence.covers(evidence.seen("s"), "codegraph", str(self.dir / "repo-evil" / "m.py"))
        )

    def test_evidence_outlasts_any_number_of_turns_in_the_same_session(self):
        evidence.record("s", "t0", "codegraph", str(self.dir / "repo"))
        for i in range(1, 30):
            evidence.record("s", f"t{i}", "codegraph", str(self.dir / f"other{i}"))
        self.assertTrue(
            evidence.covers(evidence.seen("s"), "codegraph", str(self.dir / "repo" / "m.py"))
        )
        # a different session does not see it
        self.assertEqual(evidence.seen("s2"), set())

    def test_a_subagent_inherits_from_the_turn_that_spawned_it(self):
        evidence.record("parent", "t1", "codegraph", str(self.dir / "repo"))
        evidence.link_child("child", "parent", "t1")
        self.assertTrue(
            evidence.covers(evidence.seen("child"), "codegraph", str(self.dir / "repo" / "m.py"))
        )
        # what the parent looks at in a later turn is not what the child was spawned with
        evidence.record("parent", "t2", "codegraph", str(self.dir / "other"))
        self.assertFalse(
            evidence.covers(evidence.seen("child"), "codegraph", str(self.dir / "other" / "m.py"))
        )

    def test_bad_input_is_ignored_and_the_store_is_bounded(self):
        evidence.record("", "t", "codegraph", "/x")
        evidence.link_child("a", "a", "t")
        self.assertEqual(evidence.seen(""), set())
        self.assertEqual(len(evidence._SEEN), 0)
        for i in range(evidence._MAX_SESSIONS + 50):
            evidence.record(f"s{i}", "t", "codegraph", "/x")
        self.assertEqual(len(evidence._SEEN), evidence._MAX_SESSIONS)

    def test_the_first_exploration_survives_more_than_512_turns(self):
        evidence.record("s", "t0", "codegraph", "/first")
        for i in range(1, 600):
            evidence.record("s", f"t{i}", "codegraph", f"/other{i}")
        self.assertIn("codegraph:/first", evidence.seen("s"))

    def test_the_least_recently_used_session_is_evicted(self):
        for session in ("parent", "asked", "recorded", "linked", "idle"):
            evidence.record(session, "t", "codegraph", f"/{session}")
        for i in range(512 - 5):
            evidence.record(f"filler{i}", "t", "codegraph", "/x")
        # used again, so no longer older than "idle"
        self.assertTrue(evidence.seen("asked"))
        evidence.record("recorded", "t2", "codegraph", "/y")
        evidence.link_child("linked", "parent", "t")
        for session in ("new1", "new2"):  # push out "parent", then "idle"
            evidence.record(session, "t", "codegraph", "/x")
        self.assertEqual(evidence.seen("idle"), set())
        for session in ("asked", "recorded", "linked"):
            with self.subTest(session=session):
                self.assertIn(f"codegraph:/{session}", evidence.seen(session))

    def test_asking_about_an_unknown_session_takes_no_room(self):
        for i in range(evidence._MAX_SESSIONS):
            evidence.record(f"s{i}", "t", "codegraph", "/x")
        before = list(evidence._SEEN)
        self.assertEqual(evidence.seen("unknown"), set())
        self.assertEqual(list(evidence._SEEN), before)

    def test_a_child_gets_a_copy_of_the_spawning_turn_only_and_keeps_its_own(self):
        evidence.record("parent", "t0", "codegraph", "/earlier")
        evidence.record("parent", "t1", "codegraph", "/spawning")
        evidence.record("child", "c0", "codegraph", "/mine")
        evidence.link_child("child", "parent", "t1")
        expected = {"codegraph:/mine", "codegraph:/spawning"}
        self.assertEqual(evidence.seen("child"), expected)
        evidence.forget("parent")
        self.assertEqual(evidence.seen("parent"), set())
        self.assertEqual(evidence.seen("child"), expected)

    def test_fork_turns_never_push_a_session_out_and_are_bounded(self):
        evidence.record("s", "t", "codegraph", "/kept")
        for i in range(evidence._MAX_SESSIONS + 50):
            evidence.record("s", f"f{i}", "codegraph", "/x", fork=True)
        self.assertEqual(evidence.seen("s"), {"codegraph:/kept"})
        self.assertEqual(len(evidence._FORKS), evidence._MAX_SESSIONS)

    def test_a_subagent_of_a_fork_inherits_what_that_fork_read_in_that_turn(self):
        evidence.record("parent", "f1", "codegraph", "/mine", fork=True)
        evidence.record("parent", "f2", "codegraph", "/another", fork=True)
        evidence.link_child("child", "parent", "f1")
        self.assertEqual(evidence.seen("child"), {"codegraph:/mine"})

    def test_a_subagent_of_the_parent_inherits_nothing_a_fork_read(self):
        evidence.record("parent", "t1", "codegraph", "/parent")
        evidence.record("parent", "f1", "codegraph", "/fork", fork=True)
        evidence.link_child("child", "parent", "t1")
        self.assertEqual(evidence.seen("child"), {"codegraph:/parent"})

    def test_forget_all_drops_what_forks_read(self):
        evidence.record("s", "f1", "codegraph", "/x", fork=True)
        evidence.forget_all()
        self.assertEqual(evidence.seen("s", "f1"), set())


class Gate(Tmp):
    def covered(self):
        evidence.record("s", "t", "codegraph", str(self.dir / "repo"))

    def check(self, tool, args):
        return gate.check(tool, args, "s", "t")

    def test_editing_an_existing_source_file_needs_codegraph(self):
        path = self.src()
        v = self.check("write_file", {"path": str(path), "content": "x"})
        self.assertEqual((v.allow, v.reason), (False, "uncovered"))
        self.assertIn("CodeGraph", v.message)
        self.covered()
        self.assertTrue(self.check("write_file", {"path": str(path), "content": "x"}).allow)
        self.assertTrue(
            self.check("patch", {"path": str(path), "old_string": "a", "new_string": "b"}).allow
        )

    def scratch_env(self, name="scratch"):
        d = self.dir / name
        d.mkdir(exist_ok=True)
        p = mock.patch.dict(os.environ, {"AEGIS_SCRATCH_DIRS": str(d)})
        p.start()
        self.addCleanup(p.stop)
        return d

    def test_scratch_is_a_directory_not_a_substring(self):
        self.assertFalse(gate._scratch("/tmp/cand.py"))
        self.assertFalse(gate._scratch("/var/tmp/x/cand.py"))
        self.assertFalse(gate._scratch("/srv/u/proj/tmp/m.py"))
        self.assertFalse(gate._scratch("/tmpfoo/m.py"))
        with mock.patch.dict(os.environ, {"AEGIS_SCRATCH_DIRS": "/srv/scratch"}):
            self.assertTrue(gate._scratch("/srv/scratch/a.py"))
            self.assertFalse(gate._scratch("/srv/scratchy/a.py"))
            self.assertFalse(gate._scratch("/tmp/cand.py"))

    def test_new_files_docs_and_scratch_are_free(self):
        scratch = self.scratch_env()
        self.assertTrue(self.check("write_file", {"path": str(self.dir / "repo" / "new.py")}).allow)
        self.assertTrue(self.check("write_file", {"path": str(self.src("README.md"))}).allow)
        self.assertTrue(self.check("write_file", {"path": str(scratch / "cand.py")}).allow)

    def test_rm_rf_of_a_py_tree_outside_a_repo_is_free_only_inside_scratch(self):
        scratch = self.scratch_env()
        with tempfile.TemporaryDirectory() as plain:  # /tmp: no git above it, not scratch
            for root in (Path(scratch), Path(plain)):
                (root / "tree").mkdir()
                (root / "tree" / "m.py").write_text("x")
            ok = self.check("terminal", {"command": f"rm -rf {scratch}/tree", "workdir": plain})
            self.assertTrue(ok.allow)
            bad = self.check("terminal", {"command": f"rm -rf {plain}/tree", "workdir": plain})
            self.assertEqual((bad.allow, bad.reason), (False, "uncovered"))

    def test_a_caret_that_opens_no_class_still_names_its_files(self):
        for name in ("^a.py", "z.py", "src/Main.py", "src/z.py"):
            self.src(name)
        repo = str(self.dir / "repo")
        git_baseline(repo)
        deletes = [{"command": c, "workdir": repo} for c in ("rm [[^]*", "rm src/[![^-z]*.py")]
        for args in deletes:
            with self.subTest(args["command"]):
                v = self.check("terminal", args)
                self.assertEqual((v.allow, v.reason), (False, "uncovered"), v.message)
        self.covered()
        for args in deletes:
            with self.subTest(args["command"], explored=True):
                self.assertTrue(self.check("terminal", args).allow)

    def test_a_v4a_patch_checks_every_file_it_names(self):
        path = self.src()
        patch = f"*** Begin Patch\n*** Update File: {path}\n@@\n-x\n+y\n*** End Patch"
        v = self.check("patch", {"mode": "patch", "patch": patch})
        self.assertEqual(v.reason, "uncovered")

    def test_glob_sed_and_python_scripts_are_gated(self):
        self.src("a.py")
        wd = str(self.dir / "repo")
        for cmd in (
            "sed -i 's/x/y/' *.py",
            "python3 - <<'EOF'\nfrom pathlib import Path\nPath('a.py').write_text('y')\nEOF",
            "python3 -c \"open('a.py','w').write('y')\"",
            "echo y > a.py",
            "cp /tmp/c.py a.py",
        ):
            with self.subTest(cmd=cmd):
                v = self.check("terminal", {"command": cmd, "workdir": wd})
                self.assertEqual((v.allow, v.reason), (False, "uncovered"))
        self.covered()
        self.assertTrue(
            self.check("terminal", {"command": "sed -i 's/x/y/' *.py", "workdir": wd}).allow
        )

    def test_reading_and_running_are_free(self):
        self.src("a.py")
        wd = str(self.dir / "repo")
        for cmd in ("cat a.py", "python3 a.py", "grep -rn x . | head", "git status", "pytest -q"):
            with self.subTest(cmd=cmd):
                self.assertTrue(self.check("terminal", {"command": cmd, "workdir": wd}).allow)

    def test_unresolved_write_is_blocked_in_a_git_repo_and_allowed_outside_one(self):
        repo = self.dir / "repo"
        repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        cmd = "echo hi > $OUT"
        v = self.check("terminal", {"command": cmd, "workdir": str(repo)})
        self.assertEqual((v.allow, v.reason), (False, "unresolved"))
        with mock.patch.object(probe, "_toplevel", return_value=None):
            self.assertTrue(self.check("terminal", {"command": cmd, "workdir": str(repo)}).allow)

    def test_inside_git_tells_a_repo_from_a_plain_directory(self):
        with tempfile.TemporaryDirectory() as plain:  # /tmp: no git above it
            self.assertIsNone(probe._toplevel(plain))
        repo = self.dir / "r"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        self.assertEqual(probe._toplevel(str(repo)), str(repo))

    def test_git_probe_survives_a_repo_owned_by_someone_else(self):
        repo = self.dir / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        with mock.patch.dict(os.environ, {"GIT_TEST_ASSUME_DIFFERENT_OWNER": "1"}):
            self.assertEqual(probe._toplevel(str(repo)), str(repo))

    def test_bad_input_and_exceptions_block(self):
        self.assertEqual(self.check("write_file", "not a dict").reason, "bad_input")
        self.assertEqual(self.check("write_file", {"path": "a\0b.py"}).reason, "bad_input")
        with mock.patch.object(gate.evidence, "seen", side_effect=RuntimeError("boom")):
            self.assertEqual(self.check("write_file", {"path": "x.py"}).reason, "error")

    def test_applies_agrees_with_check(self):
        for tool, args in (
            ("web_search", {"query": "x"}),
            ("read_file", "not a dict"),
            ("process_manage", {"action": "poll"}),
            ("process_manage", {}),
        ):
            with self.subTest(tool=tool, args=args):
                self.assertFalse(gate.applies(tool, args))
                self.assertEqual(self.check(tool, args), gate.ALLOW)
        for action in ("submit", "write"):
            self.assertTrue(gate.applies("process_manage", {"action": action}))
        for args in ("not a dict", None):
            with self.subTest(args=args):
                self.assertTrue(gate.applies("process_manage", args))
                self.assertEqual(self.check("process_manage", args).reason, "bad_input")

    def test_other_tools_pass_and_the_hook_shape(self):
        self.assertTrue(self.check("web_search", {"query": "x"}).allow)
        self.assertIsNone(gate.ALLOW.as_hook())
        hook = gate.Verdict(False, "no", "uncovered").as_hook()
        self.assertEqual(hook, {"action": "block", "message": "no"})


def fake_ask(probs, calls=None):
    def ask(state, questions, **kw):
        if calls is not None:
            calls.append((state, questions, kw))
        return {
            "answers": {n: {"type": "noul", "noul": probs.get(n, 0.0)} for n in questions},
            "latency_ms": 7,
        }

    return ask


class Languages(Tmp):
    """The gate must not be a Python-only gate."""

    def setUp(self):
        super().setUp()
        self.repo = self.dir / "repo"
        self.repo.mkdir()
        for name in (
            "a.go",
            "a.rs",
            "a.c",
            "a.cpp",
            "a.cs",
            "a.java",
            "a.js",
            "a.ts",
            "a.rb",
            "a.php",
            "a.scala",
            "a.lua",
            "a.pl",
            "a.r",
            "a.dart",
            "a.ex",
            "a.zig",
            "a.kt",
            "a.swift",
            "Makefile",
            "a.hs",
            "a.ml",
            "a.erl",
            "a.sql",
            "a.jl",
            "a.groovy",
            "a.elm",
            "a.nim",
            "a.cr",
            "a.clj",
            "a.fs",
        ):
            (self.repo / name).write_text("x\n")

    def verdict(self, tool, args):
        return gate.check(tool, args, "s", "t")

    def test_every_listed_language_is_gated_when_edited(self):
        for name in sorted(p.name for p in self.repo.iterdir()):
            with self.subTest(file=name):
                v = self.verdict("write_file", {"path": str(self.repo / name), "content": "y"})
                self.assertEqual((v.allow, v.reason), (False, "uncovered"))

    def test_data_and_docs_are_not_gated(self):
        for name in ("a.md", "a.json", "a.txt", "a.yaml", "a.png", "LICENSE"):
            (self.repo / name).write_text("x")
            self.assertTrue(self.verdict("write_file", {"path": str(self.repo / name)}).allow, name)

    def test_inline_scripts_in_other_languages_name_their_target(self):
        cases = {
            "ruby -e \"File.write('a.rb','x')\"": "a.rb",
            "ruby -e \"File.open('a.rb','w'){}\"": "a.rb",
            "perl -e 'open(F,\">a.pl\"); print F 1'": "a.pl",
            "php -r \"file_put_contents('a.php','x');\"": "a.php",
            "lua -e \"io.open('a.lua','w')\"": "a.lua",
            "node -e \"require('fs').writeFileSync('a.js','x')\"": "a.js",
            "deno eval \"Deno.writeTextFile('a.ts','x')\"": "a.ts",
            "Rscript -e \"writeLines('x','a.r')\"": "a.r",
        }
        for cmd, target in cases.items():
            with self.subTest(cmd=cmd):
                got = [os.path.basename(t) for t in shell.scan(cmd, str(self.repo)).targets]
                self.assertEqual(got, [target])

    def test_go_program_from_a_heredoc(self):
        cmd = (
            "go run - <<'EOF'\npackage main\nfunc main(){ os.WriteFile(\"a.go\", nil, 0644) }\nEOF"
        )
        self.assertEqual(
            [os.path.basename(t) for t in shell.scan(cmd, str(self.repo)).targets], ["a.go"]
        )

    def test_a_script_that_computes_its_path_is_unresolved_in_every_language(self):
        for cmd in (
            "ruby -e \"File.write(ARGV[0],'x')\" a.rb",
            "node -e \"require('fs').writeFileSync(process.argv[1],'x')\" a.js",
            "lua -e \"io.open(arg[1],'w')\" a.lua",
        ):
            with self.subTest(cmd=cmd):
                self.assertTrue(shell.scan(cmd, str(self.repo)).unresolved)

    def test_formatters_that_rewrite_name_their_files(self):
        for cmd, target in (
            ("gofmt -w a.go", "a.go"),
            ("prettier --write a.js", "a.js"),
            ("black a.rb", "a.rb"),
            ("rustfmt a.rs", "a.rs"),
            ("ruff check --fix a.pl", "a.pl"),
            ("clang-format -i a.c", "a.c"),
            ("eslint --fix a.ts", "a.ts"),
        ):
            with self.subTest(cmd=cmd):
                got = [os.path.basename(t) for t in shell.scan(cmd, str(self.repo)).targets]
                self.assertEqual(got, [target])

    def test_the_same_tools_without_their_write_flag_only_read(self):
        for cmd in (
            "gofmt -l a.go",
            "gofmt a.go",
            "prettier a.js",
            "black --check a.rb",
            "rustfmt --check a.rs",
            "ruff check a.pl",
            "eslint a.ts",
            "cargo fmt --check",
            "go vet ./...",
            "go build ./...",
        ):
            with self.subTest(cmd=cmd):
                w = shell.scan(cmd, str(self.repo))
                self.assertEqual((w.targets, w.unresolved), ([], False))

    def test_tools_that_rewrite_the_tree_name_nothing_and_are_unresolved(self):
        for cmd in (
            "cargo fmt",
            "cargo fix",
            "go fmt ./...",
            "go mod tidy",
            "dotnet format",
            "mix format",
        ):
            with self.subTest(cmd=cmd):
                self.assertTrue(shell.scan(cmd, str(self.repo)).unresolved)

    def test_patch_names_the_file_it_edits_and_read_only_git_writes_nothing(self):
        self.assertEqual(
            [
                os.path.basename(t)
                for t in shell.scan("patch a.c < fix.diff", str(self.repo)).targets
            ],
            ["a.c"],
        )
        self.assertTrue(shell.scan("patch < fix.diff", str(self.repo)).unresolved)
        for ro in ("git status", "git diff", "git log -1", "git add a.go", "git stash list"):
            w = shell.scan(ro, str(self.repo))
            self.assertEqual((w.targets, w.unresolved), ([], False), ro)

    def test_the_gate_stops_a_formatter_on_an_unread_file_and_lets_it_through_once_read(self):
        cmd = {"command": "gofmt -w a.go", "workdir": str(self.repo)}
        self.assertEqual(self.verdict("terminal", cmd).reason, "uncovered")
        evidence.record("s", "t", "codegraph", str(self.repo))
        self.assertTrue(self.verdict("terminal", cmd).allow)

    def names(self, cmd):
        return [os.path.basename(t) for t in shell.scan(cmd, str(self.repo)).targets]

    def test_formatters_of_every_language_name_their_files(self):
        for cmd, target in (
            ("php-cs-fixer fix a.php", "a.php"),
            ("phpcbf a.php", "a.php"),
            ("google-java-format -i a.java", "a.java"),
            ("google-java-format --replace a.java", "a.java"),
            ("ktfmt a.kt", "a.kt"),
            ("scalafmt a.scala", "a.scala"),
            ("ormolu -i a.hs", "a.hs"),
            ("fourmolu --mode inplace a.hs", "a.hs"),
            ("stylish-haskell -i a.hs", "a.hs"),
            ("zig fmt a.zig", "a.zig"),
            ("deno fmt a.ts", "a.ts"),
            ("csharpier a.cs", "a.cs"),
            ("dotnet csharpier a.cs", "a.cs"),
            ("ocamlformat -i a.ml", "a.ml"),
            ("erlfmt -w a.erl", "a.erl"),
            ("perltidy -b a.pl", "a.pl"),
            ("sqlfluff fix a.sql", "a.sql"),
            ("swift-format -i a.swift", "a.swift"),
            ("swift format -i a.swift", "a.swift"),
            ("nimpretty a.nim", "a.nim"),
            ("crystal tool format a.cr", "a.cr"),
            ("cljfmt fix a.clj", "a.clj"),
            ("fantomas a.fs", "a.fs"),
            ("elm-format --yes a.elm", "a.elm"),
            ("gofumpt -w a.go", "a.go"),
            ("clang-tidy --fix a.cpp", "a.cpp"),
            ("composer exec php-cs-fixer fix a.php", "a.php"),
            ("stack exec -- ormolu -i a.hs", "a.hs"),
            ("dotnet tool run csharpier a.cs", "a.cs"),
            ("go run mvdan.cc/gofumpt@latest -w a.go", "a.go"),
        ):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.names(cmd), [target])

    def test_their_check_modes_only_read(self):
        for cmd in (
            "php-cs-fixer fix --dry-run a.php",
            "google-java-format a.java",
            "scalafmt --test a.scala",
            "ormolu --mode check a.hs",
            "zig fmt --check a.zig",
            "deno fmt --check",
            "csharpier --check a.cs",
            "ocamlformat a.ml",
            "erlfmt a.erl",
            "perltidy a.pl",
            "sqlfluff lint a.sql",
            "swift-format a.swift",
            "ktfmt --dry-run a.kt",
            "elm-format --validate a.elm",
            "crystal tool format --check a.cr",
            "dotnet tool restore",
            "go run .",
            "./gradlew build",
            "./gradlew spotlessCheck",
            "mvn spotless:check",
            "sbt scalafmtCheck",
            "lein cljfmt check",
            "rebar3 compile",
        ):
            with self.subTest(cmd=cmd):
                w = shell.scan(cmd, str(self.repo))
                self.assertEqual((w.targets, w.trees, w.unresolved), ([], [], False))

    def test_build_tool_formatting_tasks_rewrite_the_tree(self):
        for cmd in (
            "./gradlew spotlessApply",
            "./gradlew :app:spotlessApply",
            "gradle ktlintFormat",
            "mvn spotless:apply",
            "./mvnw -q spotless:apply",
            "sbt scalafmtAll",
            "sbt Test/scalafmt",
            "rebar3 fmt",
            "lein cljfmt fix",
        ):
            with self.subTest(cmd=cmd):
                self.assertTrue(shell.scan(cmd, str(self.repo)).unresolved)

    def test_inline_writes_in_more_languages(self):
        for cmd, target in (
            ("groovy -e \"new File('a.groovy').text = 'x'\"", "a.groovy"),
            ("groovy -e \"new File('a.groovy') << 'x'\"", "a.groovy"),
            ('julia -e \'write("a.jl", "x")\'', "a.jl"),
            ('elixir -e \'File.write!("a.ex", "x")\'', "a.ex"),
            ("elixir -e 'File.open(\"a.ex\", [:write])'", "a.ex"),
            ('ghc -e \'writeFile "a.hs" "x"\'', "a.hs"),
            (
                'swift -e \'try! "x".write(toFile: "a.swift", atomically: true, encoding: .utf8)\'',
                "a.swift",
            ),
            (
                'scala -e \'java.nio.file.Files.writeString(java.nio.file.Path.of("a.scala"), "x")\'',
                "a.scala",
            ),
            ('kotlinc -script - <<\'EOF\'\nFile("a.kt").writeText("x")\nEOF', "a.kt"),
            ("dart run - <<'EOF'\nFile('a.dart').writeAsStringSync('x');\nEOF", "a.dart"),
            ('jshell <<\'EOF\'\nnew FileWriter("a.java").write("x");\nEOF', "a.java"),
            ('rust-script -e \'std::fs::write("a.rs", "x").unwrap()\'', "a.rs"),
        ):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.names(cmd), [target])

    def test_reading_in_those_languages_is_not_a_write(self):
        for cmd in (
            "ruby -e \"File.open('a.rb').read\"",
            "elixir -e 'File.open(\"a.ex\")'",
            "groovy -e \"println new File('a.groovy').text\"",
            "kotlinc -script - <<'EOF'\nprintln(File(\"a.kt\").readText())\nEOF",
            "python3 -c \"import sys; sys.stdout.write('a.py')\"",
        ):
            with self.subTest(cmd=cmd):
                w = shell.scan(cmd, str(self.repo))
                self.assertEqual((w.targets, w.unresolved), ([], False))

    def test_a_computed_path_is_unresolved_in_those_languages_too(self):
        for cmd in (
            "kotlinc -script - <<'EOF'\nFile(args[0]).writeText(\"x\")\nEOF",
            "ghc -e 'writeFile path \"x\"'",
            "elixir -e 'File.write!(path, \"x\")'",
        ):
            with self.subTest(cmd=cmd):
                self.assertTrue(shell.scan(cmd, str(self.repo)).unresolved)

    def test_wrappers_do_not_hide_the_tool(self):
        self.assertEqual(
            [
                os.path.basename(t)
                for t in shell.scan("sudo -u alice env FOO=1 gofmt -w a.go", str(self.repo)).targets
            ],
            ["a.go"],
        )
        self.assertEqual(
            [
                os.path.basename(t)
                for t in shell.scan("timeout 30 prettier --write a.js", str(self.repo)).targets
            ],
            ["a.js"],
        )


class Verify(Tmp):
    def setUp(self):
        super().setUp()
        self.repo = self.dir / "repo"
        self.repo.mkdir()
        (self.repo / "a.py").write_text("x = 1\n")
        (self.repo / "notes.md").write_text("n\n")
        git_baseline(self.repo)

    def test_a_script_that_edits_a_file_is_noticed_whatever_the_command_was(self):
        before = verify.snapshot(str(self.repo))
        (self.repo / "a.py").write_text("x = 2\n")  # what `python3 fix.py` would do
        after = verify.snapshot(str(self.repo))
        self.assertEqual(verify.changed(before, after), [str(self.repo / "a.py")])

    def test_a_new_source_file_is_noticed_and_docs_are_not(self):
        before = verify.snapshot(str(self.repo))
        (self.repo / "b.go").write_text("package main\n")
        (self.repo / "notes.md").write_text("changed\n")
        self.assertEqual(
            verify.changed(before, verify.snapshot(str(self.repo))), [str(self.repo / "b.go")]
        )

    def test_nothing_changed_means_nothing_reported(self):
        before = verify.snapshot(str(self.repo))
        self.assertEqual(verify.changed(before, verify.snapshot(str(self.repo))), [])

    def test_a_clean_source_that_a_command_takes_away_is_a_change(self):
        path = self.repo / "a.py"
        for name, take in (
            ("deleted", path.unlink),
            ("renamed", lambda: path.rename(self.repo / "a.txt")),
            ("broken link", lambda: (path.unlink(), path.symlink_to("gone"))),
        ):
            with self.subTest(name):
                path.unlink(missing_ok=True)
                path.write_text("x = 1\n")
                before = verify.snapshot(str(self.repo))
                self.assertNotIn(str(path), before)
                take()
                after = verify.snapshot(str(self.repo), track=before)
                self.assertEqual(verify.changed(before, after), [str(path)])

    def test_a_commit_without_a_content_change_is_not_a_change(self):
        (self.repo / "a.py").write_text("x = 2\n")
        (self.repo / "c.py").write_text("y = 1\n")
        before = verify.snapshot(str(self.repo))
        git_baseline(self.repo)  # commits what is on disk
        after = verify.snapshot(str(self.repo), track=before)
        self.assertEqual(verify.changed(before, after), [])

    def test_outside_a_repo_or_unknown_before_it_says_nothing(self):
        with tempfile.TemporaryDirectory() as plain:
            self.assertIsNone(verify.snapshot(plain))
        self.assertEqual(verify.changed(None, {}), [])
        self.assertEqual(verify.changed({}, None), [])

    def test_a_repo_owned_by_someone_else_is_still_readable(self):
        with mock.patch.dict(os.environ, {"GIT_TEST_ASSUME_DIFFERENT_OWNER": "1"}):
            self.assertIsNotNone(verify.snapshot(str(self.repo)))

    def test_too_many_files_means_silence_not_a_guess(self):
        for i in range(5):
            (self.repo / f"f{i}.py").write_text("x")
        with mock.patch.object(verify, "MAX_FILES", 2):
            self.assertIsNone(verify.snapshot(str(self.repo)))

    def test_scratch_files_are_ignored(self):
        scratch = self.dir / "repo" / "scratch"
        scratch.mkdir()
        with mock.patch.dict(os.environ, {"AEGIS_SCRATCH_DIRS": str(scratch)}):
            before = verify.snapshot(str(self.repo))
            (scratch / "aegis_verify_probe.py").write_text("x")
            after = verify.snapshot(str(self.repo))
        self.assertEqual(verify.changed(before, after), [])


class SubfolderOwnership(Tmp):
    def test_the_git_probe_works_from_a_subfolder_of_a_repo_owned_by_someone_else(self):
        repo = self.dir / "r"
        (repo / "sub" / "deep").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        with mock.patch.dict(os.environ, {"GIT_TEST_ASSUME_DIFFERENT_OWNER": "1"}):
            self.assertEqual(probe._toplevel(str(repo / "sub" / "deep")), str(repo))


class UnresolvedDisambiguation(Tmp):
    def test_disambiguate_unresolved_audits_and_respects_switch(self):
        repo = self.dir / "repo"
        repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        cmd = "python3 - <<'EOF'\nfor f in dynamic: open(f, 'w')\nEOF"

        seen = []

        # Fake System One saying: "No, this command is not a dangerous write (p=0.1)"
        def fake_ask(state, qs, **kw):
            seen.append(state)
            return {"answers": {"is_write": {"type": "noul", "noul": 0.1}}}

        # 1. Default (deterministic veto): blocks regardless of System One, but audits p=0.1
        v_default = gate._check_shell(
            {"command": cmd, "workdir": str(repo)}, set(), session="s", turn="t", ask=fake_ask
        )
        self.assertFalse(v_default.allow)
        self.assertEqual(v_default.reason, "unresolved")

        audits = list(audit.read("unresolved"))
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["is_write"], False)
        self.assertEqual(audits[0]["p"], 0.1)

        # 2. Disambiguate enabled: allows command when System One confirms not a write
        v_assisted = gate._check_shell(
            {"command": cmd, "workdir": str(repo)},
            set(),
            session="s",
            turn="t",
            disambiguate=True,
            ask=fake_ask,
        )
        self.assertTrue(v_assisted.allow)

        state = seen[0]
        top = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--show-toplevel"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        self.assertEqual(
            (state["command"], state["is_untrusted"], state["repo_root"]), (cmd, True, top)
        )
        self.assertEqual(state["cwd"], str(repo))
        self.assertIn("for f in dynamic: open(f, 'w')", state["unresolved_parts"])

    def test_decision_error_blocks_with_full_confidence(self):
        def broken(state, qs, **kw):
            raise client.DecisionError("down")

        self.assertEqual(gate.disambiguate_unresolved({"command": "x"}, ask=broken), (True, 1.0))


class Coverage(Tmp):
    """Writes and reads from a labelled corpus of shell commands run against a real repo."""

    def setUp(self):
        super().setUp()
        self.repo = self.dir / "repo"
        for rel in ("src/app.py", "src/util.py", "web/index.ts", "fix.patch", "README.md"):
            self.src(rel, "a = 1\n")
        git_baseline(self.repo)
        # no model call from a test: an unresolved write counts as a write
        p = mock.patch.object(gate, "disambiguate_unresolved", return_value=(True, 1.0))
        p.start()
        self.addCleanup(p.stop)

    def verdict(self, command, covered=False):
        if covered:
            evidence.record("s", "t", "codegraph", str(self.repo))
        return gate.check("terminal", {"command": command, "workdir": str(self.repo)}, "s", "t")

    def test_in_place_writers_formatters_runners_and_cd_are_seen(self):
        for cmd in (
            "perl -0pi -e 's/a/b/' src/app.py",
            "awk -i inplace '{print}' src/app.py",
            "vim -es -c '%s/a/b/g' -c 'wq' src/app.py",
            "ed -s src/app.py <<< $',s/a/b/\\nw'",
            "dd if=/dev/null of=src/app.py",
            "truncate -s 0 src/app.py",
            "rm src/app.py",
            "rm -rf src",
            "mv src/app.py /tmp/",
            "rsync /etc/hostname src/app.py",
            "curl -so src/app.py https://example.invalid/x",
            "wget -qO src/app.py https://example.invalid/x",
            "git checkout src/app.py",
            "patch -p1 < fix.patch",
            "black .",
            "black src",
            "ruff format .",
            "ruff check --fix src",
            "isort src",
            "gofmt -w .",
            "prettier --write web",
            "npx prettier --write web/index.ts",
            "uv run black src/app.py",
            "python3 -m black src/app.py",
            "cd src && sed -i 's/a/b/' app.py",
            "(cd src && echo x > app.py)",
            "pushd src && echo x > app.py",
            "bash -lc 'echo x > src/app.py'",
            "bash <<'EOF'\necho x > src/app.py\nEOF",
            "x=$(sed -i 's/a/b/' src/app.py)",
            "grep -rl a src | xargs rm",
            "npx --yes prettier@3 -w web/index.ts",
            "for f in src/*.py; do sed -i 's/a/b/' \"$f\"; done",
        ):
            with self.subTest(cmd=cmd):
                self.assertFalse(self.verdict(cmd).allow)

    def test_after_exploring_the_repo_even_unresolved_writes_pass(self):
        for cmd in (
            "black .",
            "cd src && sed -i 's/a/b/' app.py",
            "git apply fix.patch",
            "cargo fmt",
            "find src -name '*.py' -exec sed -i 's/a/b/' {} +",
            "grep -rl a src | xargs sed -i 's/a/b/'",
        ):
            with self.subTest(cmd=cmd):
                self.assertTrue(self.verdict(cmd, covered=True).allow)

    def test_quoting_input_redirects_comparisons_and_comments_are_not_writes(self):
        for cmd in (
            "echo '>' src/app.py",
            "tee /tmp/x.log < src/app.py",
            '[[ "$a" > "$b" ]] && echo yes',
            "(( 3 > 2 )) && echo ok",
            "echo hi # > src/app.py",
            "git apply --check fix.patch",
            "perl -MFile::Find -e 'print 1'",
            "python3 -i",
            "black -l 100 --check src",
            "git checkout main",
            'echo done > "$HOME/.cache/aegis-gate-test.log"',
            "cd src && cat app.py",
            "rm -rf build",
            "find . -name '*.py' -exec grep -l a {} +",
        ):
            with self.subTest(cmd=cmd):
                self.assertTrue(self.verdict(cmd).allow)

    def test_a_directory_without_tracked_source_is_not_code(self):
        (self.repo / "build").mkdir()
        (self.repo / "build" / "gen.py").write_text("x")  # untracked: generated, or new work
        self.assertTrue(self.verdict("black build").allow)
        self.assertFalse(self.verdict("black src").allow)


class RemoteTerminal(Tmp):
    """The files live on the terminal host: the gate asks there, through the terminal itself."""

    def setUp(self):
        super().setUp()
        self.repo = self.dir / "repo"
        self.src("src/app.py", "a = 1\n")
        git_baseline(self.repo)
        self.commands = []

    def host(self):
        def run(
            command, timeout, stdin=None
        ):  # what a remote shell does with the probe: run it elsewhere
            self.commands.append(command)
            done = subprocess.run(
                ["sh", "-c", command], capture_output=True, text=True, timeout=timeout, input=stdin
            )
            return done.returncode, done.stdout

        return workspace.Lazy(lambda: workspace.RemoteWorkspace(str(self.repo), run))

    def test_relative_paths_resolve_on_the_terminal_host(self):
        v = gate.check("write_file", {"path": "src/app.py"}, "s", "t", workspace=self.host())
        self.assertEqual(v.reason, "uncovered")
        self.assertTrue(self.commands[0].startswith("python3 -c"))
        v = gate.check(
            "terminal", {"command": "sed -i 's/a/b/' src/app.py"}, "s", "t", workspace=self.host()
        )
        self.assertEqual(v.reason, "uncovered")

    def test_a_command_that_writes_nothing_never_reaches_the_terminal(self):
        self.assertTrue(
            gate.check(
                "terminal", {"command": "git status && ls"}, "s", "t", workspace=self.host()
            ).allow
        )
        self.assertEqual(self.commands, [])

    def test_an_unreachable_terminal_blocks_and_says_why(self):
        dead = workspace.Lazy(
            lambda: workspace.RemoteWorkspace(
                "/x", lambda c, t, s: (255, "ssh: connection refused")
            )
        )
        v = gate.check("write_file", {"path": "/x/a.py"}, "s", "t", workspace=dead)
        self.assertEqual(v.reason, "error")
        self.assertIn("ssh: connection refused", v.message)

    def test_verify_fingerprints_on_the_terminal_host(self):
        space = self.host().get()
        before = verify.snapshot(str(self.repo), workspace=space)
        (self.repo / "src" / "app.py").write_text("a = 2\n")
        after = verify.snapshot(str(self.repo), workspace=space)
        self.assertEqual(verify.changed(before, after), [str(self.repo / "src" / "app.py")])


class GoneSessionFolder(Tmp):
    """The session's folder was deleted: the shell tools write nothing until a cd leaves it."""

    def setUp(self):
        super().setUp()
        self.repo = self.dir / "repo"
        self.src("src/app.py", "a = 1\n")
        git_baseline(self.repo)
        self.gone = self.repo / "gone"
        self.probes = 0

    def check(self, tool, args, folder=None):
        def run(command, timeout, stdin=None):
            self.probes += 1
            done = subprocess.run(
                ["sh", "-c", command],
                capture_output=True,
                text=True,
                timeout=timeout,
                input=stdin,
                cwd="/",
            )
            return done.returncode, done.stdout

        space = workspace.Lazy(lambda: workspace.RemoteWorkspace(str(folder or self.gone), run))
        return gate.check(tool, args, "s", "t", workspace=space)

    def verdicts(self, cases, expected, folder=None):
        for tool, args in cases:
            with self.subTest(tool=tool, **args):
                v = self.check(tool, args, folder)
                self.assertEqual((v.allow, v.reason), expected, v.message)

    def test_the_probe_says_whether_the_folder_is_gone(self):
        self.assertIs(probe.inspect({"cwd": str(self.gone)})["cwd_gone"], True)
        self.assertIs(probe.inspect({"cwd": str(self.repo)})["cwd_gone"], False)

    def test_absolute_targets_are_checked_as_usual_only_by_the_file_tools(self):
        repo = str(self.repo)
        shell_writes = [
            ("terminal", {"command": f"mkdir -p {self.gone}/src"}),
            ("terminal", {"command": f"rm -rf {repo}/src"}),
        ]
        free = [
            ("write_file", {"path": f"{self.gone}/new.py"}),
        ]
        guarded = [
            ("write_file", {"path": f"{repo}/src/app.py"}),
            ("patch", {"path": f"{repo}/src/app.py"}),
        ]
        relative = [("terminal", {"command": "rm -rf src", "workdir": repo})]
        self.verdicts(relative + shell_writes, GONE)
        self.verdicts(free, (True, "ok"))
        self.verdicts(guarded, (False, "uncovered"))
        evidence.record("s", "t", "codegraph", repo)
        self.verdicts(guarded, (True, "ok"))
        self.verdicts(relative + shell_writes, GONE)

    def shell_writes(self):
        """``(tool, args, verdict with the folder alive and the repo unexplored)``."""
        r = str(self.repo)
        new = f"{r}/new.txt"
        uncovered, ok = (False, "uncovered"), (True, "ok")
        terminal = [
            (f"rm {r}/src/app.py", uncovered),
            (f"rm -rf {r}/src", uncovered),
            (f"echo x > {new}", ok),
            ("cat <<cd\n'\ncd\ncd /missing; rm -rf src\n#'", ok),
            (f'f={r}/notes/a.txt; cat $f; for f in {r}/src/*.py; do rm "$f"; done', ok),
            (f"python3 -c \"open('{r}/../x','w'); open(p,'w')\"", ok),
            (f'echo x > {r}/../y; D=$(echo {r}); tar -xf A -C "$D"', ok),
            (f'D=$(echo {r}); tar -xf A -C "$D"', ok),
            (f'D=$(echo {r}); unzip A -d "$D"', ok),
            (f'D=$(echo {r}); git clone url "$D"', ok),
        ]
        cases = [("terminal", {"command": c}, v) for c, v in terminal]
        cases += [
            ("execute_code", {"code": f"open('{new}', 'w').write('x')"}, ok),
            ("execute_code", {"code": f"open('{r}/src/app.py', 'w')"}, uncovered),
            ("process_manage", {"action": "submit", "data": f"rm -rf {r}/src"}, uncovered),
        ]
        return cases

    def test_every_shell_write_is_refused_without_the_folder(self):
        cases = [(tool, args) for tool, args, _ in self.shell_writes()]
        cases += [
            (tool, {**args, "workdir": str(self.repo)})
            for tool, args in cases
            if tool == "terminal"
        ]
        for explored in (False, True):
            if explored:
                evidence.record("s", "t", "codegraph", str(self.repo))
            with self.subTest(explored=explored):
                self.verdicts(cases, GONE)

    def test_every_shell_write_keeps_its_verdict_in_a_live_folder(self):
        for tool, args, expected in self.shell_writes():
            self.verdicts([(tool, args)], expected, folder=self.repo)
            if tool == "terminal":
                explicit = {**args, "workdir": str(self.repo)}
                self.verdicts([(tool, explicit)], expected, folder=self.repo)

    def test_a_command_without_a_write_passes_without_the_folder(self):
        reads = ("ls", "git status", f"cat {self.repo}/src/app.py", f"cd {self.repo}")
        cases = [("terminal", {"command": c}) for c in reads]
        cases += [(t, {**a, "workdir": str(self.repo)}) for t, a in cases]
        cases.append(("execute_code", {"code": "print('shopt -s extglob enables @( patterns')"}))
        self.verdicts(cases, (True, "ok"))

    def test_the_way_out_that_the_message_teaches_works(self):
        write = [("terminal", {"command": f"rm -rf {self.repo}/src"})]
        cd = [("terminal", {"command": f"cd {self.repo}"})]
        self.verdicts(write, GONE)
        self.verdicts(cd, (True, "ok"))
        # the folder that cd leaves the session in
        self.verdicts(write, (False, "uncovered"), folder=self.repo)
        evidence.record("s", "t", "codegraph", str(self.repo))
        self.verdicts(write, (True, "ok"), folder=self.repo)

    def test_dev_null_is_no_write_without_the_folder(self):
        r = str(self.repo)
        reads = (f"ls {r} 2>/dev/null", f"cd {r} 2>/dev/null", "command -v git >/dev/null")
        self.verdicts([("terminal", {"command": c}) for c in reads], (True, "ok"))
        writes = (f"ls > {r}/out.txt 2>/dev/null", f"rm -rf {r}/src 2>/dev/null")
        self.verdicts([("terminal", {"command": c}) for c in writes], GONE)

    def test_targets_that_move_with_the_folder_are_blocked_even_after_exploring(self):
        evidence.record("s", "t", "codegraph", str(self.repo))
        self.verdicts(
            [
                ("terminal", {"command": "rm -rf src"}),
                ("terminal", {"command": "echo x > src/app.py"}),
                ("terminal", {"command": "mv src /nonexistent-aegis"}),
                ("terminal", {"command": "find . -delete"}),
                (
                    "terminal",
                    {"command": f"rsync -a --remove-source-files src {self.repo}/out/"},
                ),
                ("terminal", {"command": "rm -rf src", "workdir": "sub"}),
                ("terminal", {"command": "rm -rf src", "workdir": "."}),
                ("execute_code", {"code": "open('src/app.py', 'w').write('')"}),
                ("write_file", {"path": "src/app.py"}),
                ("patch", {"path": "src/app.py"}),
                ("patch", {"mode": "patch", "patch": "*** Update File: src/app.py\n"}),
            ],
            (False, "cwd_gone"),
        )

    def test_a_relative_workdir_that_climbs_out_of_the_gone_folder_is_blocked(self):
        # Hermes resolves it from another folder than the one the gate would check
        self.verdicts(
            [
                ("terminal", {"command": "rm -rf src", "workdir": w})
                for w in ("..", "../..", "../src")
            ],
            (False, "cwd_gone"),
        )

    def test_a_target_the_parser_cannot_pin_is_blocked_when_the_folder_is_gone(self):
        src, out = f"{self.repo}/src", f"{self.repo}/out"
        evidence.record("s", "t", "codegraph", str(self.repo))
        self.verdicts(
            [
                ("terminal", {"command": c})
                for c in (
                    "cd .. && cargo fmt",
                    "cd ../.. && cargo fmt",
                    "cd .. && git apply x.patch",
                    "cd ../src && cargo fmt",
                    "pushd .. && git apply x.patch",
                    "cd sub/../.. && cargo fmt",
                    f'find {src} -delete > "$LOG"',
                    f'rsync -a --delete {src}/ {out}/ > "$LOG"',
                    f'find {src} -delete; rsync -a {src}/app.py "$D"',
                    f"find {src} -delete; find {src} -fprint out.py",
                )
            ],
            (False, "cwd_gone"),
        )

    def test_a_v4a_patch_adding_or_moving_a_relative_file_is_blocked(self):
        self.verdicts(
            [
                ("patch", {"mode": "patch", "patch": "*** Add File: new.py\n+x\n"}),
                ("patch", {"mode": "patch", "patch": "*** Move File: src/app.py -> b.py\n"}),
            ],
            (False, "cwd_gone"),
        )

    def test_a_delete_root_does_not_excuse_what_else_moves_with_the_folder(self):
        src = f"{self.repo}/src"
        evidence.record("s", "t", "codegraph", str(self.repo))
        self.verdicts(
            [
                ("terminal", {"command": c})
                for c in (
                    f"find {src} -maxdepth 0 -exec rm -rf src \\;",
                    f"find {src} -exec sh -c 'rm -rf src' \\;",
                    f"find {src} -execdir mv {{}} out \\;",
                    f"find {src} -delete; cargo fmt",
                    f"rsync -a --delete {src}/ out/",
                    f"(cd {self.repo}); cargo fmt",
                    f"cd {self.repo} && cd - && cargo fmt",
                    "ls | xargs rm -rf",
                )
            ],
            (False, "cwd_gone"),
        )

    def test_a_v4a_move_with_one_relative_end_is_blocked(self):
        evidence.record("s", "t", "codegraph", str(self.repo))
        app = f"{self.repo}/src/app.py"
        self.verdicts(
            [
                ("patch", {"mode": "patch", "patch": f"*** Move File: {move}\n"})
                for move in (f"src/app.py -> {self.repo}/b.py", f"{app} -> b.py")
            ],
            (False, "cwd_gone"),
        )

    def test_a_v4a_add_or_move_with_absolute_paths_is_checked_as_usual(self):
        add = {"mode": "patch", "patch": f"*** Add File: {self.repo}/new.py\n+x\n"}
        move = {
            "mode": "patch",
            "patch": f"*** Move File: {self.repo}/src/app.py -> {self.repo}/b.py\n",
        }
        self.verdicts([("patch", add)], (True, "ok"))
        self.verdicts([("patch", move)], (False, "uncovered"))
        evidence.record("s", "t", "codegraph", str(self.repo))
        self.verdicts([("patch", add), ("patch", move)], (True, "ok"))

    def test_rsync_remove_source_files_needs_the_source_explored(self):
        case = [
            ("terminal", {"command": f"rsync -a --remove-source-files src {self.dir}/out/"}),
        ]
        self.verdicts(case, (False, "uncovered"), folder=self.repo)
        evidence.record("s", "t", "codegraph", str(self.repo))
        self.verdicts(case, (True, "ok"), folder=self.repo)

    def test_a_cd_that_may_fail_or_not_run_is_blocked_when_the_folder_is_gone(self):
        evidence.record("s", "t", "codegraph", str(self.repo))
        self.verdicts(
            [
                ("terminal", {"command": c})
                for c in (
                    "cd /missing; rm -rf src",
                    "false && cd /; rm -rf src",
                    "if false; then cd /; fi; rm -rf src",
                    "(cd /); rm -rf src",
                    "bash -c 'cd /missing; rm -rf src'",
                    f"popd; rm -rf {self.repo}/src",
                )
            ],
            GONE,
        )
        self.probes = 0
        self.verdicts([("terminal", {"command": f"cd {self.repo} && ls"})], (True, "ok"))
        self.assertEqual(self.probes, 0)

    def test_the_request_is_built_once_with_the_folder_alive(self):
        case = {"command": "rm -rf src"}
        with_workdir = {**case, "workdir": str(self.repo)}
        with mock.patch.object(
            shell.Plan, "request", autospec=True, side_effect=shell.Plan.request
        ) as built:
            self.verdicts([("terminal", case)], (False, "uncovered"), folder=self.repo)
        self.assertEqual(built.call_count, 1)
        self.verdicts([("terminal", with_workdir)], GONE)

    def test_another_users_home_is_not_an_absolute_path_when_the_folder_is_gone(self):
        self.verdicts([("write_file", {"path": "~aegis-nobody/a.py"})], (False, "cwd_gone"))

    def test_the_users_own_home_by_name_is_checked_like_any_path(self):
        me = pwd.getpwuid(os.getuid())

        def tilde(path):  # through the real home, so nothing is created there
            return f"~{me.pw_name}/{os.path.relpath(path, me.pw_dir)}"

        app, moved = tilde(self.repo / "src" / "app.py"), tilde(self.repo / "b.py")
        self.src("~aegis-nobody/a.py")  # no such user: a folder of that name in the session
        cases = [
            ("write_file", {"path": app}),
            ("patch", {"path": app}),
            ("patch", {"mode": "replace", "path": app, "old_string": "1", "new_string": "2"}),
            ("patch", {"mode": "patch", "patch": f"*** Update File: {app}\n"}),
            ("patch", {"mode": "patch", "patch": f"*** Delete File: {app}\n"}),
            ("patch", {"mode": "patch", "patch": f"*** Move File: {app} -> {moved}\n"}),
            ("write_file", {"path": "~aegis-nobody/a.py"}),
        ]
        self.verdicts(cases, (False, "uncovered"), folder=self.repo)
        evidence.record("s", "t", "codegraph", str(self.repo))
        self.verdicts(cases, (True, "ok"), folder=self.repo)

    def test_a_home_workdir_counts_as_absolute_but_not_for_a_relative_target(self):
        cases = [
            ("terminal", {"command": "rm -rf src", "workdir": "~/repo"}),
            ("terminal", {"command": "rm -rf repo/src", "workdir": "~"}),
        ]
        with mock.patch.dict(os.environ, {"HOME": str(self.dir)}):
            self.verdicts(cases, (False, "uncovered"), folder=self.repo)
            self.verdicts(cases, GONE)
            evidence.record("s", "t", "codegraph", str(self.repo))
            self.verdicts(cases, (True, "ok"), folder=self.repo)
            self.verdicts(cases, GONE)

    def test_a_path_that_climbs_above_the_home_is_found_in_a_live_folder(self):
        name = self.dir.name  # the temporary HOME: ~/../<name> is the home again
        guarded = [
            ("terminal", {"command": c})
            for c in (
                f"rm -rf ~/../{name}/repo/src",
                f"rm -rf $HOME/../{name}/repo/src",
                "rm -rf ~/repo/src",
                "rm -rf ~/repo/x/../src",
            )
        ]
        relative = [("terminal", {"command": f"rm -rf ../{name}/repo/src", "workdir": "~"})]
        free = [("terminal", {"command": "rm -rf ~/repo/nope"})]
        with mock.patch.dict(os.environ, {"HOME": str(self.dir)}):
            self.verdicts(guarded + relative, (False, "uncovered"), folder=self.repo)
            self.verdicts(free, (True, "ok"), folder=self.repo)
            self.verdicts(guarded + free + relative, GONE)
            evidence.record("s", "t", "codegraph", str(self.repo))
            self.verdicts(guarded + free + relative, (True, "ok"), folder=self.repo)
            self.verdicts(guarded + free + relative, GONE)

    def test_a_function_cd_to_an_absolute_folder_is_followed(self):
        repo = str(self.repo)
        guarded = [
            ("terminal", {"command": f"{body}; rm -rf src", "workdir": workdir})
            for folder, workdir in ((repo, repo), ("~/repo", "~/repo"), ("~/repo", repo))
            for body in (
                *(
                    f"f() {{ {cd} {folder}; }}; cd /; f"
                    for cd in ("cd", "cd -P", "cd -L", "cd --", "pushd")
                ),
                f"f() {{ cd {folder}; }}; g() {{ f; }}; cd /; g",
                # defined elsewhere and called from deeper than that
                *(
                    f"cd /; f() {{ {cd} {folder}; }}; cd /usr/share; f"
                    for cd in ("cd -P", "cd -L", "cd --")
                ),
            )
        ]
        read = f"f() {{ cd {repo}; }}; cd /; f; ls src"
        free = [("terminal", {"command": read, "workdir": repo})]
        with mock.patch.dict(os.environ, {"HOME": str(self.dir)}):
            for folder in (self.repo, self.gone):
                expected = GONE if folder == self.gone else (False, "uncovered")
                self.verdicts(guarded, expected, folder=folder)
                self.verdicts(free, (True, "ok"), folder=folder)

    def test_a_subshell_cd_in_a_function_leaves_the_caller_where_it_is(self):
        repo = str(self.repo)
        forms = [
            body
            for folder in (repo, "~/repo")
            for body in (
                f"f() {{ (cd /usr/share && ls); }}; g() {{ cd {folder}; }}; cd /; g; f",
                f"f() {{ (cd /usr/share && ls); }}; g() {{ cd {folder}; f; }}; cd /; g",
                f"f() {{ ( (cd /usr/share); ls ); }}; g() {{ cd {folder}; }}; cd /; g; f",
                f'f() {{ cd {folder}; (cd "$D" && ls); }}; cd /usr/share; f',
                f"f() {{ cd {folder}; (cd /usr/share && ls); }}; cd /usr/share; f",
                f"f() ( cd /usr/share && ls ); cd {folder}; f",
            )
        ]
        # self.dir has no source: only the folder the command ends in can refuse it
        bare = [("terminal", {"command": f"{body}; rm -rf src"}) for body in forms]
        guarded = [(tool, {**args, "workdir": str(self.dir)}) for tool, args in bare]
        only_a_subshell = f"f() {{ (cd {repo} && ls); }}; cd {self.dir}; f; rm -rf src"
        with mock.patch.dict(os.environ, {"HOME": str(self.dir)}):
            self.verdicts(bare, (False, "uncovered"), folder=self.dir)
            self.verdicts(bare, GONE)
            control = [("terminal", {"command": only_a_subshell, "workdir": repo})]
            self.verdicts(guarded, (False, "uncovered"), folder=self.dir)
            self.verdicts(control, (True, "ok"), folder=self.dir)
            self.verdicts(guarded + control, GONE)
            self.verdicts(
                [("terminal", {"command": only_a_subshell})], (True, "ok"), folder=self.repo
            )

    def test_an_unknown_subshell_before_a_cd_that_does_not_run_is_refused(self):
        repo = str(self.repo)
        # self.dir has no source and /x does not exist: only "unresolved" can refuse these
        forms = [
            f"f() {{ {sub}; {cd}; }}; g() {{ cd {repo}; }}; cd /; g; f; rm -rf src"
            for sub in ('(cd "$D" && ls)', "(popd)")
            for cd in ("false && cd /x", "cd /x | cat", "if [ -d no ]; then cd /x; fi")
        ]
        bare = [("terminal", {"command": c}) for c in forms]
        explicit = [(tool, {**args, "workdir": str(self.dir)}) for tool, args in bare]
        only_a_subshell = 'f() { (cd "$D" && ls); }; f; rm -rf src'
        control = [("terminal", {"command": only_a_subshell, "workdir": repo})]
        # no model call from a test: an unresolved write counts as a write
        model = mock.patch.object(gate, "disambiguate_unresolved", return_value=(True, 1.0))
        with model, mock.patch.dict(os.environ, {"HOME": str(self.dir)}):
            self.verdicts(bare, (False, "unresolved"), folder=self.dir)
            self.verdicts(bare, GONE)
            self.verdicts(explicit, (False, "unresolved"), folder=self.dir)
            self.verdicts(control, (False, "uncovered"), folder=self.dir)
            self.verdicts(explicit + control, GONE)

    def test_a_cd_after_a_subshell_cd_is_applied_once(self):
        # bash ends in <repo>; self.dir has no source
        h = "h() { (cd /usr/share && ls); "
        forms = [
            h + "cd repo | cat; }; f() { cd repo; }; f; h",
            h + "false && cd repo; }; f() { cd repo; }; f; h",
            h + "cd repo; }; cd repo; h",
        ]
        bare = [("terminal", {"command": f"{body}; rm -rf src"}) for body in forms]
        explicit = [(tool, {**args, "workdir": str(self.dir)}) for tool, args in bare]
        self.verdicts(bare, (False, "uncovered"), folder=self.dir)
        self.verdicts(explicit, (False, "uncovered"), folder=self.dir)
        self.verdicts(explicit, GONE)
        evidence.record("s", "t", "codegraph", str(self.repo))
        self.verdicts(explicit, (True, "ok"), folder=self.dir)
        self.verdicts(explicit, GONE)

    def in_repo(self, *commands):
        return [("terminal", {"command": c, "workdir": str(self.repo)}) for c in commands]

    def test_after_any_plain_cd_only_a_read_passes_without_the_folder(self):
        scratch = self.dir / "scratch"
        scratch.mkdir()
        os.environ["AEGIS_SCRATCH_DIRS"] = str(scratch)  # Tmp restores the environment
        paths = " ".join(
            f"{scratch}/{p}" for p in ("my-cd/x", "cd/x", "cd-x/y", "a.cd/x", "my_cd/x", "b/cd.py")
        )
        (scratch / "a.py").write_text("x = 1\n")
        writes = self.in_repo(
            f"cd /nonexistent-aegis; rm -rf {paths}",
            f"cd /nonexistent-aegis; rm -rf {scratch}/a.py",
            f"cd /n1; cd /n2; cd /n3; cd /n4; cd /n5; rm -rf {scratch}/a.py",
        )
        read = self.in_repo("cd /nonexistent-aegis && ls")
        self.verdicts(writes + read, (True, "ok"), folder=self.repo)
        self.verdicts(writes, GONE)
        self.verdicts(read, (True, "ok"))

    def glob_repo(self):
        for name in ("src/a.py", "src/b.py", "src/cd/x.py", "sub/c.py"):
            self.src(name, "a = 1\n")
        git_baseline(self.repo)

    def test_a_glob_or_braces_over_a_source_folder_needs_codegraph(self):
        self.glob_repo()
        repo = self.repo
        commands = [f"rm -rf {repo}/{t}" for t in ("s*", "??c", "{src,sub}", "s*/")]
        commands.append(f"rm -f {repo}/src/{{a,b}}.py")
        relative = ["rm -rf s*", "rm -rf ??c", "rm -rf {src,sub}", "rm -rf s*/"]
        relative.append("rm -f src/{a,b}.py")
        absolute = [("terminal", {"command": c}) for c in commands]
        explicit = self.in_repo(*commands, *relative)
        literal, moving = explicit[: len(commands)], explicit[len(commands) :]
        self.verdicts(absolute + literal + moving, (False, "uncovered"), folder=repo)
        self.verdicts(absolute + literal + moving, GONE)
        evidence.record("s", "t", "codegraph", str(repo))
        self.verdicts(absolute + literal + moving, (True, "ok"), folder=repo)
        self.verdicts(absolute + literal + moving, GONE)

    def test_a_glob_over_a_folder_without_source_or_without_recursion_passes(self):
        self.src("docs/notes.txt")
        repo = self.repo
        literal = self.in_repo(f"rm -rf {repo}/d*", f"rm -f {repo}/s*")
        moving = self.in_repo("rm -rf d*", "rm -f s*")
        self.verdicts(literal + moving, (True, "ok"), folder=repo)
        self.verdicts(literal + moving, GONE)

    def unrecorded(self, command):
        def run(command, timeout, stdin=None):
            done = subprocess.run(
                ["sh", "-c", command],
                capture_output=True,
                text=True,
                timeout=timeout,
                input=stdin,
                cwd="/",
            )
            return done.returncode, done.stdout

        space = workspace.Lazy(lambda: workspace.RemoteWorkspace(None, run))
        args = {"command": command, "workdir": str(self.repo)}
        return gate.check("terminal", args, "s", "t", workspace=space)

    def test_a_session_without_a_recorded_folder_does_not_error_on_a_cd(self):
        v = self.unrecorded("cd /nonexistent-aegis; rm -rf src")
        self.assertNotEqual(v.reason, "error", v.message)

    def test_a_session_without_a_recorded_folder_can_still_say_uncovered(self):
        v = self.unrecorded(f"rm -rf {self.repo}/src")
        self.assertEqual((v.allow, v.reason), (False, "uncovered"), v.message)

    def test_a_local_session_standing_in_a_deleted_folder_counts_as_gone(self):
        self.gone.mkdir()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.gone)
        self.gone.rmdir()  # os.getcwd() now raises FileNotFoundError
        repo = str(self.repo)
        commands = (
            "cd /nonexistent-aegis; rm -rf src",
            f"cd /nonexistent-aegis; rm -rf {repo}/src",
            f"rm -rf {repo}/src",
            f"echo x > {repo}/new.txt",
        )
        workdirs = ({}, {"workdir": "src"}, {"workdir": repo})
        writes = [("terminal", {"command": c, **w}) for c in commands for w in workdirs]
        writes.append(("execute_code", {"code": f"open('{repo}/new.txt', 'w').write('x')"}))
        # past the limit the command is not read before the folder is asked, so a read is refused too
        writes += [
            ("terminal", {"command": f"{c}\n#".ljust(gate._LONG_COMMAND + 1, "x"), **w})
            for c in ("ls", f"rm -rf {repo}/src")
            for w in workdirs[:2]
        ]
        reads = [("terminal", {"command": c, **w}) for c in ("ls", "git status") for w in workdirs]

        def check(tool, args):
            space = workspace.Lazy(workspace.LocalWorkspace)
            return gate.check(tool, args, "s", "t", workspace=space)

        for explored in (False, True):
            if explored:
                evidence.record("s", "t", "codegraph", repo)
            for tool, args in writes:
                with self.subTest(explored=explored, tool=tool, **args):
                    v = check(tool, args)
                    self.assertEqual((v.allow, v.reason), GONE, v.message)
                    self.assertEqual(v.message, gate.CWD_GONE)
            for tool, args in reads:
                with self.subTest(explored=explored, tool=tool, **args):
                    self.assertEqual(check(tool, args), gate.ALLOW)

    def test_a_cd_to_its_own_folder_that_does_not_run_leaves_the_caller_where_it_is(self):
        def forms(own, repo):
            return [
                f"{f}; g() {{ cd {repo}; }}; cd /; g; {call}"
                for f, call in (
                    (f"f() {{ false && cd {own}; }}", "f"),
                    (f"f() {{ if false; then cd {own}; fi; }}", "f"),
                    (f"f() {{ [ -d . ] && return; cd {own}; }}", "f"),
                    (f"f() {{ cd {own} | cat; }}", "f"),
                    (f"f() {{ cd {own} & wait; }}", "f"),
                    (f"f() {{ cd {own}; }}", "f | cat"),
                )
            ]

        # self.dir has no source: only the repo, where the caller stays, can refuse these.
        # A workdir is the folder of the definitions, so it is each form's own folder.
        absolute = forms(str(self.dir), str(self.repo))
        home = forms("~", "~/repo")

        def calls(end):
            return [
                ("terminal", {"command": f"{body}; {end}", "workdir": workdir})
                for bodies, workdir in ((absolute, str(self.dir)), (home, "~"))
                for body in bodies
            ]

        bare = [("terminal", {"command": f"{body}; rm -rf src"}) for body in absolute]
        with mock.patch.dict(os.environ, {"HOME": str(self.dir)}):
            self.verdicts(bare, (False, "uncovered"), folder=self.dir)
            self.verdicts(bare, GONE)
            self.verdicts(calls("rm -rf src"), (False, "uncovered"), folder=self.dir)
            self.verdicts(calls("rm -rf src"), GONE)
            for folder in (self.dir, self.gone):
                self.verdicts(calls("ls src"), (True, "ok"), folder=folder)

    def test_a_builtin_cd_that_may_not_run_in_the_caller_keeps_the_workdir_checked(self):
        cases = [
            ("terminal", {"command": f"{cd}; rm -rf src", "workdir": str(self.repo)})
            for folder in ("/", str(self.dir), "~")
            for cd in (f"false && builtin cd {folder}", f"builtin cd {folder} | cat")
        ]
        with mock.patch.dict(os.environ, {"HOME": str(self.dir)}):
            self.verdicts(cases, (False, "uncovered"), folder=self.repo)
            self.verdicts(cases, GONE)

    def test_a_patch_body_is_read_whatever_the_mode_says(self):
        cases = [
            ("patch", {"patch": body})
            for body in (
                "*** Update File: src/app.py\n",
                "*** Delete File: src/app.py\n",
                "*** Move File: src/app.py -> b.py\n",
                "***\u00a0Update\u00a0File:\u00a0src/app.py\n",
            )
        ]
        cases.append(("patch", {"mode": "patch", "patch": cases[-1][1]["patch"]}))
        self.verdicts(cases, (False, "uncovered"), folder=self.repo)
        evidence.record("s", "t", "codegraph", str(self.repo))
        self.verdicts(cases, (True, "ok"), folder=self.repo)

    def test_rsync_to_a_host_still_removes_the_source(self):
        cases = [
            ("terminal", {"command": f"rsync -a {flag} src h:/x"})
            for flag in ("--remove-source-files", "--remove-sent-files")
        ]
        self.verdicts(cases, (False, "uncovered"), folder=self.repo)
        evidence.record("s", "t", "codegraph", str(self.repo))
        self.verdicts(cases, (True, "ok"), folder=self.repo)

    def test_a_read_only_command_passes_without_probing(self):
        self.verdicts([("terminal", {"command": "git status && ls"})], (True, "ok"))
        self.assertEqual(self.probes, 0)

    def test_an_existing_folder_behaves_as_before(self):
        self.verdicts(
            [
                ("terminal", {"command": "rm -rf src"}),
                ("terminal", {"command": "rm -rf src", "workdir": "."}),
                ("write_file", {"path": "src/app.py"}),
            ],
            (False, "uncovered"),
            folder=self.repo,
        )
        evidence.record("s", "t", "codegraph", str(self.repo))
        self.verdicts(
            [("terminal", {"command": "rm -rf src"}), ("write_file", {"path": "src/app.py"})],
            (True, "ok"),
            folder=self.repo,
        )

    def brace_tree(self):
        for name in ("src/a.py", "src/b.py", "sub/c.py", "docs/notes.txt"):
            self.src(name)
        git_baseline(self.repo)
        return str(self.repo)

    def test_braces_and_bash_globs_are_refused_with_the_folder_alive_or_gone(self):
        repo = self.brace_tree()
        commands = [
            c.replace("@/", f"{repo}/")
            for c in (
                "cp @/src/{b,a}.py",
                "ln -sf /x @/src/{a,b}.py",
                "cp -r @/sub/. @/{docs,src}",
                "cp @/src/a.py{.bak,}",
                "mv @/src/a.py{.bak,}",
                "rm {-rf,@/src}",
                "rm -rf @/s[[:alpha:]]c",
                "rm -rf @/s[^x]c",
            )
        ]
        # an extglob has a literal "@" of its own
        commands += [f"rm -rf {repo}/@(src)", f"rm -rf {repo}/!(zz)"]
        cases = [("terminal", {"command": c}) for c in commands]
        self.verdicts(cases, (False, "uncovered"), folder=self.repo)
        self.verdicts(cases, GONE)

    def test_braces_that_write_no_existing_source_pass(self):
        repo = self.brace_tree()
        commands = (f"cp {repo}/src/a.py{{,.new}}", f"rm -rf {repo}/{{docs,none}}")
        self.verdicts([("terminal", {"command": c}) for c in commands], (True, "ok"), self.repo)

    def test_a_negated_subshell_after_a_keyword_is_still_judged(self):
        repo = self.brace_tree()
        commands = (
            f"if !(rm -rf {repo}/src); then :; fi",
            f"{{ !(rm -rf {repo}/src); }}",
            f"time !(rm -rf {repo}/src)",
        )
        self.verdicts(
            [("terminal", {"command": c}) for c in commands], (False, "uncovered"), self.repo
        )

    def test_a_plus_function_or_a_recursive_glob_copy_is_refused_with_the_folder_alive(self):
        self.brace_tree()
        commands = ("a+() { rm -rf src; }; a+", "cp -r sub/* .")
        self.verdicts(
            [("terminal", {"command": c}) for c in commands], (False, "uncovered"), self.repo
        )

    def test_a_flat_glob_copy_or_a_touched_range_passes_with_the_folder_alive(self):
        self.brace_tree()
        self.src("notes/n.txt")
        commands = ("cp notes/* .", "touch log{1..3}.txt")
        self.verdicts([("terminal", {"command": c}) for c in commands], (True, "ok"), self.repo)

    def test_a_cut_recursive_copy_is_refused_and_a_plain_rsync_of_a_glob_passes(self):
        self.brace_tree()
        self.src("sub/src/d.py")
        self.src("notes/n.txt")
        cut = [("terminal", {"command": "cp --recurs sub/* ."})]
        self.verdicts(cut, (False, "uncovered"), self.repo)
        self.verdicts(
            [("terminal", {"command": c}) for c in ("rsync notes/* .", "rsync sub/* .")],
            (True, "ok"),
            self.repo,
        )

    def test_a_write_without_a_literal_target_is_refused_even_with_a_workdir_and_explored(self):
        repo = self.brace_tree()
        self.src("src/cd/x.py")
        self.src("notes/a.txt")
        words = [
            "x=cd; $x /nao-existe; rm -rf src/$x",
            "x=cd; $x /nao-existe; rm -rf src/${x}",
            "x=cd; $x /nao-existe; rm -rf src/$x/x.py",
            "x='cd'; $x /nao-existe; rm -rf src/$x",
            'x="cd"; $x /nao-existe; rm -rf src/$x',
            "x=popd; y=cd; $y /nao-existe; rm -rf src/${y}",
        ]
        words += [f"false && cd /; {c}" for c in words[:2]]
        tools = (
            f"find {repo}/src -delete",
            f"rsync -a --delete {repo}/src/ {repo}/out/",
            f"cd {repo} && cargo fmt",
        )
        commands = (
            *words,
            *tools,
            # a plain cd, run, skipped or failed
            f"cd {repo} && rm -rf src",
            "cd src && rm a.py",
            "cd /nao-existe; rm -rf src",
            "cd /nonexistent-aegis; rm -rf src",
            "false && cd /; rm -rf src",
            "if false; then cd /; fi; rm -rf src",
            "pushd /nonexistent-aegis; rm -rf src",
            "cd /n1; cd /n2; cd /n3; cd /n4; rm -rf src",
            "cd /n1; cd /n2; cd /n3; cd /n4; cd /n5; rm -rf src",
            "cd /missing; rm -rf src/{cd,zz}",
            "cd /missing; rm -rf src/'cd'",
            # spelled so that the search misses it
            "false && cd /; c\\d /nao-existe; rm -rf src",
            "c\\d /nao-existe; cd /n2; rm -rf src",
            "false && cd /; c''d /nao-existe; rm -rf src",
            "c''d /nao-existe; cd /n2; rm -rf src",
            'false && cd /; "pu"shd /nao-existe; rm -rf src',
            '"pu"shd /nao-existe; cd /n2; rm -rf src',
            "sh -c 'cd /; true'; c\\d /nao-existe; rm -rf src",
            "echo cd; c\\d /nao-existe; rm -rf src",
            "command $'\\x63d' sub; rm k.py",
            "x=\\cd; $x /missing-x; rm -rf src/$x",
            "x=\\cd; x=\\cd; $x src; rm a.py",
            # in a variable, eval, trap, alias or callback
            "builtin cd src; rm a.py",
            "eval 'cd src'; rm a.py",
            "f() { eval 'cd src'; }; f; rm a.py",
            "eval 'true && cd sub'; rm k.py",
            "x='true; cd sub'; eval \"$x\"; rm k.py",
            "trap ':; cd sub' DEBUG; rm k.py",
            "x='cd src'; $x; rm a.py",
            "x='cd '; $x src; rm a.py",
            'x="command cd"; $x src; rm a.py',
            "mapfile -c1 -C ':; cd sub; :' x <<< a; rm k.py",
            "readarray -c1 -C ':; cd sub; :' x <<< a; rm k.py",
            'mapfile -c1 -C "$x" y <<< a; rm k.py',
            'readarray -c1 -C "$x" y <<< a; rm k.py',
            "shopt -s expand_aliases\nalias q='true; cd sub'\nq\nrm k.py",
            "shopt -s expand_aliases\nprintf -v 'BASH_ALIASES[q]' 'cd sub'\nq\nrm k.py",
            ": ${ true; cd sub; }; rm k.py",
            "x=${ true; cd sub; }; rm k.py",
            # a sourced script, or a command that may be a cd
            "source ./env.sh; rm a.py",
            ". ./env.sh; rm a.py",
            "X=1 source x; rm a.py",
            "X=1 . x; rm a.py",
            "\\source x; rm a.py",
            "'source' x; rm a.py",
            "time source x; rm a.py",
            "command -p . x; rm a.py",
            "c? src; rm a.py",
            "c[d] src; rm a.py",
            "{c,x}d src; rm a.py",
            "c@(d) src; rm a.py",
            "X=1 c? src; rm a.py",
            "builtin c? src; rm a.py",
            # relative targets with nothing in the way
            "[ -f a.py ] && rm a.py",
            "[[ -f a.py ]] && rm a.py",
            "mapfile -t x < notes/a.txt; echo x > notes/o.txt",
        )
        cases = self.in_repo(*commands)
        parent = f"x=\\cd; $x {self.repo.name}; $x /missing-x; rm -rf src"
        cases.append(("terminal", {"command": parent, "workdir": str(self.dir)}))
        self.verdicts(cases, GONE)
        evidence.record("s", "t", "codegraph", repo)
        self.verdicts(cases, GONE)
        bare = (*tools, f"cd {repo} && rm -rf src")
        self.verdicts([("terminal", {"command": c}) for c in bare], GONE)
        self.assertEqual(self.check(*cases[0]).message, gate.CWD_GONE)

    def test_a_literal_target_beside_a_cd_or_a_test_is_judged_only_in_a_live_folder(self):
        repo = self.brace_tree()
        commands = [f"cd {repo}/src && rm {repo}/src/a.py"]
        commands += [f"{t} && rm {repo}/src/a.py" for t in ("[ -f a.py ]", "[[ -f a.py ]]")]
        commands.append(f"mapfile -t x < notes/a.txt; echo x > {repo}/src/a.py")
        cases = self.in_repo(*commands)
        self.verdicts(cases, (False, "uncovered"), folder=self.repo)
        self.verdicts(cases, GONE)
        evidence.record("s", "t", "codegraph", repo)
        self.verdicts(cases, (True, "ok"), folder=self.repo)
        self.verdicts(cases, GONE)

    def test_the_live_folder_is_not_held_to_literal_targets(self):
        repo = self.brace_tree()
        commands = (
            "false && cd /; c\\d /nao-existe; rm -rf src",
            "c\\d /nao-existe; cd /n2; rm -rf src",
            "false && cd /; c''d /nao-existe; rm -rf src",
            "c''d /nao-existe; cd /n2; rm -rf src",
            'false && cd /; "pu"shd /nao-existe; rm -rf src',
            '"pu"shd /nao-existe; cd /n2; rm -rf src',
            "sh -c 'cd /; true'; c\\d /nao-existe; rm -rf src",
            "echo cd; c\\d /nao-existe; rm -rf src",
            "cd /n1; cd /n2; cd /n3; cd /n4; cd /n5; rm -rf src",
            "cd /nonexistent-aegis; rm -rf src",
        )
        self.verdicts(self.in_repo(*commands), (True, "ok"), folder=self.repo)
        evidence.record("s", "t", "codegraph", repo)
        self.verdicts(self.in_repo("source ./env.sh; rm a.py"), (True, "ok"), folder=self.repo)


class LiveFolderHiddenWrites(Tmp):
    """Writes that a wrong reading of the command hides; the folder exists, the repo is unexplored."""

    def setUp(self):
        super().setUp()
        self.repo = self.src("src/app.py", "a = 1\n").parent.parent

    def verdict(self, command):
        git_baseline(self.repo)
        space = workspace.Lazy(lambda: workspace.LocalWorkspace(str(self.repo)))
        v = gate.check("terminal", {"command": command}, "s", "t", workspace=space)
        return v.allow, v.reason

    def test_a_control_escape_before_a_quote_does_not_hide_the_next_command(self):
        for command in (
            r"echo $'\c\\'; rm -rf src #'",
            r"printf %s $'a\c\\'; sed -i s/a/b/ src/app.py #'",
        ):
            with self.subTest(command):
                self.assertEqual(self.verdict(command), (False, "uncovered"))

    def test_a_long_bracket_glob_still_finds_its_file(self):
        # over 1000 characters of pattern for a 253 character name: one bracket per letter
        for folder, dot, letter in (("many", "", "z"), ("hid", ".", "h")):
            self.src(f"{folder}/{dot}{letter * 250}.py")
        # more than the 1000 hits a glob keeps, all sorting before the file and none source
        for n in range(1001):
            self.src(f"many/{n:04}.txt")
        for folder, dot, letter in (("many", "", "z"), ("hid", ".", "h")):
            with self.subTest(folder):
                name = dot + f"[{letter * 3}]" * 250
                self.assertEqual(self.verdict(f"rm {folder}/{name}.py"), (False, "uncovered"))

    def test_an_extglob_that_only_reads_as_a_command_is_unresolved(self):
        command = "shopt -s extglob\necho @(#|$'\\''); rm -rf src"
        model = mock.patch.object(gate, "disambiguate_unresolved", return_value=(True, 1.0))
        with model:
            self.assertEqual(self.verdict(command), (False, "unresolved"))
        self.assertTrue(shell.parse(command, str(self.repo)).unresolved)


class ExplicitWorkdirReadsOnce(Tmp):
    def test_an_absolute_workdir_reads_the_command_once_and_no_workdir_twice(self):
        repo = self.src().parent
        git_baseline(repo)
        space = workspace.Lazy(lambda: workspace.LocalWorkspace(str(repo)))
        for args, reads in (({"workdir": str(repo)}, 1), ({}, 2)):
            with self.subTest(**args):
                parse = mock.Mock(wraps=shell.parse)
                gate._check_shell(
                    {"command": "rm -rf src", **args}, set(), space=space, parse=parse
                )
                self.assertEqual(parse.call_count, reads, parse.call_args_list)


class LongCommandReadsOnce(Tmp):
    """Without an absolute workdir, a long command is read only from the real folder."""

    def setUp(self):
        super().setUp()
        self.repo = self.src("src/app.py", "a = 1\n").parent.parent
        git_baseline(self.repo)

    def long(self, command, size=gate._LONG_COMMAND + 1):
        return f"{command}\n#".ljust(size, "x")

    def run_shell(self, command, folder=None):
        space = workspace.Lazy(lambda: workspace.LocalWorkspace(str(folder or self.repo)))
        parse = mock.Mock(wraps=shell.parse)
        entries = evidence.seen("s", "")
        v = gate._check_shell({"command": command}, entries, space=space, parse=parse)
        return v, parse

    def test_a_long_write_is_read_once_and_judged_like_the_short_one(self):
        command = self.long("rm -rf src")
        for expected in ((False, "uncovered"), (True, "ok")):
            with self.subTest(expected=expected):
                short, _ = self.run_shell("rm -rf src")
                v, parse = self.run_shell(command)
                self.assertEqual((v.allow, v.reason), expected, v.message)
                self.assertEqual(v, short)
                self.assertEqual(parse.call_args_list, [mock.call(command, str(self.repo))])
            evidence.record("s", "t", "codegraph", str(self.repo))

    def test_a_long_read_only_command_passes_without_inspecting(self):
        with mock.patch.object(workspace.LocalWorkspace, "inspect") as inspect:
            v, _ = self.run_shell(self.long("ls src"))
        self.assertEqual(v, gate.ALLOW)
        inspect.assert_not_called()

    def test_a_short_read_only_command_does_not_ask_for_the_folder(self):
        space = mock.Mock()
        self.assertEqual(gate._check_shell({"command": "ls src"}, set(), space=space), gate.ALLOW)
        space.get.assert_not_called()

    def test_the_length_limit_is_the_last_command_read_twice(self):
        for size, reads in ((gate._LONG_COMMAND, 2), (gate._LONG_COMMAND + 1, 1)):
            command = self.long("rm -rf src", size)
            with self.subTest(size=size):
                self.assertEqual(len(command), size)
                _, parse = self.run_shell(command)
                self.assertEqual(parse.call_count, reads)

    def test_a_long_relative_write_is_refused_when_the_folder_is_gone(self):
        v, _ = self.run_shell(self.long("rm -rf src"), folder=self.repo / "gone")
        self.assertEqual((v.allow, v.reason), (False, "cwd_gone"), v.message)

    def test_a_long_absolute_write_is_refused_when_the_folder_is_gone(self):
        command = self.long(f"rm -rf {self.repo}/src")
        for _ in range(2):  # unexplored, then explored
            v, _parse = self.run_shell(command, folder=self.repo / "gone")
            self.assertEqual((v.allow, v.reason), (False, "cwd_gone"), v.message)
            evidence.record("s", "t", "codegraph", str(self.repo))

    def test_without_the_folder_a_long_command_is_refused_even_when_it_only_reads(self):
        def down():
            raise workspace.ProbeError("terminal down")

        unrecorded = lambda: workspace.RemoteWorkspace(None, mock.Mock())  # noqa: E731
        for factory in (down, unrecorded):
            for command, expected in (
                (self.long("ls src"), (False, "error")),
                (self.long("rm -rf src"), (False, "error")),
                ("ls src", (True, "ok")),
            ):
                with self.subTest(factory=factory.__name__, command=command[:10], n=len(command)):
                    space = workspace.Lazy(factory)
                    v = gate.check("terminal", {"command": command}, "s", "t", workspace=space)
                    self.assertEqual((v.allow, v.reason), expected, v.message)


class LookupCalls(unittest.TestCase):
    def test_questions_use_the_research_model_and_the_caller_can_override(self):
        # Covers: setdefault of model/backup_model in _ask. Breaks: removing it, or overriding the caller's.
        seen = []

        def ask(state, questions, **kw):
            seen.append(kw)
            return {"answers": {"q": {"type": "noul", "noul": 0.5}}}

        research.needs_source("docs do python", ask=ask)
        for kw in seen:
            self.assertEqual(
                (kw["model"], kw["backup_model"]), (research.MODEL, client.BACKUP_MODEL)
            )
        self.assertEqual(research.MODEL, "microsoft/microsoft-decision-1.1")
        seen.clear()
        research.needs_source("docs do python", ask=ask, model="x/y")
        self.assertEqual(
            [(kw["model"], kw["backup_model"]) for kw in seen], [("x/y", client.BACKUP_MODEL)]
        )

    def test_models_cuts_and_the_new_question_text_are_accepted(self):
        self.assertEqual(client.PRIMARY_MODEL, "microsoft/microsoft-decision-1")
        self.assertEqual(client.BACKUP_MODEL, "typesafe/jev-1.14")
        for q in (research.NEEDS_SOURCE,):
            self.assertIn("q", client.check_questions({"q": q}))

    def test_the_questions_send_the_request_and_answer_and_fail_open(self):
        calls = []

        def ask(state, questions, **kw):
            calls.append((state, list(questions)))
            return {"answers": {"q": {"type": "noul", "noul": 0.9}}, "usage": {"cost": 0.00002}}

        self.assertEqual(research.needs_source("docs do python 3.11", ask=ask), (0.9, 0.00002))
        self.assertEqual(calls[0][0], {"user_request": "docs do python 3.11"})
        boom = mock.Mock(side_effect=client.DecisionError("timeout"))
        self.assertEqual(research.needs_source("x", ask=boom), (None, 0.0))
        self.assertEqual(research.needs_source("my password is hunter2", ask=ask), (None, 0.0))
