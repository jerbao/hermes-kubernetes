# macOS SDK

The macOS desktop build compiles two Objective-C helpers
(`apps/desktop/electron/native/command-screenshot-monitor.m` and
`hud-modifier-monitor.m`) against Cocoa and CoreGraphics. Building them on
Linux needs a macOS SDK packaged on a Mac. Electron and the native Node modules
(`node-pty`, `get-windows`) ship darwin prebuilds and need no SDK.

Package the newest SDK installed by the Xcode Command Line Tools:

```bash
xcode-select -p || xcode-select --install
scripts/package_macos_sdk.sh
```

Pass a version to choose another SDK, and a directory for the archive:

```bash
scripts/package_macos_sdk.sh 26.5 ~/Downloads
```

The script prints the archive size and SHA-256. Repeat it only when the
helpers start using an API newer than the packaged SDK; the build then fails
to compile them.

## Packing on Linux

`containers/desktop-macos.Dockerfile` packs and ad-hoc signs the macOS app on
Linux (patch 0036, osxcross, rcodesign). Build the toolchain once from a
directory holding `MacOSX26.5.sdk.tar.xz` and push it to the private Harbor
project; the SDK must never reach a public registry. CI reads the registry host
from the repository variable `HARBOR_REGISTRY` and skips the macOS job when it
is not set:

```bash
docker build -f containers/desktop-macos.Dockerfile --target toolchain \
  -t registry.example.com/desktop-macos-toolchain:26.5 /path/to/sdk-dir
docker build -f containers/desktop-macos.Dockerfile --target artifact \
  --build-arg TOOLCHAIN=registry.example.com/desktop-macos-toolchain:26.5 -o type=local,dest=out .
```
