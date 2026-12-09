#!/usr/bin/env bash
# Reproducible cross-build for linux/arm64 websad directly from harogic-websa
# (ARM64 PFB NEON + DTMB player fixes are now merged directly into harogic-websa).
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WEBSA_ROOT="${WEBSA_ROOT:-${WEBSA_DIR:-$(dirname "$REPO_ROOT")/harogic-websa}}"
OUT_BIN="${OUT_BIN:-$REPO_ROOT/build/linux-arm64/websad}"
SYSROOT="${SYSROOT:-}"
CROSS_CC="${CROSS_CC:-aarch64-linux-gnu-gcc}"
CROSS_CXX="${CROSS_CXX:-aarch64-linux-gnu-g++}"

cd "$WEBSA_ROOT/backend"
ENV_ARGS=(
  "CARGO_TARGET_AARCH64_UNKNOWN_LINUX_GNU_LINKER=$CROSS_CC"
  "CC_aarch64_unknown_linux_gnu=$CROSS_CC"
  "CXX_aarch64_unknown_linux_gnu=$CROSS_CXX"
  "AR_aarch64_unknown_linux_gnu=${AR_AARCH64:-llvm-ar}"
  "PKG_CONFIG_ALLOW_CROSS=1"
  "CARGO_PROFILE_RELEASE_LTO=fat"
  "CARGO_PROFILE_RELEASE_CODEGEN_UNITS=1"
  "CARGO_PROFILE_RELEASE_OPT_LEVEL=s"
  "CARGO_PROFILE_RELEASE_PANIC=abort"
  "CARGO_PROFILE_RELEASE_STRIP=symbols"
  "CARGO_PROFILE_RELEASE_INCREMENTAL=false"
)
if [[ -n "$SYSROOT" ]]; then
  ENV_ARGS+=(
    "PKG_CONFIG_SYSROOT_DIR=$SYSROOT"
    "PKG_CONFIG_LIBDIR=$SYSROOT/usr/lib/aarch64-linux-gnu/pkgconfig:$SYSROOT/usr/share/pkgconfig"
  )
fi
env "${ENV_ARGS[@]}" cargo build --release --target aarch64-unknown-linux-gnu --bin websad

mkdir -p "$(dirname "$OUT_BIN")"
llvm-strip -o "$OUT_BIN" "$WEBSA_ROOT/backend/target/aarch64-unknown-linux-gnu/release/websad"
chmod 755 "$OUT_BIN"
echo "Built $OUT_BIN"
