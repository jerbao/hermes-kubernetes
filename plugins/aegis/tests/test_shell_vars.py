"""Variables assigned in the same command: shell.parse expands the literals, keeps the rest unresolved."""

import os
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from aegis.fundamentum.shell import Plan, parse
from aegis.gates import gate

D = "/tmp/scr"


class ParseVarsTest(unittest.TestCase):
    def ok(self, cmd, *files):
        plan = parse(cmd, "/tmp")
        self.assertEqual((plan.files, plan.unresolved), (list(files), False), cmd)

    def unresolved(self, cmd):
        plan = parse(cmd, "/tmp")
        self.assertTrue(plan.unresolved, cmd)
        self.assertNotIn(f"{D}/f", plan.files, cmd)
        self.assertNotIn("/srv/repo/f", plan.files, cmd)

    def test_name_assigned_twice_stays_unresolved(self):
        self.unresolved(f"B={D}; B=/srv/repo; echo > $B/f")

    def test_value_from_unknown_variable(self):
        self.unresolved("A=$NOPE; echo > $A/f")

    def test_inline_python_path(self):
        self.ok(
            f"B={D}; python3 -c \"from pathlib import Path; Path('$B/f').write_text('1')\"",
            f"{D}/f",
        )

    def test_quoted_value_braced_use(self):
        self.ok(f"B='{D}' && echo > \"${{B}}/f\"", f"{D}/f")

    def test_export(self):
        self.ok(f"export B={D}; tee $B/f", f"{D}/f")

    def test_chained_variables(self):
        self.ok(f"A={D}; B=$A/sub; echo > $B/f", f"{D}/sub/f")

    def test_command_substitution(self):
        self.unresolved("B=$(mktemp -d); echo > $B/f")

    def test_reassigned_to_substitution(self):
        self.unresolved(f"B={D}; B=$(pwd); echo > $B/f")

    def test_use_before_assignment(self):
        self.unresolved(f"echo > $B/f; B={D}")

    def test_unknown_environment_variable(self):
        self.unresolved("echo > $HOME_UNKNOWN_X/f")

    def test_prefix_assignment_not_for_own_command(self):
        self.unresolved(f"B={D} tee $B/f")

    def test_same_variable_pointing_at_repo(self):
        self.ok("B=/srv/repo; echo > $B/f", "/srv/repo/f")

    def test_cd_and_subshell_still_apply(self):
        self.ok("cd /srv/a; echo > f", "/srv/a/f")
        self.ok("B=/srv/r; (cd /srv/a; echo > f); echo > $B/g", "/srv/a/f", "/srv/r/g")

    def test_assignment_inside_script_twice_stays_unresolved(self):
        self.unresolved(f"B={D}; python3 -c \"B='/srv/repo'\"; echo > $B/f")


class PendingTest(unittest.TestCase):
    def pending(self, cmd):
        return parse(cmd, "/tmp").pending

    def test_names_the_segment_not_the_whole_command(self):
        self.assertEqual(self.pending("ls; echo > $UNK/f; pwd"), ["echo > $UNK/f"])

    def test_empty_when_everything_resolves(self):
        plan = parse("B=/srv/r; echo > $B/f", "/tmp")
        self.assertEqual((plan.unresolved, plan.pending), (False, []))

    def test_interpreter_heredoc_body(self):
        self.assertEqual(
            self.pending("python3 - <<'E'\nfor f in dyn: open(f, 'w')\nE"),
            ["for f in dyn: open(f, 'w')"],
        )

    def test_whole_command_when_tokenizing_fails(self):
        cmd = "echo 'unterminated > f"
        plan = parse(cmd, "/tmp")
        self.assertEqual((plan.unresolved, plan.pending), (True, [cmd]))

    def test_one_entry_per_unresolved_segment(self):
        self.assertEqual(self.pending("echo > $A/f; echo > $A/g"), ["echo > $A/f", "echo > $A/g"])

    def test_merge_does_not_duplicate(self):
        a, b = Plan(unresolved=True, pending=["x"]), Plan(unresolved=True, pending=["x", "y"])
        a.merge(b)
        self.assertEqual(a.pending, ["x", "y"])


