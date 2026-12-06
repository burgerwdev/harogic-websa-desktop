#!/usr/bin/env python3
"""Build minimal, slimmed distroless linux/{amd64,arm64} OCI images for the MicroVM runtime.

Features:
  - Zero hardcoded machine paths (auto-resolves harogic-websa and vendor HTRA SDK)
  - Excludes bundled source archives (websa-source-*.tar.gz, ffmpeg.tar.xz, onair-source.tar.gz)
  - Rewrites frontend 'Source' links to the configured GitHub repository URL
  - Includes /state and /recordings mountpoints for host-persisted recordings
  - Strips debug info from ELF binaries and deduplicates shared libraries
  - Uses zstd -19 compression for minimal bundle size
"""

from __future__ import annotations

import argparse
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Optional

from fetch_deps import resolve_htra_sdk, resolve_onnxruntime, resolve_websa
from pkg_common import (
    DEFAULT_BUILD_DIR,
    DEFAULT_CACHE_DIR,
    DEFAULT_WEBSA_REPO,
    REPO_ROOT,
    HashingWriter,
    copy_legal_bundle,
    is_excluded_source_file,
    normalize_github_url,
    rewrite_frontend_source_links,
    run,
    strip_elf,
    write_dual_oci_tar,
)


def _ensure_frontend_dist(websa_dir: Path) -> Path:
    """Locate or build frontend/dist from harogic-websa without mutating source."""
    for cand in (websa_dir / "frontend" / "dist", websa_dir / "runtime" / "frontend" / "dist"):
        if (cand / "index.html").is_file():
            return cand
    if (websa_dir / "frontend" / "package.json").is_file() and shutil.which("npm"):
        run(["npm", "ci"], cwd=websa_dir / "frontend")
        run(["npm", "run", "build"], cwd=websa_dir / "frontend")
        if (websa_dir / "frontend" / "dist" / "index.html").is_file():
            return websa_dir / "frontend" / "dist"
    raise FileNotFoundError(
        f"Frontend dist/ not found in {websa_dir}. Run 'make frontend' inside {websa_dir} first."
    )


def _stage_frontend_with_github_links(src_frontend: Path, dst_frontend: Path, github_url: str) -> None:
    if dst_frontend.exists():
        shutil.rmtree(dst_frontend)
    shutil.copytree(src_frontend, dst_frontend, symlinks=True)
    dist_dir = dst_frontend / "dist" if (dst_frontend / "dist").is_dir() else dst_frontend
    rewrite_frontend_source_links(dist_dir, github_url)


def _build_native_bridge_amd64(build_dir: Path) -> tuple[Path, Path]:
    """Ensure x86_64 guest entrypoint and libusb-1.0.so.0 RPC shim exist."""
    ep = build_dir / "entrypoint"
    shim = build_dir / "libusb-1.0.so.0"
    cc = shutil.which("gcc") or shutil.which("clang")
    if not ep.is_file():
        if not cc:
            raise FileNotFoundError("Missing build/entrypoint and no C compiler found")
        ep.parent.mkdir(parents=True, exist_ok=True)
        run([cc, "-O2", "-Wall", "-Wextra", "-o", str(ep), str(REPO_ROOT / "entrypoint" / "entrypoint.c")])
        strip_elf(ep)
    if not shim.is_file():
        if not cc:
            raise FileNotFoundError("Missing build/libusb-1.0.so.0 and no C compiler found")
        cflags = []
        if shutil.which("pkg-config"):
            try:
                cflags = subprocess.check_output(["pkg-config", "--cflags", "libusb-1.0"], text=True).split()
            except Exception:
                pass
        run(
            [
                cc,
                "-O2",
                "-Wall",
                "-Wextra",
                "-shared",
                "-fPIC",
                "-Wl,-soname,libusb-1.0.so.0",
                "-o",
                str(shim),
                str(REPO_ROOT / "usb-bridge" / "libusb_shim.c"),
                *cflags,
                "-lpthread",
            ]
        )
        strip_elf(shim, shared=True)
    return ep, shim


