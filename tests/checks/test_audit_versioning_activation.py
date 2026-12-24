import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hermes_kubernetes.checks import audit_versioning_activation as activation
from hermes_kubernetes.terminal.versioning import projection

USAGE = "customizations/default/skills/.usage.json"


class UntrackedProjectionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        directory = Path(tmp.name).resolve()
        self.root = directory / "project"
        origin = directory / "origin.git"
        subprocess.check_call(["git", "init", "-q", "--bare", "-b", "main", str(origin)])
        subprocess.check_call(["git", "init", "-q", "-b", "main", str(self.root)])
        # The lock and the projection cache must not make the checkout dirty.
        self.write(".gitignore", "/.local/\n/state/\n")
        self.write("customizations/default/SOUL.md", "soul\n")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "initial")
        self.git("remote", "add", "origin", str(origin))
        self.git("push", "-q", "origin", "main")

    def git(self, *args):
        subprocess.check_call(["git", "-C", str(self.root), *args])

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def run_main(self):
        real_run = subprocess.run

        # check_output goes through run, so only the systemctl call is faked.
        def run(command, *args, **kwargs):
            if command[0] == "systemctl":
                return subprocess.CompletedProcess(command, 0, stdout="active\n")
            return real_run(command, *args, **kwargs)

        out = io.StringIO()
        with (
            patch.object(activation, "SocketRuntime") as runtime,
            patch("subprocess.run", run),
            patch("sys.argv", ["audit", "--root", str(self.root)]),
            contextlib.redirect_stdout(out),
        ):
            backend = runtime.return_value
            backend.capture.side_effect = lambda: {"files": projection(self.root)}
            backend.client.task.return_value = {
                "independent_envs": True,
                "private_vault_present": True,
                "profiles": ["default"],
            }
            code = activation.main()
        return code, json.loads(out.getvalue())

    def test_untracked_usage_counters_pass(self):
        self.write(USAGE, "{}\n")
        code, report = self.run_main()
        self.assertEqual(report["untracked_projection"], [])
        self.assertTrue(report["passed"])
        self.assertEqual(code, 0)

    def test_other_untracked_customization_fails(self):
        self.write(USAGE, "{}\n")
        self.write("customizations/default/notes.md", "notes\n")
        code, report = self.run_main()
        self.assertEqual(report["untracked_projection"], ["customizations/default/notes.md"])
        self.assertFalse(report["passed"])
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
