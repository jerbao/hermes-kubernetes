import re
import tempfile
import unittest
from pathlib import Path

import yaml

from hermes_kubernetes.project.image_context import prepare

ROOT = Path(__file__).resolve().parents[2]


class PluginDependencies(unittest.TestCase):
    def test_hermes_image_context_includes_plugin_requirements_txt(self):
        with tempfile.TemporaryDirectory() as folder:
            selected = prepare(ROOT, Path(folder) / "context")
        self.assertIn("dependencies/plugins/requirements.txt", selected)

    def test_every_manifest_python_dependency_is_pinned_in_requirements_in(self):
        pinned = {
            line.strip()
            for line in (ROOT / "dependencies/plugins/requirements.in").read_text().splitlines()
            if line.strip() and not line.startswith("#")
        }
        needed = {
            dep
            for manifest in ROOT.glob("plugins/*/plugin.yaml")
            for dep in yaml.safe_load(manifest.read_text()).get("python_dependencies", [])
        }
        self.assertTrue(needed)
        self.assertEqual(needed - pinned, set())


if __name__ == "__main__":
    unittest.main()
