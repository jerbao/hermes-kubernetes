"""Brace expansion, and a glob that matches a folder."""

import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from fundamentum.probe import _python_glob
from fundamentum.shell import _MAX_BRACES, parse, scan, tokenize


def words(args):
    return [t.text for t in tokenize("printf " + args)[0]][1:]


def bash(args):
    done = subprocess.run(
        ["bash", "--norc", "--noprofile", "-c", "set -f; printf '%s\\0' " + args],
        capture_output=True,
        text=True,
        check=True,
        cwd="/",
    )
    return done.stdout.split("\0")[:-1]


class BracesTest(unittest.TestCase):
    def test_words_are_those_of_bash(self):
        for args in (
            "{a,b}/{c,d}",
            "a{,b}",
            "{a,}",
            "{a,b}c{d,e}",
            "x{a,b}y{",
            "{a,b}}",
            "{a,b}{}",
            "{'a,b',c}",
            '{"a",b}',
            "a{\\,,b}",
            "'{a,b}'",
            '"x{a,b}"',
            "\\{a,b}",
            "{}",
            "{a}",
            "{a,b",
            "a,b",
        ):
            with self.subTest(args):
                self.assertEqual(words(args), bash(args))

    def test_a_nested_group_gives_the_words_of_bash_in_order(self):
        for args in ("a{b,c{d,e}}f", "{{a,b},c}"):
            with self.subTest(args):
                self.assertEqual(words(args), bash(args))

    def test_a_range_reads_as_a_star_and_a_variable_is_left_alone(self):
        self.assertEqual(words("f{1..3}"), ["f*"])
        self.assertEqual(words("{a,{1..3}}"), ["a", "*"])
        self.assertEqual(words("${x}"), ["${x}"])

    def test_past_a_limit_the_delete_is_unresolved_fast_and_bounded(self):
        for name, args in (
            ("chained", "{a,b}" * 60),
            ("more groups than a word may hold", "{a,b}" * 65),
            ("one wide group", "{%s}" % ",".join(map(str, range(5000)))),
            ("many words", " ".join(["{a,b}"] * 3000)),
        ):
            with self.subTest(name):
                start = time.monotonic()
                toks = tokenize("rm -rf " + args)[0]
                plan = parse("rm -rf " + args, "/w")
                self.assertLess(time.monotonic() - start, 2)
                # past the limit each further word still gives one token
                self.assertLessEqual(len(toks), 2 + _MAX_BRACES + len(args.split()))
                self.assertTrue(plan.unresolved)

    def test_rm_tee_and_copy_expand_braces(self):
        plan = parse("rm -r /d/{a,b}; tee /e/{c,d}; cp /s/{f,g} /t", "/w")
        self.assertLessEqual({"/d/a", "/d/b"}, {p for a in plan.args for p in a.paths})
        self.assertLessEqual({"/e/c", "/e/d"}, set(plan.files))
        self.assertLessEqual({"/s/f", "/s/g"}, set(plan.copies[0][1]))

    def test_an_extglob_argument_reads_as_a_star(self):
        for args, word in (("@(src)", "*"), ("!(zz)", "*"), ("s@(rc)", "s*"), ("+(a|b)", "*")):
            with self.subTest(args):
                self.assertEqual(words(args), [word])

    def test_a_negated_subshell_is_not_an_extglob(self):
        for command in (
            "!(rm -rf /r/src)",
            "if !(rm -rf /r/src); then :; fi",
            "while !(rm -rf /r/src); do :; done",
            "if :; then !(rm -rf /r/src); fi",
            "{ !(rm -rf /r/src); }",
            "time !(rm -rf /r/src)",
            "! !(rm -rf /r/src)",
        ):
            with self.subTest(command):
                plan = parse(command, "/w")
                self.assertIn("/r/src", {p for a in plan.args for p in a.paths})

    def paths(self, command):
        return {p for a in parse(command, "/w").args for p in a.paths}

    def test_an_assignment_keeps_its_braces(self):
        self.assertIn("/w/{a,b}", self.paths('X={a,b}; rm -rf "/w/$X"'))
        self.assertIn("/r/src", self.paths("X={a,b} rm -rf /r/{q,src}"))

    def test_a_group_the_shell_may_close_further_on_is_unresolved(self):
        self.assertTrue(parse("rm -rf /r/{a}{b,},}", "/w").unresolved)

    def test_a_negated_subshell_after_time_coproc_or_a_cd_is_read(self):
        for command in (
            "time -p !(rm -rf /r/src)",
            "coproc !(rm -rf /r/src)",
            "cd /r; if !(rm -rf src); then :; fi",
        ):
            with self.subTest(command):
                self.assertIn("/r/src", self.paths(command))

    def test_what_an_extglob_runs_is_read(self):
        self.assertIn("/r/src", self.paths("ls @($(rm -rf /r/src))"))


class PythonGlobTest(unittest.TestCase):
    def test_what_glob_lacks_is_translated(self):
        for pattern, expected in (
            ("s[^x]c", "s[!x]c"),
            ("s[!x]c", "s[!x]c"),
            ("s[[:alpha:]]c", "s?c"),
            ("s[a[:alpha:]_]c", "s?c"),
            ("s[]x]c", "s[]x]c"),
            ("/a/src/*.py", "/a/src/*.py"),
        ):
            with self.subTest(pattern):
                self.assertEqual(_python_glob(pattern), expected)


class GlobOnFoldersTest(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = Path(t.name).resolve()
        for name in ("src/a.py", "docs/notes.txt"):
            (self.dir / name).parent.mkdir()
            (self.dir / name).write_text("x")

    def trees(self, command):
        return scan(command, str(self.dir), suffixes=(".py",)).trees

    def test_a_recursive_delete_of_a_glob_takes_the_folders_that_hold_source(self):
        self.assertEqual(self.trees("rm -rf *"), [str(self.dir / "src")])
        self.assertEqual(self.trees("rm -rf s* s??"), [str(self.dir / "src")])

    def test_a_folder_without_source_or_a_plain_rm_is_no_tree(self):
        self.assertEqual(self.trees("rm -rf d*"), [])
        self.assertEqual(self.trees("rm -f s*"), [])
