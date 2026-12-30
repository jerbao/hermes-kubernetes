"""Brace expansion, and a glob that matches a folder."""

import fnmatch
import glob
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from fundamentum.probe import _python_glob
from fundamentum.shell import _MAX_BRACES, _parse, parse, parse_code, scan, tokenize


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
        for args, expected in (
            ("f{1..500}", ["f*"]),
            ("{a..c}", ["*"]),
            ("{1..9..2}", ["*"]),
            ("{a,{1..500}}", ["a", "*"]),
        ):
            with self.subTest(args):
                self.assertEqual(words(args), expected)
        self.assertEqual(words("${x}"), ["${x}"])

    def test_a_short_numeric_range_gives_the_words_of_bash(self):
        for args in ("f{1..3}", "{a,{1..3}}", "{01..03}", "{3..1}", "{008..11}"):
            with self.subTest(args):
                self.assertEqual(words(args), bash(args))
        plan = parse("rm -rf out{1..3}/{a,b}", "/w")
        self.assertEqual(
            sorted(p for a in plan.args for p in a.paths),
            [f"/w/out{n}/{c}" for n in "123" for c in "ab"],
        )
        self.assertFalse(plan.unresolved)

    def test_many_unclosed_groups_are_read_fast(self):
        start = time.monotonic()
        parse("rm -rf " + "{" * 64 + "," * 190_000, "/w")
        self.assertLess(time.monotonic() - start, 3)

    def test_a_function_named_like_an_extglob_is_read(self):
        for command in (
            "a+() { rm -rf /r/src; }; a+",
            "a@() { rm -rf /r/src; }; a@",
            "a+()\n{\n  rm -rf /r/src\n}\na+",
        ):
            with self.subTest(command):
                self.assertIn("/r/src", self.paths(command))

    def test_a_negated_subshell_after_a_function_for_or_test_keyword_is_read(self):
        for command in (
            "cd /r; function f { !(rm -rf src); }; f",
            "set -- 1; cd /r; for i do !(rm -rf src); done",
            "cd /r; if [[ 1 ]] then !(rm -rf src); fi",
        ):
            with self.subTest(command):
                paths = self.paths(command)
                self.assertIn("/r/src", paths)
                self.assertNotIn("/w/src", paths)

    def test_an_ansi_c_escape_is_decoded_or_unresolved(self):
        for command in (
            r"rm -rf $'/r/\x73rc'",
            r"rm -rf $'/r/\163rc'",
            r"rm -rf $'/r/\u0073rc'",
            r"rm -rf $'/r/\U00000073rc'",
        ):
            with self.subTest(command):
                self.assertIn("/r/src", self.paths(command))
        for escape in (r"\xff", r"\0", r"\uD800"):
            with self.subTest(escape):
                self.assertTrue(parse(f"rm -rf $'/r/{escape}'", "/w").unresolved)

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
                toks = tokenize("printf " + args, extglob=True)[0]
                self.assertEqual([t.text for t in toks][1:], [word])
        self.assertIn("/r/*", self.paths("rm -rf /r/@(src)"))

    def test_a_keyword_or_a_split_parenthesis_does_not_hide_a_command(self):
        for command in (
            "cd /r; function f { time !(rm -rf src); }; f",
            "set -- 1; cd /r; for i do time !(rm -rf src); done",
            "cd /r; if [[ 1 ]] then time -p !(rm -rf src); fi",
            "cd /r; function f { coproc !(rm -rf src); }; f",
            "a+(\\\n) { rm -rf /r/src; }; a+",
        ):
            with self.subTest(command):
                self.assertIn("/r/src", self.paths(command))

    def test_the_extglob_reading_only_adds_to_the_plain_one(self):
        def every(plan):
            found = {p for a in plan.args for p in a.paths} | set(plan.files) | set(plan.trees)
            for dest, sources in plan.copies:
                found |= {dest, *sources}
            return found

        for command in (
            "!(rm -rf /r/src)",
            "ls @($(rm -rf /r/src))",
            "a+() { rm -rf /r/src; }; a+",
            "cd /r; function f { time !(rm -rf src); }; f",
            "echo x > /r/@(a); rm -rf /r/!(b) /r/c",
            "cp /s/+(a) /t; mv /u/?(b) /v; echo y | tee /e/*(c)",
            "cd /r; if :; then !(rm -rf src; cd sub; rm -rf k); fi",
        ):
            with self.subTest(command):
                plain = every(_parse(command, "/w", 0, True, False)[0])
                self.assertTrue(plain)
                self.assertLessEqual(plain, every(parse(command, "/w")))

    def test_an_unclosed_pattern_in_python_text_is_not_unresolved(self):
        self.assertFalse(parse_code("print('total!(' + str(1) + ')')", "/w").unresolved)

    def test_a_braced_hex_or_a_control_escape_is_unresolved(self):
        for command in (r"rm -rf $'\x{73}rc'", r"rm -rf $'src\cAx'"):
            with self.subTest(command):
                self.assertTrue(parse(command, "/w").unresolved)

    def test_a_control_escape_takes_the_escaped_backslash(self):
        command = r"echo $'\c\\'; rm -rf /r/src #'"
        self.assertIn("/r/src", self.paths(command))

    def test_an_extglob_reading_that_fails_under_shopt_is_unresolved(self):
        command = "shopt -s extglob\necho @(#|$'\\''); rm -rf src"
        self.assertTrue(parse(command, "/w").unresolved)

    def test_the_shopt_option_only_counts_for_the_lines_after_its_own(self):
        text = "shopt -s extglob enables @( patterns"
        for command in (text, f"echo a\n{text}"):
            with self.subTest(command):
                self.assertFalse(parse(command, "/w").unresolved)
                self.assertFalse(parse_code(f"print({command!r})", "/w").unresolved)
        command = "shopt -s extglob\nenables @( patterns"
        self.assertTrue(parse(command, "/w").unresolved)
        self.assertTrue(parse_code(f"print({command!r})", "/w").unresolved)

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

    def test_a_class_mixed_another_way_still_matches(self):
        for pattern in ("s[][:alpha:]]c", "s[[:alpha:][]c"):
            with self.subTest(pattern):
                self.assertTrue(fnmatch.fnmatchcase("src", _python_glob(pattern)))

    def test_a_huge_name_with_classes_is_translated_fast_and_still_matches(self):
        start = time.monotonic()
        translated = _python_glob("[[:alpha:]]" * 32_000)
        self.assertTrue(fnmatch.fnmatchcase("src", translated))
        self.assertLess(time.monotonic() - start, 1)

    def test_a_huge_hidden_name_with_classes_still_matches_a_hidden_file(self):
        with tempfile.TemporaryDirectory() as folder:
            hidden = Path(folder, ".abc")
            hidden.write_text("x")
            pattern = f"{folder}/." + "[[:alpha:]]" * 100
            self.assertEqual(glob.glob(_python_glob(pattern)), [str(hidden)])

    def test_a_huge_name_without_classes_is_left_as_it_is(self):
        pattern = "/d/.[^a]" + "[b]" * 500
        self.assertEqual(_python_glob(pattern), "/d/.[!a]" + "[b]" * 500)


