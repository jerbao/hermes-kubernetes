"""A path that climbs above the home keeps its ``~``: only the terminal knows where it lands."""

import os
import shlex
import threading
import unittest
from unittest import mock

from fundamentum import shell
from fundamentum.shell import _path, parse


class HomePathTest(unittest.TestCase):
    def check(self, cases):
        for raw, cwd, expected in cases:
            with self.subTest(raw=raw, cwd=cwd):
                self.assertEqual(_path(raw, cwd), expected)

    def test_climbing_above_the_home_keeps_the_tilde(self):
        self.check(
            [
                ("~/../x", "/w", "~/../x"),
                ("$HOME/../x", "/w", "~/../x"),
                ("${HOME}/../x", "/w", "~/../x"),
                ("../x", "~", "~/../x"),
            ]
        )

    def test_staying_inside_the_home_is_still_normalised(self):
        self.check(
            [
                ("~/a/../b", "/w", "~/b"),
                ("~", "/w", "~"),
                ("~/a/..", "/w", "~"),
            ]
        )

    def test_plain_absolute_and_relative_paths_are_unchanged(self):
        self.check(
            [
                ("/a/b/../c", "/w", "/a/c"),
                ("/a/../..", "/w", "/"),
                ("src", "/w", "/w/src"),
                ("../x", "/w/s", "/w/x"),
                ("../x", ".", "../x"),
                ("src", None, None),
            ]
        )