class UnresolvedStateTest(unittest.TestCase):
    def state(self, command, **kw):
        args = dict(
            cwd="/srv/repo",
            top="/srv/repo",
            scratch=["/tmp/s"],
            targets=["/srv/repo/a"],
            pending=["echo > $X"],
        )
        return gate.unresolved_state(command, **{**args, **kw})

    def test_fields(self):
        self.assertEqual(
            self.state("echo > $X", cwd="/srv/repo/sub"),
            {
                "command": "echo > $X",
                "is_untrusted": True,
                "cwd": "/srv/repo/sub",
                "repo_root": "/srv/repo",
                "scratch_dirs": ["/tmp/s"],
                "resolved_targets": ["/srv/repo/a"],
                "unresolved_parts": ["echo > $X"],
            },
        )

    def test_long_command_arrives_whole(self):
        cmd = "echo > $X; " + "ab " * 700
        self.assertGreater(len(cmd), 2000)
        self.assertEqual(self.state(cmd)["command"], cmd)

    def test_command_cut_only_above_max(self):
        cmd = "x" * 3 + " " + "ab " * gate.MAX_COMMAND
        self.assertLess(len(self.state(cmd)["command"]), len(cmd))

    def test_secret_is_masked_in_command_and_parts(self):
        token = "sk-" + "A1b2C3d4" * 5
        s = self.state(f"curl -H 'Authorization: {token}' > $X", pending=[f"curl {token} > $X"])
        self.assertNotIn(token, s["command"])
        self.assertNotIn(token, s["unresolved_parts"][0])
        self.assertIn("[secret]", s["command"])


class QuestionTest(unittest.TestCase):
    q = gate.UNRESOLVED_QUESTION

    def test_noul_with_true_false_criteria(self):
        self.assertEqual(self.q["type"], "noul")
        self.assertEqual(set(self.q["criteria"]), {"true", "false"})

    def test_text_excludes_git_add_commit_scratch_and_outside(self):
        text = self.q["instructions"]
        self.assertIn("git add and git commit do not count", text)
        self.assertIn(
            "Writing under one of `scratch_dirs` or outside `repo_root` does not count", text
        )


class GateVarsTest(unittest.TestCase):
    def test_scratch_allowed_repo_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = os.path.realpath(tmp)
            scratch, repo = os.path.join(tmp, "scratch"), os.path.join(tmp, "repo")
            os.makedirs(scratch)
            os.makedirs(repo)
            subprocess.run(["git", "init", "-q", repo], check=True)
            open(os.path.join(repo, "m.py"), "w").close()
            with patch.object(gate, "SCRATCH_DIRS", (scratch,)):

                def run(base, name):
                    cmd = f"B={base}; echo x > $B/{name}"
                    return gate._check_shell({"command": cmd, "workdir": tmp}, set())

                self.assertTrue(run(scratch, "m.py").allow)
                verdict = run(repo, "m.py")
                self.assertFalse(verdict.allow)
                self.assertEqual(verdict.reason, "uncovered")


