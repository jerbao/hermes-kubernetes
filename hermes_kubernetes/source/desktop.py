"""Build and verify the Desktop client from the distribution's patched source."""

import argparse
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile


from hermes_kubernetes.source.editable import ensure
from hermes_kubernetes.source.prepare import project_revision
from hermes_kubernetes.source.upstream import specification

# Windows pnpm is pnpm.cmd, which CreateProcess cannot resolve from a bare name.
PNPM = shutil.which("pnpm") or "pnpm"
TESTS = [
    "src/components/provider-status-chip.test.tsx",
    "src/lib/provider-limit.test.ts",
    "src/app/shell/model-menu-panel.test.tsx",
    "src/store/browser-tab-title.test.ts",
    "src/store/session-pin-boot.test.ts",
    "src/components/assistant-ui/thread/turn-work-fold.test.ts",
    "src/components/assistant-ui/thread/response-group-background-fold.test.ts",
    "src/app/gateway/hooks/use-gateway-boot.test.tsx",
    "src/contrib/runtime-loader.remote.test.ts",
    "src/contrib/runtime-loader.test.ts",
    "src/lib/model-options.test.ts",
    "src/store/session-control.test.ts",
]


def electron_tests(root, source):
    groups = json.loads((root / "patches/series.json").read_text())["groups"]
    prefix = "apps/desktop/"
    electron = (source / prefix / "electron").resolve()
    tests = set()
    for group in groups:
        for name in group["files"]:
            if not name.startswith(prefix + "electron/"):
                continue
            path = Path(name[len(prefix) :])
            if not (source / prefix / path).resolve().is_relative_to(electron):
                raise ValueError(f"patches/series.json names a file outside electron/: {name}")
            # A patched module's sibling test must run even when no patch edits it.
            test = path if path.name.endswith(".test.ts") else path.with_suffix(".test.ts")
            if (source / prefix / test).is_file():
                tests.add(test.as_posix())
    # An empty list makes vitest run the whole electron project instead of the patched tests.
    if not tests:
        raise ValueError("no electron test matches the patch series")
    return sorted(tests)


# The MSIX logos (assets/appx) keep upstream art: this build packs no MSIX.
ICONS = Path(__file__).with_name("desktop-icons")


def icon_paths():
    return [icon.relative_to(ICONS) for icon in ICONS.rglob("*") if icon.is_file()]


def brand(source):
    """Overwrite upstream's packaged icon files with the distribution's art."""
    for icon in icon_paths():
        target = source / icon
        if not target.is_file():
            raise FileNotFoundError(f"Upstream no longer ships icon {target}")
        shutil.copyfile(ICONS / icon, target)


def unbranded(source):
    """The icon bytes to put back after a build, the user's own edits included."""
    originals = {}
    for icon in icon_paths():
        target = source / icon
        if not target.is_file():
            continue
        data = target.read_bytes()
        if data == (ICONS / icon).read_bytes():  # an interrupted build left our art behind
            head = subprocess.run(
                ["git", "-C", str(source), "show", f"HEAD:{icon.as_posix()}"], capture_output=True
            )
            data = head.stdout if head.returncode == 0 else data
        originals[target] = data
    return originals


def unbrand(originals):
    """Put back the pre-brand bytes: a dirty checkout blocks later source updates."""
    for target, data in originals.items():
        target.write_bytes(data)


def build(root, source, target=None):
    """Prepare the native build with a resolvable upstream bootstrap identity."""
    app = source / "apps/desktop"
    # A darwin target on Linux compiles its helpers with osxcross (patch 0036).
    platform, _, arch = (target or "").partition("-")

    def run(path, *args):
        subprocess.run(["node", str(source / path), *map(str, args)], cwd=app, check=True)

    run("apps/desktop/scripts/write-build-stamp.mjs")
    stamp_path = app / "build/install-stamp.json"
    stamp = json.loads(stamp_path.read_text())
    # Editable checkouts have synthetic patch commits which do not exist in
    # upstream. Bootstrap must pin the real upstream base, with local changes
    # explicitly declared and the distribution revision recorded separately.
    revision = project_revision(root)
    if revision == "local-uncommitted":  # the container build has no .git
        revision = os.environ.get("PLATFORM_REVISION") or revision
    stamp.update(
        commit=specification(root)["revision"],
        dirty=True,
        platformRevision=revision,
    )
    stamp_path.write_text(json.dumps(stamp, indent=2) + "\n")
    brand(source)
    run(
        "apps/desktop/scripts/stage-native-deps.mjs",
        *(["--platform", platform, "--arch", arch] if target else []),
    )
    run(
        "scripts/build/desktop.mjs",
        "--source",
        source,
        "--icons",
        source,
        "--stamp",
        stamp_path,
        "--native-deps",
        app / "build/native-deps",
        "--out",
        app / "dist",
        *(["--platform", platform] if target else []),
    )


