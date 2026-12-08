"""aegis.gates, offline. Real files in temp dirs; System One replies are faked."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from aegis.core import client  # noqa: E402
from aegis.gates import audit, bots, evidence, followup, gate, research, verify
from aegis.fundamentum import probe, shell, terminal as workspace  # noqa: E402


def git_baseline(repo):
    """A repo whose files are all tracked and clean, built with plumbing (no commit command)."""
    def run(*args, **kw):
        return subprocess.run(["git", "-c", "safe.directory=*", "-C", str(repo), *args],
                              check=True, capture_output=True, text=True, **kw)
    run("init", "-q")
    run("add", "-A")
    tree = run("write-tree").stdout.strip()
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    sha = run("commit-tree", tree, "-m", "init", env=env).stdout.strip()
    run("update-ref", "HEAD", sha)


class Tmp(unittest.TestCase):
    def setUp(self):
        # /tmp is scratch to the gate, so a project under test must live somewhere else
        t = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent, prefix=".gate-")
        self.addCleanup(t.cleanup)
        self.dir = Path(os.path.realpath(t.name))
        env = {k: v for k, v in os.environ.items() if k != "HERMES_HOME"}
        env["HERMES_HOME"] = str(self.dir / "hermes")
        p = mock.patch.dict(os.environ, env, clear=True)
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
        self.assertTrue(self.scan("python3 - <<'EOF'\nfor f in names: f.write_text('x')\nEOF").unresolved)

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
        seen = evidence.seen("s", "t")
        self.assertTrue(evidence.covers(seen, "codegraph", str(self.dir / "repo" / "pkg" / "m.py")))
        self.assertFalse(evidence.covers(seen, "codegraph", str(self.dir / "repo2" / "m.py")))
        self.assertFalse(evidence.covers(seen, "helper-bot", str(self.dir / "repo" / "m.py")))

    def test_a_sibling_directory_with_the_same_prefix_is_not_covered(self):
        evidence.record("s", "t", "codegraph", str(self.dir / "repo"))
        self.assertFalse(evidence.covers(evidence.seen("s", "t"), "codegraph", str(self.dir / "repo-evil" / "m.py")))

    def test_evidence_carries_across_recent_turns_in_same_session(self):
        evidence.record("s", "t1", "codegraph", str(self.dir / "repo"))
        # t2 and t3 still see t1
        self.assertTrue(evidence.covers(evidence.seen("s", "t2"), "codegraph", str(self.dir / "repo" / "m.py")))
        self.assertTrue(evidence.covers(evidence.seen("s", "t3"), "codegraph", str(self.dir / "repo" / "m.py")))
        # a different session does not see it
        self.assertEqual(evidence.seen("s2", "t1"), set())

    def test_a_subagent_inherits_from_the_turn_that_spawned_it(self):
        evidence.record("parent", "t1", "codegraph", str(self.dir / "repo"))
        evidence.link_child("child", "parent", "t1")
        self.assertTrue(evidence.covers(evidence.seen("child", "x"), "codegraph", str(self.dir / "repo" / "m.py")))
        # what the parent looks at in a later turn is not what the child was spawned with
        evidence.record("parent", "t2", "codegraph", str(self.dir / "other"))
        self.assertFalse(evidence.covers(evidence.seen("child", "x"), "codegraph", str(self.dir / "other" / "m.py")))

    def test_bad_input_is_ignored_and_the_store_is_bounded(self):
        evidence.record("", "t", "codegraph", "/x")
        evidence.link_child("a", "a", "t")
        for i in range(evidence._MAX_TURNS + 50):
            evidence.record("s", str(i), "codegraph", "/x")
        self.assertEqual(evidence.seen("", "t"), set())
        self.assertLessEqual(len(evidence._SEEN), evidence._MAX_TURNS)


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
        self.assertTrue(self.check("patch", {"path": str(path), "old_string": "a", "new_string": "b"}).allow)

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
        with tempfile.TemporaryDirectory() as plain:          # /tmp: no git above it, not scratch
            for root in (Path(scratch), Path(plain)):
                (root / "tree").mkdir()
                (root / "tree" / "m.py").write_text("x")
            ok = self.check("terminal", {"command": f"rm -rf {scratch}/tree", "workdir": plain})
            self.assertTrue(ok.allow)
            bad = self.check("terminal", {"command": f"rm -rf {plain}/tree", "workdir": plain})
            self.assertEqual((bad.allow, bad.reason), (False, "uncovered"))

    def test_a_v4a_patch_checks_every_file_it_names(self):
        path = self.src()
        patch = f"*** Begin Patch\n*** Update File: {path}\n@@\n-x\n+y\n*** End Patch"
        v = self.check("patch", {"mode": "patch", "patch": patch})
        self.assertEqual(v.reason, "uncovered")

    def test_glob_sed_and_python_scripts_are_gated(self):
        self.src("a.py")
        wd = str(self.dir / "repo")
        for cmd in ("sed -i 's/x/y/' *.py",
                    "python3 - <<'EOF'\nfrom pathlib import Path\nPath('a.py').write_text('y')\nEOF",
                    "python3 -c \"open('a.py','w').write('y')\"",
                    "echo y > a.py", "cp /tmp/c.py a.py"):
            with self.subTest(cmd=cmd):
                v = self.check("terminal", {"command": cmd, "workdir": wd})
                self.assertEqual((v.allow, v.reason), (False, "uncovered"))
        self.covered()
        self.assertTrue(self.check("terminal", {"command": "sed -i 's/x/y/' *.py", "workdir": wd}).allow)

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
        with tempfile.TemporaryDirectory() as plain:          # /tmp: no git above it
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

    def test_other_tools_pass_and_the_hook_shape(self):
        self.assertTrue(self.check("web_search", {"query": "x"}).allow)
        self.assertIsNone(gate.ALLOW.as_hook())
        hook = gate.Verdict(False, "no", "uncovered").as_hook()
        self.assertEqual(hook, {"action": "block", "message": "no"})


def fake_ask(probs, calls=None):
    def ask(state, questions, **kw):
        if calls is not None:
            calls.append((state, questions, kw))
        return {"answers": {n: {"type": "noul", "noul": probs.get(n, 0.0)} for n in questions}, "latency_ms": 7}
    return ask


class Bots(Tmp):       # Tmp: empty HERMES_HOME, so neither the host's profiles/ nor its agent-mesh members leak in
    def setUp(self):
        super().setUp()
        bots._CONFIG_CACHE.clear()
    def test_every_bot_is_a_yes_no_question_and_all_travel_in_one_call(self):
        calls = []
        r = bots.rank("review this diff", ask=fake_ask({"reviewer-bot": 0.9}, calls))
        self.assertEqual(len(calls), 1)
        # one noul question per bot + 1 ordinal review_depth score question in the same single batch
        self.assertEqual(set(calls[0][1]), set(bots.default_specs()) | {"review_depth"})
        for name, q in calls[0][1].items():
            if name == "review_depth":
                self.assertEqual(q["type"], "score")
            else:
                self.assertEqual(q["type"], "noul")
        self.assertEqual((r.ok, r.latency_ms), (True, 7))

    def test_ranked_best_first_and_ties_are_stable(self):
        r = bots.rank("x", ask=fake_ask({"research-bot": 0.8, "reviewer-bot": 0.8, "tester-bot": 0.2}))
        self.assertEqual([p.bot for p in r.picks][:3], ["research-bot", "reviewer-bot", "tester-bot"])   # tie 0.8: by name
        self.assertEqual(len(r.picks), len(bots.default_specs()))

    def test_recommendation_respects_the_threshold(self):
        r = bots.rank("x", ask=fake_ask({"reviewer-bot": 0.8, "research-bot": 0.6}))
        self.assertEqual([p.bot for p in r.recommended()], ["reviewer-bot"])
        self.assertEqual([p.bot for p in r.recommended(0.5)], ["reviewer-bot", "research-bot"])

    def test_the_default_bar_is_0_7_and_the_boundary_counts(self):
        self.assertEqual(bots.DEFAULT_THRESHOLD, 0.7)
        r = bots.rank("x", ask=fake_ask({"reviewer-bot": 0.7, "research-bot": 0.69}))
        self.assertEqual([p.bot for p in r.recommended()], ["reviewer-bot"])
        self.assertIsNone(bots.advice(bots.rank("x", ask=fake_ask({"reviewer-bot": 0.53}))))

    def test_advice_says_recommendation_and_names_only_the_chosen(self):
        text = bots.advice(bots.rank("x", ask=fake_ask({"reviewer-bot": 0.9, "research-bot": 0.1})))
        self.assertIn("reviewer-bot (0.90)", text)
        self.assertNotIn("research-bot", text)
        self.assertIn("not a requirement", text)

    def test_nothing_clears_the_bar_means_no_advice(self):
        self.assertIsNone(bots.advice(bots.rank("x", ask=fake_ask({}))))

    def test_fails_open_and_says_why(self):
        def boom(*a, **k):
            raise client.DecisionError("timeout")
        r = bots.rank("x", ask=boom)
        self.assertEqual((r.ok, r.reason, r.picks), (False, "timeout", []))
        self.assertIsNone(bots.advice(r))

    def test_empty_and_sensitive_requests_never_leave_the_machine(self):
        calls = []
        self.assertEqual(bots.rank("   ", ask=fake_ask({}, calls)).reason, "empty")
        self.assertEqual(bots.rank("my password is hunter2", ask=fake_ask({}, calls)).reason, "sensitive")
        self.assertEqual(calls, [])

    def test_the_request_is_redacted_and_capped_before_sending(self):
        calls = []
        bots.rank("mail me at a@b.com " + "x" * 5000, ask=fake_ask({}, calls))
        sent = calls[0][0]
        self.assertNotIn("a@b.com", sent)
        self.assertLessEqual(len(sent), bots.MAX_TEXT + 10)

    def test_extra_arguments_reach_the_client(self):
        calls = []
        bots.rank("x", ask=fake_ask({}, calls), timeout=1.5)
        self.assertEqual(calls[0][2], {"timeout": 1.5})


class Followup(Tmp):
    def test_report_counts_followed_unprompted_and_ignored(self):
        followup.recommended("s", "t1", {"helper-bot": 0.9, "research-bot": 0.1})
        followup.used("s", "t1", "helper-bot")
        followup.recommended("s", "t2", {"helper-bot": 0.8, "research-bot": 0.2})
        followup.recommended("s", "t3", {"helper-bot": 0.1, "research-bot": 0.1})
        followup.used("s", "t3", "research-bot")
        r = followup.report()
        self.assertEqual((r["helper-bot"]["recommended"], r["helper-bot"]["followed"], r["helper-bot"]["follow_rate"]), (2, 1, 0.5))
        self.assertEqual((r["research-bot"]["recommended"], r["research-bot"]["unprompted"]), (0, 1))

    def test_no_request_text_is_ever_written(self):
        followup.recommended("s", "t", {"helper-bot": 0.9})
        raw = "".join(p.read_text() for p in audit.folder().glob("bots-*.jsonl"))
        self.assertEqual(set(json.loads(raw)), {"ev", "s", "t", "picks", "ts"})

    def test_old_files_are_removed_and_garbage_lines_skipped(self):
        d = audit.folder()
        d.mkdir(parents=True)
        old = d / "bots-20200101.jsonl"
        old.write_text("{}\n")
        stale = time.time() - 30 * 86400
        os.utime(old, (stale, stale))
        (d / "bots-20990101.jsonl").write_text("not json\n")
        followup.recommended("s", "t", {"helper-bot": 0.9})
        self.assertFalse(old.exists())
        self.assertEqual(followup.report()["helper-bot"]["recommended"], 1)

    def test_an_unwritable_directory_never_raises(self):
        with mock.patch.object(Path, "mkdir", side_effect=OSError("ro")):
            followup.recommended("s", "t", {"helper-bot": 0.9})
            followup.used("s", "t", "helper-bot")


class Languages(Tmp):
    """The gate must not be a Python-only gate."""

    def setUp(self):
        super().setUp()
        self.repo = self.dir / "repo"
        self.repo.mkdir()
        for name in ("a.go", "a.rs", "a.c", "a.cpp", "a.cs", "a.java", "a.js", "a.ts", "a.rb", "a.php",
                     "a.scala", "a.lua", "a.pl", "a.r", "a.dart", "a.ex", "a.zig", "a.kt", "a.swift", "Makefile",
                     "a.hs", "a.ml", "a.erl", "a.sql", "a.jl", "a.groovy", "a.elm", "a.nim", "a.cr", "a.clj", "a.fs"):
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
        cmd = "go run - <<'EOF'\npackage main\nfunc main(){ os.WriteFile(\"a.go\", nil, 0644) }\nEOF"
        self.assertEqual([os.path.basename(t) for t in shell.scan(cmd, str(self.repo)).targets], ["a.go"])

    def test_a_script_that_computes_its_path_is_unresolved_in_every_language(self):
        for cmd in ("ruby -e \"File.write(ARGV[0],'x')\" a.rb",
                    "node -e \"require('fs').writeFileSync(process.argv[1],'x')\" a.js",
                    "lua -e \"io.open(arg[1],'w')\" a.lua"):
            with self.subTest(cmd=cmd):
                self.assertTrue(shell.scan(cmd, str(self.repo)).unresolved)

    def test_formatters_that_rewrite_name_their_files(self):
        for cmd, target in (("gofmt -w a.go", "a.go"), ("prettier --write a.js", "a.js"),
                            ("black a.rb", "a.rb"), ("rustfmt a.rs", "a.rs"), ("ruff check --fix a.pl", "a.pl"),
                            ("clang-format -i a.c", "a.c"), ("eslint --fix a.ts", "a.ts")):
            with self.subTest(cmd=cmd):
                got = [os.path.basename(t) for t in shell.scan(cmd, str(self.repo)).targets]
                self.assertEqual(got, [target])

    def test_the_same_tools_without_their_write_flag_only_read(self):
        for cmd in ("gofmt -l a.go", "gofmt a.go", "prettier a.js", "black --check a.rb", "rustfmt --check a.rs",
                    "ruff check a.pl", "eslint a.ts", "cargo fmt --check", "go vet ./...", "go build ./..."):
            with self.subTest(cmd=cmd):
                w = shell.scan(cmd, str(self.repo))
                self.assertEqual((w.targets, w.unresolved), ([], False))

    def test_tools_that_rewrite_the_tree_name_nothing_and_are_unresolved(self):
        for cmd in ("cargo fmt", "cargo fix", "go fmt ./...", "go mod tidy", "dotnet format", "mix format"):
            with self.subTest(cmd=cmd):
                self.assertTrue(shell.scan(cmd, str(self.repo)).unresolved)

    def test_patch_names_the_file_it_edits_and_read_only_git_writes_nothing(self):
        self.assertEqual([os.path.basename(t) for t in shell.scan("patch a.c < fix.diff", str(self.repo)).targets], ["a.c"])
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
                ("php-cs-fixer fix a.php", "a.php"), ("phpcbf a.php", "a.php"),
                ("google-java-format -i a.java", "a.java"), ("google-java-format --replace a.java", "a.java"),
                ("ktfmt a.kt", "a.kt"), ("scalafmt a.scala", "a.scala"), ("ormolu -i a.hs", "a.hs"),
                ("fourmolu --mode inplace a.hs", "a.hs"), ("stylish-haskell -i a.hs", "a.hs"),
                ("zig fmt a.zig", "a.zig"), ("deno fmt a.ts", "a.ts"), ("csharpier a.cs", "a.cs"),
                ("dotnet csharpier a.cs", "a.cs"), ("ocamlformat -i a.ml", "a.ml"), ("erlfmt -w a.erl", "a.erl"),
                ("perltidy -b a.pl", "a.pl"), ("sqlfluff fix a.sql", "a.sql"), ("swift-format -i a.swift", "a.swift"),
                ("swift format -i a.swift", "a.swift"), ("nimpretty a.nim", "a.nim"),
                ("crystal tool format a.cr", "a.cr"), ("cljfmt fix a.clj", "a.clj"), ("fantomas a.fs", "a.fs"),
                ("elm-format --yes a.elm", "a.elm"), ("gofumpt -w a.go", "a.go"), ("clang-tidy --fix a.cpp", "a.cpp"),
                ("composer exec php-cs-fixer fix a.php", "a.php"), ("stack exec -- ormolu -i a.hs", "a.hs"),
                ("dotnet tool run csharpier a.cs", "a.cs"), ("go run mvdan.cc/gofumpt@latest -w a.go", "a.go")):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.names(cmd), [target])

    def test_their_check_modes_only_read(self):
        for cmd in ("php-cs-fixer fix --dry-run a.php", "google-java-format a.java", "scalafmt --test a.scala",
                    "ormolu --mode check a.hs", "zig fmt --check a.zig", "deno fmt --check", "csharpier --check a.cs",
                    "ocamlformat a.ml", "erlfmt a.erl", "perltidy a.pl", "sqlfluff lint a.sql", "swift-format a.swift",
                    "ktfmt --dry-run a.kt", "elm-format --validate a.elm", "crystal tool format --check a.cr",
                    "dotnet tool restore", "go run .", "./gradlew build", "./gradlew spotlessCheck",
                    "mvn spotless:check", "sbt scalafmtCheck", "lein cljfmt check", "rebar3 compile"):
            with self.subTest(cmd=cmd):
                w = shell.scan(cmd, str(self.repo))
                self.assertEqual((w.targets, w.trees, w.unresolved), ([], [], False))

    def test_build_tool_formatting_tasks_rewrite_the_tree(self):
        for cmd in ("./gradlew spotlessApply", "./gradlew :app:spotlessApply", "gradle ktlintFormat",
                    "mvn spotless:apply", "./mvnw -q spotless:apply", "sbt scalafmtAll", "sbt Test/scalafmt",
                    "rebar3 fmt", "lein cljfmt fix"):
            with self.subTest(cmd=cmd):
                self.assertTrue(shell.scan(cmd, str(self.repo)).unresolved)

    def test_inline_writes_in_more_languages(self):
        for cmd, target in (
                ("groovy -e \"new File('a.groovy').text = 'x'\"", "a.groovy"),
                ("groovy -e \"new File('a.groovy') << 'x'\"", "a.groovy"),
                ("julia -e 'write(\"a.jl\", \"x\")'", "a.jl"),
                ("elixir -e 'File.write!(\"a.ex\", \"x\")'", "a.ex"),
                ("elixir -e 'File.open(\"a.ex\", [:write])'", "a.ex"),
                ("ghc -e 'writeFile \"a.hs\" \"x\"'", "a.hs"),
                ("swift -e 'try! \"x\".write(toFile: \"a.swift\", atomically: true, encoding: .utf8)'", "a.swift"),
                ("scala -e 'java.nio.file.Files.writeString(java.nio.file.Path.of(\"a.scala\"), \"x\")'",
                 "a.scala"),
                ("kotlinc -script - <<'EOF'\nFile(\"a.kt\").writeText(\"x\")\nEOF", "a.kt"),
                ("dart run - <<'EOF'\nFile('a.dart').writeAsStringSync('x');\nEOF", "a.dart"),
                ("jshell <<'EOF'\nnew FileWriter(\"a.java\").write(\"x\");\nEOF", "a.java"),
                ("rust-script -e 'std::fs::write(\"a.rs\", \"x\").unwrap()'", "a.rs")):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.names(cmd), [target])

    def test_reading_in_those_languages_is_not_a_write(self):
        for cmd in ("ruby -e \"File.open('a.rb').read\"", "elixir -e 'File.open(\"a.ex\")'",
                    "groovy -e \"println new File('a.groovy').text\"",
                    "kotlinc -script - <<'EOF'\nprintln(File(\"a.kt\").readText())\nEOF",
                    "python3 -c \"import sys; sys.stdout.write('a.py')\""):
            with self.subTest(cmd=cmd):
                w = shell.scan(cmd, str(self.repo))
                self.assertEqual((w.targets, w.unresolved), ([], False))

    def test_a_computed_path_is_unresolved_in_those_languages_too(self):
        for cmd in ("kotlinc -script - <<'EOF'\nFile(args[0]).writeText(\"x\")\nEOF",
                    "ghc -e 'writeFile path \"x\"'", "elixir -e 'File.write!(path, \"x\")'"):
            with self.subTest(cmd=cmd):
                self.assertTrue(shell.scan(cmd, str(self.repo)).unresolved)

    def test_wrappers_do_not_hide_the_tool(self):
        self.assertEqual([os.path.basename(t) for t in
                          shell.scan("sudo -u alice env FOO=1 gofmt -w a.go", str(self.repo)).targets], ["a.go"])
        self.assertEqual([os.path.basename(t) for t in
                          shell.scan("timeout 30 prettier --write a.js", str(self.repo)).targets], ["a.js"])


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
        (self.repo / "a.py").write_text("x = 2\n")                     # what `python3 fix.py` would do
        after = verify.snapshot(str(self.repo))
        self.assertEqual(verify.changed(before, after), [str(self.repo / "a.py")])

    def test_a_new_source_file_is_noticed_and_docs_are_not(self):
        before = verify.snapshot(str(self.repo))
        (self.repo / "b.go").write_text("package main\n")
        (self.repo / "notes.md").write_text("changed\n")
        self.assertEqual(verify.changed(before, verify.snapshot(str(self.repo))), [str(self.repo / "b.go")])

    def test_nothing_changed_means_nothing_reported(self):
        before = verify.snapshot(str(self.repo))
        self.assertEqual(verify.changed(before, verify.snapshot(str(self.repo))), [])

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


class BrierAndECEMetrics(Tmp):
    def test_perfect_calibration_gives_zero_brier_and_zero_ece(self):
        # 2 events: one predicted 1.0 and used, one predicted 0.0 and not used
        followup.recommended("s", "t1", {"helper-bot": 1.0})
        followup.used("s", "t1", "helper-bot")
        followup.recommended("s", "t2", {"helper-bot": 0.0})
        r = followup.report()
        self.assertEqual(r["helper-bot"]["brier_score"], 0.0)
        self.assertEqual(r["helper-bot"]["ece"], 0.0)

    def test_known_miscalibration_formula(self):
        # 1 event: predicted 0.8 but actually 0.0
        # brier = (0.8 - 0.0)^2 = 0.64
        # ece = |0.0 - 0.8| = 0.8
        followup.recommended("s", "t1", {"helper-bot": 0.8})
        r = followup.report()
        self.assertEqual(r["helper-bot"]["brier_score"], 0.64)
        self.assertEqual(r["helper-bot"]["ece"], 0.8)


class ReviewDepthRouting(unittest.TestCase):
    def test_review_depth_levels_map_to_low_medium_high(self):
        def fake_depth(score_val):
            return lambda state, qs, **kw: {
                "answers": {**{b: {"type": "noul", "noul": 0.9} for b in bots.default_specs()},
                            "review_depth": {"type": "score", "score": score_val}},
                "usage": {"cost": 0.00005},
                "latency_ms": 10,
            }

        r_low = bots.rank("edit", bots.default_specs(), ask=fake_depth(0.8))
        self.assertEqual(r_low.review_depth, "low")
        self.assertIn("suggested review depth: low", bots.advice(r_low))

        r_med = bots.rank("edit", bots.default_specs(), ask=fake_depth(2.0))
        self.assertEqual(r_med.review_depth, "medium")
        self.assertIn("suggested review depth: medium", bots.advice(r_med))

        r_high = bots.rank("edit", bots.default_specs(), ask=fake_depth(2.8))
        self.assertEqual(r_high.review_depth, "high")
        self.assertIn("suggested review depth: high", bots.advice(r_high))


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
        v_default = gate._check_shell({"command": cmd, "workdir": str(repo)}, set(),
                                      session="s", turn="t", ask=fake_ask)
        self.assertFalse(v_default.allow)
        self.assertEqual(v_default.reason, "unresolved")

        audits = list(audit.read("unresolved"))
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["is_write"], False)
        self.assertEqual(audits[0]["p"], 0.1)

        # 2. Disambiguate enabled: allows command when System One confirms not a write
        v_assisted = gate._check_shell({"command": cmd, "workdir": str(repo)}, set(),
                                       session="s", turn="t", disambiguate=True, ask=fake_ask)
        self.assertTrue(v_assisted.allow)

        state = seen[0]
        top = subprocess.run(["git", "-C", str(repo), "rev-parse", "--show-toplevel"],
                             check=True, capture_output=True, text=True).stdout.strip()
        self.assertEqual((state["command"], state["is_untrusted"], state["repo_root"]), (cmd, True, top))
        self.assertEqual(state["cwd"], str(repo))
        self.assertIn("for f in dynamic: open(f, 'w')", state["unresolved_parts"])

    def test_decision_error_blocks_with_full_confidence(self):
        def broken(state, qs, **kw):
            raise client.DecisionError("down")
        self.assertEqual(gate.disambiguate_unresolved({"command": "x"}, ask=broken), (True, 1.0))


class DynamicBotDiscovery(Tmp):
    def test_discover_profiles_lists_directories_excluding_default(self):
        pdir = self.dir / "profiles"
        for name in ("default", ".hidden", "custom-bot", "security-auditor"):
            (pdir / name).mkdir(parents=True)
        found = bots.discover_profiles(pdir)
        self.assertEqual(found, ["custom-bot", "security-auditor"])

    def test_get_active_bots_uses_curated_spec_for_known_profiles(self):
        pdir = self.dir / "profiles"
        (pdir / "reviewer-bot").mkdir(parents=True)
        active = bots.get_active_bots(pdir)
        self.assertIn("reviewer-bot", active)
        self.assertEqual(active["reviewer-bot"]["does"], bots.default_specs()["reviewer-bot"]["does"])

    def test_get_active_bots_derives_spec_for_novel_profiles(self):
        pdir = self.dir / "profiles"
        custom = pdir / "sql-specialist"
        custom.mkdir(parents=True)
        (custom / "profile.yaml").write_text("description: 'Expert in SQL optimization and schemas'\n")
        active = bots.get_active_bots(pdir)
        self.assertIn("sql-specialist", active)
        self.assertEqual(active["sql-specialist"]["does"], "Expert in SQL optimization and schemas")
        self.assertIn("sql-specialist", active["sql-specialist"]["when"])

    def test_rank_filters_to_installed_profiles_only(self):
        pdir = self.dir / "profiles"
        (pdir / "reviewer-bot").mkdir(parents=True)
        # Only reviewer-bot exists, so rank asks only for reviewer-bot
        calls = []
        r = bots.rank("diff", ask=fake_ask({"reviewer-bot": 0.95}, calls), profiles_dir=pdir)
        self.assertEqual(len(calls), 1)
        self.assertIn("reviewer-bot", calls[0][1])
        self.assertNotIn("research-bot", calls[0][1])
        self.assertEqual([p.bot for p in r.picks], ["reviewer-bot"])

MESH_CONFIG = "plugins:\n  entries:\n    agent-mesh:\n      settings:\n        members: {members}\n"


class MeshMembers(Tmp):
    """agent-mesh's allowlist (config.yaml of HERMES_HOME) filters which bots get recommended."""
    def setUp(self):
        super().setUp()
        bots._CONFIG_CACHE.clear()          # module-global cache: never leak a stamp between tests
        self.addCleanup(bots._CONFIG_CACHE.clear)
        self.cfg = self.dir / "hermes" / "config.yaml"
        self.cfg.parent.mkdir(parents=True, exist_ok=True)

    def write_cfg(self, text, mtime):
        self.cfg.write_text(text)
        os.utime(self.cfg, (mtime, mtime))

    # -- get_active_bots filter ------------------------------------------------------------------
    def test_members_keep_only_those_bots_with_specs_override(self):
        specs = {k: {"does": k, "when": "?"} for k in ("reviewer-bot", "tester-bot", "research-bot")}
        got = bots.get_active_bots(specs_override=specs, members=["reviewer-bot", "research-bot"])
        self.assertEqual(sorted(got), ["research-bot", "reviewer-bot"])

    def test_members_keep_only_those_bots_among_installed_profiles(self):
        pdir = self.dir / "profiles"
        for name in ("reviewer-bot", "tester-bot", "research-bot", "custom-bot"):
            (pdir / name).mkdir(parents=True)
        got = bots.get_active_bots(pdir, members=["reviewer-bot", "research-bot"])
        self.assertEqual(sorted(got), ["research-bot", "reviewer-bot"])
        self.assertEqual(got["reviewer-bot"]["does"], bots.default_specs()["reviewer-bot"]["does"])

    def test_members_keep_only_those_bots_without_a_profiles_dir(self):
        got = bots.get_active_bots(self.dir / "nope", members=["reviewer-bot", "research-bot"])
        self.assertEqual(sorted(got), ["research-bot", "reviewer-bot"])
        self.assertEqual(got["research-bot"], bots.default_specs()["research-bot"])

    def test_a_member_without_a_profile_or_spec_is_not_invented(self):
        pdir = self.dir / "profiles"
        (pdir / "reviewer-bot").mkdir(parents=True)
        self.assertEqual(sorted(bots.get_active_bots(pdir, members=["reviewer-bot", "ghost"])), ["reviewer-bot"])

    def test_no_members_and_no_mesh_config_means_no_filter(self):
        self.assertIsNone(bots.mesh_members())               # no config.yaml in the tmp HERMES_HOME
        self.assertEqual(sorted(bots.get_active_bots(members=None)), sorted(bots.default_specs()))
        with mock.patch.object(bots, "mesh_members", return_value=None):
            specs = {"a": {"does": "a", "when": "?"}, "b": {"does": "b", "when": "?"}}
            self.assertEqual(sorted(bots.get_active_bots(specs_override=specs)), ["a", "b"])

    @unittest.skipUnless(__import__("importlib").util.find_spec("ruamel"), "ruamel.yaml not installed")
    def test_members_default_to_the_mesh_config(self):
        self.write_cfg(MESH_CONFIG.format(members="[reviewer-bot, tester-bot]"), 1_000_000)
        self.assertEqual(sorted(bots.get_active_bots()), ["reviewer-bot", "tester-bot"])
        self.assertEqual(sorted(bots.get_active_bots(members=["research-bot"])), ["research-bot"])   # explicit wins

    # -- reading the config ----------------------------------------------------------------------
    @unittest.skipUnless(__import__("importlib").util.find_spec("ruamel"), "ruamel.yaml not installed")
    def test_members_come_from_plugins_entries_agent_mesh_settings(self):
        self.write_cfg(MESH_CONFIG.format(members="[reviewer-bot, research-bot]"), 1_000_000)
        self.assertEqual(bots._members_from_config(), ["reviewer-bot", "research-bot"])
        self.assertEqual(bots.mesh_members(), ["reviewer-bot", "research-bot"])

    def test_missing_or_broken_or_odd_config_reads_as_no_filter_and_never_raises(self):
        self.assertIsNone(bots.mesh_members())                                   # file absent
        with self.assertRaises(Exception):
            bots._members_from_config()                                          # ...and it is mesh_members that swallows
        cases = ["plugins: [unclosed\n  - : :\n", "", "plugins: 3\n",
                 "plugins:\n  entries:\n    other: {}\n",
                 MESH_CONFIG.format(members="[]"),                               # empty list
                 MESH_CONFIG.format(members="reviewer-bot")]                          # a str is not a member list
        for i, text in enumerate(cases):
            with self.subTest(text=text):
                self.write_cfg(text, 1_000_000 + i)
                self.assertIsNone(bots.mesh_members())

    @unittest.skipUnless(__import__("importlib").util.find_spec("ruamel"), "ruamel.yaml not installed")
    def test_the_config_is_reread_only_when_the_mtime_changes(self):
        self.write_cfg(MESH_CONFIG.format(members="[reviewer-bot]"), 1_000_000)
        self.assertEqual(bots.mesh_members(), ["reviewer-bot"])
        # same mtime, different content: the cache answers (no reread)
        self.write_cfg(MESH_CONFIG.format(members="[tester-bot]"), 1_000_000)
        self.assertEqual(bots.mesh_members(), ["reviewer-bot"])
        # new mtime: reread
        os.utime(self.cfg, (1_000_005, 1_000_005))
        self.assertEqual(bots.mesh_members(), ["tester-bot"])

    @unittest.skipUnless(__import__("importlib").util.find_spec("ruamel"), "ruamel.yaml not installed")
    def test_a_config_that_breaks_after_a_good_read_does_not_raise(self):
        self.write_cfg(MESH_CONFIG.format(members="[reviewer-bot]"), 1_000_000)
        self.assertEqual(bots.mesh_members(), ["reviewer-bot"])
        self.write_cfg("plugins: [unclosed\n", 1_000_010)
        self.assertIsNone(bots.mesh_members())
        self.cfg.unlink()
        self.assertIsNone(bots.mesh_members())

    # -- df1e185: unreadable config is logged once; a bot profile starts no bots ------------------
    def test_import_error_disables_the_filter_and_is_logged_exactly_once(self):
        with mock.patch.object(bots, "_members_from_config", side_effect=ImportError("No module named 'ruamel'")):
            self.assertEqual([bots.mesh_members() for _ in range(3)], [None, None, None])
        ev = list(audit.read("bots-skip"))
        self.assertEqual([e["why"] for e in ev], ["mesh_members_unreadable"])
        self.assertIn("ruamel", ev[0]["error"])

    def test_other_errors_stay_silent(self):
        with mock.patch.object(bots, "_members_from_config", side_effect=ValueError("bad")):
            self.assertIsNone(bots.mesh_members())
        self.assertEqual(list(audit.read("bots-skip")), [])

    def home(self, *parts):
        home = self.dir.joinpath(*parts)
        home.mkdir(parents=True)
        return mock.patch.dict(os.environ, {"HERMES_HOME": str(home)})

    def test_inside_a_bot_profile_no_bots_and_rank_never_asks(self):
        calls = []
        with self.home("root", "profiles", "tester-bot"):
            self.assertEqual(bots.get_active_bots(), {})
            r = bots.rank("review this diff", ask=fake_ask({"reviewer-bot": 0.9}, calls))
        self.assertEqual((r.ok, r.reason, calls), (False, "no_bots", []))

    def test_outside_a_bot_profile_the_defaults_remain(self):
        with self.home("root"):
            self.assertEqual(sorted(bots.get_active_bots()), sorted(bots.default_specs()))

    def test_a_bot_profile_with_explicit_inputs_is_not_emptied(self):
        specs = {"a": {"does": "a", "when": "?"}}
        with self.home("root", "profiles", "tester-bot"):
            self.assertEqual(sorted(bots.get_active_bots(specs_override=specs, members=None)), ["a"])
            self.assertEqual(sorted(bots.get_active_bots(members=["reviewer-bot"])), ["reviewer-bot"])
            self.assertEqual(sorted(bots.get_active_bots(self.dir / "nope")), sorted(bots.default_specs()))