class LiteralBracketTest(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = Path(t.name).resolve()

    def found(self, pattern):
        return sorted(Path(p).name for p in glob.glob(f"{self.dir}/{_python_glob(pattern)}"))

    def test_only_a_bracket_that_opens_no_class_is_escaped(self):
        for pattern, expected in (
            ("a[b", "a[[]b"),
            ("[a][", "[a][[]"),
            ("[]", "[[]]"),
            ("[!a]", "[!a]"),
            ("[^a]", "[!a]"),
            ("[]a]", "[]a]"),
            ("a[/b]", "a[[]/b]"),
        ):
            with self.subTest(pattern):
                self.assertEqual(_python_glob(pattern), expected)

    def test_names_with_a_literal_bracket_and_classes_still_match(self):
        for name in ("x[1.py", "y[]z", "a", "b", "]"):
            (self.dir / name).write_text("x")
        for pattern, names in (
            ("x[*", ["x[1.py"]),
            ("y[]*", ["y[]z"]),
            ("[a]", ["a"]),
            ("[!a]", ["]", "b"]),
            ("[]a]", ["]", "a"]),
        ):
            with self.subTest(pattern):
                self.assertEqual(self.found(pattern), names)

    def test_a_caret_that_opens_no_class_matches_what_bash_matches(self):
        (self.dir / "src").mkdir()
        names = ("^a.py", "z.py", "a.py", "x.py", "App.py", "1.py", "xa", "x:", "b]", "[a", "a-")
        for name in (*names, "src/Main.py", "src/z.py"):
            (self.dir / name).write_text("x")

        def bash_found(pattern):
            script = "shopt -s nullglob; printf '%s\\0' " + pattern
            done = subprocess.run(
                ["bash", "--norc", "--noprofile", "-c", script],
                capture_output=True,
                text=True,
                check=True,
                cwd=self.dir,
                env={"LC_ALL": "C"},
            )
            return {p for p in done.stdout.split("\0") if p}

        def gate_found(pattern):
            hits = glob.glob(_python_glob(f"{self.dir}/{pattern}"))
            return {str(Path(p).relative_to(self.dir)) for p in hits}

        for pattern in ("[[^]*", "src/[![^-z]*.py", "[![^-z]*", "[^x]*"):
            with self.subTest(pattern):
                expected = bash_found(pattern)
                self.assertTrue(expected)
                self.assertEqual(gate_found(pattern), expected)
        # a named class mixed in reads as any text: never fewer files than bash
        for pattern in ("[^[][:alpha:]", "[^a*[-[:alpha:]]"):
            with self.subTest(pattern):
                expected = bash_found(pattern)
                self.assertTrue(expected)
                self.assertLessEqual(expected, gate_found(pattern))

    def test_many_open_brackets_are_matched_fast(self):
        (self.dir / "a").write_text("x")  # glob compiles the pattern only to compare a name
        start = time.monotonic()
        self.assertEqual(self.found("[" * 16_000), [])
        self.assertLess(time.monotonic() - start, 2)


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

    def test_only_a_recursive_copy_of_a_glob_takes_the_folders_it_matches(self):
        (self.dir / "in/src").mkdir(parents=True)
        for command in ("cp -r in/* .", "cp -a in/* .", "rsync -a in/* ."):
            with self.subTest(command):
                self.assertIn(str(self.dir / "src"), self.trees(command))
        for command in ("cp docs/* .", "mv docs/* ."):
            with self.subTest(command):
                self.assertNotIn(str(self.dir / "src"), self.trees(command))

    def test_a_folder_without_source_or_a_plain_rm_is_no_tree(self):
        self.assertEqual(self.trees("rm -rf d*"), [])
        self.assertEqual(self.trees("rm -f s*"), [])
