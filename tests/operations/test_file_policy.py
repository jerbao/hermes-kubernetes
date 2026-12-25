import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from hermes_kubernetes.operations import policy
from hermes_kubernetes.operations.protocol import Client, OperationError, file_hash
from hermes_kubernetes.operations.server import Runtime, Server

BASE = "model: fake-model\nplugins:\n  enabled: [aegis]\n  disabled: [old, older]\n"
PROFILE = "profiles/analista/config.yaml"


class FilePolicyTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name).resolve()
        self.home = self.base / "state"
        self.home.mkdir()
        (self.base / "source").mkdir()
        self.runtime = Runtime(self.home, self.base / "source", self.base, {"name": "fixture"})
        self.server = Server(self.base / "socket", self.runtime)
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.client = Client(self.base / "socket")

    def tearDown(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
        self.temporary.cleanup()

    def put(self, relative, text, expected="absent"):
        source = self.base / "input"
        source.write_text(text)
        return self.client.upload(source, relative, expected)

    def refused(self, relative, text, reason="put-refused"):
        path = self.home / relative
        before = file_hash(path) if path.exists() else "absent"
        with self.assertRaisesRegex(OperationError, reason):
            self.put(relative, text, before)
        self.assertEqual(file_hash(path) if path.exists() else "absent", before)

    def config(self, relative, text, allowed):
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(BASE)
        if allowed:
            self.put(relative, text, file_hash(path))
            self.assertEqual(path.read_text(), text)
        else:
            self.refused(relative, text)

    def test_desktop_plugins_folder_is_refused(self):
        self.refused("desktop-plugins/x/plugin.js", "// fake")
        self.assertFalse((self.home / "desktop-plugins").exists())

    def test_plugin_visual_halves_are_refused_and_the_rest_allowed(self):
        for relative in (
            "plugins/quota/desktop/plugin.js",
            "plugins/quota/plugin.js",
            "profiles/analista/plugins/q/desktop/a.js",
            "profiles/analista/plugins/q/plugin.js",
        ):
            with self.subTest(relative):
                self.refused(relative, "// fake")
        (self.home / "plugins/quota").mkdir(parents=True)
        self.put("plugins/quota/plugin.yaml", "name: quota\n")
        self.assertTrue((self.home / "plugins/quota/plugin.yaml").exists())

    def test_config_changes_that_enable_plugins_or_touch_dashboard_are_refused(self):
        cases = {
            "enable": "model: fake-model\nplugins:\n  enabled: [aegis, quota]\n  disabled: [old, older]\n",
            "enable as block list": "plugins:\n  enabled:\n    - aegis\n    - quota\n  disabled: [old, older]\n",
            "undisable": "plugins:\n  enabled: [aegis]\n  disabled: [old]\n",
            "dashboard": BASE + "dashboard:\n  login: fake\n",
            "webapp": BASE + "webapp:\n  enabled: true\n",
            "desktop_plugins": BASE + "desktop_plugins:\n  enabled: [quota]\n",
            "invalid yaml": "plugins: [unclosed\n",
        }
        for name, text in cases.items():
            for relative in ("config.yaml", PROFILE):
                with self.subTest(name, relative=relative):
                    self.config(relative, text, allowed=False)

    def test_config_changes_that_do_not_widen_plugins_are_allowed(self):
        reordered = "# note\nplugins:\n  disabled: [older, old]\n  enabled:\n    - aegis\nmodel: other-fake\n"
        for relative in ("config.yaml", PROFILE):
            with self.subTest(relative):
                self.config(
                    relative,
                    "model: other-fake\nplugins:\n  enabled: [aegis]\n  disabled: [old, older]\n",
                    True,
                )
                self.config(relative, reordered, True)

    def test_gateway_code_paths_are_refused_for_check_put(self):
        for relative in (
            "plugins/p/x.py",
            "plugins/p/x.js",
            "plugins/p/x.so",
            "plugins/p/x.pth",
            "hooks/h/handler.py",
            "hooks/anything",
            "scripts/job.sh",
            "scripts/data.txt",
        ):
            with self.subTest(relative):
                self.assertEqual(policy.check_put(relative, "state"), "gateway-code-path")
        for relative in ("plugins/p/plugin.yaml", "memories/MEMORY.md"):
            with self.subTest(relative):
                self.assertIsNone(policy.check_put(relative, "state"))

    def test_config_that_adds_code_running_sections_is_refused_for_check_put(self):
        for section in ("mcp_servers", "hooks", "quick_commands"):
            with self.subTest(section):
                new = BASE + section + ":\n  x: {command: y}\n"
                self.assertEqual(
                    policy.check_put("config.yaml", "state", BASE, new), section + "-changed"
                )
        self.assertIsNone(
            policy.check_put("config.yaml", "state", BASE, BASE.replace("fake-model", "other"))
        )

    def test_credentials_are_refused_but_config_is_readable(self):
        (self.home / "webapp").mkdir()
        (self.home / "profiles/analista").mkdir(parents=True)
        for relative, text in (
            ("webapp/session-token", "fake-token"),
            (".env", "FAKE=1\n"),
            ("profiles/analista/.env", "FAKE=1\n"),
            ("config.yaml", BASE),
        ):
            (self.home / relative).write_text(text)
        for relative in ("webapp/session-token", ".env", "profiles/analista/.env"):
            with self.subTest(relative):
                with self.assertRaisesRegex(OperationError, "get-refused: credential-file"):
                    self.client.download(self.base / "out", path=relative)
                self.assertFalse((self.base / "out").exists())
        self.client.download(self.base / "config-copy", path="config.yaml")
        self.assertEqual((self.base / "config-copy").read_text(), BASE)
        self.refused(".env", "FAKE=2\n", "put-refused: credential-file")

    def test_copied_list_refuses_proxy_token_and_codex_without_the_core(self):
        self.addCleanup(policy._is_sensitive.cache_clear)
        policy._is_sensitive.cache_clear()
        with mock.patch.dict(sys.modules, {"hermes_cli.web_routers.files": None}):
            self.assertIs(policy._is_sensitive(), policy._copied_is_sensitive)
            for relative in (
                "proxy_token",
                "profiles/analista/proxy_token",
                ".codex/auth.toml",
                "profiles/analista/.codex/auth.toml",
            ):
                with self.subTest(relative):
                    self.assertEqual(policy.check_get(relative, "state"), "credential-file")
                    self.assertEqual(policy.check_put(relative, "state"), "credential-file")
            for relative in ("proxy_token_notes.md", "codex/notes.md"):
                with self.subTest(relative):
                    self.assertIsNone(policy.check_get(relative, "state"))
                    self.assertIsNone(policy.check_put(relative, "state"))

    def test_symlinked_desktop_plugins_does_not_get_around_the_rule(self):
        elsewhere = self.base / "elsewhere"
        elsewhere.mkdir()
        (self.home / "desktop-plugins").symlink_to(elsewhere)
        with self.assertRaisesRegex(OperationError, "symlink"):
            self.put("desktop-plugins/x/plugin.js", "// fake")
        self.assertEqual(list(elsewhere.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
