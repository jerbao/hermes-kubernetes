"""plan.trees receives the destination of a command that writes a whole tree."""

import unittest

from fundamentum.shell import parse


class TreesTest(unittest.TestCase):
    def test_tree_writers_record_the_destination(self):
        for cmd, dest in [
            ("cp -r x /d", "/d"), ("cp -a x /d", "/d"), ("rsync -a x/ /d/", "/d"), ("mv x /d", "/d"),
            ("tar -xf a.tar -C /d", "/d"), ("unzip a.zip -d /d", "/d"),
        ]:
            with self.subTest(cmd):
                self.assertIn(dest, [t.rstrip("/") for t in parse(cmd, "/w").trees])

    def test_plain_cp_and_mkdir_have_no_tree(self):
        for cmd in ("cp f /d/", "mkdir -p /d"):
            with self.subTest(cmd):
                self.assertEqual(parse(cmd, "/w").trees, [])
