import json
import tempfile
import unittest
from pathlib import Path

from hermes_kubernetes.checks.plugins import drift, manifest_problems, plugins, sync
from hermes_kubernetes.project.files import ignore_text, layout

GOOD = """name: demo-x
requires_hermes: ">=1.0"
optional_env:
  - {name: DEMO_X_LEVEL, description: d, default: "1"}
"""


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        write(self.root / "fundamentum/__init__.py", "")
        write(self.root / "fundamentum/shell.py", "A = 1\n")
        self.plugin = self.root / "plugins/demo-x"
        write(self.plugin / "plugin.yaml", GOOD)

    def manifest(self, text):
        write(self.plugin / "plugin.yaml", text)
        return manifest_problems(self.root, self.plugin)


class DriftTests(Base):
    def test_missing_copy(self):
        self.assertEqual(len(drift(self.root)), 2)

    def test_sync_clears_drift(self):
        self.assertEqual(sync(self.root), [self.plugin])
        self.assertEqual(drift(self.root), [])

    def test_extra_file(self):
        sync(self.root)
        write(self.plugin / "fundamentum/extra.py", "")
        self.assertEqual(len(drift(self.root)), 1)
        self.assertIn("extra.py", drift(self.root)[0])

    def test_hand_edited_copy(self):
        sync(self.root)
        write(self.plugin / "fundamentum/shell.py", "A = 2\n")
        problems = drift(self.root)
        self.assertEqual(len(problems), 1)
        self.assertIn("differs", problems[0])

    def test_sync_removes_extra_and_restores_edit(self):
        sync(self.root)
        write(self.plugin / "fundamentum/extra.py", "")
        write(self.plugin / "fundamentum/shell.py", "A = 2\n")
        sync(self.root)
        self.assertEqual(drift(self.root), [])
        self.assertEqual(plugins(self.root), [self.plugin])


class ManifestTests(Base):
    def test_valid(self):
        self.assertEqual(self.manifest(GOOD), [])

    def test_name_must_match_directory(self):
        self.assertIn(
            "name must match", self.manifest(GOOD.replace("name: demo-x", "name: other"))[0]
        )

    def test_requires_hermes_missing(self):
        text = GOOD.replace('requires_hermes: ">=1.0"\n', "")
        self.assertEqual(["requires_hermes" in p for p in self.manifest(text)], [True])

    def test_requires_env_rejected(self):
        problems = self.manifest(GOOD + "requires_env: [DEMO_X_KEY]\n")
        self.assertEqual(["optional_env entries with a default" in p for p in problems], [True])

    def test_optional_env_needs_description_and_default(self):
        for missing in ("description: d, ", 'default: "1"'):
            text = GOOD.replace(missing, "").replace(", }", "}")
            self.assertIn("need name, description and default", self.manifest(text)[0])

    def test_prefix_is_name_with_hyphen_as_underscore(self):
        problems = self.manifest(GOOD.replace("DEMO_X_LEVEL", "LEVEL"))
        self.assertEqual(len(problems), 1)
        self.assertIn("must start with DEMO_X_", problems[0])
        self.assertEqual(
            self.manifest(GOOD.replace("DEMO_X_LEVEL", "DEMO-X_LEVEL"))[0][-7:], "DEMO_X_"
        )

    def test_os_environ_and_getenv_in_plugin_code(self):
        write(self.plugin / "a.py", "import os\nx = os.environ['A']\ny = os.getenv('B')\n")
        problems = self.manifest(GOOD)
        self.assertEqual(len(problems), 2)
        self.assertIn("a.py:2", problems[0])
        self.assertIn("os.environ", problems[0])
        self.assertIn("os.getenv", problems[1])

    def test_os_environ_inside_fundamentum_copy_is_allowed(self):
        write(self.plugin / "fundamentum/c.py", "import os\nx = os.environ\n")
        self.assertEqual(self.manifest(GOOD), [])


class ProjectFilesTests(unittest.TestCase):
    def layout(self, **extra):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        value = {"schema": 1, "runtime_files": [], "skills": [], **extra}
        (Path(tmp.name) / "project-files.json").write_text(json.dumps(value))
        return layout(tmp.name)

    def test_unknown_code_directory(self):
        with self.assertRaises(ValueError):
            self.layout(code_directories=["plugins", "secrets"])

    def test_known_code_directories(self):
        self.assertEqual(
            self.layout(code_directories=["plugins", "fundamentum"])["code_directories"],
            ["plugins", "fundamentum"],
        )

    def test_ignore_text_unignores_distribution_directories(self):
        lines = ignore_text(
            {"code_directories": ["fundamentum", "plugins"], "skills": []}
        ).splitlines()
        self.assertIn("!/plugins/", lines)
        self.assertIn("!/fundamentum/", lines)


if __name__ == "__main__":
    unittest.main()
