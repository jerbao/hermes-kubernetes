"""What parse records about a command that changes folder or moves its sources away."""

import unittest

from fundamentum.shell import Plan, parse


class MovesTest(unittest.TestCase):
    def test_a_cd_anywhere_in_the_command_sets_moves_cwd(self):
        for cmd in (
            "cd /a",
            "pushd /a",
            "popd",
            "false && cd /",
            "(cd /); ls",
            "bash -c 'cd /a; ls'",
            "echo $(cd /a && ls)",
        ):
            with self.subTest(cmd):
                self.assertTrue(parse(cmd, "/w").moves_cwd)
        self.assertFalse(parse("echo cd; rm -rf src", "/w").moves_cwd)

    def test_merge_keeps_moves_cwd(self):
        plan = Plan()
        plan.merge(parse("cd /a", "/w"))
        plan.merge(parse("ls", "/w"))
        self.assertTrue(plan.moves_cwd)

    def test_rsync_t_is_times_so_only_the_source_is_removed(self):
        plan = parse("rsync -at --remove-source-files a b", "/w")
        self.assertEqual([p for group in plan.args for p in group.paths], ["/w/a"])
