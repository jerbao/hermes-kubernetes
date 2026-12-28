import os
import re
import tempfile
import tomllib
import unittest
from pathlib import Path

import yaml

from hermes_kubernetes.project.image_context import prepare

ROOT = Path(__file__).resolve().parents[2]
CORE_LOCK = Path(os.environ.get("HERMES_SOURCE_DIR", ROOT / "hermes-agent")) / "uv.lock"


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

    # PM binds the core lock's newer pins when it rebuilds a writable generation, so a plugin
    # pinned to another version makes the resolution fail and the gateway cannot start.
    @unittest.skipUnless(CORE_LOCK.is_file(), "upstream checkout missing")
    def test_plugin_pins_match_the_upstream_core_lock(self):
        core = {}
        for package in tomllib.loads(CORE_LOCK.read_text()).get("package", []):
            if "version" in package:
                core.setdefault(package["name"], set()).add(package["version"])
        checked, conflicts = set(), {}
        for line in (ROOT / "dependencies/plugins/requirements.in").read_text().splitlines():
            if not line.strip() or line.startswith("#"):
                continue
            name, version = line.strip().split("==")
            name = re.sub(r"[-_.]+", "-", name).lower()
            if name in core:
                checked.add(name)
                if version not in core[name]:
                    conflicts[name] = (version, sorted(core[name]))
        self.assertTrue(checked)
        self.assertEqual(conflicts, {})


if __name__ == "__main__":
    unittest.main()
