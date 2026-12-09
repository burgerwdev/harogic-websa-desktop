#!/usr/bin/env python3
"""Package Harogic WebSA for Linux (x86_64 and arm64).

Backends:
  - native (default): Self-contained Linux native runtime (bwrap + private glibc +
                      vendor HTRA SDK + decoders) wrapped with the Rust Tauri v2 desktop app.
  - vm     (optional): gvx (gVisor) sandbox (zero-copy USB SHM + slimmed OCI image) wrapped with
                       the Rust Tauri v2 desktop app.

All signal recordings are persisted directly to the host storage directory
(~/Harogic-WebSA/Recordings by default, bind-mounted to /recordings).
"""

from __future__ import annotations

import argparse
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional

from build_oci import _extract_existing_oci_layer, build_oci_image
from fetch_deps import resolve_appimagetool, resolve_htra_sdk, resolve_onnxruntime, resolve_websa
from pkg_common import (
    DEFAULT_BUILD_DIR,
    DEFAULT_CACHE_DIR,
    DEFAULT_DIST_DIR,
    DEFAULT_WEBSA_REPO,
    REPO_ROOT,
    build_websa_vm,
    copy_legal_bundle,
    detect_websa_version,
    is_excluded_source_file,
    normalize_github_url,
    rewrite_frontend_source_links,
    run,
    strip_elf,
    tar_zst_directory,
    write_bundle_meta,
    write_sha256,
)

DESKTOP_TAURI = REPO_ROOT / "desktop" / "src-tauri"
BIN_NAME = "harogic-websa-desktop"


def _copy_if_exists(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)


def _ldd_collect(root: Path, binary: Path, dst_rel: str, sdk_lib: Path, onair_root: Optional[Path], installed: dict, vendor: bool = False) -> None:
    source = binary.resolve()
    dst_path = root / dst_rel
    if dst_rel not in installed:
        installed[dst_rel] = source
        _copy_if_exists(source, dst_path)

    env = dict(os.environ)
    for k in ("LD_LIBRARY_PATH", "LD_PRELOAD", "LD_AUDIT"):
        env.pop(k, None)
    if vendor:
        env["LD_LIBRARY_PATH"] = str(sdk_lib)

    res = subprocess.run(["ldd", str(source)], env=env, check=True, capture_output=True, text=True)
    for line in res.stdout.splitlines():
        if "=> not found" in line:
            raise RuntimeError(f"Unresolved library for {source}: {line.strip()}")
        m = re.match(r"\s*(/.*?)\s+\(0x", line.rsplit("=>", 1)[-1])
        if not m:
            continue
        lib_path = Path(os.path.normpath(m.group(1)))
        if onair_root and lib_path.is_relative_to(onair_root):
            target = (Path("providers/onair") / lib_path.relative_to(onair_root)).as_posix()
        elif lib_path.is_relative_to(sdk_lib):
            target = (Path("opt/htraapi/lib") / sdk_lib.name / lib_path.name).as_posix()
        elif lib_path.parent.resolve() in {Path("/usr/lib"), Path("/usr/local/lib"), Path("/lib"), Path("/lib64")}:
            target = (Path("usr/lib") / lib_path.name).as_posix()
        elif lib_path.is_relative_to("/usr/lib"):
            target = lib_path.relative_to("/").as_posix()
        else:
            target = (Path("usr/lib") / lib_path.name).as_posix()

        if target not in installed:
            installed[target] = lib_path
            _copy_if_exists(lib_path, root / target)