class RunsCwdTest(unittest.TestCase):
    def cwds(self, cmd):
        return [(r.tool, r.cwd) for r in parse(cmd, "/start").runs]

    def test_cd_moves_the_cwd_of_later_runs(self):
        self.assertEqual(self.cwds("cd /a && pytest"), [("pytest", "/a")])

    def test_subshell_cd_does_not_leak_to_the_next_run(self):
        self.assertEqual(
            self.cwds("(cd /a && pytest); pytest"), [("pytest", "/a"), ("pytest", "/start")]
        )

    def tools(self, cmd):
        return [r.tool for r in parse(cmd, "/start").runs]

    def test_function_defined_and_not_called_runs_nothing(self):
        for cmd in (
            "f() { pytest; }; true",
            "function g { pytest; }; true",
            "function g() { pytest; }; true",
            "h() ( pytest ); true",
            "f() {\n  pytest\n}\ntrue",
        ):
            self.assertEqual(self.tools(cmd), ["true"], cmd)

    def test_function_defined_then_called_runs_its_body(self):
        for cmd in (
            "f() { pytest; }; f",
            "function g() { pytest; }; g",
            "h() ( pytest ); h",
            "f() {\n  pytest\n}\nf",
        ):
            self.assertIn("pytest", self.tools(cmd), cmd)

    def test_function_keyword_without_parens_defined_then_called_runs_its_body(self):
        self.assertIn("pytest", self.tools("function g { pytest; }; g"))

    def test_nested_definition_runs_only_when_both_are_called(self):
        cmd = "f() { g() { pytest; }; }; "
        self.assertNotIn("pytest", self.tools(cmd + "f"))
        self.assertIn("pytest", self.tools(cmd + "f; g"))

    def test_file_written_in_an_uncalled_function_body_is_still_a_planned_write(self):
        self.assertIn("/a/f.py", parse("f() { echo x > /a/f.py; }; true", "/start").files)

    def chain(self, n):
        defs = ["a() { pytest; }", "f1() { a; a; }"] + [
            f"f{i}() {{ f{i - 1}; f{i - 1}; }}" for i in range(2, n + 1)
        ]
        return "; ".join(defs) + f"; f{n}"

    def test_doubling_chain_of_functions_stays_small_and_fast(self):
        from aegis.gates import verify

        for n, bound in ((24, 2.0), (200, 5.0)):
            start = time.monotonic()
            plan = parse(self.chain(n), "/start")
            self.assertLess(time.monotonic() - start, bound, n)
            self.assertLess(len(plan.runs), 1000, n)
            self.assertTrue(verify.is_check(self.chain(n)), n)

    def checks_cwds(self, cmd):
        from aegis.gates import verify

        return [r.cwd for r in verify.checks(parse(cmd, "/s"))]

    def test_body_run_keeps_its_cwd_only_when_called_from_where_it_was_defined(self):
        self.assertEqual(self.checks_cwds("t() { pytest; }; cd /r && t"), [None])
        self.assertEqual(self.checks_cwds("t() { pytest; }; (cd /r && t); t"), [None, "/s"])
        self.assertEqual(self.checks_cwds("cd /r && t() { pytest; }; t"), ["/r"])

    def test_redefinition_replaces_the_body(self):
        self.assertEqual(self.checks_cwds("g() { pytest; }; g() { true; }; g"), [])
        self.assertEqual(self.checks_cwds("g() { true; }; g() { pytest; }; g"), ["/s"])

    def test_call_before_the_definition_is_not_seen(self):
        self.assertEqual(self.checks_cwds("f() { g; }; g() { pytest; }; f"), [])

    def all_prev(self, n, first="true"):
        defs = [f"f0() {{ {first}; }}"] + [
            f"f{k}() {{ echo {k}; {'; '.join(f'f{j}' for j in range(k))}; }}" for k in range(1, n)
        ]
        return "; ".join(defs) + f"; f{n - 1}"

    def timed(self, cmd, bound):
        start = time.monotonic()
        plan = parse(cmd, "/s")
        self.assertLess(time.monotonic() - start, bound)
        return plan

    def test_a_call_to_every_earlier_function_parses_in_bounded_time(self):
        from aegis.gates import verify

        plan = self.timed(self.all_prev(170), 3.0)
        self.assertEqual(verify.checks(plan), [])

    def test_a_big_body_that_is_never_called_parses_in_bounded_time(self):
        self.timed("f() { " + "; ".join(f"echo {i}" for i in range(8000)) + "; }; true", 2.0)

    def test_calls_past_the_body_budget_are_not_followed_and_do_not_raise(self):
        from aegis.gates import verify

        plan = self.timed(self.all_prev(170, "pytest"), 3.0)
        self.assertLess(len(plan.runs), 20_000)
        self.assertEqual(
            verify.checks(plan), []
        )  # documented false flag: the check behind the budget is unseen

    def test_a_chain_under_the_budget_still_counts(self):
        self.assertEqual(self.checks_cwds(self.all_prev(5, "pytest")), ["/s"] * 1)

    def test_cd_in_a_body_moves_the_cwd_only_for_a_caller_that_calls_it(self):
        for cmd, want in (
            ("f() { cd /r; }; pytest", ["/s"]),
            ("f() { cd /r; }; f; pytest", [None]),
            ("f() ( cd /r ); f; pytest", ["/s"]),
            ("cd /r; f() { cd /s; }; pytest", ["/r"]),
            ("t() { cd /r && pytest; }; t", ["/r"]),
        ):
            self.assertEqual(self.checks_cwds(cmd), want, cmd)

    def test_a_function_named_like_a_runner_shadows_it(self):
        for cmd in ("pytest() { echo hi; }; pytest", "pytest() { command true; }; true"):
            self.assertEqual(self.checks_cwds(cmd), [], cmd)

    def test_a_wrapper_named_like_its_runner_still_runs_the_binary(self):
        for cmd in (
            "make() { command make test; }; make",
            "pytest() { command pytest -q; }; pytest",
            'ruff() { uvx ruff@0.14.0 "$@"; }; ruff check .',
        ):
            self.assertEqual(self.checks_cwds(cmd), ["/s"], cmd)
        self.assertEqual(self.checks_cwds("pytest() { echo hi; }; pytest"), [])

    def test_consecutive_closing_braces_close_one_body_each(self):
        for cmd, want in (
            ("f() { g() { :; } }; pytest", ["/s"]),
            ("f() { g() { pytest; } }; f; g", ["/s"]),
            ("f() { g() { pytest; } }; true", []),
            ("echo } }; pytest", ["/s"]),
            ("{ { pytest; } }; pytest", ["/s", "/s"]),
        ):
            self.assertEqual(self.checks_cwds(cmd), want, cmd)

    def plan_view(self, cmd):
        p = parse(cmd, "/w")
        return [a.paths for a in p.args], p.copies, p.unresolved

    def seen(self, cmd, start="/w"):
        """(every path the delete gate sees, unresolved)"""
        p = parse(cmd, start)
        return {x for a in p.args for x in a.paths}, p.unresolved

    def test_cd_in_a_called_body_moves_the_caller_where_the_body_lands(self):
        for cmd, args, copies in (
            ("f() { cd /r; }; f; rm -rf tree", [["/r/tree"]], []),
            ("f() { cd /r; rm -rf x; }; f; rm -rf tree", [["/r/x"], ["/r/tree"]], []),
            (
                "function f { cd /r; }; f; mv a /b; cp c d",
                [["/r/a"]],
                [("/b", ["a"]), ("/r/d", ["c"])],
            ),
        ):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.plan_view(cmd), (args, copies, False))

    def test_a_callee_defined_after_its_caller_is_unresolved_but_keeps_the_flat_path(self):
        paths, unresolved = self.seen("g() { f; }; f() { cd /r; }; g; rm x")
        self.assertIn("/r/x", paths)
        self.assertTrue(unresolved)

    def test_the_body_cd_is_replayed_from_the_callers_cwd(self):
        # bash: /q/r/x, /q/x, /r/s/x; the flat path (5af1ae3: a body's cd takes effect where it is written) stays
        for cmd, bash, flat in (
            ("f() { cd r; }; cd /q; f; rm x", "/q/r/x", "/q/x"),
            ("f() { cd ..; }; cd /q/z; f; rm x", "/q/x", "/q/z/x"),
            ("f() { cd /r; cd s; }; cd /q; f; rm x", "/r/s/x", "/q/x"),
        ):
            with self.subTest(cmd=cmd):
                paths, unresolved = self.seen(cmd)
                self.assertLessEqual({bash, flat}, paths)
                self.assertFalse(unresolved)

    def test_a_body_cd_to_an_unknown_dir_leaves_the_delete_unresolved(self):
        paths, unresolved = self.seen("f() { cd $D; }; cd /q; f; rm x")
        self.assertTrue(unresolved)
        self.assertIn("/q/x", paths)

    def test_a_body_cd_does_not_move_a_caller_that_never_calls_it_or_calls_a_subshell(self):
        # bash: /w/x; the flat path of an uncalled body's cd (/r/x) is the extra one 5af1ae3 also gave
        for cmd in ("f() { cd /r; }; rm x", "f() ( cd /r ); f; rm x"):
            with self.subTest(cmd=cmd):
                paths, unresolved = self.seen(cmd)
                self.assertIn("/w/x", paths)
                self.assertFalse(unresolved)

    def test_a_redefined_callee_still_gives_the_path_5af1ae3_gave(self):
        # start /s/w; bash target /s/a/x in 1-4, 5af1ae3 gave the same
        for cmd in (
            "g() { :; }; f() { g; }; g() { cd /s/a; }; f; rm -rf x",
            "f() { g; }; g() { h; }; h() { cd /s/a; }; f; rm -rf x",
            "g() { cd sub; }; f() { g; }; g() { cd /s/a; }; f; rm -rf x",
            "f() { g; }; g() { :; }; g() { h; }; h() { cd /s/a; }; f; rm -rf x",
        ):
            with self.subTest(cmd=cmd):
                self.assertIn("/s/a/x", self.seen(cmd, "/s/w")[0])

    def test_a_call_whose_cd_is_unknown_stays_unresolved_and_keeps_the_flat_path(self):
        # bash: /s/z/y/sub/x, 5af1ae3: /s/z/y/x
        paths, unresolved = self.seen(
            "f() { g; }; g() { cd sub; }; cd /s/z/y; f; f; rm -rf x", "/s/w"
        )
        self.assertTrue(unresolved)
        self.assertIn("/s/z/y/x", paths)

    def test_a_body_that_calls_a_moving_callee_then_cds_keeps_the_bash_path(self):
        # bash: /s/a/sub/x; 5af1ae3: /s/z/y/x
        paths, _ = self.seen("g() { cd /s/a; }; f() { g; cd sub; }; cd /s/z/y; f; rm -rf x", "/s/w")
        self.assertLessEqual({"/s/a/sub/x", "/s/z/y/x"}, paths)

    def test_redefining_a_callee_many_times_stays_fast_and_flat_paths_match_5af1ae3(self):
        n = 2000
        chain = "f0() { cd d; }; " + "; ".join(f"f{k}() {{ f{k - 1}; }}" for k in range(1, n))
        cmd = (
            chain
            + "; "
            + "; ".join(f"f0() {{ cd e{k}; }}; f{n - 1}" for k in range(n))
            + "; rm -rf x"
        )
        start = time.monotonic()
        paths, _ = self.seen(cmd, "/s/w")
        self.assertLess(time.monotonic() - start, 2.0)
        self.assertLessEqual(
            max(map(len, paths)), 10898
        )  # measured on 5af1ae3 with this command: 2000 relative cds at top level

    def test_a_late_wide_call_graph_stays_fast_and_bounded(self):
        n = 150
        defs = [
            f"f{k}() {{ {'; '.join(f'f{j}' for j in range(k + 1, n))}; cd d; }}"
            if k < n - 1
            else f"f{k}() {{ cd d; }}"
            for k in range(n)
        ]
        start = time.monotonic()
        paths, _ = self.seen("; ".join(defs) + "; f0; rm -rf x", "/s/w")
        self.assertLess(time.monotonic() - start, 2.0)
        self.assertLessEqual(max(map(len, paths), default=0), 4096)

    def test_a_check_after_a_cd_body_keeps_an_unknown_cwd(self):
        self.assertEqual(self.checks_cwds("f() { cd /r; }; f; pytest"), [None])

    def checks_cwds_from_w(self, cmd):
        from aegis.gates import verify

        return [r.cwd for r in verify.checks(parse(cmd, "/w"))]

    def test_the_time_keyword_before_a_call_still_calls_the_function(self):
        for cmd, want in (
            ("f() { cd /r; }; time f; pytest", [None]),
            ("f() { cd /r; }; time -p f; pytest", [None]),
            ("f() { pytest; }; time f", ["/w"]),
            ("time pytest", ["/w"]),
            ("pytest() { :; }; time pytest", []),
        ):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.checks_cwds_from_w(cmd), want)

    def test_time_before_a_call_with_a_cd_body_moves_the_caller(self):
        self.assertEqual(
            self.plan_view("f() { cd /r; }; time f; rm -rf tree"), ([["/r/tree"]], [], False)
        )

    def growth_chain(self, n, calls):
        defs = ["f0() { cd d; }"] + [
            f"f{k}() {{ cd d; {'; '.join(f'f{j}' for j in range(max(0, k - calls), k))}; }}"
            for k in range(1, n)
        ]
        return "; ".join(defs) + f"; cd /q; f{n - 1}; rm -rf x"

    def test_replayed_cd_paths_do_not_grow_without_bound(self):
        for n, calls in ((60, 2), (300, 30)):
            with self.subTest(n=n, calls=calls):
                start = time.monotonic()
                args, _, _ = self.plan_view(self.growth_chain(n, calls))
                self.assertLess(time.monotonic() - start, 2.0)
                self.assertTrue(all(len(p) <= 4096 for a in args for p in a))

    def test_a_body_that_moves_and_calls_a_later_defined_moving_body_is_unknown(self):
        paths, unresolved = self.seen("f() { cd /s/a; g; }; g() { cd sub; }; f; rm -rf x", "/s/w")
        self.assertTrue(unresolved)
        self.assertIn("/s/a/sub/x", paths)  # flat; bash: /s/a/sub/x

    def test_exact_paths_are_kept_through_nested_calls_of_moving_bodies(self):
        paths, unresolved = self.seen(
            "f0() { cd d; }; f1() { cd d; f0; }; f2() { cd d; f0; f1; }; cd /q; f2; rm x"
        )
        self.assertIn("/q/d/d/d/d/x", paths)  # bash
        self.assertIn("/q/x", paths)  # flat
        self.assertFalse(unresolved)
        for cmd in (
            "g() { f; }; f() { cd /r; }; cd /q; g; rm x",
            "g() { f; }; f() { cd r; }; cd /q; g; rm x",
        ):
            with self.subTest(cmd=cmd):  # f is defined after g: unresolved, the flat path stays
                paths, unresolved = self.seen(cmd)
                self.assertIn("/q/x", paths)
                self.assertTrue(unresolved)

    def test_a_bare_cd_in_a_body_lands_in_home_and_a_backtick_cd_is_unknown(self):
        paths, unresolved = self.seen("f() { cd; }; cd /q; f; rm x")
        self.assertLessEqual({"~/x", "/q/x"}, paths)
        self.assertFalse(unresolved)
        paths, unresolved = self.seen("f() { cd `pwd`/r; }; cd /q; f; rm x")
        self.assertIn("/q/x", paths)
        self.assertTrue(unresolved)

    def test_function_keyword_body_is_seen_by_the_delete_and_copy_gates_like_the_paren_form(self):
        for cmd in ("function g { rm -rf /x; }; g", "function g { rm -rf /x; }"):
            self.assertEqual([a.paths for a in parse(cmd, "/start").args], [["/x"]], cmd)
        keyword, parens = (
            parse(c, "/start") for c in ("function g { mv a /b; }", "g() { mv a /b; }")
        )
        self.assertEqual(keyword.copies, [("/b", ["a"])])
        self.assertEqual((keyword.args, keyword.copies), (parens.args, parens.copies))


if __name__ == "__main__":
    unittest.main()
