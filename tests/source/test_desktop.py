import json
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


class SignApp(unittest.TestCase):
    def sign(self, platform):
        run = Recorder()
        with (
            patch.object(desktop.sys, "platform", platform),
            patch.object(desktop.subprocess, "run", run),
        ):
            desktop.sign_app(Path("/s"), Path("/a/Hermes.app"))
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
                        "/a/Hermes.app",
                    ],
                    {"check": True},
                )
            ],
        )

    def test_darwin_uses_codesign_not_rcodesign(self):
        calls = self.sign("darwin")
        self.assertEqual([c[0][0] for c in calls], ["codesign", "codesign"])
        self.assertEqual(
            calls[0][0][:6], ["codesign", "--force", "--deep", "--sign", "-", "--options"]
        )
        self.assertEqual(
            calls[1][0], ["codesign", "--verify", "--deep", "--strict", "/a/Hermes.app"]
        )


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


if __name__ == "__main__":
    unittest.main()