def assemble_native_rootfs_x86_64(
    out_rootfs: Path,
    websa_dir: Path,
    htra_sdk_dir: Path,
    github_url: str,
    decoders_dir: Optional[Path] = None,
    ort_dir: Optional[str] = None,
    build_dir: Path = DEFAULT_BUILD_DIR,
    cache_dir: Path = DEFAULT_CACHE_DIR,
) -> None:
    """Build a self-contained, slimmed Linux x86_64 native rootfs from source/local installs."""
    if out_rootfs.exists():
        shutil.rmtree(out_rootfs)
    for d in ("app", "dev", "etc", "proc", "recordings", "run/udev", "run/dbus", "state", "sys", "tmp", "usr/bin", "usr/lib"):
        (out_rootfs / d).mkdir(parents=True, exist_ok=True)
    (out_rootfs / "run/dbus/system_bus_socket").touch()
    for alias, target in (("lib", "usr/lib"), ("lib64", "usr/lib"), ("bin", "usr/bin"), ("usr/lib64", "lib")):
        (out_rootfs / alias).symlink_to(target)

    sdk_lib = (htra_sdk_dir / "lib" / "x86_64").resolve()
    decoders = (
        decoders_dir.resolve()
        if decoders_dir
        else Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share"))) / "websa" / "decoders"
    )
    onair_bin = decoders / "bin" / "onair-server"
    onair_root = onair_bin.resolve().parent.parent if onair_bin.exists() else None
    installed: dict[str, Path] = {}

    bwrap_bin = shutil.which("bwrap")
    if not bwrap_bin:
        raise FileNotFoundError("bubblewrap (bwrap) is required to build Linux native bundles")
    _ldd_collect(out_rootfs, Path(bwrap_bin), "usr/bin/bwrap", sdk_lib, onair_root, installed)

    # Locate or build websad (prefer freshly built build/linux-amd64/websad or backend target)
    websad_bin = build_dir / "linux-amd64" / "websad"
    if not websad_bin.is_file():
        websad_bin = websa_dir / "backend" / "target" / "release" / "websad"
    if not websad_bin.is_file():
        run(["cargo", "build", "--release", "--manifest-path", str(websa_dir / "backend" / "Cargo.toml"), "--bin", "websad"])
        websad_bin = websa_dir / "backend" / "target" / "release" / "websad"
    _ldd_collect(out_rootfs, websad_bin, "app/websad", sdk_lib, onair_root, installed)

    # ONNX Runtime
    ort_so = resolve_onnxruntime("linux", "x86_64", ort_dir=ort_dir, websa_dir=websa_dir, cache_dir=cache_dir)
    _ldd_collect(out_rootfs, ort_so, "app/libonnxruntime.so.1.23.2", sdk_lib, onair_root, installed)

    # HAROGIC HTRA SDK libraries + config
    if (htra_sdk_dir / "configs" / "htrausb.conf").is_file():
        _copy_if_exists(htra_sdk_dir / "configs" / "htrausb.conf", out_rootfs / "etc" / "htrausb.conf")
    for lib_name in ("libhtraapi.so.0", "libusb-1.0.so.0", "libliquid.so", "libDigitalSigDemod.so", "libmkl.so", "libiomp5.so"):
        cand = sdk_lib / lib_name
        if cand.exists():
            _ldd_collect(out_rootfs, cand, f"opt/htraapi/lib/x86_64/{lib_name}", sdk_lib, onair_root, installed, vendor=True)

    # Build san90_sdk shim against resolved HTRA SDK
    cxx = shutil.which("c++") or shutil.which("g++") or shutil.which("clang++")
    if not cxx:
        raise FileNotFoundError("C++ compiler required to build libwebsa_san90_sdk_session.so")
    htra_ver = sorted(sdk_lib.glob("libhtraapi.so.0.*"))
    htra_link = f"-l:{htra_ver[-1].name}" if htra_ver else "-lhtraapi"
    with tempfile.TemporaryDirectory(prefix="websa-shim-") as td:
        shim = Path(td) / "libwebsa_san90_sdk_session.so"
        run(
            [
                cxx,
                "-O2",
                "-std=c++17",
                "-pthread",
                "-shared",
                "-fPIC",
                f"-I{htra_sdk_dir / 'inc'}",
                str(websa_dir / "backend" / "sdk" / "san90_sdk.cpp"),
                f"-L{sdk_lib}",
                "-Wl,-rpath,/opt/htraapi/lib/x86_64",
                htra_link,
                "-o",
                str(shim),
            ]
        )
        _ldd_collect(out_rootfs, shim, "app/libwebsa_san90_sdk_session.so", sdk_lib, onair_root, installed, vendor=True)

    # System audio/SDR helper tools (prefer patched SoapySDRServer from build_dir when present)
    for tool in ("ffmpeg", "SoapySDRUtil", "SoapySDRServer"):
        if tool == "SoapySDRServer" and (build_dir / "SoapySDRServer").is_file():
            _ldd_collect(out_rootfs, build_dir / "SoapySDRServer", "usr/bin/SoapySDRServer", sdk_lib, onair_root, installed)
            continue
        p = shutil.which(tool)
        if p:
            _ldd_collect(out_rootfs, Path(p), f"usr/bin/{tool}", sdk_lib, onair_root, installed)

    # Optional SoapySDR modules (prefer patched libHarogicSupport.so from build_dir)
    soapy_mod_dir = Path("/usr/lib/SoapySDR/modules0.8")
    for mod in ("libHarogicSupport.so", "libremoteSupport.so"):
        built_mod = build_dir / "linux-amd64" / mod
        cand = built_mod if built_mod.is_file() else soapy_mod_dir / mod
        if cand.is_file():
            _ldd_collect(out_rootfs, cand, f"usr/lib/SoapySDR/modules0.8/{mod}", sdk_lib, onair_root, installed, vendor=True)

    # Decoders from DECODERS_DIR (when installed)
    if decoders.is_dir():
        for bname in ("multimon-ng", "rtl_433", "websa-rtty", "websa-gnss", "gnss-sdr", "websa-dtmb", "websa-dtmb-ffmpeg"):
            bp = decoders / "bin" / bname
            if bp.is_file():
                _ldd_collect(out_rootfs, bp, f"providers/bin/{bname}", sdk_lib, onair_root, installed)
        if onair_root and (onair_root / "bin" / "onair-server").is_file():
            _ldd_collect(out_rootfs, onair_root / "bin" / "onair-server", "providers/onair/bin/onair-server", sdk_lib, onair_root, installed)
            link = out_rootfs / "providers/bin/onair-server"
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to("../onair/bin/onair-server")
            if (onair_root / "web").is_dir():
                shutil.copytree(onair_root / "web", out_rootfs / "providers/onair/web", dirs_exist_ok=True)
            for notice_name in ("LICENSE", "LICENSE-NOTICES-BINARIES.md", "THIRD_PARTY.md"):
                nf = onair_root / notice_name
                if nf.is_file():
                    shutil.copy2(nf, out_rootfs / "providers" / "onair" / notice_name)
            for notice_dir in ("LICENSES", "licenses"):
                nd = onair_root / notice_dir
                if nd.is_dir():
                    shutil.copytree(nd, out_rootfs / "providers" / "onair" / notice_dir, dirs_exist_ok=True)

    # Frontend (rewritten to GitHub Source link, zero embedded source tarballs!)
    fe_src = websa_dir / "frontend" / "dist"
    if not (fe_src / "index.html").is_file():
        fe_src = websa_dir / "runtime" / "frontend" / "dist"
    shutil.copytree(fe_src, out_rootfs / "app" / "frontend" / "dist", dirs_exist_ok=True)
    rewrite_frontend_source_links(out_rootfs / "app" / "frontend" / "dist", github_url)

    nr_notices = websa_dir / "runtime" / "linux-x86_64" / "nr-notices"
    if nr_notices.is_dir():
        shutil.copytree(nr_notices, out_rootfs / "app" / "nr-notices", dirs_exist_ok=True)

    # Strip debug symbols and deduplicate shared libs
    for rel in ("app/websad", "providers/onair/bin/onair-server", "providers/bin/gnss-sdr"):
        strip_elf(out_rootfs / rel, shared=False)
    strip_elf(out_rootfs / "app" / "libwebsa_san90_sdk_session.so", shared=True)
    strip_elf(out_rootfs / "opt" / "htraapi" / "lib" / "x86_64" / "libhtraapi.so.0", shared=True)


