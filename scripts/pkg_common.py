#!/usr/bin/env python3
"""Shared English packaging utilities for Harogic WebSA cross-platform releases.

Provides:
  - Portable path defaults (zero machine-specific hardcoded paths)
  - GitHub source link normalization and frontend link rewriting (removes embedded source tarballs)
  - Reproducible dual OCI + Docker-save tar writer with /recordings mountpoint
  - Permission-preserving ZIP and tar.zst archivers and SHA-256 helpers
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import zipfile
from pathlib import Path
from typing import Iterable, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BUILD_DIR = REPO_ROOT / "build"
DEFAULT_DIST_DIR = REPO_ROOT / "dist"
DEFAULT_CACHE_DIR = REPO_ROOT / ".cache"

DEFAULT_WEBSA_REPO = "https://github.com/burgerwdev/harogic-websa.git"
DEFAULT_WEBSA_GITHUB_URL = "https://github.com/burgerwdev/harogic-websa"
IMAGE_TAG = "harogic-websa:latest"

# Source archives excluded from runtime packages to keep bundles minimal.
EXCLUDED_SOURCE_NAMES = {
    "ffmpeg.tar.xz",
    "onair-source.tar.gz",
    "avs.patch",
}
EXCLUDED_SOURCE_GLOBS = ("websa-source-*.tar.gz",)


def run(cmd: list[str | Path], cwd: Optional[Path] = None, env: Optional[dict] = None) -> None:
    print("+", " ".join(str(c) for c in cmd), flush=True)
    subprocess.run([str(c) for c in cmd], cwd=cwd, env=env, check=True)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def write_sha256(archive: Path) -> str:
    digest = sha256_file(archive)
    (archive.parent / f"{archive.name}.sha256").write_text(
        f"{digest}  {archive.name}\n", encoding="utf-8"
    )
    return digest


def write_bundle_meta(
    bundle_dir: Path,
    *,
    version: str,
    os_name: str,
    arch: str,
    backend: str,
    fmt: str,
    asset_filename: str,
) -> Path:
    """Write bundle-meta.json so the built-in OTA updater unambiguously identifies this package."""
    meta = {
        "version": version,
        "target": f"{os_name}-{arch}-{backend}-{fmt}",
        "os": os_name,
        "arch": arch,
        "backend": backend,
        "format": fmt,
        "assetFilename": asset_filename,
    }
    out = bundle_dir / "bundle-meta.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return out


def normalize_github_url(repo_url: Optional[str]) -> str:
    """Convert any Git clone URL into a clean browser-accessible HTTPS URL."""
    url = (repo_url or "").strip()
    if not url:
        return DEFAULT_WEBSA_GITHUB_URL
    # git@github.com:owner/repo.git -> https://github.com/owner/repo
    m = re.match(r"^git@([^:]+):(.+?)(?:\.git)?/?$", url)
    if m:
        return f"https://{m.group(1)}/{m.group(2)}"
    if url.startswith(("http://", "https://")):
        return re.sub(r"\.git/?$", "", url).rstrip("/")
    return DEFAULT_WEBSA_GITHUB_URL


def detect_websa_version(
    websa_dir: Optional[Path] = None, frontend_dist: Optional[Path] = None
) -> str:
    if websa_dir and (websa_dir / "pyproject.toml").is_file():
        text = (websa_dir / "pyproject.toml").read_text(encoding="utf-8", errors="replace")
        m = re.search(r'(?m)^version\s*=\s*"([0-9]+\.[0-9]+\.[0-9]+)"', text)
        if m:
            return m.group(1)
    if frontend_dist and (frontend_dist / "legal" / "source-manifest.json").is_file():
        try:
            data = json.loads(
                (frontend_dist / "legal" / "source-manifest.json").read_text(encoding="utf-8")
            )
            if isinstance(data.get("version"), str) and data["version"]:
                return data["version"]
        except Exception:
            pass
    return "1.12.35"


def is_excluded_source_file(filename: str) -> bool:
    if filename in EXCLUDED_SOURCE_NAMES:
        return True
    p = Path(filename)
    return any(p.match(pat) for pat in EXCLUDED_SOURCE_GLOBS)


def rewrite_frontend_source_links(frontend_dist: Path, github_url: str) -> None:
    """Point all frontend 'Source' links to GitHub and remove bundled source tarballs.

    Operates only on a staged/copied frontend/dist directory (never mutates source repos).
    """
    github_url = normalize_github_url(github_url)

    legal_dir = frontend_dist / "legal"
    if legal_dir.is_dir():
        for f in list(legal_dir.iterdir()):
            if f.is_file() and is_excluded_source_file(f.name):
                f.unlink()

        manifest_path = legal_dir / "source-manifest.json"
        if manifest_path.is_file():
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                manifest.pop("archive", None)
                manifest["source_url"] = github_url
                manifest_path.write_text(
                    json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
            except Exception:
                pass

    index_html = frontend_dist / "index.html"
    if index_html.is_file():
        html = index_html.read_text(encoding="utf-8")
        html = re.sub(
            r'href="/static/dist/legal/websa-source-[^"]+"(?:\s+download)?',
            f'href="{github_url}" target="_blank" rel="noopener noreferrer"',
            html,
        )
        html = re.sub(
            r'href="/static/dist/legal/__WEBSA_SOURCE_ARCHIVE__"(?:\s+download)?',
            f'href="{github_url}" target="_blank" rel="noopener noreferrer"',
            html,
        )
        index_html.write_text(html, encoding="utf-8")

    legal_html = frontend_dist / "legal.html"
    if legal_html.is_file():
        html = legal_html.read_text(encoding="utf-8")
        html = re.sub(
            r'<a\s+href="\./legal/websa-source-[^"]+"(?:\s+download)?[^>]*>.*?</a>',
            f'<a href="{github_url}" target="_blank" rel="noopener noreferrer">Source repository / GitHub</a>',
            html,
        )
        legal_html.write_text(html, encoding="utf-8")


def strip_elf(path: Path, shared: bool = False) -> None:
    """Strip debug/unneeded symbols from an ELF binary or shared library if strip tool exists."""
    if not path.is_file() or path.is_symlink():
        return
    with path.open("rb") as f:
        if f.read(4) != b"\x7fELF":
            return
    strip_bin = shutil.which("llvm-strip") or shutil.which("strip")
    if not strip_bin:
        return
    flag = "--strip-unneeded" if shared else "--strip-all"
    subprocess.run([strip_bin, flag, str(path)], check=False)


class HashingWriter:
    def __init__(self, inner):
        self.inner = inner
        self.hasher = hashlib.sha256()
        self.size = 0

    def write(self, b: bytes) -> int:
        self.hasher.update(b)
        self.size += len(b)
        return self.inner.write(b)

    def flush(self) -> None:
        self.inner.flush()

    def tell(self) -> int:
        return self.size


def write_dual_oci_tar(layer_zst: Path, diff_id: str, arch: str, out_tar: Path) -> dict:
    """Write a distroless dual OCI + Docker-save archive with zstd layer."""
    layer_sha = sha256_file(layer_zst)
    layer_size = layer_zst.stat().st_size

    config_obj = {
        "created": "2026-12-05T00:00:00Z",
        "architecture": arch,
        "os": "linux",
        "config": {
            "Entrypoint": ["/app/entrypoint"],
            "WorkingDir": "/state",
            "ExposedPorts": {"8080/tcp": {}},
            "Env": [
                "PATH=/providers/bin:/usr/bin",
                "HOME=/state",
                "XDG_DATA_HOME=/state",
                "WEBSA_RECORDING_DIR=/recordings",
                "LC_ALL=C",
                "WEBSA_STATIC=/app/frontend",
                "WEBSA_DECODERS_PREFIX=/providers",
                "WEBSA_ONAIR_SERVER=/providers/onair/bin/onair-server",
                "WEBSA_SOAPY_MODULE_PATH=/usr/lib/SoapySDR/modules0.8",
                "WEBSA_ORT_DYLIB=/app/libonnxruntime.so.1.23.2",
                "WEBSA_RUST_IQS_SHIM=/app/libwebsa_san90_sdk_session.so",
                "WEBSA_HOST=0.0.0.0",
                "WEBSA_PORT=8080",
            ],
        },
        "rootfs": {
            "type": "layers",
            "diff_ids": [f"sha256:{diff_id}"],
        },
    }
    config_bytes = json.dumps(config_obj, separators=(",", ":")).encode("utf-8")
    config_sha = sha256_bytes(config_bytes)

    manifest_obj = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": {
            "mediaType": "application/vnd.oci.image.config.v1+json",
            "digest": f"sha256:{config_sha}",
            "size": len(config_bytes),
        },
        "layers": [
            {
                "mediaType": "application/vnd.oci.image.layer.v1.tar+zstd",
                "digest": f"sha256:{layer_sha}",
                "size": layer_size,
            }
        ],
    }
    manifest_bytes = json.dumps(manifest_obj, separators=(",", ":")).encode("utf-8")
    manifest_sha = sha256_bytes(manifest_bytes)

    index_obj = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.index.v1+json",
        "manifests": [
            {
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "digest": f"sha256:{manifest_sha}",
                "size": len(manifest_bytes),
                "platform": {"architecture": arch, "os": "linux"},
                "annotations": {
                    "org.opencontainers.image.ref.name": IMAGE_TAG,
                    "io.containerd.image.name": f"docker.io/library/{IMAGE_TAG}",
                },
            }
        ],
    }
    index_bytes = json.dumps(index_obj, separators=(",", ":")).encode("utf-8")
    oci_layout_bytes = b'{"imageLayoutVersion":"1.0.0"}'

    docker_manifest_bytes = json.dumps(
        [
            {
                "Config": f"blobs/sha256/{config_sha}",
                "RepoTags": [IMAGE_TAG],
                "Layers": [f"blobs/sha256/{layer_sha}"],
            }
        ]
    ).encode("utf-8")
    docker_repos_bytes = json.dumps({"harogic-websa": {"latest": config_sha}}).encode("utf-8")

    out_tar.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(out_tar, "w", format=tarfile.GNU_FORMAT) as otf:

        def add_bytes(name: str, data: bytes) -> None:
            ti = tarfile.TarInfo(name=name)
            ti.size = len(data)
            ti.mode = 0o644
            ti.mtime = 0
            otf.addfile(ti, io.BytesIO(data))

        add_bytes("oci-layout", oci_layout_bytes)
        add_bytes("index.json", index_bytes)
        add_bytes("manifest.json", docker_manifest_bytes)
        add_bytes("repositories", docker_repos_bytes)
        add_bytes(f"blobs/sha256/{config_sha}", config_bytes)
        add_bytes(f"blobs/sha256/{manifest_sha}", manifest_bytes)

        ti = tarfile.TarInfo(name=f"blobs/sha256/{layer_sha}")
        ti.size = layer_size
        ti.mode = 0o644
        ti.mtime = 0
        with layer_zst.open("rb") as lf:
            otf.addfile(ti, lf)

    return {"layer_size": layer_size, "config_sha": config_sha, "layer_sha": layer_sha}


def zip_directory(
    src_dir: Path,
    out_zip: Path,
    include_root: bool = False,
    store_exts: Iterable[str] = (".oci.tar",),
) -> None:
    """Create a ZIP archive preserving Unix permissions and symlinks."""
    if out_zip.exists():
        out_zip.unlink()
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    base = src_dir.parent if include_root else src_dir
    store_tuple = tuple(store_exts)

    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_STORED) as zf:
        for dp, dns, fns in os.walk(src_dir, followlinks=False):
            dns.sort()
            fns.sort()
            # Handle symlinked directories
            for dn in list(dns):
                full = Path(dp) / dn
                if full.is_symlink():
                    arc = full.relative_to(base).as_posix()
                    zi = zipfile.ZipInfo(arc)
                    zi.create_system = 3
                    zi.external_attr = (stat.S_IFLNK | 0o777) << 16
                    zf.writestr(zi, os.readlink(full), compress_type=zipfile.ZIP_STORED)
                    dns.remove(dn)
            for fn in fns:
                fp = Path(dp) / fn
                arc = fp.relative_to(base).as_posix()
                if fp.is_symlink():
                    zi = zipfile.ZipInfo(arc)
                    zi.create_system = 3
                    zi.external_attr = (stat.S_IFLNK | 0o777) << 16
                    zf.writestr(zi, os.readlink(fp), compress_type=zipfile.ZIP_STORED)
                    continue
                ct = zipfile.ZIP_STORED if fn.endswith(store_tuple) else zipfile.ZIP_DEFLATED
                zi = zipfile.ZipInfo.from_file(fp, arc)
                zi.compress_type = ct
                st = fp.stat()
                zi.external_attr = (st.st_mode & 0xFFFF) << 16
                with fp.open("rb") as fobj:
                    zf.writestr(zi, fobj.read(), compress_type=ct)


def tar_zst_directory(src_dir: Path, out_arc: Path, level: int = 19) -> None:
    """Create a high-compression tar.zst archive of src_dir."""
    out_arc.parent.mkdir(parents=True, exist_ok=True)
    if out_arc.exists():
        out_arc.unlink()
    zstd_cmd = f"zstd -{level} -T0 -q"
    run(["tar", "-I", zstd_cmd, "-cf", str(out_arc), "-C", str(src_dir.parent), src_dir.name])


def copy_legal_bundle(dst_dir: Path) -> None:
    """Copy top-level Apache-2.0 LICENSE, THIRD_PARTY_NOTICES.md, and LICENSES/ into dst_dir."""
    dst_dir.mkdir(parents=True, exist_ok=True)
    for name in ("LICENSE", "THIRD_PARTY_NOTICES.md"):
        src = REPO_ROOT / name
        if src.is_file():
            shutil.copy2(src, dst_dir / name)
    lic_dir = REPO_ROOT / "LICENSES"
    if lic_dir.is_dir():
        shutil.copytree(lic_dir, dst_dir / "LICENSES", dirs_exist_ok=True)


def write_corresponding_sources(
    out_path: Path,
    version: str,
    websa_dir: Optional[Path] = None,
    desktop_repo_url: str = "https://github.com/burgerwdev/harogic-websa-desktop",
    websa_github_url: str = DEFAULT_WEBSA_GITHUB_URL,
) -> None:
    """Write a release corresponding-sources.txt manifest for bundled OSS components."""
    def git_rev(repo: Optional[Path]) -> str:
        if not repo or not (repo / ".git").exists():
            return "unknown"
        try:
            return subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=repo, text=True, stderr=subprocess.DEVNULL
            ).strip()
        except Exception:
            return "unknown"

    _, vm_ver = _parse_vm_mod_info()
    websa_rev = git_rev(websa_dir)
    desktop_rev = git_rev(REPO_ROOT)

    lines = [
        f"Harogic WebSA Desktop v{version} - Corresponding Sources & Build Provenance",
        "==========================================================================",
        "",
        "Primary Repositories (Apache-2.0):",
        f"  - harogic-websa-desktop: {desktop_repo_url} (commit: {desktop_rev})",
        f"  - harogic-websa:         {websa_github_url} (commit: {websa_rev})",
        "",
        "Patched / Bundled Upstream Open-Source Components:",
        f"  - gvx runtime (z.gfire.dev/gvx, gVisor-based): {vm_ver} (Apache-2.0)",
        f"      Source:  https://z.gfire.dev/gvx (Go module z.gfire.dev/gvx@{vm_ver})",
        "      Patches: patches/vm-vdso-and-hvf-vtimer.patch, patches/vm-udp-auto-publish.patch",
        "  - SoapyRemote (SoapySDRServer): 0.5.2 (BSL-1.0)",
        "      Source:  https://github.com/pothosware/SoapyRemote/archive/refs/tags/soapy-remote-0.5.2.tar.gz",
        "      Patches: patches/soapyremote-active-mtu.patch",
        "  - SoapyHarogic (libHarogicSupport.so): 762dbfa1512c705e1d8b86e820b06e8a10e08a92 (LGPL-2.1-or-later)",
        "      Source:  https://github.com/HAROGIC-Technologies/soapy-htra/tree/762dbfa1512c705e1d8b86e820b06e8a10e08a92",
        "      Patches: harogic-websa/tools/soapy-htra-stream-format.patch",
        "  - libusb: 1.0.30 (LGPL-2.1-or-later)",
        "      Source:  https://github.com/libusb/libusb/releases/tag/v1.0.30",
        "  - OnAir / websa-dtmb: v3.3.0 / 2da80af5597927d83d99fd832901cd51bf38dfb4 (GPL-3.0-or-later, standalone process)",
        "      Source:  https://github.com/adswill/OnAir/releases/tag/v3.3.0 and https://github.com/onair-sdr/onair",
        "      Patches: scripts/build_slim_onair.py, harogic-websa/tools/companions/dtmb/*.patch, patches/onair-dtmb-arm64-neon.patch",
        "  - FFmpeg (websa-dtmb-ffmpeg): 7.1.2 + AVS+/DRA + x264 (GPL-2.0-or-later, standalone process)",
        "      Source:  https://ffmpeg.org/releases/ffmpeg-7.1.2.tar.xz",
        "      Patches: harogic-websa/tools/companions/dtmb/player-threads.patch, AVS+/DRA patch",
        "  - FFTW: 3.3.10 (GPL-2.0-or-later, AVX2/FMA FFT backend for Linux x86_64 via usb-bridge/mkl_fftw_shim.c)",
        "      Source:  https://www.fftw.org/fftw-3.3.10.tar.gz",
        "  - Opus: 1.5.2 (BSD-3-Clause, built without DRED/OSCE neural weights)",
        "      Source:  https://downloads.xiph.org/releases/opus/opus-1.5.2.tar.gz",
        "  - gnss-sdr: (GPL-3.0-or-later, standalone process) https://github.com/gnss-sdr/gnss-sdr",
        "  - multimon-ng: (GPL-2.0-or-later, standalone process) https://github.com/EliasOenal/multimon-ng",
        "  - rtl_433: (GPL-2.0-or-later, standalone process) https://github.com/merbanan/rtl_433",
        "  - ONNX Runtime: 1.23.2 (MIT) https://github.com/microsoft/onnxruntime/releases/tag/v1.23.2",
        "  - Tauri v2: (Apache-2.0 / MIT) https://github.com/tauri-apps/tauri",
        "  - bubblewrap (Linux native edition): (LGPL-2.0-or-later) https://github.com/containers/bubblewrap",
        "",
        "Proprietary Vendor Runtime (Redistributed in official releases with vendor permission;",
        "NOT included in the Git source repositories):",
        "  - HAROGIC HTRA SDK (libhtraapi / libDigitalSigDemod)",
        "      Official downloads: https://www.harogic.com/linux-sdk/ and https://www.harogic.com/windows-sdk/",
        "",
        "See LICENSE, THIRD_PARTY_NOTICES.md, and LICENSES/ inside each release package for full license texts.",
    ]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _parse_vm_mod_info() -> tuple[str, str]:
    """Return (go_version, upstream_module_version) from vm-ext/go.mod."""
    go_mod = (REPO_ROOT / "vm-ext" / "go.mod").read_text(encoding="utf-8")
    m_go = re.search(r"(?m)^go\s+([0-9.]+)", go_mod)
    m_mod = re.search(r"(?m)^\s*z\.gfire\.dev/gvx\s+(v[^\s]+)", go_mod)
    if not m_mod:
        raise RuntimeError("Could not locate z.gfire.dev/gvx version in vm-ext/go.mod")
    return (m_go.group(1) if m_go else "1.24"), m_mod.group(1)


def _vm_patch_files() -> list[Path]:
    patches_dir = REPO_ROOT / "patches"
    if not patches_dir.is_dir():
        return []
    return sorted(p for p in patches_dir.glob("vm-*.patch") if p.is_file())


def ensure_patched_vm_workspace(cache_dir: Optional[Path] = None) -> tuple[Path, str]:
    """Prepare a reproducible patched copy of the gvx runtime module and a Go workspace.

    Applies all patches/vm-*.patch files onto a writable copy of the cached
    Go module and writes a go.work file linking vm-ext with the patched module
    without modifying tracked files. Returns (go_work_path, fingerprint).
    """
    cache_root = cache_dir or DEFAULT_CACHE_DIR
    go_ver, mod_ver = _parse_vm_mod_info()
    patches = _vm_patch_files()

    h = hashlib.sha256()
    h.update(f"vm-mod={mod_ver}\n".encode("utf-8"))
    for pf in patches:
        h.update(pf.name.encode("utf-8"))
        h.update(b"\x00")
        h.update(pf.read_bytes())
        h.update(b"\x00")
    fingerprint = h.hexdigest()

    work_dir = cache_root / "vm-patched"
    src_dir = work_dir / "src"
    go_work = work_dir / "go.work"
    stamp = work_dir / ".patch-stamp"

    if (
        stamp.is_file()
        and go_work.is_file()
        and src_dir.is_dir()
        and stamp.read_text(encoding="utf-8").strip() == fingerprint
    ):
        return go_work, fingerprint

    gomodcache = Path(
        subprocess.check_output(["go", "env", "GOMODCACHE"], text=True).strip()
    )
    orig_mod = gomodcache / "z.gfire.dev" / f"gvx@{mod_ver}"
    if not orig_mod.is_dir():
        run(["go", "mod", "download", f"z.gfire.dev/gvx@{mod_ver}"], cwd=REPO_ROOT / "vm-ext")
    if not orig_mod.is_dir():
        raise FileNotFoundError(f"Cached gvx runtime module not found at {orig_mod}")

    if src_dir.exists():
        # Make read-only module files writable before removal.
        for dp, dns, fns in os.walk(src_dir):
            os.chmod(dp, 0o755)
            for fn in fns:
                fp = Path(dp) / fn
                if not fp.is_symlink():
                    os.chmod(fp, 0o644)
        shutil.rmtree(src_dir)

    work_dir.mkdir(parents=True, exist_ok=True)
    shutil.copytree(orig_mod, src_dir, symlinks=True)
    for dp, dns, fns in os.walk(src_dir):
        os.chmod(dp, 0o755)
        for fn in fns:
            fp = Path(dp) / fn
            if not fp.is_symlink():
                os.chmod(fp, 0o644)

    for pf in patches:
        print(f"Applying gvx patch: {pf.name}", flush=True)
        with pf.open("rb") as fobj:
            subprocess.run(
                ["patch", "--batch", "-d", str(src_dir), "-p1"],
                stdin=fobj,
                check=True,
            )

    go_work.write_text(
        f"go {go_ver}\n\nuse (\n\t{(REPO_ROOT / 'vm-ext').resolve()}\n\t{src_dir.resolve()}\n)\n",
        encoding="utf-8",
    )
    stamp.write_text(fingerprint + "\n", encoding="utf-8")
    return go_work, fingerprint


def build_websa_vm(
    out_path: Path,
    goos: str,
    goarch: str,
    rebuild: bool = False,
    cache_dir: Optional[Path] = None,
) -> Path:
    """Build vm-ext (websa-vm) against the patched gvx workspace."""
    go_work, patch_fp = ensure_patched_vm_workspace(cache_dir=cache_dir)

    h = hashlib.sha256()
    h.update(f"{goos}/{goarch}/{patch_fp}\n".encode("utf-8"))
    for fp in sorted((REPO_ROOT / "vm-ext").rglob("*")):
        if fp.is_file():
            h.update(fp.relative_to(REPO_ROOT).as_posix().encode("utf-8"))
            h.update(b"\x00")
            h.update(fp.read_bytes())
    bin_fp = h.hexdigest()

    out_path.parent.mkdir(parents=True, exist_ok=True)
    bin_stamp = out_path.parent / f".{out_path.name}.sha256"
    if (
        not rebuild
        and out_path.is_file()
        and bin_stamp.is_file()
        and bin_stamp.read_text(encoding="utf-8").strip() == bin_fp
    ):
        return out_path

    env = os.environ.copy()
    env.update(
        {
            "CGO_ENABLED": "0",
            "GOOS": goos,
            "GOARCH": goarch,
            "GOWORK": str(go_work),
        }
    )
    run(
        ["go", "build", "-trimpath", "-ldflags=-s -w", "-o", str(out_path), "."],
        cwd=REPO_ROOT / "vm-ext",
        env=env,
    )
    bin_stamp.write_text(bin_fp + "\n", encoding="utf-8")
    return out_path