def _pack_root_dir_to_oci(root_dir: Path, arch: str, out_tar: Path) -> dict:
    """Pack a prepared root directory into a zstd-19 dual OCI tar archive."""
    t0 = time.monotonic()
    # Ensure standard mountpoints always exist inside the read-only EROFS image
    for d, m in (("state", 0o755), ("recordings", 0o755), ("run", 0o755), ("tmp", 0o1777)):
        p = root_dir / d
        p.mkdir(parents=True, exist_ok=True)
        os.chmod(p, m)

    with tempfile.TemporaryDirectory(prefix=f"harogic-oci-{arch}-") as td:
        td_path = Path(td)
        layer_tar = td_path / "layer.tar"
        layer_zst = td_path / "layer.tar.zst"

        skip_prefixes = ("usr/bin/bwrap", "usr/bin/busctl", "usr/lib/systemd")

        with layer_tar.open("wb") as raw_f:
            diff_hasher = HashingWriter(raw_f)
            with tarfile.open(fileobj=diff_hasher, mode="w", format=tarfile.GNU_FORMAT) as tf:
                added_dirs: set[str] = set()
                added_paths: set[str] = set()

                def add_dir(arc: str, mode: int = 0o755) -> None:
                    arc = arc.strip("/")
                    if not arc or arc in added_dirs:
                        return
                    parts = arc.split("/")
                    for i in range(1, len(parts)):
                        parent = "/".join(parts[:i])
                        if parent not in added_dirs:
                            add_dir(parent, 0o755)
                    ti = tarfile.TarInfo(name=arc)
                    ti.type = tarfile.DIRTYPE
                    ti.mode = mode
                    ti.uid = ti.gid = 0
                    ti.uname = ti.gname = "root"
                    ti.mtime = 0
                    tf.addfile(ti)
                    added_dirs.add(arc)

                def add_symlink(arc: str, target: str) -> None:
                    arc = arc.strip("/")
                    if arc in added_paths:
                        return
                    parent = os.path.dirname(arc)
                    if parent:
                        add_dir(parent)
                    ti = tarfile.TarInfo(name=arc)
                    ti.type = tarfile.SYMTYPE
                    ti.linkname = target
                    ti.mode = 0o777
                    ti.uid = ti.gid = 0
                    ti.uname = ti.gname = "root"
                    ti.mtime = 0
                    tf.addfile(ti)
                    added_paths.add(arc)

                def add_file(src: Path, arc: str) -> None:
                    arc = arc.strip("/")
                    if arc in added_paths:
                        return
                    parent = os.path.dirname(arc)
                    if parent:
                        add_dir(parent)
                    st = os.lstat(src)
                    if stat.S_ISLNK(st.st_mode):
                        add_symlink(arc, os.readlink(src))
                        return
                    ti = tarfile.TarInfo(name=arc)
                    ti.size = st.st_size
                    ti.mode = st.st_mode & 0o7777
                    ti.uid = ti.gid = 0
                    ti.uname = ti.gname = "root"
                    ti.mtime = 0
                    with src.open("rb") as fobj:
                        tf.addfile(ti, fobj)
                    added_paths.add(arc)

                for dp, dns, fns in os.walk(root_dir, followlinks=False):
                    dns.sort()
                    fns.sort()
                    rel = Path(dp).relative_to(root_dir)
                    if rel != Path("."):
                        arc_dir = rel.as_posix()
                        if any(arc_dir == p or arc_dir.startswith(p + "/") for p in skip_prefixes):
                            dns[:] = []
                            continue
                        mode = 0o1777 if arc_dir == "tmp" else (os.lstat(dp).st_mode & 0o7777)
                        add_dir(arc_dir, mode)

                    for dn in list(dns):
                        full = Path(dp) / dn
                        arc = dn if rel == Path(".") else f"{rel.as_posix()}/{dn}"
                        if any(arc == p or arc.startswith(p + "/") for p in skip_prefixes):
                            dns.remove(dn)
                            continue
                        if full.is_symlink():
                            add_symlink(arc, os.readlink(full))
                            dns.remove(dn)

                    for fn in fns:
                        if is_excluded_source_file(fn):
                            continue
                        full = Path(dp) / fn
                        arc = fn if rel == Path(".") else f"{rel.as_posix()}/{fn}"
                        if any(arc == p or arc.startswith(p + "/") for p in skip_prefixes):
                            continue
                        add_file(full, arc)

            diff_id = diff_hasher.hasher.hexdigest()
            uncompressed_size = diff_hasher.size

        run(["zstd", "-19", "-T0", "--rm", "-q", str(layer_tar), "-o", str(layer_zst)])
        meta = write_dual_oci_tar(layer_zst, diff_id, arch, out_tar)
        elapsed = time.monotonic() - t0
        print(
            f"Built linux/{arch} OCI archive {out_tar} in {elapsed:.1f}s "
            f"(uncompressed={uncompressed_size / 1048576:.1f} MiB, "
            f"zstd_layer={meta['layer_size'] / 1048576:.1f} MiB)",
            flush=True,
        )
        return {
            "uncompressed_mib": round(uncompressed_size / 1048576, 1),
            "layer_mib": round(meta["layer_size"] / 1048576, 1),
            "oci_mib": round(out_tar.stat().st_size / 1048576, 1),
        }


