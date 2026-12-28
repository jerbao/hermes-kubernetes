import base64
import contextlib
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
from hermes_kubernetes.project.files import ignore_text
import hermes_kubernetes.state.versioning as native

spec = importlib.util.spec_from_file_location(
    "version_workspace", ROOT / "hermes_kubernetes/terminal/versioning.py"
)
workspace = importlib.util.module_from_spec(spec)
spec.loader.exec_module(workspace)


# Deliberately unlike any format the generic secret filter knows.
FAKE_TOKEN = "fake-value-for-tests-only"


class VersioningTests(unittest.TestCase):
    def test_inventory_refresh_keeps_managed_restoration_intent_for_deleted_override(
        self,
    ):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            root = directory / "project"
            root.mkdir()
            home = self.home(directory / "native")
            source = directory / "source"
            bundle = directory / "bundle"
            template = bundle / "skills/own/SKILL.md"
            template.parent.mkdir(parents=True)
            template.write_text("canonical instructions")

            class Runtime:
                def capture(self):
                    return native.capture(home, source, bundle=bundle)

                def apply(self, changes):
                    return native.apply(home, changes, source, bundle)

            runtime = Runtime()
            workspace.reconcile(root, runtime)
            recipe_path = root / "customizations/default/installations.json"
            recipe = json.loads(recipe_path.read_text())
            recipe["distribution_skills"] = ["skills/own/SKILL.md"]
            recipe_path.write_bytes(native.dump(recipe))
            (root / "customizations/default/skills/own/SKILL.md").unlink()
            native.atomic(
                home / "state/hermes-provenance.json",
                native.dump({"upstream_revision": "new inventory"}),
            )
            self.assertEqual(workspace.reconcile(root, runtime)["status"], "synchronized")
            self.assertEqual((home / "skills/own/SKILL.md").read_bytes(), template.read_bytes())
            self.assertEqual(workspace.reconcile(root, runtime)["status"], "synchronized")

    def test_rebuilt_managed_inventory_is_not_a_plugin_configuration_conflict(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            root = directory / "project"
            root.mkdir()
            home = self.home(directory / "native")
            runtime = workspace.LocalRuntime(home, directory / "source")
            workspace.reconcile(root, runtime)
            path = root / "customizations/default/installations.json"
            recipe = json.loads(path.read_text())
            recipe["upstream_revision"] = "candidate metadata"
            path.write_bytes(native.dump(recipe))
            native.atomic(
                home / "state/hermes-provenance.json",
                native.dump({"upstream_revision": "active source"}),
            )
            result = workspace.reconcile(root, runtime)
            self.assertEqual(result["status"], "synchronized")
            self.assertEqual(json.loads(path.read_text())["upstream_revision"], "active source")

    def test_conflicting_plugin_metadata_is_still_blocked(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            root = directory / "project"
            root.mkdir()
            home = self.home(directory / "native")
            runtime = workspace.LocalRuntime(home, directory / "source")
            workspace.reconcile(root, runtime)
            path = root / "customizations/default/installations.json"
            recipe = json.loads(path.read_text())
            recipe["plugins"] = {"git-plugin": {"source": "git"}}
            path.write_bytes(native.dump(recipe))
            native.atomic(
                home / "plugins/.install-metadata.json",
                native.dump({"native-plugin": {"source": "native"}}),
            )
            self.assertEqual(workspace.reconcile(root, runtime)["status"], "conflict")

    def test_removing_redundant_projection_restores_managed_skill_instead_of_uninstalling(
        self,
    ):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            home = self.home(directory / "native")
            bundle = directory / "bundle"
            template = bundle / "skills/own/SKILL.md"
            template.parent.mkdir(parents=True)
            template.write_text("managed distribution instructions")
            script = template.parent / "tool.sh"
            script.write_text("#!/bin/sh\necho managed\n")
            script.chmod(0o700)
            installed = home / "skills/own/tool.sh"
            installed.write_text("#!/bin/sh\necho personal\n")
            installed.chmod(0o700)
            snapshot = native.capture(home, bundle=bundle)
            name = "customizations/default/skills/own/SKILL.md"
            recipe_name = "customizations/default/installations.json"
            recipe = json.loads(base64.b64decode(snapshot["files"][recipe_name]["data"]))
            recipe["distribution_skills"] = [
                "skills/own/SKILL.md",
                "skills/own/tool.sh",
            ]
            script_name = "customizations/default/skills/own/tool.sh"
            native.apply(
                home,
                {
                    name: {"expected": snapshot["files"][name]["sha256"], "data": None},
                    script_name: {
                        "expected": snapshot["files"][script_name]["sha256"],
                        "data": None,
                    },
                    recipe_name: {
                        "expected": snapshot["files"][recipe_name]["sha256"],
                        "data": base64.b64encode(native.dump(recipe)).decode(),
                    },
                },
                bundle=bundle,
            )
            self.assertEqual((home / "skills/own/SKILL.md").read_bytes(), template.read_bytes())
            self.assertEqual(installed.read_bytes(), script.read_bytes())
            self.assertTrue(installed.stat().st_mode & 0o111)
            self.assertNotIn(name, native.capture(home, bundle=bundle)["files"])

    def test_removing_personal_skill_still_uninstalls_it(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = self.home(Path(temporary).resolve() / "native")
            snapshot = native.capture(home)
            name = "customizations/default/skills/own/SKILL.md"
            native.apply(
                home,
                {name: {"expected": snapshot["files"][name]["sha256"], "data": None}},
            )
            self.assertFalse((home / "skills/own/SKILL.md").exists())

    def test_exported_environment_examples_restore_without_admitting_private_envs(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = self.home(Path(temporary).resolve() / "native")
            sample = home / "plugins/own/.env.example"
            sample.write_text("API_KEY=${API_KEY}\n")
            snapshot = native.capture(home)
            name = "customizations/default/plugins/own/.env.example"
            self.assertIn(name, snapshot["files"])
            for exported in snapshot["files"]:
                native.target(home, exported)
            native.apply(
                home,
                {
                    name: {
                        "expected": snapshot["files"][name]["sha256"],
                        "data": base64.b64encode(b"API_KEY=${OTHER_KEY}\n").decode(),
                    }
                },
            )
            self.assertEqual(sample.read_text(), "API_KEY=${OTHER_KEY}\n")
            for private in [".env", ".env.production", ".env.local"]:
                with self.assertRaises(ValueError):
                    native.target(home, "customizations/default/plugins/own/" + private)

    def test_git_projection_cache_follows_staged_working_and_deleted_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()

            def git(*args):
                return subprocess.check_output(
                    ["git", "-C", str(root), *args], stderr=subprocess.PIPE, text=True
                ).strip()

            git("init", "-q")
            git("config", "user.name", "fixture")
            git("config", "user.email", "fixture@example.test")
            (root / ".gitignore").write_text(".local/\n")
            name = "customizations/default/skills/own/SKILL.md"
            skill = root / name
            skill.parent.mkdir(parents=True)
            skill.write_text("first")
            git("add", ".")
            git("commit", "-qm", "initial")
            self.assertEqual(base64.b64decode(workspace.projection(root)[name]["data"]), b"first")
            read_bytes = Path.read_bytes

            def forbid_source_read(path):
                if path == skill:
                    raise AssertionError("Unchanged Git blob reread from Ceph")
                return read_bytes(path)

            with patch.object(Path, "read_bytes", forbid_source_read):
                workspace.projection(root)
            skill.write_text("working edit")
            self.assertEqual(
                base64.b64decode(workspace.projection(root)[name]["data"]),
                b"working edit",
            )
            git("add", name)
            with patch.object(Path, "read_bytes", forbid_source_read):
                workspace.projection(root)
            git("commit", "-qm", "staged edit")
            with patch.object(Path, "read_bytes", forbid_source_read):
                workspace.projection(root)
            skill.unlink()
            self.assertNotIn(name, workspace.projection(root))
            skill.write_text("restored")
            self.assertEqual(
                base64.b64decode(workspace.projection(root)[name]["data"]), b"restored"
            )
            git("update-index", "--assume-unchanged", name)
            with self.assertRaisesRegex(ValueError, "assume-unchanged"):
                workspace.projection(root)

    def test_corrupt_projection_cache_cannot_replace_the_git_source(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            name = "customizations/default/config.json"
            path = root / name
            path.parent.mkdir(parents=True)
            path.write_text("{}")
            subprocess.run(["git", "-C", str(root), "add", name], check=True)
            first = workspace.projection(root)
            cached = root / ".local/versioning/projection-cache.json.gz"
            record = json.loads(workspace.gzip.decompress(cached.read_bytes()))
            record[name]["item"]["data"] = base64.b64encode(b"corrupt cache").decode()
            native.atomic(cached, workspace.gzip.compress(native.dump(record)))
            self.assertEqual(workspace.projection(root), first)

    def test_terminal_controller_runs_without_site_packages(self):
        result = subprocess.run(
            [
                sys.executable,
                "-S",
                str(ROOT / "hermes_kubernetes/terminal/versioning.py"),
                "--help",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def home(self, path):
        path.mkdir()
        (path / "config.yaml").write_text(
            "model: {default: test}\nmcp_servers:\n  example:\n    command: npx\n    args: [example, --api-key, PRIVATE_CREDENTIAL_EXAMPLE]\n"
        )
        (path / ".env").write_text("API_KEY=PRIVATE_CREDENTIAL_EXAMPLE\n")
        (path / "skills/own").mkdir(parents=True)
        (path / "skills/own/SKILL.md").write_text("own skill")
        (path / "plugins/own").mkdir(parents=True)
        (path / "plugins/own/plugin.py").write_text('print("plugin")\n')
        return path

    def test_capture_references_secrets_tracks_own_code_and_omits_databases_and_dependencies(
        self,
    ):
        with tempfile.TemporaryDirectory() as t:
            home = self.home(Path(t).resolve() / "native")
            (home / "plugins/own/state.db").write_bytes(b"SQLite format 3\0private")
            (home / "plugins/own/node_modules").mkdir()
            (home / "plugins/own/node_modules/code.js").write_text("dependency")
            snapshot = native.capture(home, Path(t).resolve() / "source")
            encoded = json.dumps(snapshot)
            self.assertNotIn("PRIVATE_CREDENTIAL_EXAMPLE", encoded)
            config = json.loads(
                base64.b64decode(snapshot["files"]["customizations/default/config.json"]["data"])
            )
            self.assertIn("$hermes_secret", config["mcp_servers"]["example"]["args"][2])
            self.assertEqual(
                json.loads((home / "state/versioning/secrets.json").read_text()).popitem()[1],
                "PRIVATE_CREDENTIAL_EXAMPLE",
            )
            names = set(snapshot["files"])
            self.assertIn("customizations/default/plugins/own/plugin.py", names)
            self.assertFalse(
                any("node_modules" in p or p.endswith(".db") or ".env" in p for p in names)
            )

    def test_gui_and_git_edits_flow_both_ways_and_conflicts_preserve_both(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t).resolve() / "project"
            root.mkdir()
            home = self.home(Path(t).resolve() / "native")
            runtime = workspace.LocalRuntime(home, Path(t).resolve() / "source")
            first = workspace.reconcile(root, runtime)
            self.assertGreater(first["from_runtime"], 0)
            skill = root / "customizations/default/skills/own/SKILL.md"
            skill.write_text("edit from Git")
            self.assertEqual(workspace.reconcile(root, runtime)["to_runtime"], 1)
            self.assertEqual((home / "skills/own/SKILL.md").read_text(), "edit from Git")
            (home / "skills/new").mkdir()
            (home / "skills/new/SKILL.md").write_text("installed from GUI")
            workspace.reconcile(root, runtime)
            self.assertEqual(
                (root / "customizations/default/skills/new/SKILL.md").read_text(),
                "installed from GUI",
            )
            skill.write_text("Git concurrent")
            (home / "skills/own/SKILL.md").write_text("GUI concurrent")
            self.assertEqual(workspace.reconcile(root, runtime)["status"], "conflict")
            self.assertEqual(skill.read_text(), "Git concurrent")
            self.assertEqual((home / "skills/own/SKILL.md").read_text(), "GUI concurrent")

    def test_profile_metadata_round_trips_unknown_fields_and_keeps_secrets_private(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            root = directory / "project"
            root.mkdir()
            home = self.home(directory / "native")
            metadata = {
                "description": "A profile description",
                "display_name": "A display name",
                "ui_meta": {"hermes-bots": {"title": "Preserved title"}},
                "sysone": {
                    "does": ["review", "report"],
                    "when": {"include": ["pull requests"], "exclude": []},
                    "future": {"opaque": True},
                    "private_token": "METADATA_ONLY_PRIVATE_TOKEN",
                },
            }
            import yaml

            with (home / "config.yaml").open("a") as config:
                config.write("metadata_echo: METADATA_ONLY_PRIVATE_TOKEN\n")
            (home / "profile.yaml").write_text(yaml.safe_dump(metadata, sort_keys=False))
            runtime = workspace.LocalRuntime(home, directory / "source")
            self.assertEqual(workspace.reconcile(root, runtime)["status"], "synchronized")

            projection = root / "customizations/default/profile.json"
            projected = json.loads(projection.read_text())
            self.assertEqual(projected["sysone"]["does"], ["review", "report"])
            self.assertEqual(projected["sysone"]["future"], {"opaque": True})
            self.assertNotIn("PRIVATE_CREDENTIAL_EXAMPLE", projection.read_text())
            self.assertNotIn("METADATA_ONLY_PRIVATE_TOKEN", projection.read_text())
            self.assertNotIn(
                "METADATA_ONLY_PRIVATE_TOKEN",
                (root / "customizations/default/config.json").read_text(),
            )
            self.assertIn(
                "METADATA_ONLY_PRIVATE_TOKEN",
                (home / "state/versioning/secrets.json").read_text(),
            )
            self.assertIn("$hermes_secret", projected["sysone"]["private_token"])

            projected["sysone"]["when"] = {"include": ["issues"], "exclude": ["drafts"]}
            projection.write_bytes(native.dump(projected))
            self.assertEqual(workspace.reconcile(root, runtime)["to_runtime"], 1)
            active = yaml.safe_load((home / "profile.yaml").read_text())
            self.assertEqual(active["sysone"]["when"]["include"], ["issues"])
            self.assertEqual(active["sysone"]["does"], ["review", "report"])
            self.assertEqual(active["ui_meta"], metadata["ui_meta"])
            self.assertEqual(active["sysone"]["private_token"], "METADATA_ONLY_PRIVATE_TOKEN")

            active["new_upstream_field"] = {"kept": "from runtime"}
            (home / "profile.yaml").write_text(yaml.safe_dump(active, sort_keys=False))
            self.assertEqual(workspace.reconcile(root, runtime)["from_runtime"], 1)
            self.assertEqual(
                json.loads(projection.read_text())["new_upstream_field"],
                {"kept": "from runtime"},
            )

            projection.unlink()
            self.assertEqual(workspace.reconcile(root, runtime)["to_runtime"], 1)
            self.assertFalse((home / "profile.yaml").exists())
            self.assertIn("default", native.profiles(home))
            self.assertTrue((home / "config.yaml").is_file())

    def test_concurrent_profile_metadata_edits_conflict_without_overwrite(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            root = directory / "project"
            root.mkdir()
            home = self.home(directory / "native")
            import yaml

            (home / "profile.yaml").write_text("description: initial\nsysone:\n  when: initial\n")
            runtime = workspace.LocalRuntime(home, directory / "source")
            workspace.reconcile(root, runtime)
            projection = root / "customizations/default/profile.json"
            local = json.loads(projection.read_text())
            local["sysone"]["when"] = "from workspace"
            projection.write_bytes(native.dump(local))
            active = yaml.safe_load((home / "profile.yaml").read_text())
            active["sysone"]["when"] = "from runtime"
            (home / "profile.yaml").write_text(yaml.safe_dump(active, sort_keys=False))

            result = workspace.reconcile(root, runtime)
            self.assertEqual(result["status"], "conflict")
            self.assertEqual(json.loads(projection.read_text())["sysone"]["when"], "from workspace")
            self.assertEqual(
                yaml.safe_load((home / "profile.yaml").read_text())["sysone"]["when"],
                "from runtime",
            )

    def test_profile_metadata_cannot_create_an_orphan_profile(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = self.home(Path(temporary).resolve() / "native")
            metadata = native.dump({"sysone": {"does": ["inspect"]}})
            with self.assertRaisesRegex(ValueError, "existing or newly-created profile"):
                native.apply(
                    home,
                    {
                        "customizations/ghost/profile.json": {
                            "expected": None,
                            "data": base64.b64encode(metadata).decode(),
                        }
                    },
                )

    def test_profile_metadata_rejects_raw_sensitive_fields_from_git(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = self.home(Path(temporary).resolve() / "native")
            metadata = native.dump({"sysone": {"client_token": "not-for-git"}})
            with self.assertRaisesRegex(ValueError, "Sensitive profile metadata"):
                native.apply(
                    home,
                    {
                        "customizations/default/profile.json": {
                            "expected": None,
                            "data": base64.b64encode(metadata).decode(),
                        }
                    },
                )
            self.assertFalse((home / "profile.yaml").exists())

    def test_profile_metadata_rejects_non_mappings_and_recursive_yaml_aliases(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = self.home(Path(temporary).resolve() / "native")
            metadata = home / "profile.yaml"
            metadata.write_text("- not-a-mapping\n")
            with self.assertRaisesRegex(ValueError, "Invalid profile metadata"):
                native.capture(home)
            metadata.write_text("recursive: &node [*node]\n")
            with self.assertRaisesRegex(ValueError, "Invalid profile metadata"):
                native.capture(home)

    def test_configuration_round_trip_keeps_private_values_and_cas_rejects_stale_changes(
        self,
    ):
        with tempfile.TemporaryDirectory() as t:
            home = self.home(Path(t).resolve() / "native")
            snap = native.capture(home)
            key = "customizations/default/config.json"
            record = snap["files"][key]
            config = json.loads(base64.b64decode(record["data"]))
            config["model"]["default"] = "changed"
            payload = base64.b64encode(native.dump(config)).decode()
            native.apply(home, {key: {"expected": record["sha256"], "data": payload}})
            self.assertIn("PRIVATE_CREDENTIAL_EXAMPLE", (home / "config.yaml").read_text())
            with self.assertRaises(ValueError):
                native.apply(home, {key: {"expected": record["sha256"], "data": payload}})

    def test_restore_empty_home_and_new_profiles_with_independent_environment(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t).resolve() / "project"
            root.mkdir()
            home = self.home(Path(t).resolve() / "native")
            runtime = workspace.LocalRuntime(home, Path(t).resolve() / "source")
            workspace.reconcile(root, runtime)
            # A fresh state needs its private credential vault restored independently.
            restored = Path(t).resolve() / "restored"
            restored.mkdir()
            native.atomic(
                restored / "state/versioning/secrets.json",
                (home / "state/versioning/secrets.json").read_bytes(),
            )
            (root / ".local/versioning/baseline.json").unlink()
            result = workspace.reconcile(
                root, workspace.LocalRuntime(restored, Path(t).resolve() / "source")
            )
            self.assertGreater(result["to_runtime"], 0)
            self.assertEqual((restored / "skills/own/SKILL.md").read_text(), "own skill")
            new = root / "customizations/second/config.json"
            new.parent.mkdir()
            new.write_text('{"model":{"default":"second"}}')
            new_metadata = root / "customizations/second/profile.json"
            new_metadata.write_text('{"sysone":{"does":["new profile"]}}')
            workspace.reconcile(
                root, workspace.LocalRuntime(restored, Path(t).resolve() / "source")
            )
            self.assertTrue((restored / "profiles/second/.env").is_file())
            self.assertFalse((restored / "profiles/second/.env").is_symlink())
            self.assertEqual(
                native.yaml_module().safe_load(
                    (restored / "profiles/second/profile.yaml").read_text()
                )["sysone"]["does"],
                ["new profile"],
            )
            self.assertNotEqual(
                (restored / ".env").stat().st_ino,
                (restored / "profiles/second/.env").stat().st_ino,
            )

    def test_plugin_secret_is_a_private_reference_and_symlink_cannot_escape(self):
        with tempfile.TemporaryDirectory() as t:
            home = self.home(Path(t).resolve() / "native")
            (home / "plugins/own/plugin.py").write_text('secret="PRIVATE_CREDENTIAL_EXAMPLE"')
            snap = native.capture(home)
            entry = snap["files"]["customizations/default/plugins/own/plugin.py"]
            self.assertNotIn("PRIVATE_CREDENTIAL_EXAMPLE", base64.b64decode(entry["data"]).decode())
            self.assertIn("${HERMES_SECRET:", base64.b64decode(entry["data"]).decode())
            name = "customizations/default/skills/own/SKILL.md"
            (home / "skills/own/SKILL.md").unlink()
            (home / "skills/own/SKILL.md").symlink_to(Path(t).resolve() / "outside")
            with self.assertRaises(ValueError):
                native.apply(
                    home,
                    {name: {"expected": None, "data": snap["files"][name]["data"]}},
                )

    # Auto maintenance may run detached after commit/push and still write to .git during tempdir cleanup.
    @patch.dict(
        "os.environ",
        {
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "maintenance.auto",
            "GIT_CONFIG_VALUE_0": "false",
            "GIT_CONFIG_KEY_1": "gc.auto",
            "GIT_CONFIG_VALUE_1": "0",
        },
    )
    def test_auto_commit_push_and_remote_conflict_without_force(self):
        with tempfile.TemporaryDirectory() as t:
            base = Path(t).resolve()
            origin = base / "origin.git"
            root = base / "project"

            def git(path, *args):
                return subprocess.check_output(
                    ["git", "-C", str(path), *args], stderr=subprocess.PIPE, text=True
                ).strip()

            subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True)
            subprocess.run(
                ["git", "clone", "-q", str(origin), str(root)],
                check=True,
                stderr=subprocess.DEVNULL,
            )
            git(root, "switch", "-c", "main")
            git(root, "config", "user.name", "fixture")
            git(root, "config", "user.email", "fixture@example.test")
            (root / "project-files.json").write_text(
                json.dumps({"schema": 1, "runtime_files": [], "skills": []})
            )
            (root / ".gitignore").write_text("/*\n!project-files.json\n!customizations/\n")
            git(root, "add", ".")
            git(root, "commit", "-qm", "initial")
            git(root, "push", "-u", "origin", "main")
            path = root / "customizations/default/skills/new/SKILL.md"
            path.parent.mkdir(parents=True)
            path.write_text("new own skill")
            result = workspace.publish(root, quiet_seconds=0)
            self.assertEqual(result["status"], "published")
            self.assertEqual(
                git(origin, "show", "main:customizations/default/skills/new/SKILL.md"),
                "new own skill",
            )
            self.assertEqual(workspace.publish(root, quiet_seconds=0)["status"], "current")
            other = base / "other"
            subprocess.run(
                ["git", "clone", "-q", "--branch", "main", str(origin), str(other)],
                check=True,
            )
            git(other, "config", "user.name", "fixture")
            git(other, "config", "user.email", "fixture@example.test")
            remote_file = other / "customizations/default/skills/remote/SKILL.md"
            remote_file.parent.mkdir()
            remote_file.write_text("remote install")
            git(other, "add", ".")
            git(other, "commit", "-qm", "remote install")
            git(other, "push", "origin", "main")
            path.write_text("local edit")
            self.assertEqual(workspace.publish(root, quiet_seconds=0)["status"], "published")
            self.assertEqual(
                git(origin, "show", "main:customizations/default/skills/new/SKILL.md"),
                "local edit",
            )
            self.assertEqual((root / remote_file.relative_to(other)).read_text(), "remote install")
            git(other, "pull", "--ff-only", "origin", "main")
            (other / path.relative_to(root)).write_text("remote conflict")
            git(other, "add", ".")
            git(other, "commit", "-qm", "remote conflict")
            git(other, "push", "origin", "main")
            path.write_text("local conflict")
            self.assertEqual(workspace.publish(root, quiet_seconds=0)["status"], "git-conflict")
            self.assertEqual(
                git(root, "show", ":2:customizations/default/skills/new/SKILL.md"),
                "local conflict",
            )
            self.assertEqual(
                git(root, "show", ":3:customizations/default/skills/new/SKILL.md"),
                "remote conflict",
            )
            self.assertEqual(workspace.publish(root, quiet_seconds=0)["status"], "git-conflict")

    def test_usage_counter_alone_does_not_commit_but_rides_with_real_files(self):
        with tempfile.TemporaryDirectory() as t:
            base = Path(t).resolve()
            origin, root = base / "origin.git", base / "project"

            def git(*args):
                return subprocess.check_output(
                    ["git", "-C", str(root), *args], stderr=subprocess.PIPE, text=True
                ).strip()

            def write(name, text):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)

            subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True)
            subprocess.run(
                ["git", "clone", "-q", str(origin), str(root)],
                check=True,
                stderr=subprocess.DEVNULL,
            )
            git("switch", "-c", "main")
            git("config", "user.name", "fixture")
            git("config", "user.email", "fixture@example.test")
            write(
                "project-files.json", json.dumps({"schema": 1, "runtime_files": [], "skills": []})
            )
            write(".gitignore", "/*\n!project-files.json\n!customizations/\n")
            git("add", ".")
            git("commit", "-qm", "initial")
            git("push", "-u", "origin", "main")

            def publish():
                return workspace.publish(root, quiet_seconds=0)

            for profile in ("default", "testador"):
                usage = f"customizations/{profile}/skills/.usage.json"
                head = git("rev-parse", "HEAD")
                write(usage, '{"skill": 1}')
                self.assertEqual(publish(), {"status": "usage-only", "files": 1})
                self.assertEqual(git("rev-parse", "HEAD"), head)
                self.assertEqual(git("rev-parse", "origin/main"), head)
                (root / usage).unlink()

            write("customizations/default/skills/.usage.json", '{"skill": 1}')
            write("customizations/default/config.json", "{}")
            self.assertEqual(publish()["status"], "published")
            self.assertEqual(
                set(git("show", "--name-only", "--format=", "HEAD").splitlines()),
                {
                    "customizations/default/config.json",
                    "customizations/default/skills/.usage.json",
                },
            )
            self.assertEqual(publish()["status"], "current")

            write("customizations/default/config.json", '{"a": 1}')
            self.assertEqual(publish()["status"], "published")
            self.assertEqual(
                git("show", "--name-only", "--format=", "HEAD"),
                "customizations/default/config.json",
            )

    def test_usage_only_still_merges_remote_without_committing_counter(self):
        with tempfile.TemporaryDirectory() as t:
            base = Path(t).resolve()
            origin, root, other = base / "origin.git", base / "project", base / "other"

            def git(path, *args):
                return subprocess.check_output(
                    ["git", "-C", str(path), *args], stderr=subprocess.PIPE, text=True
                ).strip()

            subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True)
            subprocess.run(
                ["git", "clone", "-q", str(origin), str(root)],
                check=True,
                stderr=subprocess.DEVNULL,
            )
            git(root, "switch", "-c", "main")
            git(root, "config", "user.name", "fixture")
            git(root, "config", "user.email", "fixture@example.test")
            (root / "project-files.json").write_text(
                json.dumps({"schema": 1, "runtime_files": [], "skills": []})
            )
            (root / ".gitignore").write_text("/*\n!project-files.json\n!customizations/\n")
            git(root, "add", ".")
            git(root, "commit", "-qm", "initial")
            git(root, "push", "-u", "origin", "main")
            subprocess.run(
                ["git", "clone", "-q", "--branch", "main", str(origin), str(other)],
                check=True,
            )
            git(other, "config", "user.name", "fixture")
            git(other, "config", "user.email", "fixture@example.test")
            (other / "customizations/default").mkdir(parents=True)
            (other / "customizations/default/config.json").write_text("{}")
            git(other, "add", ".")
            git(other, "commit", "-qm", "remote config")
            git(other, "push", "origin", "main")
            remote_head = git(other, "rev-parse", "HEAD")
            usage = root / "customizations/default/skills/.usage.json"
            usage.parent.mkdir(parents=True)
            usage.write_text('{"skill": 1}')

            self.assertEqual(
                workspace.publish(root, quiet_seconds=0), {"status": "usage-only", "files": 1}
            )
            self.assertEqual(git(root, "rev-parse", "HEAD"), remote_head)
            self.assertEqual(git(root, "log", "-1", "--format=%s"), "remote config")
            self.assertTrue((root / "customizations/default/config.json").is_file())
            self.assertEqual(
                git(root, "status", "--porcelain", "-uall"),
                "?? " + usage.relative_to(root).as_posix(),
            )
            self.assertEqual(usage.read_text(), '{"skill": 1}')

    def linked_workspace(self, base, link):
        """A clone with an edited README and an untracked symlink at ``link``."""
        origin, root, shared = base / "origin.git", base / "project", base / "shared"

        def git(path, *args):
            return subprocess.check_output(
                ["git", "-C", str(path), *args], stderr=subprocess.PIPE, text=True
            ).strip()

        subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(origin)], check=True)
        subprocess.run(
            ["git", "clone", "-q", str(origin), str(root)], check=True, stderr=subprocess.PIPE
        )
        git(root, "switch", "-c", "main")
        git(root, "config", "user.name", "fixture")
        git(root, "config", "user.email", "fixture@example.test")
        value = {"schema": 1, "runtime_files": [], "skills": []}
        (root / "project-files.json").write_text(json.dumps(value))
        (root / ".gitignore").write_text(ignore_text(value))
        (root / "README.md").write_text("original")
        git(root, "add", ".")
        git(root, "commit", "-qm", "initial")
        git(root, "push", "-u", "origin", "main")
        shared.mkdir()
        (root / link).parent.mkdir(parents=True)
        (root / link).symlink_to(shared)
        (root / "README.md").write_text("edited")
        return git, origin, root

    def test_publish_skips_an_untracked_link_in_an_agent_folder(self):
        with tempfile.TemporaryDirectory() as temporary:
            link = ".claude/skills/shared"
            git, origin, root = self.linked_workspace(Path(temporary).resolve(), link)
            self.assertEqual(workspace.publish(root, quiet_seconds=0)["status"], "published")
            self.assertEqual(git(origin, "show", "main:README.md"), "edited")
            self.assertTrue((root / link).is_symlink())
            self.assertEqual(git(origin, "ls-tree", "-r", "--name-only", "main", ".claude"), "")

    def test_publish_refuses_an_untracked_link_outside_agent_folders(self):
        with tempfile.TemporaryDirectory() as temporary:
            git, origin, root = self.linked_workspace(Path(temporary).resolve(), "docs/shared")
            with self.assertRaisesRegex(ValueError, "Source symlink cannot be published"):
                workspace.publish(root, quiet_seconds=0)
            self.assertEqual(git(origin, "show", "main:README.md"), "original")

    def test_publish_names_a_tracked_file_outside_the_agent_folder_list(self):
        with tempfile.TemporaryDirectory() as temporary:
            git, origin, root = self.linked_workspace(
                Path(temporary).resolve(), ".claude/skills/shared"
            )
            config = root / ".codex/config.toml"
            config.parent.mkdir()
            config.write_text("original")
            git(root, "add", "-f", ".codex/config.toml")
            git(root, "commit", "-qm", "tracked config")
            config.write_text("edited")
            with self.assertRaises(ValueError) as refused:
                workspace.publish(root, quiet_seconds=0)
            self.assertEqual(
                str(refused.exception), "Unclassified project change: .codex/config.toml"
            )
            self.assertEqual(git(origin, "show", "main:README.md"), "original")

    def test_publish_refuses_a_token_in_the_env_of_agent_settings(self):
        with tempfile.TemporaryDirectory() as temporary:
            git, origin, root = self.linked_workspace(
                Path(temporary).resolve(), ".claude/skills/shared"
            )
            (root / ".claude/settings.json").write_text(
                json.dumps({"env": {"ANTHROPIC_AUTH_TOKEN": FAKE_TOKEN}})
            )
            head = git(root, "rev-parse", "HEAD")
            with self.assertRaises(ValueError) as refused:
                workspace.publish(root, quiet_seconds=0)
            self.assertEqual(
                str(refused.exception), "Credential in versioned content: .claude/settings.json"
            )
            self.assertNotIn(FAKE_TOKEN, str(refused.exception))
            self.assertEqual(git(root, "rev-parse", "HEAD"), head)
            self.assertEqual(git(origin, "show", "main:README.md"), "original")

    def test_settings_env_accepts_only_values_that_are_not_credentials(self):
        name = ".claude/settings.json"
        for value in (300000, "300000", True, False, "true", "false", "", "${VARIABLE}"):
            with self.subTest(value=value):
                native.check_settings(name, json.dumps({"env": {"API_KEY": value}}).encode())
        for data in (b"{not json", b'["env"]', b'{"model": "x"}'):
            with self.subTest(data=data):
                native.check_settings(name, data)
        for value in (FAKE_TOKEN, "${VARIABLE}" + FAKE_TOKEN):
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as refused:
                    native.check_settings(name, json.dumps({"env": {"API_KEY": value}}).encode())
                self.assertEqual(str(refused.exception), "Credential in versioned content: " + name)

    def test_settings_env_accepts_negative_and_decimal_numbers(self):
        for value in (-1, 1.5, "-1", "0.5"):
            with self.subTest(value=value):
                data = json.dumps({"env": {"API_KEY": value}}).encode()
                native.check_settings(".claude/settings.json", data)

    def test_settings_accepts_paths_limits_flags_references_and_passwordless_urls(self):
        env = (
            ("API_KEY_FILE", "/run/secrets/api-key"),
            ("SSL_PRIVATE_KEY_PATH", "/etc/ssl/private/server.key"),
            ("TOKEN_LIMIT", "10k"),
            ("X_TOKEN_CACHE", "off"),
            ("X_TOKEN", "${T:-}"),
            ("X_TOKEN", "${T}"),
            ("X_TOKEN", "$MY_TOKEN"),
            ("DATABASE_URL", "postgres://db.example.test:5432/app"),
            ("DATABASE_URL", "postgres://app@db.example.test/app"),
            ("DATABASE_URL", "postgres://app:${VAR}@db.example.test/app"),
            ("OAUTH_TOKEN_URL", "https://auth.example.test/oauth/token"),
            ("AWS_SECRET_NAME", "prod/app"),
            ("API_KEY_HEADER", "X-Api-Key"),
            ("COOKIE_DOMAIN", "example.test"),
            ("TOKEN_TTL", "30s"),
            ("SECRET_DIR", "/run/secrets"),
            ("X_TOKEN", "${T:-none}"),
            ("X_TOKEN", "${env:T}"),
            ("X_TOKEN_FILE", "secrets/token"),
            ("X_TOKEN_FILE", "~token"),
            ("X_TOKEN_FILE", ".token"),
            ("X_TOKEN_FILE", "C:\\keys\\t"),
            ("X_API_KEY_PATH", "secrets/key"),
            ("X_API_KEY_PATH", "~key"),
            ("X_API_KEY_PATH", ".key"),
            ("PASS_THROUGH", "abc"),
            ("BYPASS", "abc"),
        )
        settings = [{"env": {key: value}} for key, value in env]
        settings.append({"mcpServers": {"s": {"headers": {"Authorization": "Bearer ${T}"}}}})
        for value in settings:
            with self.subTest(settings=value):
                native.check_settings(".claude/settings.json", json.dumps(value).encode())

    def test_settings_refuses_credentials_in_env_and_mcp_servers(self):
        name = ".claude/settings.json"
        url = "postgres://app:" + "not-a-" + "real-password" + "@db.example.test/app"
        literal = "not-a-" + "real-value"
        settings = (
            {"env": {"X_TOKEN": "$" + "abcDEF" + "123456789"}},
            {"env": {"GH_PAT": FAKE_TOKEN}},
            {"env": {"DATABASE_URL": url}},
            {"mcpServers": {"s": {"env": {"X_TOKEN": FAKE_TOKEN}}}},
            {"mcpServers": {"s": {"headers": {"Authorization": "Bearer " + FAKE_TOKEN}}}},
            {"env": {"X_TOKEN_FILE": literal}},
            {"env": {"X_API_KEY_PATH": literal}},
            {"env": {"X_API_KEY_PATH": FAKE_TOKEN}},
            {"env": {"DB_PASS": literal}},
            {"env": {"OAUTH_TOKEN_URL": url}},
            {"env": {"AWS_SECRET_NAME": url}},
            {"env": {"X_TOKEN_FILE": url}},
            {"env": {"X_TOKEN": "${T:-" + literal + "}"}},
            {"env": {"X_TOKEN": "$" + "my_token"}},
        )
        for value in settings:
            with self.subTest(settings=value):
                with self.assertRaises(ValueError) as refused:
                    native.check_settings(name, json.dumps(value).encode())
                self.assertEqual(str(refused.exception), "Credential in versioned content: " + name)

    def test_settings_check_tolerates_sections_that_are_not_objects(self):
        shapes = (None, 1, "text", ["item"])
        settings = [*shapes]
        for shape in shapes:
            settings += [{"env": shape}, {"mcpServers": shape}, {"mcpServers": {"s": shape}}]
            settings.append({"mcpServers": {"s": {"env": shape, "headers": shape}}})
        for value in settings:
            with self.subTest(settings=value):
                native.check_settings(".claude/settings.json", json.dumps(value).encode())

    def test_publish_names_the_link_that_replaced_the_whole_skills_folder(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            git, origin, root = self.linked_workspace(base, ".claude/skills/shared")
            skills = root / ".claude/skills"
            (skills / "x").mkdir()
            (skills / "x/SKILL.md").write_text("versioned")
            git(root, "add", ".claude/skills/x/SKILL.md")
            git(root, "commit", "-qm", "versioned skill")
            head = git(root, "rev-parse", "HEAD")
            skills.rename(base / "moved")
            skills.symlink_to(base / "moved")
            with self.assertRaises(ValueError) as refused:
                workspace.publish(root, quiet_seconds=0)
            self.assertEqual(
                str(refused.exception), "Source symlink cannot be published: .claude/skills"
            )
            self.assertEqual(git(root, "rev-parse", "HEAD"), head)
            self.assertEqual(git(origin, "show", "main:README.md"), "original")

    def test_publish_accepts_a_workspace_root_reached_through_a_symlink(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            git, origin, root = self.linked_workspace(base, ".claude/skills/shared")
            alias = base / "alias"
            alias.symlink_to(root)
            self.assertEqual(workspace.publish(alias, quiet_seconds=0)["status"], "published")
            self.assertEqual(git(origin, "show", "main:README.md"), "edited")

    def test_publish_refuses_a_versioned_skill_folder_replaced_by_a_symlink(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            git, origin, root = self.linked_workspace(base, ".claude/skills/shared")
            folder = root / ".claude/skills/x"
            folder.mkdir()
            (folder / "SKILL.md").write_text("versioned")
            git(root, "add", ".claude/skills/x/SKILL.md")
            git(root, "commit", "-qm", "versioned skill")
            head = git(root, "rev-parse", "HEAD")
            shutil.rmtree(folder)
            folder.symlink_to(base / "shared")
            with self.assertRaises(ValueError) as refused:
                workspace.publish(root, quiet_seconds=0)
            self.assertEqual(
                str(refused.exception),
                "Source symlink cannot be published: .claude/skills/x",
            )
            self.assertEqual(git(root, "rev-parse", "HEAD"), head)
            self.assertEqual(git(origin, "show", "main:README.md"), "original")

    def diverged_counter(self, base, extra=(), texts=None):
        """Origin and the dirty local tree both change .usage.json (and ``extra`` files).

        ``texts`` is the (base, origin, local) content of .usage.json; None deletes it,
        and a None base leaves it out of the common commit. Bytes are written as they are.
        ``extra`` files hold "base", "remote" and "local".
        """
        origin, root, other = base / "origin.git", base / "project", base / "other"
        usage = "customizations/default/skills/.usage.json"
        names = [usage, *extra]

        def git(path, *args):
            return subprocess.check_output(
                ["git", "-C", str(path), *args], stderr=subprocess.PIPE, text=True
            ).strip()

        def clone(path):
            subprocess.run(
                ["git", "clone", "-q", str(origin), str(path)], check=True, stderr=subprocess.PIPE
            )
            git(path, "config", "user.name", "fixture")
            git(path, "config", "user.email", "fixture@example.test")

        def write(path, side):
            for name in names:
                text = ("base", "remote", "local")[side]
                if name == usage and texts:
                    text = texts[side]
                (path / name).parent.mkdir(parents=True, exist_ok=True)
                if text is None:
                    (path / name).unlink(missing_ok=True)
                elif isinstance(text, bytes):
                    (path / name).write_bytes(text)
                else:
                    (path / name).write_text(text)

        subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(origin)], check=True)
        clone(root)
        git(root, "switch", "-c", "main")
        (root / "project-files.json").write_text(
            json.dumps({"schema": 1, "runtime_files": [], "skills": []})
        )
        (root / ".gitignore").write_text("/*\n!project-files.json\n!README.md\n!customizations/\n")
        write(root, 0)
        git(root, "add", ".")
        git(root, "commit", "-qm", "initial")
        git(root, "push", "-u", "origin", "main")
        clone(other)
        write(other, 1)
        git(other, "add", "-A")
        git(other, "commit", "-qm", "remote")
        git(other, "push", "origin", "main")
        write(root, 2)
        return git, origin, root, usage

    def usage(self, **records):
        return json.dumps(records, indent=2, sort_keys=True)

    def assert_published(self, git, origin, root, usage, expected):
        self.assertEqual(workspace.publish(root, quiet_seconds=0)["status"], "published")
        self.assertEqual(json.loads((root / usage).read_text()), expected)
        self.assertEqual(json.loads(git(origin, "show", f"main:{usage}")), expected)
        self.assertFalse((root / ".git/MERGE_HEAD").exists())
        self.assertEqual(git(root, "status", "--porcelain"), "")
        self.assertEqual(workspace.publish(root, quiet_seconds=0)["status"], "current")

    def assert_held_for_review(self, git, origin, root, usage, paths, expected=("1", "2", "3")):
        head = git(origin, "rev-parse", "main")
        for _ in range(2):
            self.assertEqual(
                workspace.publish(root, quiet_seconds=0),
                {"status": "git-conflict", "paths": paths},
            )
        self.assertEqual(git(origin, "rev-parse", "main"), head)
        self.assertTrue((root / ".git/MERGE_HEAD").is_file())
        stages = git(root, "ls-files", "--unmerged", "--", usage).splitlines()
        self.assertEqual([line.split()[2] for line in stages], list(expected))

    def test_usage_deleted_on_one_side_keeps_the_edited_file(self):
        base = self.usage(a={"use_count": 1})
        edited = self.usage(a={"use_count": 2})
        for label, origin_text, local_text in (
            ("deleted locally", edited, None),
            ("deleted on origin", None, edited),
        ):
            with self.subTest(label), tempfile.TemporaryDirectory() as t:
                repo = self.diverged_counter(
                    Path(t).resolve(), texts=(base, origin_text, local_text)
                )
                self.assert_published(*repo, {"a": {"use_count": 2}})

    def test_usage_deleted_on_one_side_and_damaged_on_the_other_is_held_for_review(self):
        base = self.usage(a={"use_count": 1})
        # A deleted side leaves no index stage: 2 is local, 3 is origin.
        for label, origin_text, local_text, stages in (
            ("deleted on origin, invalid locally", None, "{broken", ("1", "2")),
            ("deleted locally, invalid on origin", "{broken", None, ("1", "3")),
            ("deleted on origin, empty locally", None, "", ("1", "2")),
            ("deleted locally, empty on origin", "", None, ("1", "3")),
            ("deleted on origin, list locally", None, "[1]", ("1", "2")),
        ):
            with self.subTest(label), tempfile.TemporaryDirectory() as t:
                git, origin, root, usage = self.diverged_counter(
                    Path(t).resolve(), texts=(base, origin_text, local_text)
                )
                self.assert_held_for_review(git, origin, root, usage, [usage], stages)

    def test_counter_conflict_keeps_the_pin_made_on_origin(self):
        def records(a=1, pinned=None):
            return self.usage(
                a={"pinned": pinned == "a", "use_count": a},
                b={"pinned": pinned == "b", "use_count": 1},
            )

        for skill in ("a", "b"):
            with self.subTest(pinned=skill), tempfile.TemporaryDirectory() as t:
                repo = self.diverged_counter(
                    Path(t).resolve(),
                    texts=(records(), records(a=2, pinned=skill), records(a=3)),
                )
                self.assert_published(*repo, json.loads(records(a=3, pinned=skill)))

    def test_counter_conflict_takes_largest_count_latest_use_and_earliest_creation(self):
        def record(count, day):
            stamp = f"2026-01-{day:02d}T00:00:00+00:00"
            counts = (
                "use_count",
                "view_count",
                "patch_count",
                "patch_generation",
                "last_reused_patch_generation",
            )
            stamps = (
                "last_used_at",
                "last_viewed_at",
                "last_patched_at",
                "created_at",
                "first_seen_at",
            )
            return {**dict.fromkeys(counts, count), **dict.fromkeys(stamps, stamp)}

        expected = record(30, 20)
        expected["created_at"] = expected["first_seen_at"] = "2026-01-05T00:00:00+00:00"
        # 30 beats 9 numerically, not as text.
        base, small, big = record(1, 10), record(9, 5), record(30, 20)
        for label, origin_record, local_record in (
            ("origin larger", big, small),
            ("local larger", small, big),
        ):
            with self.subTest(label), tempfile.TemporaryDirectory() as t:
                repo = self.diverged_counter(
                    Path(t).resolve(),
                    texts=tuple(self.usage(a=r) for r in (base, origin_record, local_record)),
                )
                self.assert_published(*repo, {"a": expected})

    def test_diverging_non_counter_field_is_held_for_review(self):
        for field, values in (
            ("state", ("active", "stale", "archived")),
            ("archived_at", (None, "2026-01-02T00:00:00+00:00", "2026-01-03T00:00:00+00:00")),
        ):
            with self.subTest(field), tempfile.TemporaryDirectory() as t:
                git, origin, root, usage = self.diverged_counter(
                    Path(t).resolve(),
                    texts=tuple(self.usage(a={field: value}) for value in values),
                )
                self.assert_held_for_review(git, origin, root, usage, [usage])

    def test_unmergeable_usage_json_is_held_for_review(self):
        base, valid = self.usage(a={"use_count": 1}), self.usage(a={"use_count": 2})
        records = tuple(self.usage(a=n) for n in (1, 2, 3))
        string = self.usage(a={"use_count": "3"})
        one, two = {"use_count": 1}, {"use_count": 2}
        pair, changed = self.usage(a=one, b=one), self.usage(a=two, b=one)
        binary = b'{"a": {"note": "\xff", "use_count": 2}}'
        # json.dumps emits the lone surrogate as an ASCII escape: valid JSON, not UTF-8 encodable.
        surrogate = self.usage(a=two, b={"note": "\ud800"})
        counted = self.usage(a={"use_count": 3})
        for label, base_text, origin_text, local_text in (
            ("invalid on origin", base, "{broken", valid),
            ("invalid locally", base, valid, "{broken"),
            ("list on origin", base, "[1]", valid),
            ("list locally", base, valid, "[1]"),
            ("record not an object", *records),
            ("string count on origin", base, string, valid),
            ("string count locally", base, valid, string),
            ("empty on origin", pair, "", changed),
            ("empty locally", pair, changed, ""),
            ("empty base", "", self.usage(a=one), self.usage(b=one)),
            ("not UTF-8 on origin", base, binary, valid),
            ("not UTF-8 locally", base, valid, binary),
            ("lone surrogate on origin", base, surrogate, counted),
            ("lone surrogate locally", base, counted, surrogate),
        ):
            with self.subTest(label), tempfile.TemporaryDirectory() as t:
                git, origin, root, usage = self.diverged_counter(
                    Path(t).resolve(), texts=(base_text, origin_text, local_text)
                )
                self.assert_held_for_review(git, origin, root, usage, [usage])

    def test_usage_moved_to_a_different_profile_on_each_side_is_held_for_review(self):
        text = self.usage(**{f"s{i}": {"use_count": i} for i in range(20)})
        moved = [f"customizations/profiles/{side}/skills/.usage.json" for side in ("a", "b")]
        with tempfile.TemporaryDirectory() as t:
            base = Path(t).resolve()
            git, origin, root, usage = self.diverged_counter(base, texts=(text, None, text))
            other = base / "other"
            for path, name in zip((other, root), moved):
                (path / name).parent.mkdir(parents=True)
                (path / name).write_text(text)
            git(other, "add", "-A")
            git(other, "commit", "-qm", "remote move")
            git(other, "push", "origin", "main")
            (root / usage).unlink()
            # Only the base stage stays on the old path: both sides renamed it.
            self.assert_held_for_review(git, origin, root, usage, sorted([usage, *moved]), ("1",))

    def test_counter_conflict_does_not_hide_a_conflict_in_another_file(self):
        texts = tuple(self.usage(a={"use_count": n}) for n in (1, 2, 3))
        for other in ("customizations/default/skills/own/SKILL.md", "README.md"):
            with self.subTest(other), tempfile.TemporaryDirectory() as t:
                git, origin, root, usage = self.diverged_counter(Path(t).resolve(), [other], texts)
                self.assert_held_for_review(git, origin, root, usage, sorted([usage, other]))
                self.assertEqual(git(origin, "show", f"main:{other}"), "remote")

    def test_failed_usage_resolution_aborts_the_merge(self):
        texts = tuple(self.usage(a={"use_count": n}) for n in (1, 2, 3))
        atomic = workspace.atomic

        def full_disk(path, data, *args):
            if Path(path).name == ".usage.json":
                raise OSError("disk full")
            return atomic(path, data, *args)

        for step, error in (("write", OSError), ("commit", RuntimeError)):
            with self.subTest(step), tempfile.TemporaryDirectory() as t:
                git, origin, root, usage = self.diverged_counter(Path(t).resolve(), texts=texts)
                head = git(origin, "rev-parse", "main")
                if step == "write":
                    failure = patch.object(workspace, "atomic", full_disk)
                else:
                    # Rejects only the commit that concludes a merge.
                    hook = root / ".git/hooks/pre-commit"
                    hook.write_text("#!/bin/sh\ntest ! -f .git/MERGE_HEAD\n")
                    hook.chmod(0o755)
                    git(root, "config", "core.hooksPath", str(hook.parent))
                    failure = contextlib.nullcontext()
                with failure, self.assertRaises(error):
                    workspace.publish(root, quiet_seconds=0)
                self.assertFalse((root / ".git/MERGE_HEAD").exists())
                self.assertEqual(git(root, "status", "--porcelain"), "")
                self.assertEqual((root / usage).read_text(), texts[2])
                self.assertEqual(git(origin, "rev-parse", "main"), head)

    def test_removed_usage_record_survives_a_counter_change_on_the_other_side(self):
        base = self.usage(a={"use_count": 1}, b={"use_count": 1})
        removed = self.usage(b={"use_count": 1})
        counted = self.usage(a={"use_count": 2}, b={"use_count": 1})
        for label, origin_text, local_text in (
            ("removed on origin", removed, counted),
            ("removed locally", counted, removed),
        ):
            with self.subTest(label), tempfile.TemporaryDirectory() as t:
                repo = self.diverged_counter(
                    Path(t).resolve(), texts=(base, origin_text, local_text)
                )
                self.assert_published(*repo, {"a": {"use_count": 2}, "b": {"use_count": 1}})

    def test_usage_added_on_both_sides_without_a_common_base_is_merged(self):
        one, five = {"use_count": 1}, {"use_count": 5}
        for label, origin_records, local_records, expected in (
            ("different skills", {"a": one}, {"b": one}, {"a": one, "b": one}),
            ("larger count on origin", {"a": five}, {"a": one}, {"a": five}),
            ("larger count locally", {"a": one}, {"a": five}, {"a": five}),
        ):
            with self.subTest(label), tempfile.TemporaryDirectory() as t:
                texts = (None, self.usage(**origin_records), self.usage(**local_records))
                git, origin, root, usage = self.diverged_counter(Path(t).resolve(), texts=texts)
                git(root, "add", usage)
                git(root, "commit", "-qm", "local")
                self.assert_published(git, origin, root, usage, expected)

    def test_uncommitted_usage_json_also_added_on_origin_is_refused(self):
        texts = (None, self.usage(a={"use_count": 1}), self.usage(b={"use_count": 1}))
        with tempfile.TemporaryDirectory() as t:
            git, origin, root, usage = self.diverged_counter(Path(t).resolve(), texts=texts)
            head, remote = git(root, "rev-parse", "HEAD"), git(origin, "rev-parse", "main")
            for _ in range(2):
                self.assertEqual(
                    workspace.publish(root, quiet_seconds=0)["status"], "existing-files"
                )
                self.assertEqual((root / usage).read_text(), texts[2])
                self.assertEqual(git(root, "rev-parse", "HEAD"), head)
                self.assertEqual(git(origin, "rev-parse", "main"), remote)
                self.assertFalse((root / ".git/MERGE_HEAD").exists())

    def test_private_key_body_stays_private_and_native_alias_restores(self):
        with tempfile.TemporaryDirectory() as t:
            home = self.home(Path(t).resolve() / "native")
            credential = (
                "-----"
                + "BEGIN PRIVATE KEY-----\nPRIVATE_BODY_NOT_FOR_GIT\n-----END PRIVATE KEY-----"
            )
            (home / "plugins/own/credential.txt").write_text(credential)
            (home / "skills/alias").symlink_to("../plugins/own", target_is_directory=True)
            snapshot = native.capture(home)
            encoded = json.dumps(snapshot)
            self.assertNotIn("PRIVATE_BODY_NOT_FOR_GIT", encoded)
            saved = json.loads(
                base64.b64decode(
                    snapshot["files"]["customizations/default/installations.json"]["data"]
                )
            )
            self.assertEqual(saved["links"], {"skills/alias": "plugins/own"})
            restored = Path(t).resolve() / "restored"
            restored.mkdir()
            native.atomic(
                restored / "state/versioning/secrets.json",
                (home / "state/versioning/secrets.json").read_bytes(),
            )
            native.apply(
                restored,
                {name: {"expected": None, **item} for name, item in snapshot["files"].items()},
            )
            self.assertEqual((restored / "plugins/own/credential.txt").read_text(), credential)
            self.assertEqual((restored / "skills/alias").resolve(), restored / "plugins/own")

    def links(self, snapshot):
        data = snapshot["files"]["customizations/default/installations.json"]["data"]
        return json.loads(base64.b64decode(data)).get("links", {})

    def test_capture_skips_dangling_alias_and_keeps_valid_alias(self):
        with tempfile.TemporaryDirectory() as t:
            home = self.home(Path(t).resolve() / "native")
            (home / "plugins/superpowers").mkdir()
            (home / "plugins/superpowers/AGENTS.md").symlink_to("CLAUDE.md")
            (home / "skills/alias").symlink_to("../plugins/own", target_is_directory=True)
            self.assertEqual(self.links(native.capture(home)), {"skills/alias": "plugins/own"})

    def test_dangling_alias_left_in_home_does_not_return_to_checkout_or_stop_sync(self):
        with tempfile.TemporaryDirectory() as t:
            directory = Path(t).resolve()
            root = directory / "project"
            root.mkdir()
            home = self.home(directory / "native")
            (home / "plugins/superpowers").mkdir()
            (home / "plugins/superpowers/CLAUDE.md").write_text("instructions")
            alias = home / "plugins/superpowers/AGENTS.md"
            alias.symlink_to("CLAUDE.md")
            runtime = workspace.LocalRuntime(home, directory / "source")
            workspace.reconcile(root, runtime)
            recipe_path = root / "customizations/default/installations.json"
            recipe = json.loads(recipe_path.read_text())
            self.assertEqual(
                recipe["links"], {"plugins/superpowers/AGENTS.md": "plugins/superpowers/CLAUDE.md"}
            )
            (home / "plugins/superpowers/CLAUDE.md").unlink()
            self.assertTrue(alias.is_symlink() and not alias.exists())
            del recipe["links"]["plugins/superpowers/AGENTS.md"]
            recipe_path.write_bytes(native.dump(recipe))
            config_path = root / "customizations/default/config.json"
            config = json.loads(config_path.read_text())
            config["model"]["default"] = "from checkout"
            config_path.write_bytes(native.dump(config))
            first = workspace.reconcile(root, runtime)
            self.assertEqual(first["status"], "synchronized", first)
            self.assertIn("from checkout", (home / "config.yaml").read_text())
            self.assertTrue(alias.is_symlink() and not alias.exists())
            self.assertEqual(workspace.reconcile(root, runtime)["status"], "synchronized")
            self.assertNotIn(
                "plugins/superpowers/AGENTS.md",
                json.loads(recipe_path.read_text()).get("links", {}),
            )

    def test_valid_alias_survives_destination_absence_and_return(self):
        with tempfile.TemporaryDirectory() as t:
            directory = Path(t).resolve()
            root = directory / "project"
            root.mkdir()
            home = self.home(directory / "native")
            alias = home / "skills/alias"
            alias.symlink_to("../plugins/own", target_is_directory=True)
            runtime = workspace.LocalRuntime(home, directory / "source")
            recipe_path = root / "customizations/default/installations.json"

            def reconcile():
                result = workspace.reconcile(root, runtime)
                self.assertEqual(result["status"], "synchronized", result)
                self.assertTrue(alias.is_symlink())

            reconcile()
            self.assertEqual(
                json.loads(recipe_path.read_text())["links"], {"skills/alias": "plugins/own"}
            )
            away = directory / "away"
            (home / "plugins/own").rename(away)
            reconcile()
            away.rename(home / "plugins/own")
            reconcile()
            self.assertTrue(alias.exists())
            self.assertEqual(
                json.loads(recipe_path.read_text())["links"], {"skills/alias": "plugins/own"}
            )

    def test_links_changed_on_both_sides_merge_without_conflict(self):
        with tempfile.TemporaryDirectory() as t:
            directory = Path(t).resolve()
            root = directory / "project"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            home = self.home(directory / "native")
            (home / "plugins/gone").mkdir()
            (home / "plugins/gone/plugin.py").write_text("gone")
            (home / "skills/a").symlink_to("../plugins/gone", target_is_directory=True)
            (home / "skills/b").symlink_to("../plugins/own", target_is_directory=True)
            runtime = workspace.LocalRuntime(home, directory / "source")
            workspace.reconcile(root, runtime)
            recipe_path = root / "customizations/default/installations.json"
            recipe = json.loads(recipe_path.read_text())
            self.assertEqual(
                recipe["links"], {"skills/a": "plugins/gone", "skills/b": "plugins/own"}
            )
            shutil.rmtree(home / "plugins/gone")
            self.assertFalse((home / "skills/a").exists())
            del recipe["links"]["skills/a"]
            recipe_path.write_bytes(native.dump(recipe))
            (home / "skills/c").symlink_to("../plugins/own", target_is_directory=True)

            first = workspace.reconcile(root, runtime)
            self.assertEqual(first["status"], "synchronized", first)
            second = workspace.reconcile(root, runtime)
            self.assertEqual(second["status"], "synchronized", second)
            self.assertEqual(
                json.loads(recipe_path.read_text())["links"],
                {"skills/b": "plugins/own", "skills/c": "plugins/own"},
            )

    def test_alias_outside_skills_and_plugins_is_refused_even_when_destination_is_missing(self):
        with tempfile.TemporaryDirectory() as t:
            directory = Path(t).resolve()
            home = self.home(directory / "native")
            (home / "skills/own/gone").symlink_to(directory / "missing")
            with self.assertRaises(ValueError):
                native.capture(home)
            (home / "skills/own/gone").unlink()
            (home / "skills/own/gone").symlink_to(home / "config.yaml")
            with self.assertRaises(ValueError):
                native.capture(home)

    def test_failed_install_restores_native_files(self):
        with tempfile.TemporaryDirectory() as t:
            home = self.home(Path(t).resolve() / "native")
            snap = native.capture(home)
            name = "customizations/default/config.json"
            config = json.loads(base64.b64decode(snap["files"][name]["data"]))
            config["model"]["default"] = "candidate"
            original = (home / "config.yaml").read_bytes()
            changes = {
                name: {
                    "expected": snap["files"][name]["sha256"],
                    "data": base64.b64encode(native.dump(config)).decode(),
                },
                "customizations/default/python-lock.json": {
                    "expected": None,
                    "data": base64.b64encode(
                        native.dump({"extras": [], "lock": "fixture"})
                    ).decode(),
                },
            }
            with patch.object(
                native,
                "restore_python_installation",
                side_effect=ValueError("fixture failure"),
            ):
                with self.assertRaises(ValueError):
                    native.apply(home, changes)
            self.assertEqual((home / "config.yaml").read_bytes(), original)
            self.assertFalse((home / "state/versioning/desired-python.json").exists())


class MergeBaseHistoryTests(unittest.TestCase):
    def repo(self, directory):
        root = Path(directory).resolve()

        def git(*args):
            return subprocess.check_output(
                [
                    "git",
                    "-C",
                    str(root),
                    "-c",
                    "user.name=fixture",
                    "-c",
                    "user.email=fixture@example.test",
                    *args,
                ],
                stderr=subprocess.PIPE,
                text=True,
            ).strip()

        git("init", "-q")
        return root, git

    def test_merge_base_finds_content_at_55th_most_recent_of_60_commits(self):
        with tempfile.TemporaryDirectory() as temporary:
            root, git = self.repo(temporary)
            for i in range(1, 61):
                (root / "a.json").write_text(json.dumps({"v": i}))
                git("add", "a.json")
                git("commit", "-qm", str(i))
            old = json.dumps({"v": 6}).encode()
            base = workspace.merge_base(root, "a.json", workspace.digest(old), "x")
            self.assertEqual(base, old)

    def test_with_blobs_baseline_survives_gc_of_never_committed_content(self):
        with tempfile.TemporaryDirectory() as temporary:
            root, git = self.repo(temporary)
            (root / "a.json").write_text("committed")
            git("add", "a.json")
            git("commit", "-qm", "one")
            content = b"baseline-only"
            (root / "a.json").write_bytes(content)
            result = workspace.with_blobs(root, {"a.json": workspace.digest(content)})
            git("checkout", "-q", "a.json")
            git("gc", "-q", "--prune=now")
            git("rev-parse", "--verify", "refs/hermes/baseline")
            self.assertEqual(workspace.merge_base(root, "a.json", result["a.json"], "x"), content)


if __name__ == "__main__":
    unittest.main()
