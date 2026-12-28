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