class AdviceDepthLine(unittest.TestCase):
    def ranking(self, picks, depth="high"):
        return bots.Ranking([bots.Pick(n, p, n) for n, p in picks], True, review_depth=depth)

    def test_depth_line_when_reviewer_bot_or_tester_bot_is_chosen(self):
        for name in ("reviewer-bot", "tester-bot"):
            with self.subTest(name=name):
                text = bots.advice(self.ranking([(name, 0.9), ("research-bot", 0.1)]))
                self.assertIn("suggested review depth: high", text)
        self.assertIn("suggested review depth: high", bots.advice(self.ranking([("research-bot", 0.9), ("tester-bot", 0.8)])))

    def test_no_depth_line_for_other_bots_or_below_the_bar_or_without_depth(self):
        self.assertNotIn("PROFUNDIDADE", bots.advice(self.ranking([("research-bot", 0.9), ("reviewer-bot", 0.5)])))
        self.assertNotIn("PROFUNDIDADE", bots.advice(self.ranking([("acceptance-bot", 0.9)])))
        self.assertNotIn("PROFUNDIDADE", bots.advice(self.ranking([("reviewer-bot", 0.9)], depth=None)))


if __name__ == "__main__":
    unittest.main()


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
        for cmd in ("perl -0pi -e 's/a/b/' src/app.py", "awk -i inplace '{print}' src/app.py",
                    "vim -es -c '%s/a/b/g' -c 'wq' src/app.py", "ed -s src/app.py <<< $',s/a/b/\\nw'",
                    "dd if=/dev/null of=src/app.py", "truncate -s 0 src/app.py", "rm src/app.py", "rm -rf src",
                    "mv src/app.py /tmp/", "rsync /etc/hostname src/app.py",
                    "curl -so src/app.py https://example.invalid/x", "wget -qO src/app.py https://example.invalid/x",
                    "git checkout src/app.py", "patch -p1 < fix.patch",
                    "black .", "black src", "ruff format .", "ruff check --fix src", "isort src", "gofmt -w .",
                    "prettier --write web", "npx prettier --write web/index.ts", "uv run black src/app.py",
                    "python3 -m black src/app.py", "cd src && sed -i 's/a/b/' app.py", "(cd src && echo x > app.py)",
                    "pushd src && echo x > app.py", "bash -lc 'echo x > src/app.py'",
                    "bash <<'EOF'\necho x > src/app.py\nEOF", "x=$(sed -i 's/a/b/' src/app.py)",
                    "grep -rl a src | xargs rm", "npx --yes prettier@3 -w web/index.ts",
                    "for f in src/*.py; do sed -i 's/a/b/' \"$f\"; done"):
            with self.subTest(cmd=cmd):
                self.assertFalse(self.verdict(cmd).allow)

    def test_after_exploring_the_repo_even_unresolved_writes_pass(self):
        for cmd in ("black .", "cd src && sed -i 's/a/b/' app.py", "git apply fix.patch", "cargo fmt",
                    "find src -name '*.py' -exec sed -i 's/a/b/' {} +", "grep -rl a src | xargs sed -i 's/a/b/'"):
            with self.subTest(cmd=cmd):
                self.assertTrue(self.verdict(cmd, covered=True).allow)

    def test_quoting_input_redirects_comparisons_and_comments_are_not_writes(self):
        for cmd in ("echo '>' src/app.py", "tee /tmp/x.log < src/app.py", "[[ \"$a\" > \"$b\" ]] && echo yes",
                    "(( 3 > 2 )) && echo ok", "echo hi # > src/app.py", "git apply --check fix.patch",
                    "perl -MFile::Find -e 'print 1'", "python3 -i", "black -l 100 --check src", "git checkout main",
                    "echo done > \"$HOME/.cache/aegis-gate-test.log\"", "cd src && cat app.py",
                    "rm -rf build", "find . -name '*.py' -exec grep -l a {} +"):
            with self.subTest(cmd=cmd):
                self.assertTrue(self.verdict(cmd).allow)

    def test_a_directory_without_tracked_source_is_not_code(self):
        (self.repo / "build").mkdir()
        (self.repo / "build" / "gen.py").write_text("x")      # untracked: generated, or new work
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
        def run(command, timeout):        # what a remote shell does with the probe: run it elsewhere
            self.commands.append(command)
            done = subprocess.run(["sh", "-c", command], capture_output=True, text=True, timeout=timeout)
            return done.returncode, done.stdout
        return workspace.Lazy(lambda: workspace.RemoteWorkspace(str(self.repo), run))

    def test_relative_paths_resolve_on_the_terminal_host(self):
        v = gate.check("write_file", {"path": "src/app.py"}, "s", "t", workspace=self.host())
        self.assertEqual(v.reason, "uncovered")
        self.assertTrue(self.commands[0].startswith("python3 -c"))
        v = gate.check("terminal", {"command": "sed -i 's/a/b/' src/app.py"}, "s", "t", workspace=self.host())
        self.assertEqual(v.reason, "uncovered")

    def test_a_command_that_writes_nothing_never_reaches_the_terminal(self):
        self.assertTrue(gate.check("terminal", {"command": "git status && ls"}, "s", "t", workspace=self.host()).allow)
        self.assertEqual(self.commands, [])

    def test_an_unreachable_terminal_blocks_and_says_why(self):
        dead = workspace.Lazy(lambda: workspace.RemoteWorkspace("/x", lambda c, t: (255, "ssh: connection refused")))
        v = gate.check("write_file", {"path": "/x/a.py"}, "s", "t", workspace=dead)
        self.assertEqual(v.reason, "error")
        self.assertIn("ssh: connection refused", v.message)

    def test_verify_fingerprints_on_the_terminal_host(self):
        space = self.host().get()
        before = verify.snapshot(str(self.repo), workspace=space)
        (self.repo / "src" / "app.py").write_text("a = 2\n")
        after = verify.snapshot(str(self.repo), workspace=space)
        self.assertEqual(verify.changed(before, after), [str(self.repo / "src" / "app.py")])


