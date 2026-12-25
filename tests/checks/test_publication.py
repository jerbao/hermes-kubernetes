import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from hermes_kubernetes.checks.publication import audit

TOKEN = b"ghp_" + b"A1b2C3d4E5" * 3 + b"A1b2C3"  # ghp_ + 36 alphanumerics


class BinaryTrackedFileTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        subprocess.check_call(["git", "-C", tmp.name, "init", "-q"])
        self.track("README.md", b"public\n")

    def track(self, name, data):
        (self.root / name).write_bytes(data)
        subprocess.check_call(["git", "-C", str(self.root), "add", "--", name])

    def run_audit(self, **kwargs):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            audit(self.root, **kwargs)
        return json.loads(out.getvalue())

    def test_non_utf8_binary_passes_and_is_counted(self):
        self.track("icon.png", b"\x89PNG\xed\x00")
        self.assertEqual(self.run_audit()["files"], 2)

    def test_token_inside_binary_is_rejected(self):
        self.track("icon.png", b"\xed\xff" + TOKEN + b"\xed\x00")
        with self.assertRaisesRegex(
            ValueError, "Credential-shaped content requires review: icon.png"
        ):
            self.run_audit()

    def test_deny_marker_inside_binary_is_rejected(self):
        self.track("icon.png", b"\xed\xffFulano\xed\x00")
        with self.assertRaisesRegex(ValueError, "Personal identifier in public source: icon.png"):
            self.run_audit(markers=("fulano",))

    def test_accented_marker_inside_binary_is_rejected(self):
        self.track("icon.png", b"\xed\xff" + "Jos\u00e9".encode() + b"\xed\x00")
        with self.assertRaisesRegex(ValueError, "Personal identifier in public source: icon.png"):
            self.run_audit(markers=("jos\u00e9",))


if __name__ == "__main__":
    unittest.main()
