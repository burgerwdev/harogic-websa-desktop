#!/usr/bin/env bash
# Reproducible cross-build for linux/arm64 websa-dtmb-ffmpeg (FFmpeg 7.1.2 + AVS+ + DRA).
#
# CRITICAL on aarch64:
#   - Plain `char` is UNSIGNED on aarch64-linux-gnu, whereas upstream `avs.patch`
#     (`libavcodec/libcavs.c`) declares `char bits_to_go;` and relies on signed
#     decrement `if (--cb->bits_to_go < 0) get_byte();` plus signed `char` VLC
#     tables initialized with `-1`. Without `-fsigned-char`, Clang folds
#     `--cb->bits_to_go < 0` to `false`, causing a 100% CPU infinite loop on the
#     first AVS+ frame during DTMB playback.
#   - `avs.patch` registers the DRA audio decoder under `libdra` (`CONFIG_LIBDRA_DECODER`),
#     so `--enable-decoder` must include `libdra` in addition to `cavs` and `dra`.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT_BIN="${OUT_BIN:-$REPO_ROOT/build/linux-arm64/decoders/bin/websa-dtmb-ffmpeg}"
X264_LIB_DIR="${X264_LIB_DIR:-$REPO_ROOT/build/linux-arm64/decoders/lib}"
LIC_DIR="${LIC_DIR:-$HOME/.local/share/websa/decoders/share/licenses/websa-dtmb-ffmpeg}"
WEBSA_ROOT="${WEBSA_ROOT:-${WEBSA_DIR:-$(dirname "$REPO_ROOT")/harogic-websa}}"
PLAYER_THREADS_PATCH="${PLAYER_THREADS_PATCH:-$WEBSA_ROOT/tools/companions/dtmb/player-threads.patch}"
CROSS_CC="${CROSS_CC:-aarch64-linux-gnu-gcc}"
CROSS_CXX="${CROSS_CXX:-aarch64-linux-gnu-g++}"

WORK_DIR="$(mktemp -d /tmp/dtmb-ffmpeg-arm64.XXXXXX)"
trap 'rm -rf "$WORK_DIR"' EXIT

TMP_X264="$WORK_DIR/x264-dev"
mkdir -p "$TMP_X264"

python3 - "$TMP_X264" <<'PY'
import gzip, os, re, subprocess, sys, urllib.request

dst = sys.argv[1]
idx_url = "https://deb.debian.org/debian/dists/trixie/main/binary-arm64/Packages.gz"
raw = gzip.decompress(urllib.request.urlopen(idx_url, timeout=30).read()).decode("utf-8", "replace")
m = re.search(r"(?m)^Package: libx264-dev\n.*?(?=\n\n|\Z)", raw, re.S)
if not m:
    raise RuntimeError("libx264-dev not found in Debian trixie arm64 Packages.gz")
fn = re.search(r"(?m)^Filename: (\S+)", m.group(0)).group(1)
deb = os.path.join(dst, "libx264-dev.deb")
urllib.request.urlretrieve("https://deb.debian.org/debian/" + fn, deb)
subprocess.run(["bsdtar", "-xf", deb, "-C", dst], check=True)
for f in os.listdir(dst):
    if f.startswith("data.tar"):
        subprocess.run(["bsdtar", "-xf", os.path.join(dst, f), "-C", dst], check=True)
PY

mkdir -p "$TMP_X264/usr/lib/aarch64-linux-gnu/pkgconfig"
cp -a "$X264_LIB_DIR"/libx264.so* "$TMP_X264/usr/lib/aarch64-linux-gnu/"
cat > "$TMP_X264/usr/lib/aarch64-linux-gnu/pkgconfig/x264.pc" <<EOF
prefix=$TMP_X264/usr
exec_prefix=\${prefix}
libdir=\${prefix}/lib/aarch64-linux-gnu
includedir=\${prefix}/include

Name: x264
Description: H.264 (MPEG4 AVC) encoder library
Version: 0.164.3108
Libs: -L\${libdir} -lx264
Libs.private: -lpthread -lm -ldl
Cflags: -I\${includedir}
EOF

tar -xf "$LIC_DIR/ffmpeg.tar.xz" -C "$WORK_DIR"
cd "$WORK_DIR/ffmpeg-7.1.2"
git init -q
git apply --recount -p2 "$LIC_DIR/avs.patch"
perl -pi -e 's/\r\n/\n/g' libavcodec/libcavs.c libavcodec/libcavsdec.c libavcodec/dradec.c libavcodec/libdradec.c
git apply "$PLAYER_THREADS_PATCH"

export PKG_CONFIG_PATH="$TMP_X264/usr/lib/aarch64-linux-gnu/pkgconfig"
export PKG_CONFIG_LIBDIR="$TMP_X264/usr/lib/aarch64-linux-gnu/pkgconfig"

./configure \
  --enable-cross-compile --arch=aarch64 --target-os=linux \
  --cc="$CROSS_CC" \
  --cxx="$CROSS_CXX" \
  --ar=llvm-ar --ranlib=llvm-ranlib --strip=llvm-strip --pkg-config=pkg-config \
  --extra-cflags="-Os -fsigned-char -ffunction-sections -fdata-sections -I$TMP_X264/usr/include" \
  --extra-ldflags="-L$TMP_X264/usr/lib/aarch64-linux-gnu -Wl,--gc-sections" \
  --disable-everything --disable-doc --disable-debug --disable-avdevice --disable-network --disable-autodetect \
  --enable-gpl --enable-libx264 --enable-small \
  --enable-decoder=cavs,dra,libdra,mp3float,mp2float,aac,aac_latm,ac3,eac3,h264,hevc,mpeg2video,rawvideo,opus,pcm_f32le \
  --enable-parser=cavsvideo,mpegaudio,aac,aac_latm,ac3,h264,hevc,mpegvideo,opus \
  --enable-demuxer=mpegts,rawvideo,ogg,pcm_f32le \
  --enable-encoder=libx264,aac,pcm_f32le \
  --enable-muxer=mp4,mpegts,opus,ogg,pcm_f32le \
  --enable-protocol=file,pipe \
  --enable-filter=aresample,scale,format,fps,yadif,apad,atrim,aformat,anull \
  --extra-version=websa-dtmb-avsplus1

cat >> Makefile <<'EOF'
libavcodec/libcavs.o: CFLAGS += -O3 -fvectorize -fsigned-char -Wno-error=missing-prototypes
libavcodec/libcavsdec.o: CFLAGS += -fsigned-char -Wno-error=missing-prototypes
libavcodec/dradec.o: CFLAGS += -O3 -fvectorize -fsigned-char -Wno-error=missing-prototypes
libavcodec/libdradec.o: CFLAGS += -fsigned-char -Wno-error=missing-prototypes
EOF

make -j"$(nproc)" ffmpeg
mkdir -p "$(dirname "$OUT_BIN")"
llvm-strip -o "$OUT_BIN" ffmpeg
chmod 755 "$OUT_BIN"
echo "Built $OUT_BIN"
