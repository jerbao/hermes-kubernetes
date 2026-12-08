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
