"""What parse records about a command that changes folder or moves its sources away."""

import unittest
from unittest import mock

from fundamentum import shell
from fundamentum.shell import Args, Plan, Writes, parse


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

    def test_request_keeps_first_appearance_order_and_splits_off_globs(self):
        plan = Plan(
            files=["/w/b", "/w/*.py", "/w/a", "/w/b"],
            args=[Args(["/w/c", "/w/a", "/w/x?"]), Args(["/w/*.py", "/w/[d]", "/w/e"])],
            copies=[("/w/a", ["/s/f", "/s/*.md"]), ("/w/out", ["/s/f/", "/t/f"])],
        )
        self.assertEqual(
            plan.request(),
            {
                "paths": ["/w/b", "/w/a", "/w/c", "/w/e", "/w/a/f", "/w/out", "/w/out/f"],
                "globs": ["/w/*.py", "/w/x?", "/w/[d]", "/w/a/*.md"],
            },
        )

    def test_request_does_not_compare_every_path_with_every_other(self):
        compared = []

        class Path(str):
            __hash__ = str.__hash__

            def __eq__(self, other):
                compared.append(None)
                return str.__eq__(self, other)

        paths = [Path(f"/w/{i}{'*' * (i % 2)}") for i in range(400)]
        Plan(files=paths).request()
        self.assertLessEqual(len(compared), len(paths))

    def test_merge_file_and_writes_add_do_not_compare_every_path_with_every_other(self):
        compared = []

        class Path(str):
            __hash__ = str.__hash__

            def __eq__(self, other):
                compared.append(None)
                return str.__eq__(self, other)

        def paths():  # equal texts in new objects, so a repeat costs a real comparison
            return [Path(f"/w/{i}") for i in range(400)]

        def merge(name):
            plan = Plan()
            for path in paths() + paths():
                plan.merge(Plan(**{name: [path]}))

        def file():
            plan = Plan()
            # _path normalizes into a plain str, which would not be counted
            with mock.patch.object(shell, "_path", lambda raw, cwd: Path(raw)):
                for path in paths() + paths():
                    plan.file(path, "/w")

        def writes_add():
            writes = Writes()
            for path in paths() + paths():
                writes.add(path, False)

        for label, run in (
            ("merge files", lambda: merge("files")),
            ("merge trees", lambda: merge("trees")),
            ("merge roots", lambda: merge("roots")),
            ("merge pending", lambda: merge("pending")),
            ("file", file),
            ("Writes.add", writes_add),
        ):
            with self.subTest(label):
                compared.clear()
                run()
                self.assertLessEqual(len(compared), 800)

    def test_merge_keeps_first_appearance_order_without_repeats(self):
        for name in ("files", "trees", "roots", "pending"):
            with self.subTest(name):
                plan = Plan(**{name: ["/w/b", "/w/a"]})
                plan.merge(Plan(**{name: ["/w/a", "/w/c"]}))
                getattr(plan, name).append("/w/d")
                plan.merge(Plan(**{name: ["/w/e", "/w/d", "/w/b", "/w/e"]}))
                self.assertEqual(getattr(plan, name), ["/w/b", "/w/a", "/w/c", "/w/d", "/w/e"])