class FunctionCdTest(unittest.TestCase):
    def paths(self, command, cwd):
        return parse(command, cwd).request()["paths"]

    def test_a_replayed_cd_that_climbs_above_the_home_keeps_the_tilde(self):
        for command in (
            "f() { cd ../..; }; cd ~/c; f; rm -rf src",
            "f() { cd ../..; }; (cd ~/c && f && rm -rf src)",
            "f() { cd ../..; }; g() { f; }; cd ~/c; g; rm -rf src",
        ):
            with self.subTest(command):
                paths = self.paths(command, "~/a/b")
                self.assertIn("~/c/../../src", paths)
                self.assertEqual([p for p in paths if not p.startswith("~/")], [])

    def test_the_replay_does_not_depend_on_the_parsers_own_folder(self):
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir("/")
        paths = self.paths("f() { cd ../..; }; cd ~/a/b/c; f; rm -rf src", "~")
        self.assertIn("~/a/src", paths)

    def lands(self, cwd, cases):
        for command, expected in cases:
            with self.subTest(command, cwd=cwd):
                self.assertIn(expected, self.paths(f"{command}; rm -rf src", cwd))

    def test_an_absolute_cd_to_the_folder_of_the_definition_moves_the_caller(self):
        for folder in ("/w/repo", "~/repo"):
            self.lands(
                folder,
                [
                    (f"f() {{ {cd} {folder}; }}; cd /; f", f"{folder}/src")
                    for cd in ("cd", "cd -P", "cd -L", "cd --", "pushd")
                ]
                + [(f"f() {{ cd {folder}; }}; g() {{ f; }}; cd /; g", f"{folder}/src")],
            )

    def test_options_of_cd_are_not_its_target(self):
        # the caller is deeper than the definition: a cd replayed as relative lands elsewhere
        for target in ("/x", "~/x"):
            self.lands(
                "/w/repo",
                [
                    (f"f() {{ {cd} {target}; }}; cd /a/b/c; f", f"{target}/src")
                    for cd in ("cd -P", "cd -L", "cd --", "pushd")
                ]
                + [(f"f() {{ cd -P {target}; }}; g() {{ f; }}; cd /a/b/c; g", f"{target}/src")],
            )

    def test_a_relative_cd_or_no_cd_in_a_function_is_replayed_from_the_caller(self):
        # /a/src is the line-by-line read, which only ever adds paths
        for command, expected in (
            ("f() { cd sub; }; cd /a; f", ["/a/src", "/a/sub/src"]),
            ("f() { ls; }; cd /a; f", ["/a/src"]),
        ):
            with self.subTest(command):
                self.assertEqual(self.paths(f"{command}; rm -rf src", "/w/repo"), expected)

    def test_a_subshell_cd_in_a_function_does_not_move_the_caller(self):
        self.lands(
            "/w",
            [
                ("f() { (cd /x && ls); }; g() { cd /b; }; cd /a; g; f", "/b/src"),
                ("f() { (cd /x && ls); }; g() { cd /b; f; }; cd /a; g", "/b/src"),
                ("f() { ( (cd /x && ls); ls ); }; g() { cd /b; }; cd /a; g; f", "/b/src"),
                ("f() { (cd /y; (cd /x && ls); ls); }; g() { cd /b; }; cd /a; g; f", "/b/src"),
            ],
        )
        self.lands(
            "~/w",
            [
                ("f() { (cd ~/x && ls); }; g() { cd ~/b; }; cd ~/a; g; f", "~/b/src"),
                ("f() { (cd ~/x && ls); }; g() { cd ~/b; f; }; cd ~/a; g", "~/b/src"),
            ],
        )

    def test_an_unknown_subshell_cd_does_not_make_the_function_unknown(self):
        self.lands(
            "/w",
            [
                ('f() { (cd "$D" && ls); }; g() { cd /b; }; cd /a; g; f', "/b/src"),
                ('f() { cd /b; (cd "$D" && ls); }; cd /a/d/e; f', "/b/src"),
                ('f() { (cd "$D" && ls); cd /b; }; cd /a/d/e; f', "/b/src"),
                ('f() { cd /b; ( (cd "$D"); ls ); }; cd /a/d/e; f', "/b/src"),
            ],
        )

    def test_a_real_cd_beside_a_subshell_still_moves_the_caller(self):
        self.lands(
            "/w",
            [
                ("f() { cd /b; (cd /x && ls); }; cd /a/d/e; f", "/b/src"),
                ("f() { (cd /x && ls); cd /b; }; cd /a/d/e; f", "/b/src"),
                ("f() { cd /b; ( (cd /x); ls ); }; cd /a/d/e; f", "/b/src"),
            ],
        )

    def test_a_cd_after_a_subshell_cd_is_applied_once(self):
        # bash ends in /p/repo
        h = "h() { (cd /x && ls); "
        self.lands(
            "/p",
            [
                (h + "cd repo | cat; }; f() { cd repo; }; f; h", "/p/repo/src"),
                (h + "false && cd repo; }; f() { cd repo; }; f; h", "/p/repo/src"),
                (h + "cd repo; }; cd repo; h", "/p/repo/src"),
            ],
        )

    def test_a_function_with_a_subshell_body_does_not_move_the_caller(self):
        self.lands(
            "/w",
            [
                ("f() ( cd /x && ls ); cd /b; f", "/b/src"),
                ("f() ( cd /x && ls ); g() { cd /b; f; }; cd /a; g", "/b/src"),
            ],
        )

    def not_run(self, own):
        """A function holding a `cd` to ``own`` that does not move the caller, and its call."""
        return [
            (f"f() {{ false && cd {own}; }}", "f"),
            (f"f() {{ if false; then cd {own}; fi; }}", "f"),
            (f"f() {{ [ -d . ] && return; cd {own}; }}", "f"),
            (f"f() {{ cd {own} | cat; }}", "f"),
            (f"f() {{ cd {own} & wait; }}", "f"),
            (f"f() {{ cd {own}; }}", "f | cat"),
        ]

    def test_a_cd_to_its_own_folder_that_does_not_run_keeps_the_callers_folder(self):
        for own, other in (("/w", "/b"), ("~/w", "~/b")):
            self.lands(
                own,
                [
                    (f"{f}; g() {{ cd {other}; }}; cd /a; g; {call}", f"{other}/src")
                    for f, call in self.not_run(own)
                ],
            )

    def test_a_cd_to_its_own_folder_that_runs_is_still_followed(self):
        self.lands(
            "/w",
            [
                ("f() { cd /w; }; g() { cd /b; }; cd /a; g; f", "/w/src"),
                ("f() { cd /w; }; g() { cd /b; f; }; cd /a; g", "/w/src"),
            ],
        )

    def test_an_unknown_subshell_before_a_cd_that_does_not_run_is_not_resolved(self):
        # bash ends in /b, where g left the caller
        for sub in ('(cd "$D" && ls)', "(popd)"):
            for cd in ("false && cd /x", "cd /x | cat", "if [ -d no ]; then cd /x; fi"):
                command = f"f() {{ {sub}; {cd}; }}; g() {{ cd /b; }}; cd /a; g; f; rm -rf src"
                with self.subTest(command):
                    plan = parse(command, "/w")
                    self.assertTrue(plan.unresolved or "/b/src" in plan.request()["paths"])

    def check_cwd(self, command):
        (run,) = [r for r in parse(command, "/w").runs if r.tool == "pytest"]
        return run.cwd

    def test_a_function_cd_to_the_callers_folder_keeps_the_cwd_of_the_next_check(self):
        for command in ("f() { cd /w; }; f; pytest", "f() { cd /w; }; g() { f; }; g; pytest"):
            with self.subTest(command):
                self.assertEqual(self.check_cwd(command), "/w")

    def test_a_function_cd_to_another_folder_drops_the_cwd_of_the_next_check(self):
        for command in ("f() { cd /b; }; f; pytest", "f() { cd sub; }; f; pytest"):
            with self.subTest(command):
                self.assertIsNone(self.check_cwd(command))

    def test_a_check_after_a_call_that_left_another_folder_has_no_cwd(self):
        # bash runs pytest in /b: keeping /w would clear the mark of a repo that was not tested
        t = "t() { pytest; }; "
        for command in (
            "cd /a; f() { cd /b || cd /w; }; cd /w; f; pytest",
            "cd /a; f() { cd /b; false && cd /w; }; cd /w; f; pytest",
            "cd /a; f() { cd /b; cd /w | cat; }; cd /w; f; pytest",
            t + "f() { false && cd /w; }; cd /b; f; t",
            t + "f() { cd /w | cat; }; cd /b; f; t",
            t + "cd /a; f() { false && cd /w; }; cd /b; f; t",
        ):
            with self.subTest(command):
                self.assertIsNone(self.check_cwd(command))

    def test_the_second_read_does_not_repeat_the_runs(self):
        for f, call in [*self.not_run("/w"), ("f() { cd /w; }", "f")]:
            command = f"{f}; g() {{ cd /b; }}; cd /a; g; {call}; rm -rf src"
            with self.subTest(command):
                tools = [run.tool for run in parse(command, "/w").runs]
                self.assertEqual((tools.count("f"), tools.count("rm")), (1, 1))


