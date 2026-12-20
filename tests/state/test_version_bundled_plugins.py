import hashlib
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

import hermes_kubernetes.state.versioning as native


def fake_pm(members):
    workspace = types.ModuleType("pm.workspace")
    workspace.enabled_member_dirs = lambda: list(members)
    workspace._member_key = lambda path: "key:" + str(path.resolve())
    pm = types.ModuleType("pm")
    pm.workspace = workspace
    return patch.dict(sys.modules, {"pm": pm, "pm.workspace": workspace})


class BundledPluginTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.home = root / "home"
        self.source = root / "source"
        self.outside = root / "outside"
        for path in (self.home, self.source, self.outside):
            path.mkdir()
        key = hashlib.sha256(str(self.source.resolve()).encode()).hexdigest()[:16]
        store = self.home / "installs" / key
        store.mkdir(parents=True)
        lock = store / "uv.lock"
        lock.write_text("lock home=%s source=%s" % (self.home, self.source))
        (store / "facts.json").write_text(
            json.dumps({"packages": {"venv": {"resolved_lock": str(lock), "extras": ["x"]}}})
        )

    def installation(self, *members):
        with fake_pm(members):
            return native.python_installation(self.home, self.source)

    def test_member_inside_home_keeps_relative_key(self):
        member = self.home / "plugins/mine"
        member.mkdir(parents=True)
        record = self.installation(member)
        self.assertEqual(list(record["members"]), ["plugins/mine"])

    def test_member_inside_source_gets_source_placeholder_key(self):
        member = self.source / "plugins/regula"
        member.mkdir(parents=True)
        record = self.installation(member)
        self.assertEqual(list(record["source_members"]), ["plugins/regula"])
        self.assertEqual(record["members"], {})
        self.assertEqual(record["lock"], "lock home=${HERMES_HOME} source=${HERMES_SOURCE}")

    def test_member_outside_home_and_source_is_refused(self):
        with self.assertRaisesRegex(
            ValueError, "PM plugin dependency is outside the selected home"
        ):
            self.installation(self.outside)

    def portable(self, relative):
        record = {"lock": "L ${HERMES_SOURCE} ${HERMES_HOME}", "members": {relative: "old"}}
        with fake_pm(()):
            return native.portable_python_lock(self.home, self.source, record)

    def test_source_key_resolves_against_source(self):
        (self.source / "plugins/regula").mkdir(parents=True)
        text = self.portable("${HERMES_SOURCE}/plugins/regula")
        self.assertEqual(text, "L %s %s" % (self.source, self.home))

    def test_source_key_resolves_member_key_against_source(self):
        (self.source / "plugins/regula").mkdir(parents=True)
        record = {"lock": "old", "members": {"${HERMES_SOURCE}/plugins/regula": "old"}}
        with fake_pm(()):
            text = native.portable_python_lock(self.home, self.source, record)
        self.assertEqual(text, "key:" + str(self.source / "plugins/regula"))

    def test_source_members_field_resolves_against_source(self):
        (self.source / "plugins/regula").mkdir(parents=True)
        record = {"lock": "old", "members": {}, "source_members": {"plugins/regula": "old"}}
        with fake_pm(()):
            text = native.portable_python_lock(self.home, self.source, record)
        self.assertEqual(text, "key:" + str(self.source / "plugins/regula"))

    def test_home_key_resolves_against_home(self):
        (self.home / "plugins/mine").mkdir(parents=True)
        record = {"lock": "old", "members": {"plugins/mine": "old"}}
        with fake_pm(()):
            text = native.portable_python_lock(self.home, self.source, record)
        self.assertEqual(text, "key:" + str(self.home / "plugins/mine"))

    def test_dotdot_absolute_and_symlink_escape_are_refused(self):
        (self.source / "link").symlink_to(self.outside)
        for relative, message in (
            ("${HERMES_SOURCE}/../outside", "Invalid PM member path"),
            ("${HERMES_SOURCE}//etc", "Invalid PM member path"),
            ("${HERMES_SOURCE}/link", "PM member outside source"),
        ):
            with self.subTest(relative=relative), self.assertRaisesRegex(ValueError, message):
                self.portable(relative)


if __name__ == "__main__":
    unittest.main()
