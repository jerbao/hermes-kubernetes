import io
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from hermes_kubernetes.operations import policy
from hermes_kubernetes.operations.protocol import Client, OperationError
from hermes_kubernetes.operations.server import Runtime, Server

UPDATES = [
    "/opt/hermes/.venv/bin/python",
    "/opt/hermes-personal/hermes_kubernetes/mcp/updates.py",
    "plan",
    "--all",
]
INSTALL = ["hermes", "plugins", "install", "owner/repo"]


class ExecPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name).resolve()
        self.home = self.base / "state"
        self.home.mkdir()
        self.source = self.base / "source"
        (self.source / ".venv/bin").mkdir(parents=True)
        self.marker = self.base / "marker.json"
        fake = self.source / ".venv/bin/hermes"
        fake.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            f"open({str(self.marker)!r}, 'w').write(json.dumps("
            "{'argv': sys.argv[1:], 'env': dict(os.environ)}))\n"
        )
        fake.chmod(0o755)
        self.runtime = Runtime(self.home, self.source, self.base, {"name": "fixture"})
        self.server = Server(self.base / "socket", self.runtime)
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.client = Client(self.base / "socket")

    def tearDown(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
        self.temporary.cleanup()

    def run_fake(self, argv):
        result = self.client.execute(argv, io.BytesIO(), io.BytesIO())
        self.assertEqual(result["returncode"], 0)
        return json.loads(self.marker.read_text())

    def assertRefused(self, argv):
        with self.assertRaisesRegex(OperationError, "exec-refused"):
            self.client.execute(argv, io.BytesIO(), io.BytesIO())
        self.assertFalse(self.marker.exists(), argv)

    def test_skill_command_runs_with_its_argv(self):
        argv = ["hermes", "--profile", "default", "plugins", "list", "--user", "--json"]
        self.assertEqual(self.run_fake(argv)["argv"], argv[1:])

    def test_install_needs_no_enable(self):
        self.assertRefused(INSTALL + ["--yes-deps", "--enable"])
        self.assertRefused(INSTALL)
        self.assertRefused(INSTALL + ["--yes-deps"])
        self.assertRefused(INSTALL + ["--no-enable", "--enable"])
        self.assertEqual(self.run_fake(INSTALL + ["--no-enable"])["argv"][-1], "--no-enable")

    def test_plugins_enable_is_refused_after_profile_too(self):
        self.assertRefused(["hermes", "--profile", "x", "plugins", "enable", "quota"])
        self.assertRefused(["hermes", "plugins", "enable", "quota"])
        self.assertRefused(["hermes", "plugins", "--profile", "x", "enable", "quota"])

    def test_config_set_of_enabling_keys_is_refused(self):
        for key in (
            "plugins.enabled",
            "plugins",
            "dashboard.basic_auth.secret",
            "desktop_plugins.enabled",
        ):
            self.assertRefused(["hermes", "config", "set", key, "[x]"])
        self.assertEqual(
            self.run_fake(["hermes", "config", "set", "model", "x"])["argv"][-2:], ["model", "x"]
        )

    def test_mcp_server_registration_is_refused_but_listing_is_not(self):
        for action in ("add", "install"):
            with self.subTest(action):
                self.assertEqual(
                    policy.check_exec(["hermes", "mcp", action, "srv", "--command", "x"], "state"),
                    "mcp-server-registration",
                )
        self.assertIsNone(policy.check_exec(["hermes", "mcp", "list"], "state"))

    def test_config_set_of_code_running_keys_is_refused(self):
        for key in (
            "mcp_servers.x.command",
            "mcp.servers",
            "hooks.pre_tool_call",
            "hooks_auto_accept",
            "quick_commands.x",
        ):
            with self.subTest(key):
                argv = ["hermes", "config", "set", key, "x"]
                self.assertEqual(policy.check_exec(argv, "state"), "config-key-not-allowed")
        self.assertIsNone(
            policy.check_exec(["hermes", "config", "set", "model.default", "x"], "state")
        )

    def test_anything_but_a_skill_command_is_refused(self):
        for argv in (
            ["sh", "-c", "true"],
            [sys.executable, "-c", "print(1)"],
            ["hermes", "-z", "hi"],
            ["hermes", "chat"],
            ["/tmp/x/hermes", "plugins", "list"],
        ):
            self.assertRefused(argv)

    def test_child_env_is_filtered(self):
        with mock.patch.dict(os.environ, {"FAKE_SECRET": "s3cret"}):
            env = self.run_fake(["hermes", "status"])["env"]
        self.assertNotIn("FAKE_SECRET", env)
        self.assertEqual(env["HERMES_HOME"], str(self.home))
        self.assertTrue(env["PATH"].startswith(str(self.source / ".venv/bin") + ":"))


class UpdatesScopeTests(unittest.TestCase):
    def test_agent_starting_actions_are_refused_but_listings_are_not(self):
        for argv in (
            ["hermes", "cron", "run", "job"],
            ["hermes", "cron", "tick"],
            ["hermes", "-p", "x", "kanban", "dispatch"],
            ["hermes", "kanban", "--bo", "b", "daemon"],
        ):
            self.assertEqual(policy.check_exec(argv, "state"), "runs-an-agent", argv)
        for argv in (
            ["hermes", "cron", "list"],
            ["hermes", "kanban", "--board", "dispatch", "list"],
            ["hermes", "kanban", "create", "dispatch"],
        ):
            self.assertIsNone(policy.check_exec(argv, "state"), argv)

    def test_updates_only_in_integration_scope(self):
        self.assertIsNone(policy.check_exec(UPDATES, "integration"))
        self.assertIsNotNone(policy.check_exec(UPDATES, "state"))


if __name__ == "__main__":
    unittest.main()