def _assemble_native_rootfs_from_oci(
    oci_tar: Path,
    out_rootfs: Path,
    arch: str,
    build_dir: Path,
) -> None:
    """Derive a slimmed Linux native (bwrap) rootfs directly from the verified slim OCI image."""
    if out_rootfs.exists():
        shutil.rmtree(out_rootfs)
    out_rootfs.mkdir(parents=True, exist_ok=True)
    _extract_existing_oci_layer(oci_tar, out_rootfs)

    # Ensure native bwrap mountpoints exist
    for d in ("dev", "proc", "sys", "recordings", "state", "run/udev", "run/dbus", "tmp", "usr/bin", "usr/lib"):
        (out_rootfs / d).mkdir(parents=True, exist_ok=True)
    (out_rootfs / "run" / "dbus" / "system_bus_socket").touch()

    # Remove gvx-only entrypoint & USB RPC bridge shim (native bwrap opens host /dev/bus/usb directly)
    for gvx_only in (
        out_rootfs / "app" / "entrypoint",
        out_rootfs / "usr" / "lib" / "harogic" / "bridge" / "libusb-1.0.so.0",
    ):
        if gvx_only.is_file() or gvx_only.is_symlink():
            gvx_only.unlink()

    # Inject matching-architecture bwrap + its direct libcap dependency
    if arch == "x86_64":
        bwrap_src = shutil.which("bwrap")
        if not bwrap_src:
            raise FileNotFoundError("bubblewrap (bwrap) is required for Linux x86_64 native bundle")
        shutil.copy2(bwrap_src, out_rootfs / "usr" / "bin" / "bwrap")
        os.chmod(out_rootfs / "usr" / "bin" / "bwrap", 0o755)
        strip_elf(out_rootfs / "usr" / "bin" / "bwrap", shared=False)
        for cap_cand in (Path("/usr/lib/libcap.so.2"), Path("/lib/x86_64-linux-gnu/libcap.so.2")):
            if cap_cand.is_file():
                dst_cap = out_rootfs / "usr" / "lib" / "libcap.so.2"
                if dst_cap.exists() or dst_cap.is_symlink():
                    dst_cap.unlink()
                shutil.copy2(cap_cand.resolve(), dst_cap)
                os.chmod(dst_cap, 0o755)
                strip_elf(dst_cap, shared=True)
                break
    else:
        native_dir = build_dir / "linux-arm64" / "native"
        bwrap_src = native_dir / "bwrap"
        if not bwrap_src.is_file():
            raise FileNotFoundError(
                f"Missing arm64 bwrap binary at {bwrap_src} for Linux arm64 native packaging"
            )
        shutil.copy2(bwrap_src, out_rootfs / "usr" / "bin" / "bwrap")
        os.chmod(out_rootfs / "usr" / "bin" / "bwrap", 0o755)
        for lib in sorted(native_dir.glob("*.so*")):
            dst_l = out_rootfs / "usr" / "lib" / lib.name
            if dst_l.exists() or dst_l.is_symlink():
                dst_l.unlink()
            shutil.copy2(lib.resolve(), dst_l)
            os.chmod(dst_l, 0o755)