class SecondReadingTest(unittest.TestCase):
    CD = "f() { cd /w; }; f"  # a `cd` to the folder it is in: parse reads the command twice

    def test_targets_inside_substitutions_and_shell_heredocs_stay_in_the_plan(self):
        command = f"{self.CD}; echo $(rm -rf a); echo `rm -rf b`; bash <<E\nrm -rf c\nE\n"
        self.assertIs(shell._parse(command, "/w", 0, True)[1], True)
        paths = parse(command, "/w").request()["paths"]
        for expected in ("/w/a", "/w/b", "/w/c"):
            self.assertIn(expected, paths)

    def test_the_work_grows_linearly_with_the_nesting_levels(self):
        for name, nest in (
            ("substitution", lambda inner, level: f"echo $({inner})"),
            ("shell heredoc", lambda inner, level: f"bash <<E{level}\n{inner}\nE{level}"),
        ):
            with self.subTest(name):
                command, calls = f"{self.CD}; rm -rf x", []
                for level in range(3):
                    command = f"{self.CD}; {nest(command, level)}"
                    with mock.patch.object(shell, "_parse", wraps=shell._parse) as spy:
                        parse(command, "/w")
                    calls.append(spy.call_count)
                self.assertGreater(calls[1], calls[0])
                self.assertEqual(calls[2] - calls[1], calls[1] - calls[0], calls)


def clear_caches():
    for name in ("_tokens",):
        getattr(getattr(shell, name, None), "cache_clear", lambda: None)()


