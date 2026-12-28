import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

from hermes_kubernetes.runtime.dependencies import prepare_store
from hermes_kubernetes.runtime.configuration import restore_mcp, BRIDGE

OURS, OTHER, THIRD = "351f81cc06284494", "a" * 16, "b" * 16


def node(version, **changes):
    entry = f"node-{version}-linux-x64"
    return {
        "entry": entry,
        "version": version,
        "target": "linux-x64",
        "artifacts": [hashlib.sha256(entry.encode()).hexdigest()],
        "digest": hashlib.sha256(f"tree {entry}".encode()).hexdigest(),
        "env": {},
        "owners": [OURS],
        **changes,
    }


class DependenciesTests(unittest.TestCase):
    def boot(self, volume, image, boots=1, installed=None):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        packaged, store = root / "image", root / "home/tools"
        packaged.mkdir()
        store.mkdir(parents=True)
        if installed:
            (store / installed).mkdir()
            (store / installed / "old").write_text("volume binary")
        for record in image.values():
            if "entry" in record:
                (packaged / record["entry"]).mkdir()
                (packaged / record["entry"] / "bin").write_text("image binary")
        (packaged / "facts.json").write_text(json.dumps({"schema": 1, "packages": image}))
        (store / "facts.json").write_text(json.dumps({"schema": 1, "packages": volume}))
        snapshots = []
        for _ in range(boots):
            prepare_store(root / "home", packaged)
            snapshots.append(json.loads((store / "facts.json").read_text()))
        return store, snapshots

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

    def test_seed_links_packaged_tools_and_keeps_user_features(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            packaged, home = root / "image", root / "home"
            packaged.mkdir()
            home.mkdir()
            baseline = {"schema": 1, "extras": ["all", "messaging"]}
            (root / "enabled-features.json").write_text(json.dumps(baseline))
            (packaged / "uv-v1").mkdir()
            (packaged / "uv-v1/uv").write_text("image binary")
            (packaged / "facts.json").write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "packages": {"uv": {"entry": "uv-v1", "version": "1"}},
                    }
                )
            )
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

    def test_image_tool_replaces_the_older_selection_on_the_volume(self):
        image = node("26.15.1", env={"PATH": ["{store}/node-26.15.1-linux-x64/bin"]})
        store, [facts] = self.boot({"node": node("26.12.1")}, {"node": image})
        self.assertEqual(facts["packages"]["node"], image)
        self.assertEqual((store / image["entry"] / "bin").read_text(), "image binary")

    def test_image_tool_wins_when_any_identity_field_differs(self):
        image = node("26.15.1")
        for field, value in (
            ("artifacts", ["0" * 64]),
            ("version", "26.15.0"),
            ("target", "linux-arm64"),
        ):
            with self.subTest(field=field):
                volume = {**image, "digest": "0" * 64, field: value}
                _, [facts] = self.boot({"node": volume}, {"node": image})
                self.assertEqual(facts["packages"]["node"], image)

    def test_same_identity_keeps_the_volume_record_owners_and_history(self):
        volume = node(
            "26.15.1",
            owners=[OTHER, OURS],
            previous=[node("26.12.1", owners=[THIRD])],
            digest="0" * 64,
        )
        _, [facts] = self.boot({"node": volume}, {"node": node("26.15.1")})
        self.assertEqual(facts["packages"]["node"], volume)

    def test_volume_only_tools_and_state_records_are_left_alone(self):
        volume = {
            "ripgrep": {"entry": "ripgrep-1-linux-x64", "version": "1"},
            "venv": {"stamp": "volume", "extras": ["mcp"]},
        }
        image = {
            "node": node("26.15.1"),
            "venv": {"stamp": "image", "extras": ["all"]},
        }
        _, [facts] = self.boot(volume, image)
        self.assertEqual(facts["packages"], {**volume, "node": image["node"]})

    def test_history_keeps_only_the_claims_of_other_installs(self):
        unowned = node("19.0.0")
        del unowned["owners"]
        volume = node(
            "26.12.1",
            owners=[OURS, OTHER],
            previous=[
                node("24.0.0", owners=[OURS, THIRD], previous=[node("18.0.0")]),
                node("22.0.0", owners=[OURS]),
                node("20.0.0", owners=[]),
                unowned,
            ],
        )
        _, [facts] = self.boot({"node": volume}, {"node": node("26.15.1")})
        self.assertEqual(
            facts["packages"]["node"],
            {
                **node("26.15.1"),
                "previous": [
                    node("26.12.1", owners=[OTHER]),
                    node("24.0.0", owners=[THIRD]),
                ],
            },
        )

    def test_history_is_omitted_when_no_other_install_claims_a_row(self):
        for owners in ([OURS], []):
            with self.subTest(owners=owners):
                volume = node("26.12.1", owners=owners)
                _, [facts] = self.boot({"node": volume}, {"node": node("26.15.1")})
                self.assertEqual(facts["packages"]["node"], node("26.15.1"))

    def test_owners_of_the_image_entry_move_to_the_selected_record(self):
        stale = node("26.15.1", owners=[OURS, OTHER], artifacts=["0" * 64])
        nested = node("26.12.1", previous=[{**stale, "owners": [OTHER]}])
        for where, volume in (("current", stale), ("previous", nested)):
            with self.subTest(where=where):
                _, [facts] = self.boot({"node": volume}, {"node": node("26.15.1")})
                self.assertEqual(facts["packages"]["node"], node("26.15.1", owners=[OURS, OTHER]))

    def test_history_keeps_the_first_row_of_each_entry(self):
        volume = node(
            "26.12.1",
            previous=[
                node("24.0.0", owners=[OTHER]),
                node("24.0.0", owners=[THIRD], digest="0" * 64),
            ],
        )
        _, [facts] = self.boot({"node": volume}, {"node": node("26.15.1")})
        self.assertEqual(facts["packages"]["node"]["previous"], [node("24.0.0", owners=[OTHER])])

    def test_malformed_volume_records_select_the_image_record(self):
        valid = node("24.0.0", owners=[THIRD])
        cases = (
            ("owners int", {"owners": 1}, []),
            ("owners bool", {"owners": True}, []),
            ("previous dict", {"previous": {"node": valid}}, []),
            ("previous int", {"previous": 1}, []),
            ("previous item not a dict", {"previous": ["junk", 1, None, valid]}, [valid]),
            (
                "entry list",
                {"previous": [node("22.0.0", entry=["node"], owners=[OTHER]), valid]},
                [valid],
            ),
        )
        for name, changes, history in cases:
            with self.subTest(name):
                volume = node("26.12.1", **changes)
                _, [facts] = self.boot({"node": volume}, {"node": node("26.15.1")})
                expected = node("26.15.1", previous=history) if history else node("26.15.1")
                self.assertEqual(facts["packages"]["node"], expected)

    def test_replaced_real_directory_is_moved_aside_and_linked_to_the_image(self):
        image = node("26.15.1")
        entry = image["entry"]
        volume = node("26.15.1", artifacts=["0" * 64])
        store, _ = self.boot({"node": volume}, {"node": image}, installed=entry)
        self.assertTrue((store / entry).is_symlink())
        self.assertEqual((store / entry / "bin").read_text(), "image binary")
        [preserved] = store.glob(f".staging-*/{entry}/old")
        self.assertEqual(preserved.read_text(), "volume binary")

    def test_real_directory_matching_the_image_identity_stays_in_place(self):
        image = node("26.15.1")
        entry = image["entry"]
        volume = node("26.15.1", digest="0" * 64)
        store, _ = self.boot({"node": volume}, {"node": image}, installed=entry)
        self.assertFalse((store / entry).is_symlink())
        self.assertEqual((store / entry / "old").read_text(), "volume binary")
        self.assertEqual(list(store.glob(".staging-*")), [])

    def test_second_boot_leaves_facts_unchanged(self):
        volume = node("26.12.1", owners=[OURS, OTHER])
        _, [first, second] = self.boot({"node": volume}, {"node": node("26.15.1")}, boots=2)
        self.assertEqual(first, second)