def _extract_existing_oci_layer(existing_oci: Path, dst_root: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="harogic-oci-unpack-") as td:
        td_path = Path(td)
        with tarfile.open(existing_oci) as tf:
            layer_member = None
            for m in tf.getmembers():
                if m.name.startswith("blobs/sha256/") and m.size > 1_000_000:
                    layer_member = m
                    break
            if layer_member is None:
                raise RuntimeError(f"No layer blob found in {existing_oci}")
            tf.extract(layer_member, td_path)
            layer_zst = td_path / layer_member.name
            layer_raw = td_path / "layer.tar"
            run(["zstd", "-d", "-q", str(layer_zst), "-o", str(layer_raw)])
            dst_root.mkdir(parents=True, exist_ok=True)
            run(["tar", "-xf", str(layer_raw), "-C", str(dst_root)])


def _apply_common_slimming(root_dir: Path, github_url: str, fresh_frontend_dist: Optional[Path] = None) -> None:
    """Apply consistent slimming, ELF stripping, dedup, and GitHub source link rewrite."""
    frontend_dist = root_dir / "app" / "frontend" / "dist"
    if fresh_frontend_dist and fresh_frontend_dist.is_dir():
        if frontend_dist.exists():
            shutil.rmtree(frontend_dist)
        shutil.copytree(fresh_frontend_dist, frontend_dist, symlinks=True)
    if frontend_dist.is_dir():
        rewrite_frontend_source_links(frontend_dist, github_url)

    # Remove excluded source tarballs anywhere in share/
    for share_dir in (root_dir / "providers" / "share", root_dir / "app" / "frontend" / "dist" / "legal"):
        if share_dir.is_dir():
            for p in list(share_dir.rglob("*")):
                if p.is_file() and is_excluded_source_file(p.name):
                    p.unlink()

    # Overlay OnAir license notices when present in build_dir/onair-notices
    onair_notices = DEFAULT_BUILD_DIR / "onair-notices"
    if onair_notices.is_dir() and (root_dir / "providers" / "onair").is_dir():
        shutil.copytree(onair_notices, root_dir / "providers" / "onair", dirs_exist_ok=True)

    # Include desktop project Apache-2.0 LICENSE and third-party notices inside /app/licenses
    copy_legal_bundle(root_dir / "app" / "licenses")

    # Strip unstripped binaries/libs safely
    strip_elf(root_dir / "providers" / "onair" / "bin" / "onair-server", shared=False)
    for arch_sub in ("aarch64", "x86_64"):
        strip_elf(root_dir / "opt" / "htraapi" / "lib" / arch_sub / "libhtraapi.so.0", shared=True)

    # Deduplicate onair shared libraries already present in /usr/lib
    onair_lib = root_dir / "providers" / "onair" / "lib"
    usr_lib = root_dir / "usr" / "lib"
    if onair_lib.is_dir() and usr_lib.is_dir():
        for dup in (
            "libcrypto.so.3",
            "libssl.so.3",
            "libSoapySDR.so.0.8",
            "libcap.so.2",
            "libhackrf.so.0",
            "libusb-1.0.so.0",
        ):
            cand = onair_lib / dup
            if (cand.is_file() or cand.is_symlink()) and (usr_lib / dup).exists():
                cand.unlink()


