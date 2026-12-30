import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hermes_kubernetes.project import review

SETTINGS = ".claude/settings.json"
LAYOUT = {"schema": 1, "runtime_files": [], "skills": []}
# No known token format: only the key name under "env" marks it as a credential.
TOKEN = "-".join(("opaque", "made", "up")) + "7" * 12


def git(root, *args):
    identity = ("-c", "user.name=test", "-c", "user.email=test@example.invalid")
    subprocess.run(["git", "-C", str(root), *identity, *args], check=True)


def write_settings(root, env):
    (root / SETTINGS).write_text(json.dumps({"env": env}))


@contextlib.contextmanager
def repository(committed_env=None):
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        (root / "project-files.json").write_text(json.dumps(LAYOUT))
        (root / ".claude").mkdir()
        if committed_env is not None:
            write_settings(root, committed_env)
        git(root, "init", "-q")
        git(root, "add", "-A")
        git(root, "commit", "-qm", "base")
        with mock.patch.object(review, "root", root):
            yield root


class ReviewSettingsTests(unittest.TestCase):
    def test_token_of_unknown_format_in_env_is_refused_without_echoing_it(self):
        for state, committed in (("untracked", None), ("tracked", {"LANG": "C"})):
            with self.subTest(state=state), repository(committed) as root:
                write_settings(root, {"SERVICE_API_KEY": TOKEN})
                output = io.StringIO()
                with (
                    contextlib.redirect_stdout(output),
                    contextlib.redirect_stderr(output),
                    self.assertRaises(ValueError) as refused,
                ):
                    review.main()
                message = str(refused.exception)
                self.assertEqual(message, "Content requires private review: " + SETTINGS)
                self.assertNotIn(TOKEN, message + output.getvalue())

    def test_harmless_env_values_are_reviewed(self):
        with repository() as root:
            write_settings(root, {"LANG": "C", "CLAUDE_CODE_API_KEY_HELPER_TTL_MS": "60000"})
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                review.main()
            result = json.loads(output.getvalue())
            self.assertEqual(result["status"], "reviewed")
            self.assertEqual(result["paths"], [SETTINGS])


if __name__ == "__main__":
    unittest.main()
