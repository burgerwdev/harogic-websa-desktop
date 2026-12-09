#!/usr/bin/env python3
"""Package Harogic WebSA for Windows (amd64 and arm64).

Backends:
  - vm     (default):  WHPX gvx (gVisor) sandbox (websa-vm.exe + harogic-usb-proxy.exe + libusb-1.0.dll +
                       slimmed Linux OCI image) + Tauri v2 WebView2 desktop app.
  - native (optional): Native Windows websad.exe + Windows HAROGIC HTRA SDK DLLs +
                       Rust Tauri v2 WebView2 desktop app.

Signal recordings are persisted directly to the Windows host directory
(%USERPROFILE%\\Harogic-WebSA\\Recordings by default, mapped to /recordings in vm mode).
"""

from __future__ import annotations

import argparse
import os
import platform
import shutil
import sys
from pathlib import Path
from typing import Optional

from build_oci import build_oci_image
from fetch_deps import (
    resolve_cargo_xwin,
    resolve_htra_sdk,
    resolve_libusb,
    resolve_onnxruntime,
    resolve_websa,
)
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
    rewrite_frontend_source_links,
    run,
    write_bundle_meta,
    write_sha256,
    zip_directory,
)

DESKTOP_TAURI = REPO_ROOT / "desktop" / "src-tauri"
BIN_NAME = "harogic-websa-desktop.exe"


def _windows_rust_target(arch: str) -> str:
    if arch == "arm64":
        return "aarch64-pc-windows-msvc"
    return "x86_64-pc-windows-msvc"


def build_windows_tauri(arch: str, cache_dir: Path, skip_build: bool) -> Path:
    target = _windows_rust_target(arch)
    bin_path = DESKTOP_TAURI / "target" / target / "release" / BIN_NAME
    if skip_build and bin_path.is_file():
        return bin_path

    if platform.system() == "Windows":
        run(
            [
                "cargo",
                "build",
                "--manifest-path",
                str(DESKTOP_TAURI / "Cargo.toml"),
                "--release",
                "--target",
                target,
            ]
        )
    else:
        # Cross-compile Windows MSVC Tauri GUI binary from Linux/macOS using cargo-xwin + lld-link.
        cargo_xwin = resolve_cargo_xwin(cache_dir=cache_dir)
        env = os.environ.copy()
        env["XWIN_CACHE_DIR"] = str((cache_dir / "xwin").resolve())
        env["XWIN_ACCEPT_LICENSE"] = "yes"
        # Ensure llvm-rc is discoverable for embedding the Windows .ico icon & manifest
        if shutil.which("llvm-rc") and "RC" not in env:
            env["RC"] = shutil.which("llvm-rc")  # type: ignore[assignment]
        # Suppress harmless lld-link LNK4099 warnings for Microsoft CRT .lib files shipped without .pdb
        rustflags_key = f"CARGO_TARGET_{target.upper().replace('-', '_')}_RUSTFLAGS"
        existing_rf = env.get(rustflags_key, "").strip()
        if "/ignore:4099" not in existing_rf:
            env[rustflags_key] = f"{existing_rf} -C link-arg=/ignore:4099".strip()
        run(
            [
                str(cargo_xwin),
                "xwin",
                "build",
                "--manifest-path",
                str(DESKTOP_TAURI / "Cargo.toml"),
                "--release",
                "--target",
                target,
            ],
            env=env,
        )

    if not bin_path.is_file():
        raise FileNotFoundError(f"Expected compiled Windows Tauri GUI binary at {bin_path}")
    return bin_path


def ensure_windows_go_binaries(arch: str, build_dir: Path, rebuild: bool = False) -> tuple[Path, Path]:
    out_dir = build_dir / f"windows-{arch}"
    out_dir.mkdir(parents=True, exist_ok=True)
    vm_bin = build_websa_vm(out_dir / "websa-vm.exe", goos="windows", goarch=arch, rebuild=rebuild)
    proxy = out_dir / "harogic-usb-proxy.exe"

    env = os.environ.copy()
    env.update({"CGO_ENABLED": "0", "GOOS": "windows", "GOARCH": arch})

    if rebuild or not proxy.is_file():
        run(["go", "build", "-trimpath", "-ldflags=-s -w", "-o", str(proxy), "."], cwd=REPO_ROOT / "usb-proxy", env=env)
    return vm_bin, proxy


