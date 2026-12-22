"""Without a configured workspace the terminal folder defaults to ~/.nyra; a given workspace wins."""

import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from hermes_kubernetes.runtime.configuration import ssh_workspace_configuration
from hermes_kubernetes.runtime.environment_hint import build


class WorkspaceDefaultTests(unittest.TestCase):
    def cwd(self, instance):
        scope = types.ModuleType("agent.secret_scope")
        scope.load_env_file = lambda path: {}
        stubs = {"agent": types.ModuleType("agent"), "agent.secret_scope": scope}
        with tempfile.TemporaryDirectory() as t, mock.patch.dict(sys.modules, stubs):
            root = Path(t)
            config = ssh_workspace_configuration({}, root, root, instance)
        return config["terminal"]["cwd"]

    def test_configuration_defaults_to_nyra(self):
        self.assertEqual(self.cwd({}), "~/.nyra")

    def test_configuration_uses_given_workspace(self):
        self.assertEqual(self.cwd({"workspace": "/checkout"}), "/checkout")

    def test_hint_defaults_to_nyra(self):
        self.assertIn("Its ~/.nyra is a Git checkout", build({}, Path("/state")))

    def test_hint_uses_given_workspace(self):
        hint = build({"workspace": "/checkout"}, Path("/state"))
        self.assertIn("Its /checkout is a Git checkout", hint)
        self.assertNotIn("~/.nyra", hint)


if __name__ == "__main__":
    unittest.main()
