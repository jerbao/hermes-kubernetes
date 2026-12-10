"""touch is a write of its operands; mkdir's operands are Args that may or may not exist."""

import unittest

from fundamentum.shell import parse


class TouchTest(unittest.TestCase):
    def files(self, cmd):
        plan = parse(cmd, "/w")
        self.assertFalse(plan.unresolved, cmd)
        return plan.files

    def test_operands_are_written(self):
        self.assertEqual(self.files("touch a b"), ["/w/a", "/w/b"])

    def test_option_values_are_not_files(self):
        self.assertEqual(self.files("touch -d yesterday f"), ["/w/f"])
        self.assertEqual(self.files("touch -r ref f"), ["/w/f"])

    def test_flag_without_value(self):
        self.assertEqual(self.files("touch -c f"), ["/w/f"])

    def test_follows_cd(self):
        self.assertEqual(self.files("cd /x && touch OFF"), ["/x/OFF"])

    def test_piped_into_xargs_is_unresolved(self):
        self.assertTrue(parse("ls | xargs touch", "/w").unresolved)


class MkdirTest(unittest.TestCase):
    def only_arg(self, cmd, paths):
        plan = parse(cmd, "/w")
        self.assertEqual(plan.files, [], cmd)
        self.assertEqual(len(plan.args), 1, cmd)
        arg = plan.args[0]
        self.assertEqual((arg.paths, arg.recursive, arg.required), (paths, False, False), cmd)

    def test_absolute_with_p(self):
        self.only_arg("mkdir -p /x/y", ["/x/y"])

    def test_mode_value_is_not_a_path(self):
        self.only_arg("mkdir -m 700 d", ["/w/d"])

    def test_variable_expanded(self):
        self.only_arg("D=/x; mkdir $D/r", ["/x/r"])


if __name__ == "__main__":
    unittest.main()
