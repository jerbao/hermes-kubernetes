import unittest

from hermes_kubernetes.source.tests import commands

PYTEST = ["bash", "scripts/run_tests.sh"]


def install(package):
    return [
        "bash",
        "scripts/run-in-hermes-env",
        "npm",
        "ci",
        "--ignore-scripts",
        "--no-audit",
        "--no-fund",
        "--prefix",
        package,
    ]


def node(*files):
    return ["bash", "scripts/run-in-hermes-env", "node", "--test", *files]


class NativeTestCommandsTests(unittest.TestCase):
    def test_pytest_paths_keep_declared_order_without_node_tests(self):
        declared = ["tests/test_b.py", "bridge/send.test.mjs", "tests/test_a.py"]
        self.assertEqual(commands(declared)[0], [*PYTEST, "tests/test_b.py", "tests/test_a.py"])

    def test_node_package_is_installed_before_its_test_runs(self):
        self.assertEqual(
            commands(["scripts/bridge/send.test.mjs"]),
            [install("scripts/bridge"), node("scripts/bridge/send.test.mjs")],
        )

    def test_each_node_folder_gets_one_install_and_one_run(self):
        self.assertEqual(
            commands(["one/a.test.mjs", "two/c.test.mjs", "one/b.test.mjs"]),
            [
                install("one"),
                node("one/a.test.mjs", "one/b.test.mjs"),
                install("two"),
                node("two/c.test.mjs"),
            ],
        )

    def test_full_runs_the_whole_pytest_tree_and_still_the_node_tests(self):
        self.assertEqual(
            commands(["tests/test_a.py", "bridge/send.test.mjs"], full=True),
            [[*PYTEST, "tests/"], install("bridge"), node("bridge/send.test.mjs")],
        )

    def test_nothing_declared_runs_nothing(self):
        self.assertEqual(commands([]), [])
