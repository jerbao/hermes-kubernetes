from pathlib import Path
import stat
import subprocess
import tempfile
import time
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
TASK = "Authorize only the installation runtime key"
KEY = "ssh-ed25519 AAAA runtime"


def step_argv(home: Path, key: str = KEY) -> list[str]:
    plays = yaml.safe_load((ROOT / "deploy/ansible/terminal.yml").read_text())
    task = next(t for p in plays for t in p["tasks"] if t.get("name") == TASK)
    subs = {"{{ terminal_user }}": "u", "{{ terminal_public_key }}": key}
    argv = []
    for item in task["ansible.builtin.command"]["argv"]:
        for a, b in subs.items():
            item = item.replace(a, b)
        argv.append(item.replace("/home/u/", f"{home}/"))
    return argv


class AuthorizedKeysStepTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        self.ssh = self.home / ".ssh"
        self.ssh.mkdir(mode=0o700)
        self.keys = self.ssh / "authorized_keys"

    def run_step(self):
        return subprocess.run(step_argv(self.home), capture_output=True, text=True, check=True)

    def test_second_run_adds_nothing_and_prints_no_added(self):
        first = self.run_step()
        second = self.run_step()
        self.assertIn("added", first.stdout)
        self.assertNotIn("added", second.stdout)
        self.assertEqual(self.keys.read_text(), KEY + "\n")

    def test_blocks_while_another_process_holds_the_ssh_dir_lock(self):
        holder = subprocess.Popen(["flock", str(self.ssh), "sleep", "1.5"])
        self.addCleanup(holder.wait)
        deadline = time.monotonic() + 5
        while subprocess.run(["flock", "-n", str(self.ssh), "true"]).returncode == 0:
            self.assertLess(time.monotonic(), deadline, "holder never took the lock")
            time.sleep(0.05)
        start = time.monotonic()
        result = self.run_step()
        self.assertGreater(time.monotonic() - start, 0.8)
        self.assertIn("added", result.stdout)

    def test_existing_line_without_trailing_newline_keeps_key_on_its_own_line(self):
        self.keys.write_text("other")
        self.run_step()
        self.assertEqual(self.keys.read_text(), "other\n" + KEY + "\n")

    def test_new_file_is_mode_0600(self):
        self.run_step()
        self.assertEqual(stat.S_IMODE(self.keys.stat().st_mode), 0o600)

    def test_existing_loose_file_is_tightened_to_0600(self):
        self.keys.write_text("other\n")
        self.keys.chmod(0o664)
        self.run_step()
        self.assertEqual(stat.S_IMODE(self.keys.stat().st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