def ensure_linux_arm64_sysroot(cache_dir: Path) -> Path:
    """Provision and cache a Debian trixie arm64 GTK3/WebKit2GTK sysroot for cross-compiling Tauri."""
    override = os.environ.get("LINUX_ARM64_SYSROOT", "").strip()
    if override:
        p = Path(override).expanduser().resolve()
        if not p.is_dir():
            raise FileNotFoundError(f"LINUX_ARM64_SYSROOT does not exist: {p}")
        return p

    sysroot = cache_dir / "deps" / "linux-arm64-sysroot"
    stamp = sysroot / ".sysroot-ready-v1"
    if stamp.is_file() and (sysroot / "usr" / "lib" / "aarch64-linux-gnu" / "pkgconfig" / "webkit2gtk-4.1.pc").is_file():
        return sysroot

    container_cli = shutil.which("podman") or shutil.which("docker")
    if not container_cli:
        raise RuntimeError(
            "Cross-compiling Linux ARM64 Tauri requires either LINUX_ARM64_SYSROOT or podman/docker "
            "to build a cached Debian arm64 GTK3/WebKit2GTK sysroot."
        )

    print(f"Preparing cached Debian arm64 GTK3/WebKit2GTK sysroot at {sysroot}...", flush=True)
    if sysroot.exists():
        shutil.rmtree(sysroot)
    sysroot.mkdir(parents=True, exist_ok=True)

    setup_sh = r"""
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
dpkg --add-architecture arm64
apt-get update -qq
apt-get install -y -qq --no-install-recommends \
  libc6-dev:arm64 \
  libgcc-14-dev:arm64 \
  libstdc++-14-dev:arm64 \
  libglib2.0-dev:arm64 \
  libgtk-3-dev:arm64 \
  libsoup-3.0-dev:arm64 \
  libwebkit2gtk-4.1-dev:arm64 \
  libjavascriptcoregtk-4.1-dev:arm64 \
  libgdk-pixbuf-2.0-dev:arm64 \
  libpango1.0-dev:arm64 \
  libcairo2-dev:arm64 \
  libatk1.0-dev:arm64 \
  libxdo-dev:arm64 \
  pkg-config

mkdir -p /out/usr/lib /out/usr/include /out/usr/share
cp -a /usr/include/. /out/usr/include/
cp -a /usr/lib/aarch64-linux-gnu /out/usr/lib/
if [ -d /usr/lib/gcc/aarch64-linux-gnu ]; then
  mkdir -p /out/usr/lib/gcc
  cp -a /usr/lib/gcc/aarch64-linux-gnu /out/usr/lib/gcc/
fi
if [ -d /usr/share/pkgconfig ]; then
  cp -a /usr/share/pkgconfig /out/usr/share/
fi
if [ -e /out/usr/lib/aarch64-linux-gnu/ld-linux-aarch64.so.1 ]; then
  ln -sfn aarch64-linux-gnu/ld-linux-aarch64.so.1 /out/usr/lib/ld-linux-aarch64.so.1
fi
ln -sfn usr/lib /out/lib
ln -sfn usr/lib /out/lib64

# Rewrite absolute symlinks inside /out to relative paths so clang/lld --sysroot resolves them cleanly
python3 - <<'PY' || true
import os
from pathlib import Path
root = Path("/out")
for dp, dns, fns in os.walk(root):
    for name in list(dns) + list(fns):
        p = Path(dp) / name
        if p.is_symlink():
            target = os.readlink(p)
            if target.startswith("/"):
                rel = os.path.relpath(root / target.lstrip("/"), p.parent)
                p.unlink()
                p.symlink_to(rel)
PY
"""
    # Fallback pure-shell symlink fixer in case python3 is absent in debian:trixie-slim
    setup_sh += r"""
if ! command -v python3 >/dev/null 2>&1; then
  find /out -type l | while read -r link; do
    tgt="$(readlink "$link")"
    case "$tgt" in
      /*)
        # Convert /lib/... or /usr/... relative to /out
        rel_dir="$(dirname "$link")"
        new_tgt="$(realpath --relative-to="$rel_dir" -m "/out$tgt")"
        ln -sfn "$new_tgt" "$link"
        ;;
    esac
  done
fi
"""
    run(
        [
            container_cli,
            "run",
            "--rm",
            "--platform",
            "linux/amd64",
            "-v",
            f"{sysroot}:/out",
            "docker.io/library/debian:trixie-slim",
            "sh",
            "-c",
            setup_sh,
        ]
    )
    stamp.write_text("debian-trixie-arm64-v1\n", encoding="utf-8")
    return sysroot


