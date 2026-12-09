#!/usr/bin/env bash
# Packages a macOS SDK from the Xcode Command Line Tools for the macOS desktop build on Linux.
# Usage: scripts/package_macos_sdk.sh [SDK_VERSION] [OUTPUT_DIR]
set -euo pipefail

[[ "$(uname -s)" == Darwin ]] || { echo "run this on macOS" >&2; exit 1; }
sdks=/Library/Developer/CommandLineTools/SDKs
[[ -d "$sdks" ]] || { echo "missing $sdks: run xcode-select --install" >&2; exit 1; }

version=${1:-$(cd "$sdks" && find . -maxdepth 1 -type d -name 'MacOSX*.*.sdk' | sed 's|^\./MacOSX||; s|\.sdk$||' | sort -V | tail -1)}
name="MacOSX$version.sdk"
[[ -d "$sdks/$name" && ! -L "$sdks/$name" ]] || { echo "no SDK directory $sdks/$name" >&2; exit 1; }
[[ -f "$sdks/$name/usr/include/c++/v1/version" ]] || { echo "$name has no libc++ headers" >&2; exit 1; }

out=${2:-$PWD}
mkdir -p "$out"
archive="$out/$name.tar.xz"
# tar keeps symlinks as links; a recursive copy fails on the self-referencing Ruby.framework headers.
tar -C "$sdks" -cJf "$archive" "$name"
ls -lh "$archive"
shasum -a 256 "$archive"
