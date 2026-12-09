#!/usr/bin/env python3
"""Build, assemble, ad-hoc sign, and archive Harogic WebSA for macOS Apple Silicon (arm64).

Architecture: Apple Hypervisor.framework gvx (gVisor) sandbox (zero-copy USB SHM) + Rust Tauri v2 Desktop App.
Works both natively on Apple Silicon macOS and via cross-compilation on Linux using
clang + ld64.lld + MacOSX15.5.sdk + rcodesign (auto-fetched if not present).
"""

from __future__ import annotations

import argparse
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

from build_oci import build_oci_image
from fetch_deps import resolve_libusb, resolve_macos_cross, resolve_websa
from pkg_common import (
    DEFAULT_BUILD_DIR,
    DEFAULT_CACHE_DIR,
    DEFAULT_DIST_DIR,
    DEFAULT_WEBSA_REPO,
    REPO_ROOT,
    build_websa_vm,
    copy_legal_bundle,
    detect_websa_version,
    normalize_github_url,
    run,
    write_bundle_meta,
    write_sha256,
    zip_directory,
)

DESKTOP_TAURI = REPO_ROOT / "desktop" / "src-tauri"
APP_NAME = "Harogic WebSA"
APP_BUNDLE = f"{APP_NAME}.app"
BIN_NAME = "harogic-websa-desktop"
BUNDLE_ID = "com.harogic.websa"


def render_info_plist(version: str) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleDevelopmentRegion</key>
    <string>en</string>
    <key>CFBundleDisplayName</key>
    <string>{APP_NAME}</string>
    <key>CFBundleExecutable</key>
    <string>{BIN_NAME}</string>
    <key>CFBundleIconFile</key>
    <string>icon.icns</string>
    <key>CFBundleIdentifier</key>
    <string>{BUNDLE_ID}</string>
    <key>CFBundleInfoDictionaryVersion</key>
    <string>6.0</string>
    <key>CFBundleName</key>
    <string>{APP_NAME}</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleShortVersionString</key>
    <string>{version}</string>
    <key>CFBundleVersion</key>
    <string>{version}</string>
    <key>LSApplicationCategoryType</key>
    <string>public.app-category.utilities</string>
    <key>LSMinimumSystemVersion</key>
    <string>13.0</string>
    <key>NSHighResolutionCapable</key>
    <true/>
    <key>NSSupportsAutomaticGraphicsSwitching</key>
    <true/>
    <key>NSAppTransportSecurity</key>
    <dict>
        <key>NSAllowsLocalNetworking</key>
        <true/>
    </dict>
