#!/usr/bin/env bash
# Reproducible cross-build for linux/arm64 websa-dtmb (OnAir DTMB + ARM64 NEON LDPC).
#
# Applies the upstream harogic-websa DTMB companion patches plus our ARM64 NEON
# LDPC acceleration patch (`patches/onair-dtmb-arm64-neon.patch`), which gives
# a ~4.46x LDPC speedup on ARM64 (bit-exact across all 3 DTMB rates 0.4/0.6/0.8).

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT_BIN="${OUT_BIN:-$REPO_ROOT/build/linux-arm64/decoders/bin/websa-dtmb}"
FFTW_LIB_DIR="${FFTW_LIB_DIR:-$REPO_ROOT/build/linux-arm64/decoders/lib}"
ONAIR_TAR="${ONAIR_TAR:-$HOME/.local/share/websa/decoders/share/licenses/websa-dtmb/onair-source.tar.gz}"
WEBSA_ROOT="${WEBSA_ROOT:-${WEBSA_DIR:-$(dirname "$REPO_ROOT")/harogic-websa}}"
COMPANION_DIR="${COMPANION_DIR:-$WEBSA_ROOT/tools/companions/dtmb}"
NEON_PATCH="${NEON_PATCH:-$REPO_ROOT/patches/onair-dtmb-arm64-neon.patch}"
CROSS_CXX="${CROSS_CXX:-aarch64-linux-gnu-g++}"
REVISION="2da80af5597927d83d99fd832901cd51bf38dfb4"

WORK_DIR="$(mktemp -d /tmp/dtmb-dec-arm64.XXXXXX)"
trap 'rm -rf "$WORK_DIR"' EXIT

tar -xzf "$ONAIR_TAR" -C "$WORK_DIR"
cd "$WORK_DIR"

patch -s -p1 < "$COMPANION_DIR/centered-input.patch"
patch -s -p1 < "$COMPANION_DIR/fftw.patch"
patch -s -p1 < "$COMPANION_DIR/leakage.patch"
patch -s -p1 < "$COMPANION_DIR/fec-throughput.patch"
patch -s -p1 < "$NEON_PATCH"

mkdir -p "$WORK_DIR/inc"
cp /usr/include/fftw3.h "$WORK_DIR/inc/"

SRCS=()
for unit in defs front sync demod map ldpc ldpc_tables chain rx; do
  SRCS+=("core/src/dtmb/dtmb_$unit.cpp")
done

"$CROSS_CXX" -std=c++20 -O3 -DNDEBUG \
  -fcx-limited-range -fcomplex-arithmetic=basic \
  -fno-math-errno -fno-trapping-math -fno-signed-zeros -fassociative-math -pthread \
  -DDECT2_PORTABLE -DWEBSA_DTMB_CENTERED -DWEBSA_DTMB_FFTW \
  "-DWEBSA_ONAIR_REV=\"$REVISION\"" \
  -I core/include -I "$WORK_DIR/inc" \
  "$COMPANION_DIR/main.cpp" "$COMPANION_DIR/fft.cpp" \
  "${SRCS[@]}" core/src/dsp/dsp_compat.cpp core/src/dsp/gpu_ldpc_stub.cpp \
  -L"$FFTW_LIB_DIR" -lfftw3f -o "$WORK_DIR/websa-dtmb"

mkdir -p "$(dirname "$OUT_BIN")"
llvm-strip -o "$OUT_BIN" "$WORK_DIR/websa-dtmb"
chmod 755 "$OUT_BIN"
echo "Built $OUT_BIN"
