import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from hermes_kubernetes.project.files import allowed, ignore_text, layout

BASE = {"schema": 1, "runtime_files": ["start.py"], "skills": ["hermes-self-management"]}
WITH = {**BASE, "directories": [".nyra"]}
AGENT = (".claude", ".agents", ".gemini", ".codex", ".cursor", ".nyra")


def write_layout(root, value):
    (Path(root) / "project-files.json").write_text(json.dumps(value))
    return layout(root)


def ignored(root, name):
    return subprocess.run(["git", "-C", str(root), "check-ignore", "-q", name]).returncode == 0


def git_repo(root, value):
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
    (Path(root) / ".gitignore").write_text(ignore_text(value))


CLI = (".agents", ".claude", ".codex", ".cursor", ".gemini")
CLI_PRIVATE = (
    "oauth_creds.json",
    "google_accounts.json",
    "auth.json",
    ".credentials.json",
    "mcp.json",
    "projects/x/session.jsonl",
    "settings.local.json",
)
CLI_TRACKED = (
    "notes.md",
    "settings.json",
    "rules/a.md",
    "skills/x/SKILL.md",
    "hooks/x.py",
    "commands/x.md",
    "agents/x.md",
)
NYRA_TRACKED = (".nyra/pending.md", ".nyra/environment.json", ".nyra/plugins/x/plugin.yaml")
STYLE = ".claude/output-styles/a.md"
WHOLE = {**BASE, "directories": [".claude"]}
CASES = [(f"{folder}/{name}", False) for folder in CLI for name in CLI_PRIVATE]
CASES += [(f"{folder}/{name}", True) for folder in CLI for name in CLI_TRACKED]
CASES += [(name, True) for name in NYRA_TRACKED] + [(STYLE, False)]


class ProjectDirectoriesTests(unittest.TestCase):
    def test_cli_folders_track_only_instructions_and_known_subfolders(self):
        for name, expected in CASES:
            with self.subTest(name=name):
                self.assertEqual(allowed(name, BASE), expected)

    def test_listed_cli_folder_is_tracked_whole(self):
        self.assertTrue(allowed(STYLE, WHOLE))

    def test_git_ignore_agrees_with_allowed_in_agent_folders(self):
        for value, cases in ((BASE, CASES), (WHOLE, [(STYLE, True)])):
            with tempfile.TemporaryDirectory() as root:
                git_repo(root, value)
                for name, expected in cases:
                    with self.subTest(name=name, directories=value.get("directories")):
                        self.assertEqual(not ignored(root, name), expected)

    def test_credential_files_are_private_at_any_depth_of_an_agent_folder(self):
        names = [
            f"{folder}/{path}{file}"
            for folder in AGENT
            for path in ("", "skills/x/", "skills/x/deep/er/")
            for file in (".credentials.json", "oauth_creds.json")
        ]
        # A folder listed in "directories" is tracked whole, so only the name can refuse it.
        for value in (BASE, {**BASE, "directories": list(AGENT)}):
            with tempfile.TemporaryDirectory() as root:
                git_repo(root, value)
                for name in names:
                    with self.subTest(name=name, directories=value.get("directories")):
                        self.assertFalse(allowed(name, value))
                        self.assertTrue(ignored(root, name))

    def test_extra_directory_is_allowed_and_unignored(self):
        self.assertTrue(allowed(".nyra/pending.md", WITH))
        self.assertIn("!/.nyra/", ignore_text(WITH).splitlines())

    def test_contract_without_directories_already_frees_agent_directories(self):
        lines = ignore_text(BASE).splitlines()
        for name in AGENT:
            self.assertIn("!/" + name + "/", lines)
        self.assertEqual(ignore_text(BASE), ignore_text({**BASE, "directories": []}))

    def test_extra_directory_already_in_agent_list_is_not_duplicated(self):
        self.assertEqual(ignore_text(WITH), ignore_text(BASE))
        self.assertEqual(ignore_text(WITH).splitlines().count("!/.nyra/"), 1)

    def test_extra_directory_outside_agent_list_is_added(self):
        extra = set(ignore_text({**BASE, "directories": [".foo"]}).splitlines()) - set(
            ignore_text(BASE).splitlines()
        )
        self.assertEqual(extra, {"!/.foo/"})

    def test_agent_directories_allowed_without_the_key(self):
        self.assertTrue(allowed(".nyra/pending.md", BASE))
        self.assertTrue(allowed(".claude/settings.json", BASE))
        for name in AGENT:
            self.assertTrue(allowed(name + "/x.md", BASE), name)
        self.assertFalse(allowed(".foo/x", BASE))

    def test_local_files_are_private_everywhere(self):
        self.assertFalse(allowed(".nyra/NYRA.local.md", BASE))
        self.assertFalse(allowed(".claude/settings.local.json", BASE))
        self.assertFalse(allowed("docs/x.local.md", BASE))
        lines = ignore_text(BASE).splitlines()
        self.assertIn("*.local.md", lines)
        self.assertIn("*.local.json", lines)

    def test_env_inside_agent_directory_is_blocked_without_the_key(self):
        self.assertFalse(allowed(".nyra/.env", BASE))
        self.assertFalse(allowed(".claude/.env.prod", BASE))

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

    def test_git_keeps_agent_directory_files_with_or_without_the_key(self):
        for value in (WITH, BASE):
            with (
                self.subTest(directories="directories" in value),
                tempfile.TemporaryDirectory() as root,
            ):
                git_repo(root, value)
                self.assertFalse(ignored(root, ".nyra/pending.md"))
                self.assertFalse(ignored(root, ".claude/settings.json"))

    def test_git_ignores_local_files_and_unlisted_directories(self):
        with tempfile.TemporaryDirectory() as root:
            git_repo(root, BASE)
            self.assertTrue(ignored(root, ".nyra/NYRA.local.md"))
            self.assertTrue(ignored(root, ".claude/settings.local.json"))
            self.assertTrue(ignored(root, ".foo/x"))
            self.assertTrue(ignored(root, ".nyra/.env"))

    def test_git_still_ignores_private_files_inside_extra_directory(self):
        with tempfile.TemporaryDirectory() as root:
            git_repo(root, WITH)
            self.assertTrue(ignored(root, ".nyra/.env"))
            self.assertTrue(ignored(root, ".nyra/x.key"))


if __name__ == "__main__":
    unittest.main()
