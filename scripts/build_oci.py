#!/usr/bin/env python3
"""Build minimal, slimmed distroless linux/{amd64,arm64} OCI images for the gvx (gVisor) runtime.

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
import collections
import hashlib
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


def _build_mkl_fftw_shim_amd64(build_dir: Path) -> Optional[Path]:
    """Build AVX2/FMA FFTW3-backed libmkl.so shim (~15 KiB) replacing 47 MiB Intel MKL + libiomp5."""
    src = REPO_ROOT / "usb-bridge" / "mkl_fftw_shim.c"
    if not src.is_file():
        return None
    out = build_dir / "linux-amd64" / "libmkl.so"
    dec_lib = build_dir / "linux-amd64" / "decoders" / "lib"
    fftw_core = dec_lib / "libfftw3f.so.3"
    newest_dep = max([src.stat().st_mtime] + ([fftw_core.stat().st_mtime] if fftw_core.is_file() else []))
    if out.is_file() and out.stat().st_mtime >= newest_dep:
        return out
    cc = shutil.which("gcc") or shutil.which("clang")
    if not cc:
        return out if out.is_file() else None
    out.parent.mkdir(parents=True, exist_ok=True)
    link_args = [str(fftw_core), "-lpthread"] if fftw_core.is_file() else ["-lfftw3f", "-lpthread"]
    run(
        [
            cc,
            "-O2",
            "-Wall",
            "-Wextra",
            "-shared",
            "-fPIC",
            "-Wl,-soname,libmkl.so",
            str(src),
            *link_args,
            "-o",
            str(out),
        ]
    )
    strip_elf(out, shared=True)
    os.chmod(out, 0o755)
    return out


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


def _elf_dynamic_info(path: Path) -> Optional[tuple[list[str], Optional[str], list[str]]]:
    """Return (needed, soname, rpaths) for an ELF file, or None if not ELF."""
    try:
        with path.open("rb") as f:
            if f.read(4) != b"\x7fELF":
                return None
    except OSError:
        return None
    res = subprocess.run(["readelf", "-d", "-W", str(path)], capture_output=True, text=True)
    if res.returncode != 0:
        return None
    needed: list[str] = []
    soname: Optional[str] = None
    rpaths: list[str] = []
    for line in res.stdout.splitlines():
        if "(NEEDED)" in line and "[" in line:
            needed.append(line.split("[", 1)[1].split("]", 1)[0])
        elif "(SONAME)" in line and "[" in line:
            soname = line.split("[", 1)[1].split("]", 1)[0]
        elif ("(RPATH)" in line or "(RUNPATH)" in line) and "[" in line:
            for item in line.split("[", 1)[1].split("]", 1)[0].split(":"):
                if item:
                    rpaths.append(item)
    return needed, soname, rpaths


def _dedup_identical_files(directory: Path) -> None:
    """Replace byte-identical regular files in a license directory with relative symlinks."""
    if not directory.is_dir():
        return
    seen: dict[str, Path] = {}
    for p in sorted(directory.rglob("*")):
        if not p.is_file() or p.is_symlink() or p.stat().st_size < 4096:
            continue
        digest = hashlib.sha256(p.read_bytes()).hexdigest()
        first = seen.get(digest)
        if first is None:
            seen[digest] = p
        else:
            rel_target = os.path.relpath(first, p.parent)
            p.unlink()
            p.symlink_to(rel_target)


def _strip_all_elfs(root_dir: Path) -> None:
    """Strip debug/unneeded symbols from every ELF executable and shared library."""
    for dp, _, fns in os.walk(root_dir, followlinks=False):
        for fn in fns:
            p = Path(dp) / fn
            if p.is_symlink() or not p.is_file():
                continue
            try:
                with p.open("rb") as f:
                    if f.read(4) != b"\x7fELF":
                        continue
            except OSError:
                continue
            is_shared = ".so" in fn or fn.endswith(".so")
            # Do not strip ld-linux dynamic loader (glibc requires its symbols for dlopen/gdb)
            if fn.startswith("ld-linux"):
                continue
            strip_elf(p, shared=is_shared)


def _prune_unreachable_shared_libs(root_dir: Path) -> int:
    """Remove orphaned .so files not reachable via DT_NEEDED from any root binary or dlopen allowlist."""
    elfs: dict[str, tuple[list[str], Optional[str], list[str]]] = {}
    by_name: dict[str, list[str]] = collections.defaultdict(list)
    root_resolved = root_dir.resolve()

    for dp, _, fns in os.walk(root_dir, followlinks=False):
        for fn in fns:
            p = Path(dp) / fn
            rel = p.relative_to(root_dir).as_posix()
            if p.is_symlink():
                by_name[fn].append(rel)
                continue
            if p.is_file():
                info = _elf_dynamic_info(p)
                if info is not None:
                    elfs[rel] = info
                    by_name[fn].append(rel)
                    if info[1]:
                        by_name[info[1]].append(rel)

    def resolve_target(rel_path: str) -> Optional[str]:
        p = root_dir / rel_path
        if p.is_symlink():
            try:
                rp = p.resolve().relative_to(root_resolved).as_posix()
                return rp if rp in elfs else None
            except Exception:
                return None
        return rel_path if rel_path in elfs else None

    # Root executables + known runtime dlopen() targets
    dlopen_allow = {
        "app/libonnxruntime.so.1.23.2",
        "app/libwebsa_san90_sdk_session.so",
        "usr/lib/SoapySDR/modules0.8/libHarogicSupport.so",
        "usr/lib/harogic/bridge/libusb-1.0.so.0",
        "usr/lib/libusb-1.0.so.0",
        "opt/htraapi/lib/x86_64/libmkl.so",
        "opt/htraapi/lib/x86_64/libhtraapi.so.0",
        "opt/htraapi/lib/x86_64/libusb-1.0.so.0",
        "opt/htraapi/lib/aarch64/libarmral.so",
        "opt/htraapi/lib/aarch64/libhtraapi.so.0",
        "opt/htraapi/lib/aarch64/libusb-1.0.so.0",
    }
    roots: set[str] = set()
    for rel in elfs:
        fn = os.path.basename(rel)
        if (
            rel in dlopen_allow
            or fn.startswith(("ld-linux", "libnss_"))
            or (rel.startswith(("app/", "usr/bin/", "providers/bin/", "providers/onair/bin/")) and ".so" not in fn)
        ):
            roots.add(rel)

    reachable: set[str] = set()
    queue = collections.deque(roots)
    while queue:
        cur = queue.popleft()
        if cur in reachable or cur not in elfs:
            continue
        reachable.add(cur)
        needed = elfs[cur][0]
        for lib in needed:
            for cand in by_name.get(lib, ()):
                tgt = resolve_target(cand)
                if tgt and tgt not in reachable:
                    queue.append(tgt)

    removed = 0
    for rel in sorted(elfs):
        if rel not in reachable:
            p = root_dir / rel
            if p.is_file() and not p.is_symlink():
                p.unlink()
                removed += 1

    # Remove symlinks pointing to pruned libraries
    for dp, _, fns in os.walk(root_dir, followlinks=False):
        for fn in fns:
            p = Path(dp) / fn
            if p.is_symlink():
                try:
                    target = p.resolve(strict=True)
                    if not target.exists():
                        p.unlink()
                except FileNotFoundError:
                    p.unlink()
    return removed


def _apply_common_slimming(root_dir: Path, github_url: str, fresh_frontend_dist: Optional[Path] = None) -> None:
    """Apply consistent slimming, dead-asset pruning, ELF stripping, dedup, and ELF GC."""
    frontend_dist = root_dir / "app" / "frontend" / "dist"
    if fresh_frontend_dist and fresh_frontend_dist.is_dir():
        if frontend_dist.exists():
            shutil.rmtree(frontend_dist)
        shutil.copytree(fresh_frontend_dist, frontend_dist, symlinks=True)
    if frontend_dist.is_dir():
        rewrite_frontend_source_links(frontend_dist, github_url)
        # Remove dead/duplicate frontend assets never requested by the browser UI:
        #   - models/dfn/DeepFilterNet3_onnx.tar.gz (7.61 MiB, already embedded inside websad via include_bytes!)
        #   - dfn/df_bg.wasm + df.js (8.19 MiB, unused browser diagnostics)
        #   - dsp.wasm (2.74 MiB, zero references in frontend/backend)
        for dead_dir in (frontend_dist / "models" / "dfn", frontend_dist / "dfn"):
            if dead_dir.is_dir():
                shutil.rmtree(dead_dir)
        dead_models = frontend_dist / "models"
        if dead_models.is_dir() and not any(dead_models.iterdir()):
            dead_models.rmdir()
        dead_wasm = frontend_dist / "dsp.wasm"
        if dead_wasm.is_file():
            dead_wasm.unlink()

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
    # Remove unused OnAir browser UI (websad runs onair-server headless over WS/HTTP API only)
    onair_web = root_dir / "providers" / "onair" / "web"
    if onair_web.is_dir():
        shutil.rmtree(onair_web)
    _dedup_identical_files(root_dir / "providers" / "onair" / "licenses")

    # Include desktop project Apache-2.0 LICENSE and third-party notices inside /app/licenses
    copy_legal_bundle(root_dir / "app" / "licenses")

    # Remove unused SoapyRemote client module (container runs SoapySDRServer + libHarogicSupport only)
    # and unused HTRA Demod plugin (never called by san90_shim or SoapyHarogic)
    for unused in (
        root_dir / "usr" / "lib" / "SoapySDR" / "modules0.8" / "libremoteSupport.so",
        root_dir / "opt" / "htraapi" / "lib" / "x86_64" / "libDigitalSigDemod.so",
        root_dir / "opt" / "htraapi" / "lib" / "aarch64" / "libDigitalSigDemod.so",
    ):
        if unused.is_file() or unused.is_symlink():
            unused.unlink()

    # Deduplicate SoapySDRServer when present in both /providers/bin and /usr/bin
    prov_soapy = root_dir / "providers" / "bin" / "SoapySDRServer"
    usr_soapy = root_dir / "usr" / "bin" / "SoapySDRServer"
    if prov_soapy.is_file() and usr_soapy.is_file() and not usr_soapy.is_symlink():
        usr_soapy.unlink()
        usr_soapy.symlink_to("../../providers/bin/SoapySDRServer")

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

    # Strip all ELF binaries and shared libraries, then prune unreachable shared libraries
    _strip_all_elfs(root_dir)
    pruned = _prune_unreachable_shared_libs(root_dir)
    if pruned:
        print(f"Pruned {pruned} unreachable shared libraries via ELF DT_NEEDED GC", flush=True)


def _overlay_slim_companions(stage: Path, arch: str, build_dir: Path) -> None:
    """Overlay slimmed companion binaries/libs (onair-server, unified ffmpeg, clean libopus, slim gnss-sdr)."""
    arch_dir = build_dir / f"linux-{arch}"
    usr_lib = stage / "usr" / "lib"
    usr_lib.mkdir(parents=True, exist_ok=True)

    # 1. Slim headless onair-server (removes libhamlib / libhackrf / FFmpeg / Whisper bloat)
    slim_onair = arch_dir / "onair-server"
    if slim_onair.is_file():
        dst = stage / "providers" / "onair" / "bin" / "onair-server"
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(slim_onair, dst)
        os.chmod(dst, 0o755)
        link = stage / "providers" / "bin" / "onair-server"
        link.parent.mkdir(parents=True, exist_ok=True)
        if link.exists() or link.is_symlink():
            link.unlink()
        link.symlink_to("../onair/bin/onair-server")

    # 2. Clean libopus.so.0 (without DRED/OSCE neural PLC weights: ~300 KiB vs ~4 MiB)
    #    and AVX2+FMA+OpenMP libfftw3f.so.3 / libfftw3f_omp.so.3 when staged
    dec_lib_dir = arch_dir / "decoders" / "lib"
    slim_opus = dec_lib_dir / "libopus.so.0"
    if slim_opus.is_file():
        for old in list(usr_lib.glob("libopus.so*")):
            if old.is_file() or old.is_symlink():
                old.unlink()
        shutil.copy2(slim_opus, usr_lib / "libopus.so.0")
        os.chmod(usr_lib / "libopus.so.0", 0o755)
    fftw_src = dec_lib_dir / "libfftw3f.so.3"
    if fftw_src.is_file():
        for old in list(usr_lib.glob("libfftw3f.so*")):
            if old.is_file() or old.is_symlink():
                old.unlink()
        shutil.copy2(fftw_src, usr_lib / "libfftw3f.so.3")
        os.chmod(usr_lib / "libfftw3f.so.3", 0o755)
    wisdom_src = arch_dir / "decoders" / "etc" / "fftw" / "wisdomf"
    if wisdom_src.is_file():
        wisdom_dst = stage / "etc" / "fftw" / "wisdomf"
        wisdom_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(wisdom_src, wisdom_dst)

    # 3. Unified slim websa-dtmb-ffmpeg (includes libopus so standalone ffmpeg is a symlink)
    slim_ffmpeg = arch_dir / "decoders" / "bin" / "websa-dtmb-ffmpeg"
    if slim_ffmpeg.is_file():
        dst = stage / "providers" / "bin" / "websa-dtmb-ffmpeg"
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(slim_ffmpeg, dst)
        os.chmod(dst, 0o755)
        # Check if unified binary links libopus.so.0; if so, replace duplicate ffmpeg with symlink
        dyn = _elf_dynamic_info(dst)
        if dyn and any("libopus.so" in lib for lib in dyn[0]):
            for ff_path, rel_tgt in (
                (stage / "providers" / "bin" / "ffmpeg", "websa-dtmb-ffmpeg"),
                (stage / "usr" / "bin" / "ffmpeg", "../../providers/bin/websa-dtmb-ffmpeg"),
            ):
                if ff_path.parent.is_dir():
                    if ff_path.exists() or ff_path.is_symlink():
                        ff_path.unlink()
                    ff_path.symlink_to(rel_tgt)

    # 4. Slim gnss-sdr + clean libmatio (without HDF5/UHD/Python/OsmoSDR/IIO/PCAP)
    slim_gnss = arch_dir / "gnss" / "bin" / "gnss-sdr"
    if slim_gnss.is_file():
        dst = stage / "providers" / "bin" / "gnss-sdr"
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(slim_gnss, dst)
        os.chmod(dst, 0o755)
    gnss_lib_dir = arch_dir / "gnss" / "lib"
    if gnss_lib_dir.is_dir():
        if any(gnss_lib_dir.glob("libmatio.so*")):
            for old in list(usr_lib.glob("libmatio.so*")):
                if old.is_file() or old.is_symlink():
                    old.unlink()
        for lib in sorted(gnss_lib_dir.glob("*.so*")):
            dst_l = usr_lib / lib.name
            if dst_l.exists() or dst_l.is_symlink():
                dst_l.unlink()
            if lib.is_file() and not lib.is_symlink():
                shutil.copy2(lib, dst_l)
                os.chmod(dst_l, 0o755)
            elif lib.is_symlink():
                dst_l.symlink_to(os.readlink(lib))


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

            # Always overlay freshly built amd64 websad, SoapyHarogic, SoapySDRServer, USB shim, and slim companions
            _overlay_slim_companions(stage, "amd64", build_dir)
            mkl_shim = _build_mkl_fftw_shim_amd64(build_dir)
            if mkl_shim and mkl_shim.is_file():
                sdk_x64 = stage / "opt" / "htraapi" / "lib" / "x86_64"
                sdk_x64.mkdir(parents=True, exist_ok=True)
                shutil.copy2(mkl_shim, sdk_x64 / "libmkl.so")
                os.chmod(sdk_x64 / "libmkl.so", 0o755)
                iomp = sdk_x64 / "libiomp5.so"
                if iomp.is_file() or iomp.is_symlink():
                    iomp.unlink()

            patched_websad_amd64 = build_dir / "linux-amd64" / "websad"
            if patched_websad_amd64.is_file():
                shutil.copy2(patched_websad_amd64, stage / "app" / "websad")
                os.chmod(stage / "app" / "websad", 0o755)
            patched_san90_amd64 = build_dir / "linux-amd64" / "libwebsa_san90_sdk_session.so"
            if patched_san90_amd64.is_file():
                shutil.copy2(patched_san90_amd64, stage / "app" / "libwebsa_san90_sdk_session.so")
                os.chmod(stage / "app" / "libwebsa_san90_sdk_session.so", 0o755)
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

            _overlay_slim_companions(stage, "arm64", build_dir)
            patched_websad_arm64 = build_dir / "linux-arm64" / "websad"
            if patched_websad_arm64.is_file():
                shutil.copy2(patched_websad_arm64, stage / "app" / "websad")
                os.chmod(stage / "app" / "websad", 0o755)
            patched_san90_arm64 = build_dir / "linux-arm64" / "libwebsa_san90_sdk_session.so"
            if patched_san90_arm64.is_file():
                shutil.copy2(patched_san90_arm64, stage / "app" / "libwebsa_san90_sdk_session.so")
                os.chmod(stage / "app" / "libwebsa_san90_sdk_session.so", 0o755)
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