def sign_app(source, app):
    """Seal a locally built bundle with an ad-hoc signature and upstream's Electron entitlements."""
    entitlements = source / "apps/desktop/electron/entitlements.mac.plist"
    if sys.platform != "darwin":
        # rcodesign signs nested code before the bundle, as codesign --deep does.
        # Settings without a path scope reach only the main binary, not the Electron helpers.
        inherited = entitlements.with_name("entitlements.mac.inherit.plist")
        scoped = []
        for helper in sorted(app.glob("Contents/Frameworks/*Helper*.app")):
            path = helper.relative_to(app).as_posix()
            scoped += ["--code-signature-flags", f"{path}:runtime"]
            scoped += ["--entitlements-xml-file", f"{path}:{inherited}"]
        subprocess.run(
            ["rcodesign", "sign", "--code-signature-flags", "runtime"]
            + ["--entitlements-xml-file", str(entitlements), *scoped, str(app)],
            check=True,
        )
        return
    subprocess.run(
        ["codesign", "--force", "--deep", "--sign", "-", "--options", "runtime"]
        + ["--entitlements", str(entitlements), str(app)],
        check=True,
    )
    subprocess.run(["codesign", "--verify", "--deep", "--strict", str(app)], check=True)


def install_app(source, destination):
    """Replace a macOS application transactionally, retaining all user data."""
    if sys.platform != "darwin" or destination.suffix != ".app":
        raise ValueError("--install-app requires a macOS .app destination")
    candidates = list((source / "apps/desktop/release").glob("mac*/Nyra.app"))
    if len(candidates) != 1:
        raise ValueError("Pack exactly one native Nyra.app before installing")
    with tempfile.TemporaryDirectory(prefix=".hermes-install-", dir=destination.parent) as folder:
        staged = Path(folder) / destination.name
        previous = Path(folder) / "previous.app"
        subprocess.run(["ditto", str(candidates[0]), str(staged)], check=True)
        sign_app(source, staged)
        # The app being replaced may be the legacy Hermes; quitting must not fail when none runs.
        for name in ("Nyra", "Hermes"):
            script = f'if application "{name}" is running then tell application "{name}" to quit'
            subprocess.run(["osascript", "-e", script], check=False)
            # Quitting may be denied, cancelled or slow: never replace a bundle in use.
            probe = (
                "repeat 60 times\n"
                f'if not (application "{name}" is running) then return "stopped"\n'
                "delay 0.5\n"
                "end repeat\n"
                'return "running"'
            )
            state = subprocess.run(
                ["osascript", "-e", probe], check=False, capture_output=True, text=True
            ).stdout.strip()
            if state == "running":
                raise RuntimeError(f"{name} is still running; quit it before installing")
            # The probe also fails for an app that is not installed; only the bundle being replaced matters.
            if state != "stopped" and destination.stem == name and destination.exists():
                raise RuntimeError(f"Could not confirm that {name} quit; quit it before installing")
        if destination.exists():
            destination.rename(previous)
        try:
            staged.rename(destination)
        except OSError:
            if previous.exists():
                previous.rename(destination)
            raise
    subprocess.run(["open", str(destination)], check=True)


def main():
    root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=root / "hermes-agent")
    parser.add_argument("--install", action="store_true", help="Install locked pnpm dependencies")
    parser.add_argument("--test", action="store_true")
    parser.add_argument("--build", action="store_true")
    parser.add_argument("--pack", action="store_true", help="Create a native unpacked application")
    parser.add_argument("--target", choices=["darwin-arm64"], help="Pack for macOS from Linux")
    parser.add_argument("--sign-app", type=Path, help="Ad-hoc sign a macOS .app in place")
    parser.add_argument("--install-app", type=Path, help="Install a packed .app and reopen it")
    args = parser.parse_args()
    if not any((args.install, args.test, args.build, args.pack, args.install_app, args.sign_app)):
        parser.error("Select --install, --test, --build, --pack, --sign-app or --install-app")
    source = args.source.resolve()
    ensure(root, source, allow_local_edits=True)
    app = source / "apps/desktop"
    if args.install:
        # Hermes >= 0.23.1 installs its workspaces with pnpm only (npm is refused by engines).
        subprocess.run(
            [
                PNPM,
                "install",
                "--frozen-lockfile",
                "--ignore-scripts",
                "--filter",
                "{./apps/desktop}...",
            ],
            cwd=source,
            check=True,
        )
    if args.test:
        subprocess.run([PNPM, "run", "test:ui", *TESTS], cwd=app, check=True)
        subprocess.run(
            [PNPM, "exec", "vitest", "run", "--project", "electron", *electron_tests(root, source)],
            cwd=app,
            check=True,
        )
    if args.build or args.pack:
        # Not `git checkout`: that would also discard the user's own icon edits.
        originals = unbranded(source)
        try:
            build(root, source, args.target)
            if args.pack:
                # The builder refuses to download Electron itself; prepare the locked runtime first.
                subprocess.run(
                    [
                        "node",
                        str(source / "scripts/build/electron-runtime.mjs"),
                        "--source",
                        str(source),
                    ],
                    check=True,
                )
                subprocess.run(
                    [PNPM, "run", "builder", "--dir", "--publish", "never"]
                    + (["--mac", "--arm64"] if args.target else []),
                    cwd=app,
                    check=True,
                )
        finally:
            unbrand(originals)
    if args.sign_app:
        sign_app(source, args.sign_app.resolve())
    if args.install_app:
        install_app(source, args.install_app.resolve())


if __name__ == "__main__":
    main()