def build_linux_tauri_binary(arch: str, skip_build: bool, cache_dir: Path = DEFAULT_CACHE_DIR) -> Path:
    rust_target = "x86_64-unknown-linux-gnu" if arch == "x86_64" else "aarch64-unknown-linux-gnu"
    host_arch = platform.machine()
    native_host = (arch == "x86_64" and host_arch in ("x86_64", "amd64")) or (
        arch == "arm64" and host_arch in ("aarch64", "arm64")
    )

    if native_host:
        bin_path = DESKTOP_TAURI / "target" / "release" / BIN_NAME
        if not (skip_build and bin_path.is_file()):
            run(["cargo", "build", "--manifest-path", str(DESKTOP_TAURI / "Cargo.toml"), "--release"])
        return bin_path

    bin_path = DESKTOP_TAURI / "target" / rust_target / "release" / BIN_NAME
    if not (skip_build and bin_path.is_file()):
        env = os.environ.copy()
        if arch == "arm64" and not env.get("PKG_CONFIG_SYSROOT_DIR") and not env.get("PKG_CONFIG_aarch64_unknown_linux_gnu"):
            sysroot = ensure_linux_arm64_sysroot(cache_dir)
            wrapper = REPO_ROOT / "scripts" / "linux-arm64-clang.sh"
            os.chmod(wrapper, 0o755)
            env["LINUX_ARM64_SYSROOT"] = str(sysroot)
            env["CARGO_TARGET_AARCH64_UNKNOWN_LINUX_GNU_LINKER"] = str(wrapper)
            env["CC_aarch64_unknown_linux_gnu"] = str(wrapper)
            env["CXX_aarch64_unknown_linux_gnu"] = str(wrapper)
            env["AR_aarch64_unknown_linux_gnu"] = shutil.which("llvm-ar") or "ar"
            env["PKG_CONFIG_ALLOW_CROSS"] = "1"
            env["PKG_CONFIG_SYSROOT_DIR"] = str(sysroot)
            env["PKG_CONFIG_LIBDIR"] = f"{sysroot}/usr/lib/aarch64-linux-gnu/pkgconfig:{sysroot}/usr/share/pkgconfig"
            env.pop("PKG_CONFIG_PATH", None)
        run(
            [
                "cargo",
                "build",
                "--manifest-path",
                str(DESKTOP_TAURI / "Cargo.toml"),
                "--release",
                "--target",
                rust_target,
            ],
            env=env,
        )
    return bin_path


def ensure_linux_vm_binaries(arch: str, build_dir: Path, rebuild: bool = False) -> tuple[Path, Path]:
    goarch = "amd64" if arch == "x86_64" else "arm64"
    if goarch == "amd64":
        vm_path = build_dir / "websa-vm"
        proxy = build_dir / "linux-amd64" / "harogic-usb-proxy"
    else:
        vm_path = build_dir / "linux-arm64" / "websa-vm"
        proxy = build_dir / "linux-arm64" / "harogic-usb-proxy"

    vm_bin = build_websa_vm(vm_path, goos="linux", goarch=goarch, rebuild=rebuild)
    env = os.environ.copy()
    env.update({"CGO_ENABLED": "0", "GOOS": "linux", "GOARCH": goarch})

    if rebuild or not proxy.is_file():
        proxy.parent.mkdir(parents=True, exist_ok=True)
        run(["go", "build", "-trimpath", "-ldflags=-s -w", "-o", str(proxy), "."], cwd=REPO_ROOT / "usb-proxy", env=env)
    return vm_bin, proxy


def _copy_tree_hardlink(src: Path, dst: Path) -> None:
    """Copy directory tree using hardlinks where possible (preserving symlinks)."""
    def copy_fn(s: str, d: str) -> None:
        try:
            os.link(s, d)
        except OSError:
            shutil.copy2(s, d)

    shutil.copytree(src, dst, symlinks=True, copy_function=copy_fn)


