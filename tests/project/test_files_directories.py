import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from hermes_kubernetes.project.files import allowed, ignore_text, layout

BASE = {"schema": 1, "runtime_files": ["start.py"], "skills": ["hermes-self-management"]}
WITH = {**BASE, "directories": [".nyra"]}


def write_layout(root, value):
    (Path(root) / "project-files.json").write_text(json.dumps(value))
    return layout(root)


def ignored(root, name):
    return subprocess.run(["git", "-C", str(root), "check-ignore", "-q", name]).returncode == 0


def git_repo(root, value):
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
    (Path(root) / ".gitignore").write_text(ignore_text(value))


class ProjectDirectoriesTests(unittest.TestCase):
    def test_extra_directory_is_allowed_and_unignored(self):
        self.assertTrue(allowed(".nyra/PENDENCIAS.md", WITH))
        self.assertIn("!/.nyra/", ignore_text(WITH).splitlines())

    def test_old_contract_without_directories_is_unchanged(self):
        self.assertFalse(allowed(".nyra/PENDENCIAS.md", BASE))
        self.assertNotIn("!/.nyra/", ignore_text(BASE).splitlines())
        self.assertEqual(ignore_text(BASE), ignore_text({**BASE, "directories": []}))
        extra = set(ignore_text(WITH).splitlines()) - set(ignore_text(BASE).splitlines())
        self.assertEqual(extra, {"!/.nyra/"})

    def test_private_files_stay_blocked_inside_extra_directory(self):
        self.assertFalse(allowed(".nyra/.env", WITH))
        self.assertFalse(allowed(".nyra/x.key", WITH))

    def test_layout_rejects_invalid_directory_names(self):
        for name in ("../x", "A", "a/b", "", "runtime", "skills", "memories", "sessions"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as root:
                with self.assertRaisesRegex(ValueError, "Invalid project directory"):
                    write_layout(root, {**BASE, "directories": [name]})

    def test_layout_rejects_reserved_directory_names(self):
        for name in (".git", ".venv", ".ssh", ".hermes", ".cache"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as root:
                with self.assertRaisesRegex(ValueError, "reserved"):
                    write_layout(root, {**BASE, "directories": [name]})

    def test_layout_rejects_directories_that_is_not_a_list_of_strings(self):
        for bad in ("nyra", {".nyra": 1}, [1]):
            with self.subTest(bad=bad), tempfile.TemporaryDirectory() as root:
                with self.assertRaisesRegex(ValueError, "Invalid project directory"):
                    write_layout(root, {**BASE, "directories": bad})

    def test_layout_accepts_valid_directories(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(write_layout(root, WITH)["directories"], [".nyra"])

    def test_git_keeps_extra_directory_files_only_with_the_key(self):
        for value, expected in ((WITH, False), (BASE, True)):
            with (
                self.subTest(directories="directories" in value),
                tempfile.TemporaryDirectory() as root,
            ):
                git_repo(root, value)
                self.assertEqual(ignored(root, ".nyra/PENDENCIAS.md"), expected)

    def test_git_still_ignores_private_files_inside_extra_directory(self):
        with tempfile.TemporaryDirectory() as root:
            git_repo(root, WITH)
            self.assertTrue(ignored(root, ".nyra/.env"))
            self.assertTrue(ignored(root, ".nyra/x.key"))


if __name__ == "__main__":
    unittest.main()