def main() -> None:
    parser = argparse.ArgumentParser(description="Package Harogic WebSA for Windows (vm or native + Tauri).")
    parser.add_argument("--arch", default="amd64", choices=["amd64", "x86_64", "arm64", "aarch64"])
    parser.add_argument("--backend", default=os.environ.get("WIN_BACKEND", "vm"), choices=["vm", "native"])
    parser.add_argument("--websa-dir", default=os.environ.get("WEBSA_DIR", ""))
    parser.add_argument("--websa-repo", default=os.environ.get("WEBSA_REPO", DEFAULT_WEBSA_REPO))
    parser.add_argument("--websa-ref", default=os.environ.get("WEBSA_REF", ""))
    parser.add_argument("--github-url", default=os.environ.get("WEBSA_GITHUB_URL", ""))
    parser.add_argument("--htra-windows-sdk-dir", default=os.environ.get("HTRA_WINDOWS_SDK_DIR", ""))
    parser.add_argument("--htra-windows-sdk-url", default=os.environ.get("HTRA_WINDOWS_SDK_URL", ""))
    parser.add_argument("--windows-websad-bin", default=os.environ.get("WINDOWS_WEBSAD_BIN", ""))
    parser.add_argument("--libusb-dir", default=os.environ.get("LIBUSB_DIR", ""))
    parser.add_argument("--ort-dir", default=os.environ.get("ORT_DIR", ""))
    parser.add_argument("--build-dir", default=os.environ.get("BUILD_DIR", str(DEFAULT_BUILD_DIR)))
    parser.add_argument("--dist-dir", default=os.environ.get("DIST_DIR", str(DEFAULT_DIST_DIR)))
    parser.add_argument("--cache-dir", default=os.environ.get("CACHE_DIR", str(DEFAULT_CACHE_DIR)))
    parser.add_argument("--skip-tauri-build", action="store_true")
    parser.add_argument("--rebuild-oci", action="store_true")
    args = parser.parse_args()

    arch = "amd64" if args.arch in ("amd64", "x86_64") else "arm64"
    build_dir = Path(args.build_dir).expanduser().resolve()
    dist_dir = Path(args.dist_dir).expanduser().resolve()
    cache_dir = Path(args.cache_dir).expanduser().resolve()

    websa_dir = resolve_websa(args.websa_dir or None, args.websa_repo or None, args.websa_ref or None, cache_dir)
    github_url = args.github_url.strip() or normalize_github_url(args.websa_repo)
    version = detect_websa_version(websa_dir=websa_dir)

    if args.backend == "native":
        # Fetch Windows vendor HTRA SDK (local path or auto-download from harogic.com)
        win_sdk = resolve_htra_sdk(
            "windows",
            sdk_dir=args.htra_windows_sdk_dir or None,
            sdk_url=args.htra_windows_sdk_url or None,
            cache_dir=cache_dir,
        )
        print(f"Resolved Windows HAROGIC HTRA SDK: {win_sdk}", flush=True)

        websad_exe = Path(args.windows_websad_bin).expanduser().resolve() if args.windows_websad_bin else None
        if websad_exe is None:
            cand = websa_dir / "backend" / "target" / _windows_rust_target(arch) / "release" / "websad.exe"
            if cand.is_file():
                websad_exe = cand

        if websad_exe is None or not websad_exe.is_file():
            raise RuntimeError(
                "Windows native websad.exe not found.\n"
                "Note: Upstream harogic-websa's backend/src currently uses Linux-specific syscalls "
                "(std::os::unix::*, libc::prctl, sched_setaffinity) and cannot compile natively for Windows yet.\n"
                "Options:\n"
                "  1. Build Windows using the WHPX gvx sandbox backend (works today with full 60/60 decoders):\n"
                f"       make windows-{arch} WIN_BACKEND=vm\n"
                "  2. Or provide a Windows-ported websad.exe via:\n"
                f"       make windows-{arch} WINDOWS_WEBSAD_BIN=/path/to/websad.exe"
            )

        tauri_exe = build_windows_tauri(arch, cache_dir=cache_dir, skip_build=args.skip_tauri_build)

        bundle_name = f"Harogic-WebSA-Windows-{arch}"
        stage_dir = dist_dir / bundle_name
        if stage_dir.exists():
            shutil.rmtree(stage_dir)
        for sub in ("bin", "sdk", "frontend"):
            (stage_dir / sub).mkdir(parents=True, exist_ok=True)

        shutil.copy2(tauri_exe, stage_dir / "Harogic-WebSA.exe")
        shutil.copy2(websad_exe, stage_dir / "bin" / "websad.exe")

        ort_dll = resolve_onnxruntime("windows", arch, ort_dir=args.ort_dir or None, cache_dir=cache_dir)
        shutil.copy2(ort_dll, stage_dir / "bin" / "onnxruntime.dll")

        # Select architecture-specific DLL directory (SA_Windows_API/x64/htra_api) so x86 never overwrites x64.
        sdk_arch_dir = win_sdk
        for cand in (
            win_sdk / "SA_Windows_API" / "x64" / "htra_api",
            win_sdk / "x64" / "htra_api",
            win_sdk / "x64",
        ):
            if cand.is_dir():
                sdk_arch_dir = cand
                break
        for dll in sdk_arch_dir.glob("*.dll"):
            shutil.copy2(dll, stage_dir / "sdk" / dll.name)
        if (sdk_arch_dir / "CalFile").is_dir():
            shutil.copytree(sdk_arch_dir / "CalFile", stage_dir / "sdk" / "CalFile", dirs_exist_ok=True)

        fe_src = websa_dir / "frontend" / "dist"
        if not (fe_src / "index.html").is_file():
            fe_src = websa_dir / "runtime" / "frontend" / "dist"
        shutil.copytree(fe_src, stage_dir / "frontend" / "dist", dirs_exist_ok=True)
        rewrite_frontend_source_links(stage_dir / "frontend" / "dist", github_url)

        copy_legal_bundle(stage_dir)
        (stage_dir / "README.txt").write_text(
            f"Harogic WebSA v{version} - Windows {arch} (Native + Tauri Desktop)\n"
            "==================================================================\n\n"
            "Native Windows Desktop Application\n"
            "  - Double-click Harogic-WebSA.exe to launch.\n"
            "  - Signal recordings and presets are saved directly to:\n"
            "      %USERPROFILE%\\Harogic-WebSA\\Recordings\n"
            f"  - Source repository: {github_url}\n",
            encoding="utf-8",
        )
    else:
        bundle_name = f"Harogic-WebSA-Windows-{arch}"
        stage_dir = dist_dir / bundle_name
        if stage_dir.exists():
            shutil.rmtree(stage_dir)
        for sub in ("bin", "image"):
            (stage_dir / sub).mkdir(parents=True, exist_ok=True)

        vm_exe, proxy_exe = ensure_windows_go_binaries(arch, build_dir)
        libusb_dll = resolve_libusb(f"windows-{arch}", args.libusb_dir or None, cache_dir=cache_dir)

        oci_tar = build_dir / f"harogic-websa-linux-{arch}.oci.tar"
        if args.rebuild_oci or not oci_tar.is_file():
            build_oci_image(
                arch=arch,
                out_tar=oci_tar,
                websa_dir=websa_dir,
                github_url=github_url,
                build_dir=build_dir,
                cache_dir=cache_dir,
            )

        tauri_exe = build_windows_tauri(arch, cache_dir=cache_dir, skip_build=args.skip_tauri_build)
        shutil.copy2(tauri_exe, stage_dir / "Harogic-WebSA.exe")
        launcher_note = "Rust Tauri v2 WebView2 Desktop App (modern RF splash screen, zero console window)"

        shutil.copy2(vm_exe, stage_dir / "bin" / "websa-vm.exe")
        shutil.copy2(proxy_exe, stage_dir / "bin" / "harogic-usb-proxy.exe")
        shutil.copy2(libusb_dll, stage_dir / "bin" / "libusb-1.0.dll")
        shutil.copy2(oci_tar, stage_dir / "image" / f"harogic-websa-linux-{arch}.oci.tar")
        copy_legal_bundle(stage_dir)

        (stage_dir / "README.txt").write_text(
            f"Harogic WebSA v{version} - Windows {arch} (WHPX gvx Edition)\n"
            "================================================================\n\n"
            f"Launcher: {launcher_note}\n"
            "  - Includes websa-vm.exe, harogic-usb-proxy.exe, official libusb-1.0.dll, and slimmed OCI image.\n"
            "  - Signal recordings and presets are bind-mounted directly to your Windows host at:\n"
            "      %USERPROFILE%\\Harogic-WebSA\\Recordings\n"
            f"  - Source repository: {github_url}\n\n"
            "Quick Start:\n"
            "  1. Enable Windows Hypervisor Platform (WHPX) in Windows Features.\n"
            "  2. Connect HAROGIC SAN-90 (bind to WinUSB via Zadig once if libusb reports an access error).\n"
            "  3. Double-click Harogic-WebSA.exe.\n",
            encoding="utf-8",
        )

    out_zip = dist_dir / f"{bundle_name}.zip"
    write_bundle_meta(
        stage_dir,
        version=version,
        os_name="windows",
        arch=arch,
        backend=args.backend,
        fmt="zip",
        asset_filename=out_zip.name,
    )
    zip_directory(stage_dir, out_zip, include_root=True)
    digest = write_sha256(out_zip)

    sz_mib = out_zip.stat().st_size / 1048576
    print(f"\nDONE! Built Windows {arch} ({args.backend}) release:")
    print(f"  Dir:    {stage_dir}")
    print(f"  Zip:    {out_zip} ({sz_mib:.1f} MiB)")
    print(f"  SHA256: {digest}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