def build_appimage(
    stage_dir: Path,
    out_appimage: Path,
    arch: str,
    version: str,
    backend: str,
    appimagetool_bin: str,
    cache_dir: Path,
) -> Path:
    """Assemble a clean AppDir and pack a single-file portable Type-2 AppImage."""
    tool = resolve_appimagetool(appimagetool_bin or None, cache_dir=cache_dir)
    appimage_arch = "x86_64" if arch == "x86_64" else "aarch64"

    with tempfile.TemporaryDirectory(prefix="harogic-appdir-") as td:
        appdir = Path(td) / "Harogic-WebSA.AppDir"
        usr_bin = appdir / "usr" / "bin"
        usr_share = appdir / "usr" / "share" / "harogic-websa"
        usr_bin.mkdir(parents=True, exist_ok=True)
        usr_share.mkdir(parents=True, exist_ok=True)

        shutil.copy2(stage_dir / "Harogic-WebSA", usr_bin / BIN_NAME)
        os.chmod(usr_bin / BIN_NAME, 0o755)

        for item in stage_dir.iterdir():
            if item.name in ("Harogic-WebSA", "Harogic-WebSA.desktop", "icon.png", "bundle-meta.json"):
                continue
            target = usr_share / item.name
            if item.is_dir() and not item.is_symlink():
                _copy_tree_hardlink(item, target)
            elif item.is_symlink():
                target.symlink_to(os.readlink(item))
            else:
                shutil.copy2(item, target)

        write_bundle_meta(
            usr_share,
            version=version,
            os_name="linux",
            arch=arch,
            backend=backend,
            fmt="appimage",
            asset_filename=out_appimage.name,
        )

        shutil.copy2(DESKTOP_TAURI / "icons" / "128x128@2x.png", appdir / "harogic-websa.png")
        (appdir / ".DirIcon").symlink_to("harogic-websa.png")

        (appdir / "harogic-websa.desktop").write_text(
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Name=Harogic WebSA\n"
            f"Comment=HAROGIC RF Spectrum Analyzer ({backend} v{version})\n"
            f"Exec={BIN_NAME}\n"
            "Icon=harogic-websa\n"
            "Terminal=false\n"
            "Categories=Utility;\n",
            encoding="utf-8",
        )

        apprun = appdir / "AppRun"
        apprun.write_text(
            "#!/bin/sh\n"
            "set -e\n"
            'HERE="$(dirname "$(readlink -f "$0")")"\n'
            'export APPDIR="$HERE"\n'
            'export HAROGIC_BUNDLE_DIR="$HERE/usr/share/harogic-websa"\n'
            'export NO_PROXY="127.0.0.1,localhost${NO_PROXY:+,$NO_PROXY}"\n'
            'export no_proxy="127.0.0.1,localhost${no_proxy:+,$no_proxy}"\n'
            f'exec "$HERE/usr/bin/{BIN_NAME}" "$@"\n',
            encoding="utf-8",
        )
        os.chmod(apprun, 0o755)

        out_appimage.parent.mkdir(parents=True, exist_ok=True)
        if out_appimage.exists():
            out_appimage.unlink()

        env = os.environ.copy()
        env["ARCH"] = appimage_arch
        env["APPIMAGE_EXTRACT_AND_RUN"] = "1"
        cmd = [str(tool), "--no-appstream", "--comp", "zstd", str(appdir), str(out_appimage)]
        print("+", " ".join(cmd), flush=True)
        res = subprocess.run(cmd, env=env)
        if res.returncode != 0:
            # Fallback if an older system appimagetool lacks zstd support
            fallback_cmd = [str(tool), "--no-appstream", str(appdir), str(out_appimage)]
            run(fallback_cmd, env=env)

        os.chmod(out_appimage, 0o755)
        return out_appimage


