import json
from pathlib import Path
import sys
import tempfile
import unittest

from hermes_kubernetes.runtime.dependencies import prepare_store
from hermes_kubernetes.runtime.configuration import restore_mcp, BRIDGE


class DependenciesTests(unittest.TestCase):
    def test_legacy_bridge_path_restores_original_definition_and_live_options(self):
        config = {
            "mcp_servers": {
                "legacy": {
                    "command": "python",
                    "args": ["/opt/hermes-personal/ssh_mcp.py", "legacy"],
                    "enabled": False,
                    "env": {"TOKEN": "profile-value"},
                }
            }
        }
        original = {"legacy": {"command": "npx", "args": ["api-mcp@1.0.0"]}}
        restored = restore_mcp(config, original)["mcp_servers"]["legacy"]
        self.assertEqual(restored["command"], "npx")
        self.assertEqual(restored["args"], ["api-mcp@1.0.0"])
        self.assertFalse(restored["enabled"])
        self.assertEqual(restored["env"], {"TOKEN": "profile-value"})
        with self.assertRaisesRegex(ValueError, "Missing original MCP"):
            restore_mcp(config)

    def test_native_migration_preserves_live_credentials_toggles_and_comments_inputs(
        self,
    ):
        config = {
            "personal": ["keep"],
            "mcp_servers": {
                "one": {
                    "command": "python",
                    "args": [BRIDGE, "one"],
                    "enabled": False,
                    "env": {"KEY": "updated"},
                },
                "new": {"command": "uvx", "args": ["new-mcp"]},
            },
        }
        restored = restore_mcp(
            config, {"one": {"command": "npx", "args": ["original"], "cwd": "/project"}}
        )
        self.assertEqual(
            restored["mcp_servers"]["one"],
            {
                "command": "npx",
                "args": ["original"],
                "enabled": False,
                "env": {"KEY": "updated"},
                "cwd": "/project",
            },
        )
        self.assertEqual(restored["mcp_servers"]["new"], config["mcp_servers"]["new"])
        self.assertEqual(config["mcp_servers"]["one"]["args"], [BRIDGE, "one"])

    IMAGE_UV = {
        "entry": "uv-v1",
        "version": "1",
        "target": "linux-x64",
        "artifacts": {"uv": "image"},
    }

    def _image(self, root):
        packaged, home = root / "image", root / "home"
        packaged.mkdir()
        home.mkdir()
        (packaged / "uv-v1").mkdir()
        (packaged / "uv-v1/uv").write_text("image binary")
        (packaged / "facts.json").write_text(
            json.dumps(
                {
                    "schema": 1,
                    "packages": {
                        "uv": self.IMAGE_UV,
                        "venv": {"stamp": "image", "extras": ["all"]},
                    },
                }
            )
        )
        return packaged, home

    def _seed(self, home, packaged):
        store = prepare_store(home, packaged)
        return json.loads((store / "facts.json").read_text())["packages"], store

    def _seed_over(self, packages):
        packaged, home = self._pvc(packages)
        return self._seed(home, packaged)

    def _pvc(self, packages):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        packaged, home = self._image(Path(temporary.name))
        (home / "tools").mkdir()
        (home / "tools/facts.json").write_text(json.dumps({"schema": 1, "packages": packages}))
        return packaged, home

    def test_seed_links_packaged_tools_and_keeps_user_features(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            packaged, home = self._image(root)
            baseline = {"schema": 1, "extras": ["all", "messaging"]}
            (root / "enabled-features.json").write_text(json.dumps(baseline))
            store = prepare_store(home, packaged)
            self.assertEqual(json.loads((home / "enabled-features.json").read_text()), baseline)
            self.assertEqual((home / "enabled-features.json").stat().st_mode & 0o777, 0o600)
            self.assertTrue((store / "uv-v1").is_symlink())
            self.assertEqual((store / "uv-v1/uv").read_text(), "image binary")
            user_features = {"schema": 1, "extras": ["mcp"]}
            (home / "enabled-features.json").write_text(json.dumps(user_features))
            prepare_store(home, packaged)
            self.assertEqual(
                json.loads((home / "enabled-features.json").read_text()), user_features
            )

    def test_seed_replaces_stale_version_and_links_the_image_entry(self):
        stale = dict(self.IMAGE_UV, entry="uv-v0", version="0")
        packages, store = self._seed_over({"uv": stale})
        self.assertEqual(packages["uv"], {**self.IMAGE_UV, "previous": [stale]})
        self.assertTrue((store / "uv-v1").is_symlink())
        self.assertEqual((store / "uv-v1/uv").read_text(), "image binary")

    def test_seed_replaces_record_with_same_version_but_other_build(self):
        for key, value in (("target", "linux-arm64"), ("artifacts", {"uv": "old"})):
            with self.subTest(key):
                packages, _ = self._seed_over({"uv": {**self.IMAGE_UV, key: value}})
                # Same entry as the image's: no other files to roll back to.
                self.assertEqual(packages["uv"], {**self.IMAGE_UV, "previous": []})

    def test_seed_keeps_matching_record_pvc_only_tools_and_venv(self):
        pvc = {
            "uv": dict(self.IMAGE_UV, owners=["pm"], previous=[{"entry": "uv-v0"}]),
            "extra": {"entry": "extra-v9", "version": "9"},
            "venv": {"stamp": "pvc", "extras": ["mcp"]},
        }
        packages, _ = self._seed_over(pvc)
        self.assertEqual(packages, pvc)

    def test_seed_is_idempotent(self):
        stale = dict(self.IMAGE_UV, entry="uv-v0", version="0")
        packages, store = self._seed_over({"uv": stale})
        first = (store / "facts.json").read_bytes()
        prepare_store(store.parent, store.parent.parent / "image")
        self.assertEqual((store / "facts.json").read_bytes(), first)
        self.assertEqual(packages["uv"].get("previous"), [stale])

    def test_seed_keeps_older_previous_without_repeating_the_image_entry(self):
        older = dict(self.IMAGE_UV, entry="uv-older", version="0.1")
        stale = dict(self.IMAGE_UV, entry="uv-v0", version="0")
        repeated = dict(self.IMAGE_UV, version="0.9")
        packages, _ = self._seed_over({"uv": {**stale, "previous": [repeated, older]}})
        self.assertEqual(packages["uv"], {**self.IMAGE_UV, "previous": [stale, older]})

    def test_seed_rolls_back_to_the_earlier_image_on_the_same_store(self):
        with tempfile.TemporaryDirectory() as temporary:
            packaged, home = self._image(Path(temporary))
            first, second = (
                dict(self.IMAGE_UV, entry=f"uv-{version}", version=version)
                for version in ("26.12.1", "26.15.1")
            )
            for record in (first, second, first):
                (packaged / record["entry"]).mkdir(exist_ok=True)
                (packaged / record["entry"] / "uv").write_text(record["version"])
                (packaged / "facts.json").write_text(
                    json.dumps({"schema": 1, "packages": {"uv": record}})
                )
                packages, store = self._seed(home, packaged)
            self.assertEqual(packages["uv"], {**first, "previous": [second]})
            self.assertEqual((store / first["entry"] / "uv").read_text(), "26.12.1")
            self.assertEqual((store / second["entry"] / "uv").read_text(), "26.15.1")

    def test_seed_sets_aside_a_real_directory_holding_another_build(self):
        packaged, home = self._pvc({"uv": {**self.IMAGE_UV, "artifacts": {"uv": "old"}}})
        (home / "tools/uv-v1").mkdir()
        (home / "tools/uv-v1/uv").write_text("old binary")
        _, store = self._seed(home, packaged)
        self.assertTrue((store / "uv-v1").is_symlink())
        self.assertEqual((store / "uv-v1").resolve(), (packaged / "uv-v1").resolve())
        kept = [
            path.read_text()
            for path in store.rglob("uv")
            if path.is_file() and not path.parent.is_symlink()
        ]
        self.assertEqual(kept, ["old binary"])

    def test_seed_repoints_a_symlink_holding_another_build(self):
        packaged, home = self._pvc({"uv": {**self.IMAGE_UV, "artifacts": {"uv": "old"}}})
        elsewhere = home / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "uv").write_text("old binary")
        (home / "tools/uv-v1").symlink_to(elsewhere, target_is_directory=True)
        _, store = self._seed(home, packaged)
        self.assertEqual((store / "uv-v1").resolve(), (packaged / "uv-v1").resolve())
        self.assertEqual((elsewhere / "uv").read_text(), "old binary")

    def test_seed_treats_a_null_record_as_absent(self):
        packages, _ = self._seed_over({"uv": None})
        self.assertEqual(packages["uv"], self.IMAGE_UV)
