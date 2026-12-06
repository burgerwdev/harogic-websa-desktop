#!/usr/bin/env bash
set -euo pipefail

# Finalize Harogic-WebSA-macOS-arm64 on an Apple Silicon Mac (or macos-15 CI runner):
# 1. Compile the tiny (~30 KB) native macOS harogic-usb-proxy against libusb-1.0 (zero-copy SHM).
# 2. Ad-hoc codesign bin/websa-vm with com.apple.security.hypervisor entitlement for Apple HVF.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BUNDLE_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

if [[ "$(uname -s)" != "Darwin" || "$(uname -m)" != "arm64" ]]; then
  echo "Error: run this script on Apple Silicon macOS (arm64)." >&2
  exit 1
fi

LIBUSB_PREFIX="${LIBUSB_PREFIX:-$(brew --prefix libusb 2>/dev/null || true)}"
if [[ -z "${LIBUSB_PREFIX}" || ! -f "${LIBUSB_PREFIX}/include/libusb-1.0/libusb.h" ]]; then
  echo "Error: libusb not found. Install it first with: brew install libusb" >&2
  exit 1
fi

echo "==> Building native macOS arm64 harogic-usb-proxy (zero-copy SHM)..."
mkdir -p "${BUNDLE_DIR}/bin"

# Link statically against libusb-1.0.a + macOS IOKit/CoreFoundation/Security so the bundle
# runs on any Apple Silicon Mac without requiring Homebrew at runtime!
if [[ -f "${LIBUSB_PREFIX}/lib/libusb-1.0.a" ]]; then
  clang -O2 -arch arm64 -Wall -Wextra -Wno-format-truncation \
    -I"${LIBUSB_PREFIX}/include" \
    -o "${BUNDLE_DIR}/bin/harogic-usb-proxy" \
    "${BUNDLE_DIR}/src/usb-bridge/host_usb_proxy.c" \
    "${LIBUSB_PREFIX}/lib/libusb-1.0.a" \
    -framework IOKit -framework CoreFoundation -framework Security -lobjc -lpthread
else
  clang -O2 -arch arm64 -Wall -Wextra -Wno-format-truncation \
    -I"${LIBUSB_PREFIX}/include" -L"${LIBUSB_PREFIX}/lib" \
    -o "${BUNDLE_DIR}/bin/harogic-usb-proxy" \
    "${BUNDLE_DIR}/src/usb-bridge/host_usb_proxy.c" \
    -lusb-1.0 -lpthread
fi
strip -x "${BUNDLE_DIR}/bin/harogic-usb-proxy"

echo "==> Signing bin/websa-vm with Hypervisor.framework entitlement..."
codesign --force --sign "${CODESIGN_IDENTITY:--}" \
  --entitlements "${BUNDLE_DIR}/macos/entitlements.plist" \
  "${BUNDLE_DIR}/bin/websa-vm"
codesign --force --sign "${CODESIGN_IDENTITY:--}" \
  "${BUNDLE_DIR}/Harogic-WebSA" \
  "${BUNDLE_DIR}/bin/harogic-usb-proxy"

echo "==> Verifying entitlements..."
codesign -d --entitlements - "${BUNDLE_DIR}/bin/websa-vm" 2>&1 | grep -q "com.apple.security.hypervisor"

echo ""
echo "DONE! macOS Apple Silicon bundle is ready:"
echo "  ${BUNDLE_DIR}/Harogic-WebSA --check-usb"
echo "  ${BUNDLE_DIR}/Harogic-WebSA"
