"""A path that climbs above the home keeps its ``~``: only the terminal knows where it lands."""

import os
import unittest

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