def build_oci_image(
    arch: str,
    out_tar: Path,
    websa_dir: Path,
    github_url: str,
    build_dir: Path = DEFAULT_BUILD_DIR,
    rootfs_dir: Optional[Path] = None,
    arm64_ext4: Optional[Path] = None,
    htra_sdk_dir: Optional[Path] = None,
    cache_dir: Path = DEFAULT_CACHE_DIR,
) -> dict:
    """Build or refresh a slimmed linux/{amd64,arm64} OCI archive."""
    arch = arch.lower()
    if arch in ("x86_64", "x64"):
        arch = "amd64"
    elif arch == "aarch64":
        arch = "arm64"

    frontend_dist = _ensure_frontend_dist(websa_dir)

    with tempfile.TemporaryDirectory(prefix=f"harogic-oci-stage-{arch}-") as td:
        stage = Path(td) / "rootfs"

        if arch == "amd64":
            # Locate rootfs source: explicit --rootfs-dir, existing dist rootfs, or existing OCI tar
            candidate_rootfs = [
                rootfs_dir,
                REPO_ROOT / "dist" / "Harogic-WebSA-Linux-x86_64" / "rootfs",
            ]
            chosen_rootfs = next((p for p in candidate_rootfs if p and p.is_dir()), None)

            if chosen_rootfs is not None:
                shutil.copytree(chosen_rootfs, stage, symlinks=True)
                ep, shim = _build_native_bridge_amd64(build_dir)
                (stage / "app").mkdir(parents=True, exist_ok=True)
                (stage / "usr" / "lib" / "harogic" / "bridge").mkdir(parents=True, exist_ok=True)
                shutil.copy2(ep, stage / "app" / "entrypoint")
                os.chmod(stage / "app" / "entrypoint", 0o755)
                shutil.copy2(shim, stage / "usr" / "lib" / "harogic" / "bridge" / "libusb-1.0.so.0")
                os.chmod(stage / "usr" / "lib" / "harogic" / "bridge" / "libusb-1.0.so.0", 0o755)
            elif out_tar.is_file():
                print(f"Refreshing existing amd64 OCI archive {out_tar}...", flush=True)
                _extract_existing_oci_layer(out_tar, stage)
            else:
                # Assemble fresh native amd64 rootfs first using package_linux helper
                from package_linux import assemble_native_rootfs_x86_64

                sdk = htra_sdk_dir or resolve_htra_sdk("linux", cache_dir=cache_dir)
                assemble_native_rootfs_x86_64(
                    out_rootfs=stage,
                    websa_dir=websa_dir,
                    htra_sdk_dir=sdk,
                    github_url=github_url,
                    build_dir=build_dir,
                    cache_dir=cache_dir,
                )
                ep, shim = _build_native_bridge_amd64(build_dir)
                (stage / "usr" / "lib" / "harogic" / "bridge").mkdir(parents=True, exist_ok=True)
                shutil.copy2(ep, stage / "app" / "entrypoint")
                os.chmod(stage / "app" / "entrypoint", 0o755)
                shutil.copy2(shim, stage / "usr" / "lib" / "harogic" / "bridge" / "libusb-1.0.so.0")
                os.chmod(stage / "usr" / "lib" / "harogic" / "bridge" / "libusb-1.0.so.0", 0o755)

            # Always overlay freshly built amd64 websad, SoapyHarogic, SoapySDRServer, and USB shim
            patched_websad_amd64 = build_dir / "linux-amd64" / "websad"
            if patched_websad_amd64.is_file():
                shutil.copy2(patched_websad_amd64, stage / "app" / "websad")
                os.chmod(stage / "app" / "websad", 0o755)
            patched_harogic_amd64 = build_dir / "linux-amd64" / "libHarogicSupport.so"
            if patched_harogic_amd64.is_file():
                soapy_dst = stage / "usr" / "lib" / "SoapySDR" / "modules0.8" / "libHarogicSupport.so"
                soapy_dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(patched_harogic_amd64, soapy_dst)
                os.chmod(soapy_dst, 0o755)
            patched_soapy_amd64 = build_dir / "SoapySDRServer"
            if patched_soapy_amd64.is_file():
                for dst in (stage / "usr" / "bin" / "SoapySDRServer", stage / "providers" / "bin" / "SoapySDRServer"):
                    if dst.parent.is_dir():
                        shutil.copy2(patched_soapy_amd64, dst)
                        os.chmod(dst, 0o755)
            patched_shim_amd64 = build_dir / "libusb-1.0.so.0"
            if patched_shim_amd64.is_file():
                (stage / "usr" / "lib" / "harogic" / "bridge").mkdir(parents=True, exist_ok=True)
                shutil.copy2(patched_shim_amd64, stage / "usr" / "lib" / "harogic" / "bridge" / "libusb-1.0.so.0")
                os.chmod(stage / "usr" / "lib" / "harogic" / "bridge" / "libusb-1.0.so.0", 0o755)

            _apply_common_slimming(stage, github_url, fresh_frontend_dist=frontend_dist)
            return _pack_root_dir_to_oci(stage, "amd64", out_tar)

        if arch == "arm64":
            ep_bin = build_dir / "linux-arm64" / "entrypoint"
            shim_so = build_dir / "linux-arm64" / "libusb-1.0.so.0"
            chosen_ext4 = arm64_ext4 if (arm64_ext4 and arm64_ext4.is_file()) else None

            if chosen_ext4 and ep_bin.is_file() and shim_so.is_file() and shutil.which("debugfs") or (
                chosen_ext4 and ep_bin.is_file() and shim_so.is_file() and Path("/sbin/debugfs").is_file()
            ):
                ext_dir = Path(td) / "ext"
                ext_dir.mkdir()
                debugfs = shutil.which("debugfs") or "/sbin/debugfs"
                run([debugfs, "-R", f"rdump / {ext_dir}", str(chosen_ext4)])

                for d in (
                    "app",
                    "etc",
                    "run",
                    "tmp",
                    "state",
                    "recordings",
                    "usr/bin",
                    "usr/lib",
                    "usr/lib/harogic/bridge",
                    "usr/lib/SoapySDR/modules0.8",
                    "opt/htraapi/lib/aarch64",
                    "providers/bin",
                    "providers/onair",
                ):
                    (stage / d).mkdir(parents=True, exist_ok=True)
                (stage / "lib").symlink_to("usr/lib")
                (stage / "usr" / "lib" / "aarch64-linux-gnu").symlink_to(".")

                shutil.copytree(ext_dir / "app", stage / "app", dirs_exist_ok=True, symlinks=True)
                patched_websad = build_dir / "linux-arm64" / "websad"
                if patched_websad.is_file():
                    shutil.copy2(patched_websad, stage / "app" / "websad")
                    os.chmod(stage / "app" / "websad", 0o755)
                shutil.copy2(ep_bin, stage / "app" / "entrypoint")
                os.chmod(stage / "app" / "entrypoint", 0o755)

                if (ext_dir / "htrausb.conf").is_file():
                    shutil.copy2(ext_dir / "htrausb.conf", stage / "etc" / "htrausb.conf")
                shutil.copytree(ext_dir / "lib", stage / "usr" / "lib", dirs_exist_ok=True, symlinks=True)

                sdk_src = ext_dir / "sdk" / "lib" / "aarch64"
                if htra_sdk_dir and (htra_sdk_dir / "lib" / "aarch64").is_dir():
                    sdk_src = htra_sdk_dir / "lib" / "aarch64"
                for item in sdk_src.iterdir():
                    if item.name == "libusb-1.0.so.0":
                        shutil.copy2(item, stage / "usr" / "lib" / "libusb-1.0.so.0")
                    elif item.is_symlink():
                        dst_l = stage / "opt" / "htraapi" / "lib" / "aarch64" / item.name
                        if dst_l.exists() or dst_l.is_symlink():
                            dst_l.unlink()
                        dst_l.symlink_to(os.readlink(item))
                    elif item.is_file():
                        shutil.copy2(item, stage / "opt" / "htraapi" / "lib" / "aarch64" / item.name)

                shutil.copy2(shim_so, stage / "usr" / "lib" / "harogic" / "bridge" / "libusb-1.0.so.0")
                os.chmod(stage / "usr" / "lib" / "harogic" / "bridge" / "libusb-1.0.so.0", 0o755)

                shutil.copytree(ext_dir / "bin", stage / "providers" / "bin", dirs_exist_ok=True, symlinks=True)
                dec_bin = build_dir / "linux-arm64" / "decoders" / "bin"
                if dec_bin.is_dir():
                    for b in dec_bin.iterdir():
                        shutil.copy2(b, stage / "providers" / "bin" / b.name)
                        os.chmod(stage / "providers" / "bin" / b.name, 0o755)
                dec_lib = build_dir / "linux-arm64" / "decoders" / "lib"
                if dec_lib.is_dir():
                    shutil.copytree(dec_lib, stage / "usr" / "lib", dirs_exist_ok=True, symlinks=True)
                gnss_bridge = build_dir / "linux-arm64" / "websa-gnss"
                if gnss_bridge.is_file():
                    shutil.copy2(gnss_bridge, stage / "providers" / "bin" / "websa-gnss")
                    os.chmod(stage / "providers" / "bin" / "websa-gnss", 0o755)
                gnss_bin = build_dir / "linux-arm64" / "gnss" / "bin" / "gnss-sdr"
                if gnss_bin.is_file():
                    shutil.copy2(gnss_bin, stage / "providers" / "bin" / "gnss-sdr")
                    os.chmod(stage / "providers" / "bin" / "gnss-sdr", 0o755)
                gnss_lib = build_dir / "linux-arm64" / "gnss" / "lib"
                if gnss_lib.is_dir():
                    shutil.copytree(gnss_lib, stage / "usr" / "lib", dirs_exist_ok=True, symlinks=True)

                shutil.copytree(ext_dir / "onair", stage / "providers" / "onair", dirs_exist_ok=True, symlinks=True)
                onair_link = stage / "providers" / "bin" / "onair-server"
                if onair_link.exists() or onair_link.is_symlink():
                    onair_link.unlink()
                onair_link.symlink_to("../onair/bin/onair-server")

                shutil.copytree(
                    ext_dir / "soapy",
                    stage / "usr" / "lib" / "SoapySDR" / "modules0.8",
                    dirs_exist_ok=True,
                    symlinks=True,
                )

                # Copy NR notices from websa if present
                nr_notices = websa_dir / "runtime" / "linux-x86_64" / "nr-notices"
                if nr_notices.is_dir():
                    shutil.copytree(nr_notices, stage / "app" / "nr-notices", dirs_exist_ok=True)
            elif out_tar.is_file():
                print(f"Refreshing existing arm64 OCI archive {out_tar}...", flush=True)
                _extract_existing_oci_layer(out_tar, stage)
            else:
                raise FileNotFoundError(
                    f"Cannot build linux/arm64 OCI from scratch: missing {out_tar} and no ARM64 runtime.ext4 source. "
                    "Pass --arm64-ext4 or supply a prebuilt build/harogic-websa-linux-arm64.oci.tar."
                )

            patched_websad_arm64 = build_dir / "linux-arm64" / "websad"
            if patched_websad_arm64.is_file():
                shutil.copy2(patched_websad_arm64, stage / "app" / "websad")
                os.chmod(stage / "app" / "websad", 0o755)
            patched_soapy_server = build_dir / "linux-arm64" / "SoapySDRServer"
            if patched_soapy_server.is_file():
                (stage / "providers" / "bin").mkdir(parents=True, exist_ok=True)
                shutil.copy2(patched_soapy_server, stage / "providers" / "bin" / "SoapySDRServer")
                os.chmod(stage / "providers" / "bin" / "SoapySDRServer", 0o755)
                usr_soapy = stage / "usr" / "bin" / "SoapySDRServer"
                if usr_soapy.is_file() or usr_soapy.is_symlink():
                    shutil.copy2(patched_soapy_server, usr_soapy)
                    os.chmod(usr_soapy, 0o755)
            patched_harogic_soapy = build_dir / "linux-arm64" / "libHarogicSupport.so"
            if patched_harogic_soapy.is_file():
                soapy_mod_dst = stage / "usr" / "lib" / "SoapySDR" / "modules0.8" / "libHarogicSupport.so"
                soapy_mod_dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(patched_harogic_soapy, soapy_mod_dst)
                os.chmod(soapy_mod_dst, 0o755)
            if shim_so.is_file():
                (stage / "usr" / "lib" / "harogic" / "bridge").mkdir(parents=True, exist_ok=True)
                shutil.copy2(shim_so, stage / "usr" / "lib" / "harogic" / "bridge" / "libusb-1.0.so.0")
                os.chmod(stage / "usr" / "lib" / "harogic" / "bridge" / "libusb-1.0.so.0", 0o755)

            _apply_common_slimming(stage, github_url, fresh_frontend_dist=frontend_dist)
            return _pack_root_dir_to_oci(stage, "arm64", out_tar)

    raise ValueError(f"Unsupported architecture: {arch}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Build slimmed Harogic WebSA OCI image.")
    parser.add_argument("--arch", required=True, choices=["amd64", "arm64", "x86_64", "aarch64"])
    parser.add_argument("--output", default="")
    parser.add_argument("--websa-dir", default=os.environ.get("WEBSA_DIR", ""))
    parser.add_argument("--websa-repo", default=os.environ.get("WEBSA_REPO", DEFAULT_WEBSA_REPO))
    parser.add_argument("--websa-ref", default=os.environ.get("WEBSA_REF", ""))
    parser.add_argument("--github-url", default=os.environ.get("WEBSA_GITHUB_URL", ""))
    parser.add_argument("--htra-sdk-dir", default=os.environ.get("HTRA_SDK_DIR", ""))
    parser.add_argument("--rootfs-dir", default=os.environ.get("ROOTFS_DIR", ""))
    parser.add_argument("--arm64-ext4", default=os.environ.get("ARM64_EXT4", ""))
    parser.add_argument("--build-dir", default=os.environ.get("BUILD_DIR", str(DEFAULT_BUILD_DIR)))
    parser.add_argument("--cache-dir", default=os.environ.get("CACHE_DIR", str(DEFAULT_CACHE_DIR)))
    args = parser.parse_args()

    arch_norm = "amd64" if args.arch in ("amd64", "x86_64") else "arm64"
    build_dir = Path(args.build_dir).expanduser().resolve()
    cache_dir = Path(args.cache_dir).expanduser().resolve()
    out_tar = (
        Path(args.output).expanduser().resolve()
        if args.output
        else build_dir / f"harogic-websa-linux-{arch_norm}.oci.tar"
    )
    websa_dir = resolve_websa(
        args.websa_dir or None,
        args.websa_repo or None,
        args.websa_ref or None,
        cache_dir,
    )
    github_url = args.github_url.strip() or normalize_github_url(args.websa_repo)
    htra_sdk = Path(args.htra_sdk_dir).expanduser().resolve() if args.htra_sdk_dir else None
    rootfs = Path(args.rootfs_dir).expanduser().resolve() if args.rootfs_dir else None
    ext4 = Path(args.arm64_ext4).expanduser().resolve() if args.arm64_ext4 else None

    stats = build_oci_image(
        arch=arch_norm,
        out_tar=out_tar,
        websa_dir=websa_dir,
        github_url=github_url,
        build_dir=build_dir,
        rootfs_dir=rootfs,
        arm64_ext4=ext4,
        htra_sdk_dir=htra_sdk,
        cache_dir=cache_dir,
    )
    print(f"OCI summary ({arch_norm}): {stats}", flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
