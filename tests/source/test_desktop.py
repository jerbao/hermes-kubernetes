import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hermes_kubernetes.source import desktop


class Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))


def build_argv(target):
    """Run desktop.build against a fake source tree and return the recorded argv lists."""
    with tempfile.TemporaryDirectory() as folder:
        source = Path(folder) / "src"
        stamp = source / "apps/desktop/build/install-stamp.json"
        stamp.parent.mkdir(parents=True)
        stamp.write_text(json.dumps({}))
        run = Recorder()
        with (
            patch.object(desktop.subprocess, "run", run),
            patch.object(desktop, "specification", lambda root: {"revision": "up"}),
            patch.object(desktop, "project_revision", lambda root: "rev"),
            patch.object(desktop, "brand", lambda source: None),
        ):
            desktop.build(Path(folder), source, target) if target else desktop.build(
                Path(folder), source
            )
        return [a for a, _ in run.calls], source


def by_script(calls, name):
    (hit,) = [c for c in calls if c[1].endswith(name)]
    return hit


class BuildTarget(unittest.TestCase):
    def test_without_target_argv_unchanged(self):
        calls, source = build_argv(None)
        app = source / "apps/desktop"
        self.assertEqual(
            by_script(calls, "stage-native-deps.mjs"),
            ["node", str(source / "apps/desktop/scripts/stage-native-deps.mjs")],
        )
        self.assertEqual(
            by_script(calls, "scripts/build/desktop.mjs"),
            [
                "node",
                str(source / "scripts/build/desktop.mjs"),
                "--source",
                str(source),
                "--icons",
                str(source),
                "--stamp",
                str(app / "build/install-stamp.json"),
                "--native-deps",
                str(app / "build/native-deps"),
                "--out",
                str(app / "dist"),
            ],
        )

    def test_darwin_arm64_passes_platform_and_arch_to_stage(self):
        calls, source = build_argv("darwin-arm64")
        self.assertEqual(
            by_script(calls, "stage-native-deps.mjs"),
            [
                "node",
                str(source / "apps/desktop/scripts/stage-native-deps.mjs"),
                "--platform",
                "darwin",
                "--arch",
                "arm64",
            ],
        )

    def test_darwin_arm64_passes_only_platform_to_desktop_build(self):
        calls, _ = build_argv("darwin-arm64")
        argv = by_script(calls, "scripts/build/desktop.mjs")
        self.assertEqual(argv[-2:], ["--platform", "darwin"])
        self.assertNotIn("--arch", argv)


class StampRevision(unittest.TestCase):
    def stamped(self, revision, env):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "src"
            stamp = source / "apps/desktop/build/install-stamp.json"
            stamp.parent.mkdir(parents=True)
            stamp.write_text("{}")
            with (
                patch.object(desktop.subprocess, "run", Recorder()),
                patch.object(desktop, "specification", lambda root: {"revision": "up"}),
                patch.object(desktop, "project_revision", lambda root: revision),
                patch.object(desktop, "brand", lambda source: None),
                patch.dict("os.environ", env),
            ):
                desktop.build(Path(folder), source)
            return json.loads(stamp.read_text())["platformRevision"]

    def test_platform_revision_env_only_replaces_an_uncommitted_revision(self):
        env = {"PLATFORM_REVISION": "abc"}
        self.assertEqual(self.stamped("local-uncommitted", env), "abc")
        self.assertEqual(self.stamped("rev", env), "rev")
        self.assertEqual(
            self.stamped("local-uncommitted", {"PLATFORM_REVISION": ""}), "local-uncommitted"
        )