class LookupCalls(unittest.TestCase):
    def test_what_counts_as_consulting_a_source(self):
        yes = [("web_search", {"query": "x"}), ("web_extract", {"urls": ["u"]}), ("browser_navigate", {"url": "u"}),
               ("mcp__context7__query-docs", {}), ("mcp_context7_resolve-library-id", {}),
               ("agent_request", {"bot": "research-bot", "question": "q"}), ("agent_spawn", {"bot": "research-bot"}),
               ("terminal", {"command": "curl -s https://docs.python.org/3.11/library/asyncio.html"}),
               ("terminal", {"command": "pip show requests"}), ("terminal", {"command": "python3 -m pydoc asyncio"}),
               ("terminal", {"command": "kubectl logs --help"}), ("terminal", {"command": "npm view react version"}),
               ("skill_view", {"name": "delegate-bot"}), ("read_file", {"path": "a.py"}),
               ("search_files", {"pattern": "x"}), ("session_search", {"query": "x"})]
        no = [("agent_spawn", {"bot": "helper-bot"}), ("terminal", {"command": "pytest -q"}), ("terminal", {"command": "ls"}),
              ("write_file", {"path": "a"}),
              ("terminal", {"command": "echo curly"})]
        for name, args in yes:
            with self.subTest(name=name, args=args):
                self.assertTrue(research.is_lookup(name, args))
        for name, args in no:
            with self.subTest(name=name, args=args):
                self.assertFalse(research.is_lookup(name, args))

    def test_terminal_reads_of_the_users_systems_count_and_writes_do_not(self):
        # Cobre: _READ_COMMANDS, o lookahead de `>` e _REMOTE. Derruba: tirar qualquer um dos três.
        yes = ["kubectl -n x get pods", "cd x && git log -3", "sudo -u postgres psql -d db -Atc 'select 1'",
               "python3 hermes.py runtime exec -- sh -c 'cat /opt/data/x'", "tail -f app.log",
               "git -C repo diff --stat", "docker logs api", "gh pr checks 8", "echo ok\ncat /etc/os-release",
               "ssh root@10.80.0.2 \"sudo -u postgres psql -d db -Atc 'select 1'\"",
               "ssh -J j@1.2.3.4 root@h 'df -h /x'"]
        no = ["pytest -q", "ls", "echo curly", "cat > notes.txt <<EOF\nx\nEOF", "kubectl apply -f a.yml", "git push",
              "grep foo a.py > out.txt", "kubectl -n x delete pod y", "rm -rf build", "sudo -u x rm -rf /tmp/a",
              "ssh root@h 'systemctl restart nginx'", "ssh root@h 'mkdir -p /x'"]
        for command in yes:
            with self.subTest(yes=command):
                self.assertTrue(research.is_lookup("terminal", {"command": command}))
        for command in no:
            with self.subTest(no=command):
                self.assertFalse(research.is_lookup("terminal", {"command": command}))

    def test_questions_use_the_research_model_and_the_caller_can_override(self):
        # Cobre: setdefault de model/backup_model em _ask. Derruba: removê-lo, ou sobrescrever o do chamador.
        seen = []

        def ask(state, questions, **kw):
            seen.append(kw)
            return {"answers": {"q": {"type": "noul", "noul": 0.5}}}

        research.needs_source("docs do python", ask=ask)
        research.states_facts("pedido", "resposta", ask=ask)
        research.covered_earlier(["q"], "resposta", ask=ask)
        for kw in seen:
            self.assertEqual((kw["model"], kw["backup_model"]), (research.MODEL, client.BACKUP_MODEL))
        self.assertEqual(research.MODEL, "microsoft/microsoft-decision-1.1")
        seen.clear()
        research.needs_source("docs do python", ask=ask, model="x/y")
        research.states_facts("pedido", "resposta", ask=ask, model="x/y", backup_model=None)
        self.assertEqual([(kw["model"], kw["backup_model"]) for kw in seen],
                         [("x/y", client.BACKUP_MODEL), ("x/y", None)])

    def test_models_cuts_and_the_new_question_text_are_accepted(self):
        self.assertEqual(client.PRIMARY_MODEL, "microsoft/microsoft-decision-1")
        self.assertEqual(client.BACKUP_MODEL, "typesafe/jev-1.14")
        self.assertEqual(research.ANSWER_CUT, 0.7)
        for q in (research.NEEDS_SOURCE, research.STATES_FACTS, research.COVERED_EARLIER):
            self.assertIn("q", client.check_questions({"q": q}))

    def test_the_questions_send_the_request_and_answer_and_fail_open(self):
        calls = []

        def ask(state, questions, **kw):
            calls.append((state, list(questions)))
            return {"answers": {"q": {"type": "noul", "noul": 0.9}}, "usage": {"cost": 0.00002}}

        self.assertEqual(research.needs_source("docs do python 3.11", ask=ask), (0.9, 0.00002))
        self.assertEqual(research.states_facts("pedido", "resposta com fatos", ask=ask), (0.9, 0.00002))
        self.assertEqual(calls[0][0], {"user_request": "docs do python 3.11"})
        self.assertEqual(calls[1][0], {"user_request": "pedido", "assistant_answer": "resposta com fatos"})
        # covered_earlier: lista de perguntas + resposta
        self.assertEqual(research.covered_earlier(["q1", "q2"], "resp", ask=ask), (0.9, 0.00002))
        self.assertEqual(calls[2][0], {"earlier_questions": ["q1", "q2"], "assistant_answer": "resp"})
        boom = mock.Mock(side_effect=client.DecisionError("timeout"))
        self.assertEqual(research.needs_source("x", ask=boom), (None, 0.0))
        self.assertEqual(research.needs_source("my password is hunter2", ask=ask), (None, 0.0))
