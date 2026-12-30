"""plan.trees receives the destination of a command that writes a whole tree."""

import unittest

from fundamentum.shell import Plan, parse, parse_code


class TreesTest(unittest.TestCase):
    def test_tree_writers_record_the_destination(self):
        for cmd, dest in [
            ("cp -r x /d", "/d"),
            ("cp -a x /d", "/d"),
            ("rsync -a x/ /d/", "/d"),
            ("mv x /d", "/d"),
            ("tar -xf a.tar -C /d", "/d"),
            ("unzip a.zip -d /d", "/d"),
        ]:
            with self.subTest(cmd):
                self.assertIn(dest, [t.rstrip("/") for t in parse(cmd, "/w").trees])

    def test_git_clone_and_bsdtar_record_the_destination(self):
        for cmd, cwd, dest in [
            ("git clone u /d", "/w", "/d"),
            ("git clone -b x --depth 1 u /d", "/w", "/d"),
            ("git clone git@h:x/data.git", "/opt", "/opt/data"),
            ("git clone https://h/x/opt.git", "/opt", "/opt/opt"),
            ("bsdtar -xf a -C /d", "/w", "/d"),
            ("gtar -xf a -C /d", "/w", "/d"),
            ("unzip -dq a.zip", "/w", "/w/q"),
        ]:
            with self.subTest(cmd):
                self.assertEqual([t.rstrip("/") for t in parse(cmd, cwd).trees], [dest])

    def test_bsdtar_listing_has_no_tree(self):
        self.assertEqual(parse("bsdtar -tf a", "/w").trees, [])

    def test_plain_cp_and_mkdir_have_no_tree(self):
        for cmd in ("cp f /d/", "mkdir -p /d"):
            with self.subTest(cmd):
                self.assertEqual(parse(cmd, "/w").trees, [])


class LostTreeTest(unittest.TestCase):
    def test_a_tree_sent_where_only_the_shell_knows_is_a_write(self):
        for cmd in ('tar -xf a -C "$D"', 'unzip a.zip -d "$D"', 'git clone u "$D"'):
            with self.subTest(cmd):
                plan = parse(cmd, "/w")
                self.assertTrue(plan.lost_tree)
                self.assertFalse(plan.empty())
                self.assertFalse(plan.unresolved)
                self.assertEqual(plan.trees, [])

    def test_a_literal_destination_or_a_listing_loses_no_tree(self):
        for cmd in ("tar -xf a -C /d", "git clone u /d", 'tar -tf "$D"', "ls"):
            with self.subTest(cmd):
                self.assertFalse(parse(cmd, "/w").lost_tree)

    def test_merge_keeps_lost_tree(self):
        plan = Plan()
        plan.merge(parse('tar -xf a -C "$D"', "/w"))
        plan.merge(parse("ls", "/w"))
        self.assertTrue(plan.lost_tree)
        self.assertFalse(plan.empty())
        code = "import os\nos.system('tar -xf a -C \"$D\"')"
        self.assertTrue(parse_code(code, "/w").lost_tree)


class TarGitFlagsTest(unittest.TestCase):
    def test_glued_tar_dir_and_git_value_options_record_the_destination(self):
        for cmd, cwd, dest in [
            ("tar -xf a.tar -C/opt/data/regula", "/w", "/opt/data/regula"),
            ("tar xf a.tar -C/opt/data/regula", "/w", "/opt/data/regula"),
            ("git clone --filter blob:none u /opt/data/regula", "/w", "/opt/data/regula"),
            ("git clone --filter=blob:none u /opt/data/regula", "/w", "/opt/data/regula"),
            ("git clone --shallow-since 2020-01-01 u /opt/data/regula", "/w", "/opt/data/regula"),
            ("git clone u", "/w", "/w/u"),
            ("tar -xfx.tar -C /opt/data/regula", "/w", "/opt/data/regula"),
            ("tar -xvfx.tar -C /opt/data/regula", "/w", "/opt/data/regula"),
            ("tar -xzfx.tgz --directory=/opt/data/regula", "/w", "/opt/data/regula"),
            ("tar -xfarchive -C /opt/data/regula", "/w", "/opt/data/regula"),
            ("tar -kxf a -C /opt/data/regula", "/w", "/opt/data/regula"),
            ("tar -Jxf a -C /opt/data/regula", "/w", "/opt/data/regula"),
            ("tar -xf/tmp/a.tar -C /opt/data/regula", "/w", "/opt/data/regula"),
        ]:
            with self.subTest(cmd):
                self.assertEqual([t.rstrip("/") for t in parse(cmd, cwd).trees], [dest])

    def test_tar_create_has_no_tree(self):
        for cmd in (
            "tar -c -f out.tar -C /opt/data index",
            "tar -czf out.tar box",
            "tar -fx.tar -c -C /opt/data/regula",
            "tar -tvf a -C /opt/data/regula",
            "tar -c -Ixz -f out.tar dir",
            "tar -c -Xexclude.txt -f out.tar .",
            "tar -c -Tlist.txt -f out.tar",
            "tar -c -Vxlabel -f out.tar d",
            "tar -c -Nxmas -f out.tar d",
        ):
            with self.subTest(cmd):
                self.assertEqual(parse(cmd, "/w").trees, [])
