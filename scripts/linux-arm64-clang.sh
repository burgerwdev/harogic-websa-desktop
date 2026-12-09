#!/usr/bin/env bash
set -euo pipefail

# Cross-compile / link wrapper for aarch64-unknown-linux-gnu on x86_64 Linux using Clang + lld + Debian arm64 sysroot.
SYSROOT="${LINUX_ARM64_SYSROOT:-}"
if [[ -z "$SYSROOT" || ! -d "$SYSROOT" ]]; then
  echo "Error: Linux arm64 sysroot not found (set LINUX_ARM64_SYSROOT)" >&2
  exit 1
fi

GCC_DIR=""
for cand in "$SYSROOT"/usr/lib/gcc-cross/aarch64-linux-gnu/* "$SYSROOT"/usr/lib/gcc/aarch64-linux-gnu/*; do
  if [[ -d "$cand" && -f "$cand/crtbeginS.o" ]]; then
    GCC_DIR="$cand"
    break
  fi
done

# Distinguish compile-only invocations (-c / -E / -S) from link invocations.
is_link=1
for arg in "$@"; do
  case "$arg" in
    -c|-E|-S|-M|-MM)
      is_link=0
      break
      ;;
  esac
done

COMMON_ARGS=(
  --target=aarch64-unknown-linux-gnu
  --sysroot="$SYSROOT"
  -isystem "$SYSROOT/usr/include/aarch64-linux-gnu"
  -isystem "$SYSROOT/usr/include"
)

if [[ -n "$GCC_DIR" ]]; then
  COMMON_ARGS+=(-B "$GCC_DIR")
fi

if [[ "$is_link" -eq 1 ]]; then
  LINK_ARGS=(
    -fuse-ld=lld
    -L "$SYSROOT/usr/lib/aarch64-linux-gnu"
    -Wl,-rpath-link,"$SYSROOT/usr/lib/aarch64-linux-gnu"
    -Wl,-rpath-link,"$SYSROOT/lib/aarch64-linux-gnu"
  )
  if [[ -n "$GCC_DIR" ]]; then
    LINK_ARGS+=(-L "$GCC_DIR")
  fi
  exec clang "${COMMON_ARGS[@]}" "${LINK_ARGS[@]}" "$@"
else
  exec clang "${COMMON_ARGS[@]}" "$@"
fi