class NestedReadingCacheTest(unittest.TestCase):
    def test_the_reads_of_nested_shells_do_not_multiply_per_level(self):
        command, calls = "ls", []
        for _ in range(shell.MAX_DEPTH):
            command = f"f() {{ cd /w; }}; cd /a; f; sh -c {shlex.quote(command)}"
            clear_caches()
            with mock.patch.object(shell, "_parse", wraps=shell._parse) as spy:
                parse(command, "/w")
            calls.append(spy.call_count)
        self.assertGreater(calls[1], calls[0])
        self.assertEqual(calls[2] - calls[1], calls[1] - calls[0], calls)

    def test_a_repeated_nested_script_has_the_runs_of_two_separate_readings(self):
        # the trailing space makes a second text that reads the same: it cannot share the first reading
        for command in (
            "sh -c 'pytest'; sh -c '{}'",
            "f() {{ sh -c 'pytest'; sh -c '{}'; }}; f",
            "f() {{ sh -c 'pytest'; }}; g() {{ sh -c '{}'; }}; f; g",
            "f() {{ sh -c 'pytest'; }}; sh -c '{}'; f",
        ):
            with self.subTest(command):
                counts = []
                for second in ("pytest", "pytest "):
                    clear_caches()
                    runs = parse(command.format(second), "/w").runs
                    counts.append(sum(run.tool == "pytest" for run in runs))
                self.assertEqual(counts, [2, 2])

    def test_changing_a_returned_plan_does_not_change_the_next_reading(self):
        command = "sh -c 'echo > out; rm -rf src; cp a b; cp -r d e; rm $X; find t -delete; pytest'"
        clear_caches()
        expected = parse(command, "/w")
        plan = parse(command, "/w")
        self.assertEqual(plan, expected)
        for name in ("files", "args", "copies", "trees", "pending", "roots", "runs"):
            self.assertTrue(getattr(plan, name), name)
            getattr(plan, name).clear()
        self.assertEqual(parse(command, "/w"), expected)

    def test_the_same_nested_script_resolves_against_each_folder(self):
        script = "sh -c 'rm -rf src'"
        clear_caches()
        paths = parse(f"cd /a; {script}; cd /b; {script}", "/w").request()["paths"]
        self.assertEqual(paths, ["/a/src", "/b/src"])
        for folder in ("/c", "/d"):
            self.assertEqual(parse(script, folder).request()["paths"], [f"{folder}/src"])

    def test_many_short_nested_shells_do_not_make_the_innermost_text_be_read_again(self):
        reads = []
        for shorts in (0, 40):
            # one innermost text per variant: neither can answer for the other
            inner = command = f"rm -rf inner{shorts}"
            for level in range(shell.MAX_DEPTH):
                others = "".join(f"; sh -c 'echo {level}-{i}'" for i in range(shorts))
                command = f"f() {{ cd /w; }}; cd /a; f; sh -c {shlex.quote(command)}{others}"
            clear_caches()
            with mock.patch.object(shell, "_parse", wraps=shell._parse) as spy:
                parse(command, "/w")
            reads.append(sum(call.args[0] == inner for call in spy.call_args_list))
        self.assertGreater(reads[0], 0)
        self.assertEqual(reads[1], reads[0], reads)

    def test_no_reading_is_kept_after_the_outermost_parse(self):
        command = "sh -c 'rm -rf a'; sh -c 'rm -rf b'"
        parse(command, "/w")
        self.assertFalse(hasattr(shell._reading, "plans"))
        real, seen = shell._read, []

        def fail_on_the_second_nested_text(text, cwd, depth):
            if text == "rm -rf b":
                seen.append(len(shell._reading.plans))
                raise RuntimeError("boom")
            return real(text, cwd, depth)

        with mock.patch.object(shell, "_read", fail_on_the_second_nested_text):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                parse(command, "/w")
        self.assertEqual(seen, [1])  # it failed with a reading already kept
        self.assertFalse(hasattr(shell._reading, "plans"))
        self.assertEqual(parse(command, "/w").request()["paths"], ["/w/a", "/w/b"])

    def test_threads_reading_at_the_same_time_keep_their_own_readings(self):
        commands = [f"cd /d{i}; sh -c 'rm -rf x{i}'; sh -c 'rm -rf src'" for i in range(4)]
        expected = [parse(command, "/w") for command in commands]
        together = threading.Barrier(len(commands), timeout=10)
        real, kept, got = shell._parse, [], [None] * len(commands)

        def meet(text, cwd, depth, follow_home, extglob=False):
            if not depth:  # every thread is inside its outermost parse here
                together.wait()
                kept.append(shell._reading.plans)
                together.wait()
            return real(text, cwd, depth, follow_home, extglob)

        def read(i):
            got[i] = parse(commands[i], "/w")

        with mock.patch.object(shell, "_parse", meet):
            threads = [threading.Thread(target=read, args=(i,)) for i in range(len(commands))]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(20)
        self.assertEqual(got, expected)
        self.assertEqual(len({id(plans) for plans in kept}), len(commands))