</dict>
</plist>
"""


def ensure_darwin_go_binaries(build_dir: Path, rebuild: bool = False) -> tuple[Path, Path]:
    out_dir = build_dir / "darwin-arm64"
    out_dir.mkdir(parents=True, exist_ok=True)
    vm_runner = build_websa_vm(out_dir / "websa-vm", goos="darwin", goarch="arm64", rebuild=rebuild)
    proxy = out_dir / "harogic-usb-proxy"

    env = os.environ.copy()
    env.update({"CGO_ENABLED": "0", "GOOS": "darwin", "GOARCH": "arm64"})

    if rebuild or not proxy.is_file():
        run(
            ["go", "build", "-trimpath", "-ldflags=-s -w", "-o", str(proxy), "."],
            cwd=REPO_ROOT / "usb-proxy",
            env=env,
        )
    return vm_runner, proxy


def build_tauri_binary(cache_dir: Path, macos_sdk: str, skip_build: bool) -> Path:
    bin_path = DESKTOP_TAURI / "target" / "aarch64-apple-darwin" / "release" / BIN_NAME
    if skip_build and bin_path.is_file():
        return bin_path

    env = os.environ.copy()
    env.setdefault("MACOSX_DEPLOYMENT_TARGET", "13.0")

    if platform.system() == "Linux":
        sdk, _ = resolve_macos_cross(macos_sdk_path=macos_sdk or None, cache_dir=cache_dir)
        wrapper = REPO_ROOT / "scripts" / "macos-arm64-clang.sh"
        env["MACOS_SDK_PATH"] = str(sdk)
        env["SDKROOT"] = str(sdk)
        env["CARGO_TARGET_AARCH64_APPLE_DARWIN_LINKER"] = str(wrapper)
        env["CC_aarch64_apple_darwin"] = str(wrapper)
        env["CXX_aarch64_apple_darwin"] = str(wrapper)
        env["AR_aarch64_apple_darwin"] = shutil.which("llvm-ar") or "ar"
        env["CFLAGS_aarch64_apple_darwin"] = f"--target=arm64-apple-macos13.0 -isysroot {sdk}"

    run(
        [
            "cargo",
            "build",
            "--manifest-path",
            str(DESKTOP_TAURI / "Cargo.toml"),
            "--release",
            "--target",
            "aarch64-apple-darwin",
        ],
        env=env,
    )
    if not bin_path.is_file():
        raise FileNotFoundError(f"Expected compiled macOS binary at {bin_path}")
    return bin_path


def sign_app_bundle(app_dir: Path, entitlements: Path, cache_dir: Path, rcodesign_bin: str) -> None:
    if platform.system() == "Darwin":
        identity = os.environ.get("CODESIGN_IDENTITY", "-")
        res_bin = app_dir / "Contents" / "Resources" / "bin"
        run(["codesign", "--force", "--sign", identity, str(res_bin / "libusb-1.0.0.dylib")])
        run(["codesign", "--force", "--sign", identity, str(res_bin / "harogic-usb-proxy")])
        run(
            [
                "codesign",
                "--force",
                "--sign",
                identity,
                "--entitlements",
                str(entitlements),
                str(res_bin / "websa-vm"),
            ]
        )
        run(["codesign", "--force", "--sign", identity, str(app_dir)])
        out = subprocess.check_output(
            ["codesign", "-d", "--entitlements", "-", str(res_bin / "websa-vm")],
            stderr=subprocess.STDOUT,
            text=True,
        )
        if "com.apple.security.hypervisor" not in out:
            raise RuntimeError("Verification failed: websa-vm missing hypervisor entitlement")
        return

    _, rc = resolve_macos_cross(rcodesign_bin=rcodesign_bin or None, cache_dir=cache_dir)
    run(
        [
            str(rc),
            "sign",
            "--entitlements-xml-file",
            f"Contents/Resources/bin/websa-vm:{entitlements}",
            str(app_dir),
        ]
    )
    info_vm = subprocess.check_output(
        [str(rc), "print-signature-info", str(app_dir / "Contents" / "Resources" / "bin" / "websa-vm")],
        text=True,
    )
    if "com.apple.security.hypervisor" not in info_vm:
        raise RuntimeError("Verification failed: websa-vm lacks com.apple.security.hypervisor")
    info_main = subprocess.check_output(
        [str(rc), "print-signature-info", str(app_dir / "Contents" / "MacOS" / BIN_NAME)],
        text=True,
    )
    if "code_directory" not in info_main:
        raise RuntimeError("Verification failed: main Mach-O executable missing code signature")
    print("Verified ad-hoc Apple Silicon signatures + com.apple.security.hypervisor on websa-vm.", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Package Harogic WebSA macOS Apple Silicon (HVF gvx + Tauri).")
    parser.add_argument("--websa-dir", default=os.environ.get("WEBSA_DIR", ""))
    parser.add_argument("--websa-repo", default=os.environ.get("WEBSA_REPO", DEFAULT_WEBSA_REPO))
    parser.add_argument("--websa-ref", default=os.environ.get("WEBSA_REF", ""))
    parser.add_argument("--github-url", default=os.environ.get("WEBSA_GITHUB_URL", ""))
    parser.add_argument("--htra-sdk-dir", default=os.environ.get("HTRA_SDK_DIR", ""))
    parser.add_argument("--libusb-dir", default=os.environ.get("LIBUSB_DIR", ""))
    parser.add_argument("--arm64-ext4", default=os.environ.get("ARM64_EXT4", ""))
    parser.add_argument("--macos-sdk-path", default=os.environ.get("MACOS_SDK_PATH", ""))
    parser.add_argument("--rcodesign-bin", default=os.environ.get("APPLE_CODESIGN_TOOL", ""))
    parser.add_argument("--build-dir", default=os.environ.get("BUILD_DIR", str(DEFAULT_BUILD_DIR)))
    parser.add_argument("--dist-dir", default=os.environ.get("DIST_DIR", str(DEFAULT_DIST_DIR)))
    parser.add_argument("--cache-dir", default=os.environ.get("CACHE_DIR", str(DEFAULT_CACHE_DIR)))
    parser.add_argument("--skip-tauri-build", action="store_true")
    parser.add_argument("--rebuild-oci", action="store_true")
    parser.add_argument("--rebuild-go", action="store_true")
    args = parser.parse_args()

    build_dir = Path(args.build_dir).expanduser().resolve()
    dist_dir = Path(args.dist_dir).expanduser().resolve()
    cache_dir = Path(args.cache_dir).expanduser().resolve()

    websa_dir = resolve_websa(
        args.websa_dir or None,
        args.websa_repo or None,
        args.websa_ref or None,
        cache_dir,
    )
    github_url = args.github_url.strip() or normalize_github_url(args.websa_repo)
    version = detect_websa_version(websa_dir=websa_dir)

    vm_src, proxy_src = ensure_darwin_go_binaries(build_dir, rebuild=args.rebuild_go)
    libusb_src = resolve_libusb("darwin-arm64", args.libusb_dir or None, cache_dir=cache_dir)

    oci_tar = build_dir / "harogic-websa-linux-arm64.oci.tar"
    if args.rebuild_oci or not oci_tar.is_file():
        build_oci_image(
            arch="arm64",
            out_tar=oci_tar,
            websa_dir=websa_dir,
            github_url=github_url,
            build_dir=build_dir,
            arm64_ext4=Path(args.arm64_ext4).expanduser().resolve() if args.arm64_ext4 else None,
            htra_sdk_dir=Path(args.htra_sdk_dir).expanduser().resolve() if args.htra_sdk_dir else None,
            cache_dir=cache_dir,
        )

    tauri_bin = build_tauri_binary(cache_dir, args.macos_sdk_path, skip_build=args.skip_tauri_build)
    entitlements_src = REPO_ROOT / "macos" / "entitlements.plist"
    icns_src = DESKTOP_TAURI / "icons" / "icon.icns"

    stage_dir = dist_dir / "Harogic-WebSA-macOS-arm64"
    if stage_dir.exists():
        shutil.rmtree(stage_dir)

    app_dir = stage_dir / APP_BUNDLE
    contents = app_dir / "Contents"
    macos_dir = contents / "MacOS"
    res_dir = contents / "Resources"
    res_bin = res_dir / "bin"
    res_image = res_dir / "image"
    res_macos = res_dir / "macos"

    for d in (macos_dir, res_bin, res_image, res_macos):
        d.mkdir(parents=True, exist_ok=True)

    (contents / "Info.plist").write_text(render_info_plist(version), encoding="utf-8")
    (contents / "PkgInfo").write_text("APPL????", encoding="ascii")

    shutil.copy2(tauri_bin, macos_dir / BIN_NAME)
    shutil.copy2(icns_src, res_dir / "icon.icns")
    shutil.copy2(vm_src, res_bin / "websa-vm")
    shutil.copy2(proxy_src, res_bin / "harogic-usb-proxy")
    shutil.copy2(libusb_src, res_bin / "libusb-1.0.0.dylib")
    shutil.copy2(oci_tar, res_image / "harogic-websa-linux-arm64.oci.tar")
    shutil.copy2(entitlements_src, res_macos / "entitlements.plist")
    copy_legal_bundle(res_dir / "licenses")
    write_bundle_meta(
        res_dir,
        version=version,
        os_name="darwin",
        arch="arm64",
        backend="vm",
        fmt="app",
        asset_filename="Harogic-WebSA-macOS-arm64.zip",
    )

    for exe in (
        macos_dir / BIN_NAME,
        res_bin / "websa-vm",
        res_bin / "harogic-usb-proxy",
        res_bin / "libusb-1.0.0.dylib",
    ):
        os.chmod(exe, 0o755)

    sign_app_bundle(app_dir, entitlements_src, cache_dir, args.rcodesign_bin)
    copy_legal_bundle(stage_dir)

    (stage_dir / "README.txt").write_text(
        f"Harogic WebSA v{version} - macOS Apple Silicon (HVF gvx + Tauri)\n"
        "===================================================================\n\n"
        "Zero-Dependency Desktop Application (Rust Tauri + HVF gvx / gVisor + Zero-Copy USB SHM)\n"
        "  - Double-click \"Harogic WebSA.app\" (or drag it into /Applications).\n"
        "  - No Terminal window, no .command script, no Docker Desktop, no Homebrew required.\n"
        "  - Signal recordings and presets are persisted directly on your Mac at:\n"
        "      ~/Harogic-WebSA/Recordings  (override with --recordings-dir or WEBSA_RECORDING_DIR)\n"
        "  - Use Workspace -> Open Recordings Folder in the menu bar to inspect recorded files.\n"
        "  - Use Cmd+O (Workspace -> Open in System Browser) anytime to open in Safari/Chrome.\n"
        f"  - Source repository: {github_url}\n\n"
        "First Launch Note (Gatekeeper for ad-hoc signed builds):\n"
        "  If macOS reports the downloaded app is damaged or from an unidentified developer,\n"
        "  clear the download quarantine attribute once in Terminal:\n"
        "      xattr -dr com.apple.quarantine \"Harogic WebSA.app\"\n",
        encoding="utf-8",
    )

    out_zip = dist_dir / "Harogic-WebSA-macOS-arm64.zip"
    zip_directory(stage_dir, out_zip, include_root=False)
    digest = write_sha256(out_zip)

    sz_mib = out_zip.stat().st_size / 1048576
    print(f"\nDONE! Built macOS Apple Silicon (HVF gvx + Tauri) release:")
    print(f"  App:    {app_dir}")
    print(f"  Zip:    {out_zip} ({sz_mib:.1f} MiB)")
    print(f"  SHA256: {digest}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
