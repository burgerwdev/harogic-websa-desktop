#!/usr/bin/env bash
set -euo pipefail

# Cross-compile / link wrapper for aarch64-apple-darwin on Linux using Clang + ld64.lld + MacOSX.sdk.
SDK="${MACOS_SDK_PATH:-${SDKROOT:-$HOME/.cache/harogic-macos-cross/MacOSX15.5.sdk}}"
if [[ ! -d "$SDK" ]]; then
  echo "Error: macOS SDK not found at $SDK (set MACOS_SDK_PATH or SDKROOT)" >&2
  exit 1
fi

MIN_VER="${MACOSX_DEPLOYMENT_TARGET:-13.0}"

# Distinguish compile-only invocations (-c / -E / -S) from link invocations so -fuse-ld isn't flagged as unused.
is_link=1
for arg in "$@"; do
  case "$arg" in
    -c|-E|-S|-M|-MM)
      is_link=0
      break
      ;;
  esac
done

if [[ "$is_link" -eq 1 ]]; then
  exec clang \
    --target=arm64-apple-macos"${MIN_VER}" \
    -isysroot "$SDK" \
    -fuse-ld=lld \
    -Wl,-syslibroot,"$SDK" \
    -Wl,-platform_version,macos,"${MIN_VER}",15.5 \
    -Wl,-dead_strip \
    "$@"
else
  exec clang \
    --target=arm64-apple-macos"${MIN_VER}" \
    -isysroot "$SDK" \
    "$@"
fi