def write_desktop_entry(stage_dir: Path, version: str, backend: str) -> None:
    shutil.copy2(DESKTOP_TAURI / "icons" / "128x128@2x.png", stage_dir / "icon.png")
    (stage_dir / "Harogic-WebSA.desktop").write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Harogic WebSA\n"
        f"Comment=HAROGIC RF Spectrum Analyzer ({backend} desktop edition v{version})\n"
        "Exec=./Harogic-WebSA\n"
        "Icon=./icon.png\n"
        "Terminal=false\n"
        "Categories=Utility;Science;HamRadio;\n",
        encoding="utf-8",
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Package Harogic WebSA for Linux (native or vm + Tauri).")
    parser.add_argument("--arch", default="x86_64", choices=["x86_64", "amd64", "arm64", "aarch64"])
    parser.add_argument("--backend", default=os.environ.get("LINUX_BACKEND", "native"), choices=["native", "vm"])
    parser.add_argument("--format", default=os.environ.get("LINUX_FORMAT", "all"), choices=["all", "appimage", "tar"])
    parser.add_argument("--appimagetool-bin", default=os.environ.get("APPIMAGETOOL_BIN", ""))
    parser.add_argument("--websa-dir", default=os.environ.get("WEBSA_DIR", ""))
    parser.add_argument("--websa-repo", default=os.environ.get("WEBSA_REPO", DEFAULT_WEBSA_REPO))
    parser.add_argument("--websa-ref", default=os.environ.get("WEBSA_REF", ""))
    parser.add_argument("--github-url", default=os.environ.get("WEBSA_GITHUB_URL", ""))
    parser.add_argument("--htra-sdk-dir", default=os.environ.get("HTRA_SDK_DIR", ""))
    parser.add_argument("--htra-linux-sdk-url", default=os.environ.get("HTRA_LINUX_SDK_URL", ""))
    parser.add_argument("--decoders-dir", default=os.environ.get("DECODERS_DIR", ""))
    parser.add_argument("--ort-dir", default=os.environ.get("ORT_DIR", ""))
    parser.add_argument("--rootfs-dir", default=os.environ.get("ROOTFS_DIR", ""))
    parser.add_argument("--arm64-ext4", default=os.environ.get("ARM64_EXT4", ""))
    parser.add_argument("--build-dir", default=os.environ.get("BUILD_DIR", str(DEFAULT_BUILD_DIR)))
    parser.add_argument("--dist-dir", default=os.environ.get("DIST_DIR", str(DEFAULT_DIST_DIR)))
    parser.add_argument("--cache-dir", default=os.environ.get("CACHE_DIR", str(DEFAULT_CACHE_DIR)))
    parser.add_argument("--skip-tauri-build", action="store_true")
    parser.add_argument("--rebuild-oci", action="store_true")
    args = parser.parse_args()

    arch = "x86_64" if args.arch in ("x86_64", "amd64") else "arm64"
    oci_arch = "amd64" if arch == "x86_64" else "arm64"
    build_dir = Path(args.build_dir).expanduser().resolve()
    dist_dir = Path(args.dist_dir).expanduser().resolve()
    cache_dir = Path(args.cache_dir).expanduser().resolve()

    websa_dir = resolve_websa(args.websa_dir or None, args.websa_repo or None, args.websa_ref or None, cache_dir)
    github_url = args.github_url.strip() or normalize_github_url(args.websa_repo)
    version = detect_websa_version(websa_dir=websa_dir)

    tauri_bin = build_linux_tauri_binary(arch, skip_build=args.skip_tauri_build, cache_dir=cache_dir)
    udev_rules = REPO_ROOT / "linux" / "70-websa-analyzers.rules"

    if args.backend == "native":
        bundle_name = f"Harogic-WebSA-Linux-{arch}"
        stage_dir = dist_dir / bundle_name
        if stage_dir.exists():
            shutil.rmtree(stage_dir)
        (stage_dir / "usb").mkdir(parents=True, exist_ok=True)

        shutil.copy2(tauri_bin, stage_dir / "Harogic-WebSA")
        os.chmod(stage_dir / "Harogic-WebSA", 0o755)
        if udev_rules.is_file():
            shutil.copy2(udev_rules, stage_dir / "usb" / "70-websa-analyzers.rules")
        write_desktop_entry(stage_dir, version, "native")

        # Populate self-contained native rootfs
        dst_rootfs = stage_dir / "rootfs"
        chosen_rootfs = Path(args.rootfs_dir).expanduser().resolve() if args.rootfs_dir else None
        if chosen_rootfs is not None and not chosen_rootfs.is_dir():
            raise FileNotFoundError(f"Specified --rootfs-dir does not exist: {chosen_rootfs}")

        oci_tar = build_dir / f"harogic-websa-linux-{oci_arch}.oci.tar"
        if chosen_rootfs is not None:
            print(f"Staging Linux native rootfs from {chosen_rootfs}...", flush=True)
            shutil.copytree(chosen_rootfs, dst_rootfs, symlinks=True)
            # Refresh frontend (GitHub Source link, remove embedded source tarballs) and mountpoints
            fe_src = websa_dir / "frontend" / "dist"
            if (fe_src / "index.html").is_file():
                if (dst_rootfs / "app" / "frontend" / "dist").exists():
                    shutil.rmtree(dst_rootfs / "app" / "frontend" / "dist")
                shutil.copytree(fe_src, dst_rootfs / "app" / "frontend" / "dist", symlinks=True)
            rewrite_frontend_source_links(dst_rootfs / "app" / "frontend" / "dist", github_url)
            for p in list((dst_rootfs / "providers" / "share").rglob("*")) if (dst_rootfs / "providers" / "share").is_dir() else []:
                if p.is_file() and is_excluded_source_file(p.name):
                    p.unlink()
            (dst_rootfs / "recordings").mkdir(parents=True, exist_ok=True)
            (dst_rootfs / "state").mkdir(parents=True, exist_ok=True)
            patched_websad = build_dir / f"linux-{oci_arch}" / "websad"
            if patched_websad.is_file():
                shutil.copy2(patched_websad, dst_rootfs / "app" / "websad")
                os.chmod(dst_rootfs / "app" / "websad", 0o755)
            strip_elf(dst_rootfs / "providers" / "onair" / "bin" / "onair-server", shared=False)
        elif oci_tar.is_file() and (arch == "x86_64" or (build_dir / "linux-arm64" / "native" / "bwrap").is_file()):
            print(f"Staging slim Linux {arch} native rootfs from {oci_tar}...", flush=True)
            _assemble_native_rootfs_from_oci(oci_tar, dst_rootfs, arch, build_dir)
        elif arch == "x86_64":
            htra_sdk = resolve_htra_sdk(
                "linux",
                sdk_dir=args.htra_sdk_dir or None,
                sdk_url=args.htra_linux_sdk_url or None,
                cache_dir=cache_dir,
            )
            assemble_native_rootfs_x86_64(
                out_rootfs=dst_rootfs,
                websa_dir=websa_dir,
                htra_sdk_dir=htra_sdk,
                github_url=github_url,
                decoders_dir=Path(args.decoders_dir).expanduser() if args.decoders_dir else None,
                ort_dir=args.ort_dir or None,
                build_dir=build_dir,
                cache_dir=cache_dir,
            )
        else:
            raise FileNotFoundError(
                "Linux arm64 native packaging requires --rootfs-dir or running on an arm64 Linux host. "
                "Alternatively, build with: make linux-arm64 LINUX_BACKEND=vm"
            )

        copy_legal_bundle(stage_dir)
        (stage_dir / "README.txt").write_text(
            f"Harogic WebSA v{version} - Linux {arch} (Native + Tauri Desktop)\n"
            "================================================================\n\n"
            "Self-Contained Native Linux Desktop Application\n"
            "  - Runs directly on the host Linux kernel (no VM overhead) with a modern Tauri desktop UI.\n"
            "  - Signal recordings and presets are persisted directly on your host at:\n"
            "      ~/Harogic-WebSA/Recordings  (override with --recordings-dir or WEBSA_RECORDING_DIR)\n"
            f"  - Source repository: {github_url}\n\n"
            "Quick Start:\n"
            "  1. (One-time USB rule) sudo install -m 0644 usb/70-websa-analyzers.rules /etc/udev/rules.d/ && sudo udevadm control --reload-rules && sudo udevadm trigger\n"
            "  2. Double-click ./Harogic-WebSA (or run ./Harogic-WebSA --fake without hardware)\n",
            encoding="utf-8",
        )
    else:
        bundle_name = f"Harogic-WebSA-Linux-{arch}-vm"
        stage_dir = dist_dir / bundle_name
        if stage_dir.exists():
            shutil.rmtree(stage_dir)
        for sub in ("bin", "image", "usb"):
            (stage_dir / sub).mkdir(parents=True, exist_ok=True)

        vm_src, proxy_src = ensure_linux_vm_binaries(arch, build_dir)
        oci_tar = build_dir / f"harogic-websa-linux-{oci_arch}.oci.tar"
        if args.rebuild_oci or not oci_tar.is_file():
            build_oci_image(
                arch=oci_arch,
                out_tar=oci_tar,
                websa_dir=websa_dir,
                github_url=github_url,
                build_dir=build_dir,
                rootfs_dir=Path(args.rootfs_dir).expanduser().resolve() if args.rootfs_dir else None,
                arm64_ext4=Path(args.arm64_ext4).expanduser().resolve() if args.arm64_ext4 else None,
                htra_sdk_dir=Path(args.htra_sdk_dir).expanduser().resolve() if args.htra_sdk_dir else None,
                cache_dir=cache_dir,
            )

        shutil.copy2(tauri_bin, stage_dir / "Harogic-WebSA")
        shutil.copy2(vm_src, stage_dir / "bin" / "websa-vm")
        shutil.copy2(proxy_src, stage_dir / "bin" / "harogic-usb-proxy")
        shutil.copy2(oci_tar, stage_dir / "image" / f"harogic-websa-linux-{oci_arch}.oci.tar")
        if udev_rules.is_file():
            shutil.copy2(udev_rules, stage_dir / "usb" / "70-websa-analyzers.rules")
        for exe in (stage_dir / "Harogic-WebSA", stage_dir / "bin" / "websa-vm", stage_dir / "bin" / "harogic-usb-proxy"):
            os.chmod(exe, 0o755)
        write_desktop_entry(stage_dir, version, "vm")
        copy_legal_bundle(stage_dir)

        (stage_dir / "README.txt").write_text(
            f"Harogic WebSA v{version} - Linux {arch} (gvx Zero-Copy SHM + Tauri Desktop)\n"
            "===============================================================================\n\n"
            "Sandboxed gvx (gVisor) Zero-Copy SHM Desktop Application\n"
            "  - Signal recordings and presets are bind-mounted directly to your host at:\n"
            "      ~/Harogic-WebSA/Recordings  (override with --recordings-dir or WEBSA_RECORDING_DIR)\n"
            f"  - Source repository: {github_url}\n\n"
            "Quick Start:\n"
            "  1. (One-time USB rule) sudo install -m 0644 usb/70-websa-analyzers.rules /etc/udev/rules.d/ && sudo udevadm control --reload-rules && sudo udevadm trigger\n"
            "  2. Double-click ./Harogic-WebSA (or run ./Harogic-WebSA --fake without hardware)\n",
            encoding="utf-8",
        )

    outputs = []
    if args.format in ("all", "tar"):
        out_arc = dist_dir / f"{bundle_name}.tar.zst"
        write_bundle_meta(
            stage_dir,
            version=version,
            os_name="linux",
            arch=arch,
            backend=args.backend,
            fmt="tar",
            asset_filename=out_arc.name,
        )
        tar_zst_directory(stage_dir, out_arc, level=19)
        digest = write_sha256(out_arc)
        outputs.append(("Archive", out_arc, digest))

    if args.format in ("all", "appimage"):
        out_appimage = dist_dir / f"{bundle_name}.AppImage"
        build_appimage(
            stage_dir=stage_dir,
            out_appimage=out_appimage,
            arch=arch,
            version=version,
            backend=args.backend,
            appimagetool_bin=args.appimagetool_bin,
            cache_dir=cache_dir,
        )
        digest = write_sha256(out_appimage)
        outputs.append(("AppImage", out_appimage, digest))

    print(f"\nDONE! Built Linux {arch} ({args.backend} + Tauri) release:")
    print(f"  Dir:      {stage_dir}")
    for label, path, digest in outputs:
        sz_mib = path.stat().st_size / 1048576
        print(f"  {label:8s}: {path} ({sz_mib:.1f} MiB)")
        print(f"  SHA256  : {digest}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