class SignApp(unittest.TestCase):
    def sign(self, platform):
        run = Recorder()
        with (
            patch.object(desktop.sys, "platform", platform),
            patch.object(desktop.subprocess, "run", run),
        ):
            desktop.sign_app(Path("/s"), Path("/a/Nyra.app"))
        return run.calls

    def test_linux_uses_rcodesign_only(self):
        calls = self.sign("linux")
        self.assertEqual(
            calls,
            [
                (
                    [
                        "rcodesign",
                        "sign",
                        "--code-signature-flags",
                        "runtime",
                        "--entitlements-xml-file",
                        "/s/apps/desktop/electron/entitlements.mac.plist",
                        "/a/Nyra.app",
                    ],
                    {"check": True},
                )
            ],
        )

    def test_linux_scopes_runtime_and_entitlements_to_each_electron_helper(self):
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder) / "Nyra.app"
            helpers = ["Nyra Helper (GPU).app", "Nyra Helper.app"]
            for name in helpers:
                (app / "Contents/Frameworks" / name).mkdir(parents=True)
            run = Recorder()
            with (
                patch.object(desktop.sys, "platform", "linux"),
                patch.object(desktop.subprocess, "run", run),
            ):
                desktop.sign_app(Path("/s"), app)
        argv = run.calls[0][0]
        folder = "/s/apps/desktop/electron"
        paths = [f"Contents/Frameworks/{name}" for name in helpers]
        values = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--entitlements-xml-file"]
        self.assertEqual(
            values,
            [f"{folder}/entitlements.mac.plist"]
            + [f"{path}:{folder}/entitlements.mac.inherit.plist" for path in paths],
        )
        for path in paths:
            self.assertIn(f"{path}:runtime", argv)
        self.assertEqual(argv[-1], str(app))

    def test_darwin_uses_codesign_not_rcodesign(self):
        calls = self.sign("darwin")
        self.assertEqual([c[0][0] for c in calls], ["codesign", "codesign"])
        self.assertEqual(
            calls[0][0][:6], ["codesign", "--force", "--deep", "--sign", "-", "--options"]
        )
        self.assertEqual(calls[1][0], ["codesign", "--verify", "--deep", "--strict", "/a/Nyra.app"])


