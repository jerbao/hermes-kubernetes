"""enable_sync writes the sync units for the real data folder, never a literal %h/.nyra."""

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hermes_kubernetes.terminal import bootstrap

REPO = "git@github.com:owner/repo.git"
SERVICE = (
    "[Service]\n"
    "WorkingDirectory=%h/.nyra\n"
    "ExecStart=/usr/bin/python3 %h/.nyra/hermes.py sync --publish\n"
)
TIMER = "[Timer]\nOnCalendar=hourly\n"
real_run = subprocess.run


def git(root, *args):
    real_run(["git", "-C", str(root), *args], check=True, capture_output=True)


def systemctl_stub(command, *args, **kwargs):
    if command[0] == "systemctl":
        return subprocess.CompletedProcess(command, 0)
    return real_run(command, *args, **kwargs)


class BootstrapSyncUnitTests(unittest.TestCase):
    def written(self, *folder):
        with tempfile.TemporaryDirectory() as t:
            home = Path(t)
            workspace = home.joinpath(*folder)
            (workspace / "systemd").mkdir(parents=True)
            git(workspace, "init", "-q")
            git(workspace, "remote", "add", "origin", REPO)
            (workspace / "systemd/hermes-workspace-sync.service").write_text(SERVICE)
            (workspace / "systemd/hermes-workspace-sync.timer").write_text(TIMER)
            with (
                mock.patch.object(Path, "home", return_value=home),
                mock.patch.object(subprocess, "run", side_effect=systemctl_stub) as run,
            ):
                bootstrap.prepare(REPO, enable_sync=True, home=workspace)
            calls = [c.args[0][0] for c in run.call_args_list]
            self.assertEqual(calls.count("systemctl"), 2)
            units = home / ".config/systemd/user"
            self.assertEqual((units / "hermes-workspace-sync.timer").read_text(), TIMER)
            return (units / "hermes-workspace-sync.service").read_text(), workspace

    def check(self, *folder):
        text, workspace = self.written(*folder)
        self.assertIn(f"WorkingDirectory={workspace}\n", text)
        self.assertIn(f'ExecStart=/usr/bin/python3 "{workspace}/hermes.py" sync --publish\n', text)
        self.assertNotIn("%h/.nyra", text)

    def test_legacy_hermes_folder(self):
        self.check(".hermes")

    def test_nyra_folder(self):
        self.check(".nyra")

    def test_space_and_percent_are_escaped_for_systemd(self):
        text, workspace = self.written("a b", "50%", ".hermes")
        escaped = str(workspace).replace("%", "%%")
        self.assertIn("/a b/50%%/.hermes", escaped)
        self.assertIn(f"WorkingDirectory={escaped}\n", text)
        self.assertIn(f'ExecStart=/usr/bin/python3 "{escaped}/hermes.py" sync --publish\n', text)
        self.assertNotIn("%h/.nyra", text)


if __name__ == "__main__":
    unittest.main()