class SecondReadingNeedTest(unittest.TestCase):
    def reads(self, command):
        clear_caches()
        with mock.patch.object(shell, "_parse", wraps=shell._parse) as spy:
            plan = parse(command, "/w")
        return plan, [call.args[3] for call in spy.call_args_list]

    def test_a_relative_cd_that_stays_adds_no_reading_at_any_level(self):
        # `cd x` alone is the control: its caller has two folders, which is what multiplies the reads
        commands = ["ls", "ls"]
        for level in range(shell.MAX_DEPTH):
            commands = [
                f"f() {{ {body}; }}; cd y; f; sh -c {shlex.quote(command)}"
                for body, command in zip(("cd .; cd x", "cd x"), commands)
            ]
            with self.subTest(level=level):
                follows, control = (self.reads(command)[1] for command in commands)
                self.assertNotIn(False, follows)
                self.assertEqual(len(follows), len(control))

    def test_an_absolute_or_unknown_cd_that_stays_is_read_twice(self):
        # `cd sub` after it: the body does not end where it was defined, which would ask by itself
        for command in (
            "f() { cd /w; cd sub; }; f",
            'cd "$A"; f() { cd "$X"; }; f',
        ):
            with self.subTest(command):
                self.assertIn(False, self.reads(command)[1])

    def test_a_cd_that_may_not_run_keeps_both_destinations(self):
        for cd, call in (
            ("false && cd /w", "f"),
            ("cd /w | cat", "f"),
        ):
            with self.subTest(cd):
                command = f"f() {{ {cd}; cd sub; }}; g() {{ cd /b; }}; cd /a; g; {call}; rm -rf src"
                plan, follows = self.reads(command)
                self.assertIn(False, follows)
                paths = plan.request()["paths"]
                self.assertIn("/w/sub/src", paths)
                self.assertIn("/b/sub/src", paths)  # bash: the caller was in /b

    def test_a_kept_reading_is_not_reused_at_the_depth_limit(self):
        text = "sh -c 'ls'"
        deep = text
        for _ in range(shell.MAX_DEPTH - 1):
            deep = f"sh -c {shlex.quote(deep)}"
        shallow = f"sh -c {shlex.quote(text)}"
        clear_caches()
        self.assertFalse(parse(shallow, "/w").unresolved)
        with mock.patch.object(shell, "_read", wraps=shell._read) as spy:
            plan = parse(f"{shallow}; sh -c {shlex.quote(deep)}", "/w")
        depths = [call.args[2] for call in spy.call_args_list if call.args[0] == text]
        self.assertEqual(depths, [1, shell.MAX_DEPTH])
        self.assertTrue(plan.unresolved)


class UniqueTest(unittest.TestCase):
    def test_add_after_a_direct_append_does_not_repeat(self):
        for first in ((), ("a",)):
            with self.subTest(first=first):
                items = shell._Unique()
                items.add(*first)
                items.append("b")
                items.add("b", "c")
                self.assertEqual(items, [*first, "b", "c"])
                items.append("d")
                items.add("d")
                self.assertEqual(items, [*first, "b", "c", "d"])

    def test_one_made_from_a_list_does_not_repeat_what_it_already_has(self):
        items = shell._Unique(["a", "b"])
        items.add("b", "c", "a")
        self.assertEqual(items, ["a", "b", "c"])