class InstallApp(unittest.TestCase):
    def install(self, *releases):
        """Create Nyra.app under each release/<dir>, run install_app, return (error, calls)."""
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "src"
            for release in releases:
                (source / "apps/desktop/release" / release / "Nyra.app").mkdir(parents=True)
            destination = Path(folder) / "Applications/Nyra.app"
            destination.parent.mkdir()
            calls = []

            def run(argv, **kwargs):
                calls.append(argv)
                if argv[0] == "ditto":
                    Path(argv[2]).mkdir()
                return subprocess.CompletedProcess(argv, 0, stdout="stopped\n")

            error = None
            with (
                patch.object(desktop.sys, "platform", "darwin"),
                patch.object(desktop.subprocess, "run", run),
                patch.object(desktop, "sign_app", lambda *a: None),
            ):
                try:
                    desktop.install_app(source, destination)
                except ValueError as exc:
                    error = str(exc)
            return error, calls, source

    def test_no_nyra_app_is_refused(self):
        error, calls, _ = self.install()
        self.assertEqual(error, "Pack exactly one native Nyra.app before installing")
        self.assertEqual(calls, [])

    def test_two_nyra_apps_are_refused(self):
        error, calls, _ = self.install("mac", "mac-arm64")
        self.assertEqual(error, "Pack exactly one native Nyra.app before installing")
        self.assertEqual(calls, [])

    def test_single_nyra_app_is_found_and_copied(self):
        error, calls, source = self.install("mac-arm64")
        self.assertIsNone(error)
        found = str(source / "apps/desktop/release/mac-arm64/Nyra.app")
        self.assertEqual(calls[0][:2], ["ditto", found])
        self.assertTrue(any(c[0] == "osascript" and 'application "Nyra"' in c[2] for c in calls))

    def test_quit_does_not_abort_when_no_app_runs_and_legacy_hermes_is_quit_too(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "src"
            (source / "apps/desktop/release/mac-arm64/Nyra.app").mkdir(parents=True)
            destination = Path(folder) / "Applications/Nyra.app"
            destination.parent.mkdir()
            calls = []

            def run(argv, **kwargs):
                calls.append(argv)
                if argv[0] == "ditto":
                    Path(argv[2]).mkdir()
                if argv[0] == "osascript" and kwargs.get("check"):
                    raise subprocess.CalledProcessError(1, argv)
                # the state probe fails too: non-zero with nothing on stdout
                return subprocess.CompletedProcess(argv, 1, stdout="")

            with (
                patch.object(desktop.sys, "platform", "darwin"),
                patch.object(desktop.subprocess, "run", run),
                patch.object(desktop, "sign_app", lambda *a: None),
            ):
                desktop.install_app(source, destination)
        quits = [c[2] for c in calls if c[0] == "osascript" and "to quit" in c[2]]
        self.assertEqual(
            [("Nyra" in q, "Hermes" in q) for q in quits], [(True, False), (False, True)]
        )
        self.assertEqual(calls[-1][0], "open")

    def test_app_still_running_aborts_before_the_installed_bundle_moves(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "src"
            (source / "apps/desktop/release/mac-arm64/Nyra.app").mkdir(parents=True)
            destination = Path(folder) / "Applications/Nyra.app"
            destination.mkdir(parents=True)
            (destination / "installed").touch()
            moves = []
            rename = Path.rename

            def run(argv, **kwargs):
                if argv[0] == "ditto":
                    Path(argv[2]).mkdir()
                return subprocess.CompletedProcess(argv, 0, stdout="running\n")

            def spy(path, target):
                moves.append(path)
                return rename(path, target)

            with (
                patch.object(desktop.sys, "platform", "darwin"),
                patch.object(desktop.subprocess, "run", run),
                patch.object(desktop, "sign_app", lambda *a: None),
                patch.object(Path, "rename", spy),
                self.assertRaisesRegex(RuntimeError, "Nyra is still running"),
            ):
                desktop.install_app(source, destination)
            self.assertNotIn(destination, moves)
            self.assertTrue((destination / "installed").is_file())


class InstallAppUnknownQuitState(unittest.TestCase):
    """The quit probe answers neither "running" nor "stopped" (rc 1, empty stdout)."""

    def install(self, folder, destination, stopped=()):
        source = Path(folder) / "src"
        (source / "apps/desktop/release/mac-arm64/Nyra.app").mkdir(parents=True)

        def run(argv, **kwargs):
            if argv[0] == "ditto":
                Path(argv[2]).mkdir()
                (Path(argv[2]) / "new").touch()
            if argv[0] == "osascript" and any(f'"{name}"' in argv[2] for name in stopped):
                return subprocess.CompletedProcess(argv, 0, stdout="stopped\n")
            return subprocess.CompletedProcess(argv, 1, stdout="")

        with (
            patch.object(desktop.sys, "platform", "darwin"),
            patch.object(desktop.subprocess, "run", run),
            patch.object(desktop, "sign_app", lambda *a: None),
        ):
            desktop.install_app(source, destination)

    def test_refuses_to_replace_an_installed_bundle(self):
        for name, stopped in (("Nyra", ()), ("Hermes", ("Nyra",))):
            with self.subTest(name), tempfile.TemporaryDirectory() as folder:
                destination = Path(folder) / f"Applications/{name}.app"
                destination.mkdir(parents=True)
                (destination / "installed").touch()
                with self.assertRaisesRegex(RuntimeError, f"Could not confirm that {name} quit"):
                    self.install(folder, destination, stopped)
                self.assertEqual([p.name for p in destination.iterdir()], ["installed"])

    def test_installs_when_the_unconfirmed_app_is_not_installed(self):
        for label, installed, stopped in (
            ("nothing installed", False, ()),
            ("legacy Hermes absent", True, ("Nyra",)),
        ):
            with self.subTest(label), tempfile.TemporaryDirectory() as folder:
                destination = Path(folder) / "Applications/Nyra.app"
                destination.parent.mkdir()
                if installed:
                    destination.mkdir()
                self.install(folder, destination, stopped)
                self.assertEqual([p.name for p in destination.iterdir()], ["new"])


class PackFlags(unittest.TestCase):
    def pack(self, *flags):
        run = Recorder()
        with (
            patch("sys.argv", ["desktop.py", "--source", "/s", "--pack", *flags]),
            patch.object(desktop, "ensure", lambda *a, **k: None),
            patch.object(desktop, "build", lambda *a, **k: None),
            patch.object(desktop, "PNPM", "pnpm"),
            patch.object(desktop.subprocess, "run", run),
        ):
            desktop.main()
        (builder,) = [a for a, _ in run.calls if a[:3] == ["pnpm", "run", "builder"]]
        return builder

    def test_pack_without_target_has_no_mac_flags(self):
        self.assertEqual(self.pack(), ["pnpm", "run", "builder", "--dir", "--publish", "never"])

    def test_pack_with_target_adds_mac_arm64(self):
        self.assertEqual(
            self.pack("--target", "darwin-arm64"),
            ["pnpm", "run", "builder", "--dir", "--publish", "never", "--mac", "--arm64"],
        )


class ElectronTests(unittest.TestCase):
    def derive(self, files, existing):
        with tempfile.TemporaryDirectory() as folder:
            root, source = Path(folder) / "root", Path(folder) / "src"
            (root / "patches").mkdir(parents=True)
            groups = [{"files": f} for f in files]
            (root / "patches/series.json").write_text(json.dumps({"groups": groups}))
            for name in existing:
                (source / "apps/desktop" / name).parent.mkdir(parents=True, exist_ok=True)
                (source / "apps/desktop" / name).touch()
            return desktop.electron_tests(root, source)

    def test_only_electron_tests_sorted_unprefixed_and_deduplicated(self):
        got = self.derive(
            [
                [
                    "apps/desktop/electron/zeta.test.ts",
                    "apps/desktop/electron/mid.test.ts",
                    "apps/desktop/electron/gamma.test.ts",
                    "apps/desktop/electron/alpha.test.ts",
                    "apps/desktop/electron/delta.test.ts",
                    "apps/desktop/electron/beta.test.ts",
                    "apps/desktop/electron/main.ts",
                    "apps/desktop/src/lib/x.test.ts",
                    "apps/desktop/src/app.ts",
                    "terminal_backends/credential_files.py",
                ],
                ["apps/desktop/electron/alpha.test.ts"],
            ],
            [f"electron/{n}.test.ts" for n in ("zeta", "mid", "gamma", "alpha", "delta", "beta")]
            + ["electron/main.ts", "src/lib/x.test.ts"],
        )
        self.assertEqual(
            got,
            [f"electron/{n}.test.ts" for n in ("alpha", "beta", "delta", "gamma", "mid", "zeta")],
        )

    def test_module_without_sibling_test_stays_out_and_sibling_is_pulled_in(self):
        got = self.derive(
            [["apps/desktop/electron/entry.ts", "apps/desktop/electron/fs-ipc.ts"]],
            ["electron/entry.ts", "electron/fs-ipc.ts", "electron/fs-ipc.test.ts"],
        )
        self.assertEqual(got, ["electron/fs-ipc.test.ts"])

    def test_listed_test_missing_from_source_raises_when_nothing_else_matches(self):
        with self.assertRaisesRegex(ValueError, "no electron test"):
            self.derive([["apps/desktop/electron/gone.test.ts"]], [])

    def test_series_without_electron_files_raises(self):
        with self.assertRaisesRegex(ValueError, "no electron test"):
            self.derive([["apps/desktop/src/app.ts"]], ["src/app.test.ts"])

    def test_missing_listed_test_is_dropped_when_another_matches(self):
        got = self.derive(
            [["apps/desktop/electron/gone.test.ts", "apps/desktop/electron/a.test.ts"]],
            ["electron/a.test.ts"],
        )
        self.assertEqual(got, ["electron/a.test.ts"])

    def test_dotdot_escape_from_electron_raises(self):
        with self.assertRaisesRegex(ValueError, "outside electron/"):
            self.derive(
                [["apps/desktop/electron/../../x.ts"]],
                ["electron/a.test.ts", "../x.test.ts"],
            )


if __name__ == "__main__":
    unittest.main()
