#!/usr/bin/env python3
"""Portable dependency and vendor SDK resolver for Harogic WebSA builds.

Eliminates hardcoded machine paths by resolving each dependency in order:
  1. Explicit user-provided local path (Make variable / CLI flag / env var)
  2. Sibling checkout or standard local install path
  3. Local build cache (.cache/deps/)
  4. Automatic download from upstream GitHub / official HAROGIC vendor URL
"""

from __future__ import annotations

import argparse
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path
from typing import Optional

from pkg_common import (
    DEFAULT_CACHE_DIR,
    DEFAULT_WEBSA_REPO,
    REPO_ROOT,
    normalize_github_url,
    run,
)

DEFAULT_HTRA_LINUX_SDK_URL = "https://www.harogic.com/wp-content/uploads/2026/09/SA_Linux_API.zip"
DEFAULT_HTRA_LINUX_SDK_PAGE = "https://www.harogic.com/linux-sdk/"
DEFAULT_HTRA_WINDOWS_SDK_URL = "https://www.harogic.com/wp-content/uploads/2026/09/SA_Windows_API.zip"
DEFAULT_HTRA_WINDOWS_SDK_PAGE = "https://www.harogic.com/windows-sdk/"

LIBUSB_VERSION = "1.0.30"
LIBUSB_7Z_URL = f"https://github.com/libusb/libusb/releases/download/v{LIBUSB_VERSION}/libusb-{LIBUSB_VERSION}.7z"
LIBUSB_TAR_URL = f"https://github.com/libusb/libusb/releases/download/v{LIBUSB_VERSION}/libusb-{LIBUSB_VERSION}.tar.bz2"

ORT_VERSION = "1.23.2"
ORT_URLS = {
    ("linux", "x86_64"): f"https://github.com/microsoft/onnxruntime/releases/download/v{ORT_VERSION}/onnxruntime-linux-x64-{ORT_VERSION}.tgz",
    ("linux", "arm64"): f"https://github.com/microsoft/onnxruntime/releases/download/v{ORT_VERSION}/onnxruntime-linux-aarch64-{ORT_VERSION}.tgz",
    ("windows", "amd64"): f"https://github.com/microsoft/onnxruntime/releases/download/v{ORT_VERSION}/onnxruntime-win-x64-{ORT_VERSION}.zip",
    ("windows", "arm64"): f"https://github.com/microsoft/onnxruntime/releases/download/v{ORT_VERSION}/onnxruntime-win-arm64-{ORT_VERSION}.zip",
}

MACOS_SDK_VERSION = "15.5"
MACOS_SDK_URL = f"https://github.com/joseluisq/macosx-sdks/releases/download/{MACOS_SDK_VERSION}/MacOSX{MACOS_SDK_VERSION}.sdk.tar.xz"
RCODESIGN_VERSION = "0.29.0"
RCODESIGN_URL = (
    f"https://github.com/indygreg/apple-platform-rs/releases/download/"
    f"apple-codesign/{RCODESIGN_VERSION}/apple-codesign-{RCODESIGN_VERSION}-x86_64-unknown-linux-musl.tar.gz"
)
APPIMAGETOOL_URLS = {
    "x86_64": "https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-x86_64.AppImage",
    "aarch64": "https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-aarch64.AppImage",
}
CARGO_XWIN_VERSION = "0.24.2"
CARGO_XWIN_URL = (
    f"https://github.com/rust-cross/cargo-xwin/releases/download/"
    f"v{CARGO_XWIN_VERSION}/cargo-xwin-v{CARGO_XWIN_VERSION}.x86_64-unknown-linux-musl.tar.gz"
)


def download_file(url: str, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    if tmp.exists():
        tmp.unlink()
    print(f"Downloading {url} -> {dest}", flush=True)
    if shutil.which("curl"):
        run(["curl", "-fL", "--retry", "3", "-o", str(tmp), url])
    else:
        req = urllib.request.Request(url, headers={"User-Agent": "harogic-websa-packager/1.0"})
        with urllib.request.urlopen(req, timeout=120) as resp, tmp.open("wb") as out:
            shutil.copyfileobj(resp, out)
    tmp.replace(dest)
    return dest


def discover_vendor_zip_url(page_url: str, pattern: str, fallback_url: str) -> str:
    """Attempt to discover the latest vendor SDK archive URL from HAROGIC's SDK page."""
    try:
        req = urllib.request.Request(page_url, headers={"User-Agent": "harogic-websa-packager/1.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            html = resp.read().decode("utf-8", "replace")
        matches = re.findall(pattern, html, flags=re.IGNORECASE)
        if matches:
            return matches[0]
    except Exception:
        pass
    return fallback_url


def resolve_websa(
    websa_dir: Optional[str] = None,
    websa_repo: Optional[str] = None,
    websa_ref: Optional[str] = None,
    cache_dir: Path = DEFAULT_CACHE_DIR,
) -> Path:
    """Locate harogic-websa locally (explicit or sibling dir) or clone from GitHub."""
    if websa_dir:
        p = Path(websa_dir).expanduser().resolve()
        if (p / "backend" / "Cargo.toml").is_file() or (p / "frontend").is_dir():
            return p
        raise FileNotFoundError(f"WEBSA_DIR does not look like a harogic-websa checkout: {p}")

    # Search sibling directory (same level as this repo) and local child directory first.
    for candidate in (
        REPO_ROOT.parent / "harogic-websa",
        REPO_ROOT / "harogic-websa",
        cache_dir / "deps" / "harogic-websa",
    ):
        if (candidate / "backend" / "Cargo.toml").is_file():
            return candidate.resolve()

    repo_url = (websa_repo or os.environ.get("WEBSA_REPO") or DEFAULT_WEBSA_REPO).strip()
    clone_dest = (cache_dir / "deps" / "harogic-websa").resolve()
    clone_dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["git", "clone", "--depth", "1"]
    if websa_ref:
        cmd.extend(["--branch", websa_ref])
    cmd.extend([repo_url, str(clone_dest)])
    run(cmd)
    return clone_dest


def _is_valid_linux_htra_sdk(path: Path) -> bool:
    return (path / "inc" / "htra_api.h").is_file() and (
        (path / "lib" / "x86_64").is_dir() or (path / "lib" / "aarch64").is_dir()
    )


def _normalize_extracted_linux_sdk(extracted_root: Path, dest: Path) -> Path:
    """Normalize HAROGIC SA_Linux_API.zip into standard inc/, lib/{x86_64,aarch64}, configs/ layout."""
    if dest.exists():
        shutil.rmtree(dest)
    (dest / "inc").mkdir(parents=True, exist_ok=True)
    (dest / "configs").mkdir(parents=True, exist_ok=True)

    # Locate htra_api.h and library architecture folders anywhere inside the unpacked archive.
    for h_file in extracted_root.rglob("*.h"):
        if h_file.name.startswith("htra_api") or h_file.name == "liquid.h":
            shutil.copy2(h_file, dest / "inc" / h_file.name)

    for cfg_name in ("htrausb.conf", "htra-cyusb.rules"):
        for found in extracted_root.rglob(cfg_name):
            shutil.copy2(found, dest / "configs" / cfg_name)
            break

    for arch in ("x86_64", "aarch64"):
        for cand in extracted_root.rglob(arch):
            if cand.is_dir() and any(cand.glob("libhtraapi.so*")):
                target_arch = dest / "lib" / arch
                target_arch.mkdir(parents=True, exist_ok=True)
                for item in cand.iterdir():
                    if item.is_file() or item.is_symlink():
                        dst_item = target_arch / item.name
                        if item.is_symlink():
                            if dst_item.exists() or dst_item.is_symlink():
                                dst_item.unlink()
                            dst_item.symlink_to(os.readlink(item))
                        else:
                            shutil.copy2(item, dst_item)
                # Ensure standard SONAME symlinks exist if zip stripped them
                versioned = sorted(target_arch.glob("libhtraapi.so.0.*"))
                if versioned:
                    latest = versioned[-1].name
                    for alias in ("libhtraapi.so.0", "libhtraapi.so"):
                        link = target_arch / alias
                        if not link.exists() and not link.is_symlink():
                            link.symlink_to(latest)
                break

    if not _is_valid_linux_htra_sdk(dest):
        raise RuntimeError(
            f"Downloaded HAROGIC Linux SDK archive did not contain expected inc/htra_api.h and lib/{{x86_64,aarch64}}/libhtraapi.so* (extracted under {dest})"
        )
    return dest


def resolve_htra_sdk(
    os_name: str = "linux",
    sdk_dir: Optional[str] = None,
    sdk_url: Optional[str] = None,
    cache_dir: Path = DEFAULT_CACHE_DIR,
) -> Path:
    """Resolve HAROGIC vendor HTRA SDK locally or download automatically from harogic.com."""
    os_key = os_name.lower()

    if sdk_dir:
        p = Path(sdk_dir).expanduser().resolve()
        if os_key == "linux" and _is_valid_linux_htra_sdk(p):
            return p
        if os_key == "windows" and p.is_dir():
            return p
        raise FileNotFoundError(f"Specified HTRA SDK directory is invalid for {os_key}: {p}")

    if os_key == "linux":
        for cand in (Path("/opt/htraapi"), cache_dir / "deps" / "htra-sdk-linux"):
            if _is_valid_linux_htra_sdk(cand):
                return cand.resolve()

        url = (sdk_url or "").strip() or discover_vendor_zip_url(
            DEFAULT_HTRA_LINUX_SDK_PAGE,
            r'https://www\.harogic\.com/wp-content/uploads/[^"\'<>]+SA_Linux_API[^"\'<>]*\.zip',
            DEFAULT_HTRA_LINUX_SDK_URL,
        )
        dest = (cache_dir / "deps" / "htra-sdk-linux").resolve()
        with tempfile.TemporaryDirectory(prefix="htra-linux-sdk-") as td:
            td_path = Path(td)
            archive = download_file(url, td_path / "SA_Linux_API.zip")
            unpacked = td_path / "unpacked"
            unpacked.mkdir()
            with zipfile.ZipFile(archive) as zf:
                zf.extractall(unpacked)
            # Extract nested tarballs/zips if HAROGIC wraps a .tar.gz inside SA_Linux_API.zip
            for nested in list(unpacked.rglob("*.tar.gz")) + list(unpacked.rglob("*.tgz")):
                with tarfile.open(nested) as tf:
                    tf.extractall(nested.parent)
            return _normalize_extracted_linux_sdk(unpacked, dest)

    if os_key == "windows":
        dest = (cache_dir / "deps" / "htra-sdk-windows").resolve()
        if dest.is_dir() and any(dest.rglob("*.dll")):
            return dest

        url = (sdk_url or "").strip() or discover_vendor_zip_url(
            DEFAULT_HTRA_WINDOWS_SDK_PAGE,
            r'https://www\.harogic\.com/wp-content/uploads/[^"\'<>]+SA_Windows_API[^"\'<>]*\.zip',
            DEFAULT_HTRA_WINDOWS_SDK_URL,
        )
        with tempfile.TemporaryDirectory(prefix="htra-win-sdk-") as td:
            td_path = Path(td)
            archive = download_file(url, td_path / "SA_Windows_API.zip")
            if dest.exists():
                shutil.rmtree(dest)
            dest.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(archive) as zf:
                zf.extractall(dest)
        return dest

    raise ValueError(f"Unsupported HTRA SDK OS: {os_name}")


def resolve_libusb(
    platform_key: str,
    libusb_dir: Optional[str] = None,
    cache_dir: Path = DEFAULT_CACHE_DIR,
) -> Path:
    """Resolve platform libusb runtime library locally or download/build official v1.0.30."""
    filename = "libusb-1.0.0.dylib" if platform_key.startswith("darwin-") else "libusb-1.0.dll"

    candidates = []
    if libusb_dir:
        base = Path(libusb_dir).expanduser().resolve()
        candidates.extend([base / platform_key / filename, base / filename])
    candidates.append(cache_dir / "deps" / "libusb" / platform_key / filename)
    if platform_key == "darwin-arm64":
        candidates.extend(
            [
                Path("/opt/homebrew/opt/libusb/lib/libusb-1.0.0.dylib"),
                Path("/usr/local/opt/libusb/lib/libusb-1.0.0.dylib"),
            ]
        )
    for c in candidates:
        if c.is_file():
            return c.resolve()

    if platform_key.startswith("windows-"):
        dest = (cache_dir / "deps" / "libusb" / platform_key / filename).resolve()
        with tempfile.TemporaryDirectory(prefix="libusb-win-") as td:
            td_path = Path(td)
            arc = download_file(LIBUSB_7Z_URL, td_path / f"libusb-{LIBUSB_VERSION}.7z")
            ext = td_path / "ext"
            ext.mkdir()
            if shutil.which("bsdtar"):
                run(["bsdtar", "-xf", str(arc), "-C", str(ext)])
            elif shutil.which("7z"):
                run(["7z", "x", f"-o{ext}", str(arc)])
            else:
                raise RuntimeError("Install bsdtar or 7z to extract official libusb Windows archive")
            arch_dir = "VS2022/MS64/dll" if platform_key == "windows-amd64" else "VS2022/ARM64/dll"
            dll = ext / arch_dir / "libusb-1.0.dll"
            if not dll.is_file():
                found = list(ext.rglob("libusb-1.0.dll"))
                if not found:
                    raise FileNotFoundError(f"libusb-1.0.dll not found inside {LIBUSB_7Z_URL}")
                dll = found[0]
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dll, dest)
            return dest

    if platform_key == "darwin-arm64":
        dest = (cache_dir / "deps" / "libusb" / platform_key / filename).resolve()
        with tempfile.TemporaryDirectory(prefix="libusb-darwin-") as td:
            td_path = Path(td)
            arc = download_file(LIBUSB_TAR_URL, td_path / f"libusb-{LIBUSB_VERSION}.tar.bz2")
            run(["tar", "-xjf", str(arc), "-C", str(td_path)])
            src = td_path / f"libusb-{LIBUSB_VERSION}"
            libusb_src = src / "libusb"
            # Build libusb-1.0.0.dylib directly (works on both macOS and Linux cross-compile hosts).
            c_sources = [
                libusb_src / "core.c",
                libusb_src / "descriptor.c",
                libusb_src / "hotplug.c",
                libusb_src / "io.c",
                libusb_src / "strerror.c",
                libusb_src / "sync.c",
                libusb_src / "os" / "darwin_usb.c",
                libusb_src / "os" / "events_posix.c",
                libusb_src / "os" / "threads_posix.c",
            ]
            (src / "config.h").write_text(
                "#define DEFAULT_VISIBILITY __attribute__((visibility(\"default\")))\n"
                "#define ENABLE_LOGGING 1\n"
                "#define HAVE_CLOCK_GETTIME 1\n"
                "#define HAVE_NFDS_T 1\n"
                "#define HAVE_PIPE2 0\n"
                "#define HAVE_PTHREAD_CONDATTR_SETCLOCK 0\n"
                "#define HAVE_PTHREAD_SETNAME_NP 1\n"
                "#define HAVE_PTHREAD_THREADID_NP 1\n"
                "#define HAVE_STRING_H 1\n"
                "#define HAVE_STRUCT_TIMESPEC 1\n"
                "#define HAVE_SYS_TIME_H 1\n"
                "#define PLATFORM_POSIX 1\n",
                encoding="utf-8",
            )
            dest.parent.mkdir(parents=True, exist_ok=True)
            env = os.environ.copy()
            if platform.system() == "Linux":
                sdk, _ = resolve_macos_cross(cache_dir=cache_dir)
                cc = str(REPO_ROOT / "scripts" / "macos-arm64-clang.sh")
                env["MACOS_SDK_PATH"] = str(sdk)
                env["SDKROOT"] = str(sdk)
                env["MACOSX_DEPLOYMENT_TARGET"] = "13.0"
                cmd = [cc]
            else:
                cmd = ["clang", "-arch", "arm64", "-mmacosx-version-min=13.0"]
            cmd.extend(
                [
                    "-O2",
                    "-fPIC",
                    "-dynamiclib",
                    "-install_name",
                    "@loader_path/libusb-1.0.0.dylib",
                    f"-I{src}",
                    f"-I{libusb_src}",
                    *[str(s) for s in c_sources],
                    "-framework",
                    "IOKit",
                    "-framework",
                    "CoreFoundation",
                    "-framework",
                    "Security",
                    "-lobjc",
                    "-lpthread",
                    "-o",
                    str(dest),
                ]
            )
            run(cmd, env=env)
            os.chmod(dest, 0o755)
            return dest

    raise FileNotFoundError(
        f"Missing {filename} for {platform_key}. Provide LIBUSB_DIR or place it at .cache/deps/libusb/{platform_key}/{filename}."
    )


def resolve_onnxruntime(
    os_name: str,
    arch: str,
    ort_dir: Optional[str] = None,
    websa_dir: Optional[Path] = None,
    cache_dir: Path = DEFAULT_CACHE_DIR,
) -> Path:
    """Resolve ONNX Runtime v1.23.2 shared library locally or auto-download from Microsoft releases."""
    key = (os_name.lower(), arch.lower())
    lib_name = "onnxruntime.dll" if key[0] == "windows" else f"libonnxruntime.so.{ORT_VERSION}"

    candidates = []
    if ort_dir:
        base = Path(ort_dir).expanduser().resolve()
        candidates.extend([base / lib_name, base / "lib" / lib_name])
    if websa_dir and key == ("linux", "x86_64"):
        candidates.append(websa_dir / "runtime" / "linux-x86_64" / lib_name)
    candidates.append(cache_dir / "deps" / "onnxruntime" / f"{key[0]}-{key[1]}" / lib_name)

    for c in candidates:
        if c.is_file():
            return c.resolve()

    url = ORT_URLS.get(key)
    if not url:
        raise FileNotFoundError(f"No ONNX Runtime download URL configured for {key}")

    dest = (cache_dir / "deps" / "onnxruntime" / f"{key[0]}-{key[1]}" / lib_name).resolve()
    with tempfile.TemporaryDirectory(prefix="ort-dl-") as td:
        td_path = Path(td)
        arc = download_file(url, td_path / Path(url).name)
        ext = td_path / "ext"
        ext.mkdir()
        if str(arc).endswith(".zip"):
            with zipfile.ZipFile(arc) as zf:
                zf.extractall(ext)
        else:
            with tarfile.open(arc) as tf:
                tf.extractall(ext)
        matches = list(ext.rglob(lib_name))
        if not matches:
            raise FileNotFoundError(f"{lib_name} not found inside {url}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(matches[0], dest)
        os.chmod(dest, 0o755)
        return dest


def resolve_macos_cross(
    macos_sdk_path: Optional[str] = None,
    rcodesign_bin: Optional[str] = None,
    cache_dir: Path = DEFAULT_CACHE_DIR,
) -> tuple[Path, Path]:
    """Ensure MacOSX15.5.sdk and rcodesign exist for Linux -> macOS arm64 cross-compilation."""
    sdk_candidates = []
    if macos_sdk_path:
        sdk_candidates.append(Path(macos_sdk_path).expanduser())
    if os.environ.get("MACOS_SDK_PATH"):
        sdk_candidates.append(Path(os.environ["MACOS_SDK_PATH"]).expanduser())
    sdk_candidates.extend(
        [
            cache_dir / "macos-cross" / f"MacOSX{MACOS_SDK_VERSION}.sdk",
            Path.home() / ".cache" / "harogic-macos-cross" / f"MacOSX{MACOS_SDK_VERSION}.sdk",
        ]
    )
    sdk: Optional[Path] = None
    for c in sdk_candidates:
        if c.is_dir():
            sdk = c.resolve()
            break
    if sdk is None:
        cross_dir = (cache_dir / "macos-cross").resolve()
        cross_dir.mkdir(parents=True, exist_ok=True)
        arc = download_file(MACOS_SDK_URL, cross_dir / f"MacOSX{MACOS_SDK_VERSION}.sdk.tar.xz")
        run(["tar", "-xf", str(arc), "-C", str(cross_dir)])
        arc.unlink(missing_ok=True)
        sdk = cross_dir / f"MacOSX{MACOS_SDK_VERSION}.sdk"

    rc_candidates = []
    if rcodesign_bin:
        rc_candidates.append(Path(rcodesign_bin).expanduser())
    if shutil.which("rcodesign"):
        rc_candidates.append(Path(shutil.which("rcodesign")))  # type: ignore[arg-type]
    rc_candidates.extend(
        [
            cache_dir / "macos-cross" / "rcodesign",
            Path.home() / ".cache" / "harogic-macos-cross" / "rcodesign",
        ]
    )
    rc: Optional[Path] = None
    for c in rc_candidates:
        if c.is_file() and os.access(c, os.X_OK):
            rc = c.resolve()
            break
    if rc is None:
        cross_dir = (cache_dir / "macos-cross").resolve()
        cross_dir.mkdir(parents=True, exist_ok=True)
        arc = download_file(RCODESIGN_URL, cross_dir / "rcodesign.tar.gz")
        run(["tar", "-xzf", str(arc), "-C", str(cross_dir), "--strip-components=1"])
        arc.unlink(missing_ok=True)
        rc = cross_dir / "rcodesign"
        os.chmod(rc, 0o755)

    return sdk, rc


def resolve_appimagetool(
    appimagetool_bin: Optional[str] = None,
    cache_dir: Path = DEFAULT_CACHE_DIR,
) -> Path:
    """Resolve appimagetool locally or auto-download the official continuous release."""
    host_arch = platform.machine().lower()
    if host_arch in ("amd64", "x86_64"):
        host_arch = "x86_64"
    elif host_arch in ("arm64", "aarch64"):
        host_arch = "aarch64"

    candidates = []
    if appimagetool_bin:
        candidates.append(Path(appimagetool_bin).expanduser())
    if os.environ.get("APPIMAGETOOL_BIN"):
        candidates.append(Path(os.environ["APPIMAGETOOL_BIN"]).expanduser())
    sys_tool = shutil.which("appimagetool")
    if sys_tool:
        candidates.append(Path(sys_tool))
    candidates.append(cache_dir / "deps" / "appimagetool" / f"appimagetool-{host_arch}.AppImage")

    for c in candidates:
        if c.is_file() and os.access(c, os.X_OK):
            return c.resolve()

    url = APPIMAGETOOL_URLS.get(host_arch)
    if not url:
        raise RuntimeError(f"Unsupported host architecture for appimagetool: {host_arch}")

    dest = (cache_dir / "deps" / "appimagetool" / f"appimagetool-{host_arch}.AppImage").resolve()
    download_file(url, dest)
    os.chmod(dest, 0o755)
    return dest


def resolve_cargo_xwin(
    cargo_xwin_bin: Optional[str] = None,
    cache_dir: Path = DEFAULT_CACHE_DIR,
) -> Path:
    """Resolve cargo-xwin locally or auto-download the prebuilt Linux release binary."""
    candidates = []
    if cargo_xwin_bin:
        candidates.append(Path(cargo_xwin_bin).expanduser())
    if os.environ.get("CARGO_XWIN_BIN"):
        candidates.append(Path(os.environ["CARGO_XWIN_BIN"]).expanduser())
    sys_tool = shutil.which("cargo-xwin")
    if sys_tool:
        candidates.append(Path(sys_tool))
    candidates.append(cache_dir / "deps" / "cargo-xwin" / "cargo-xwin")

    for c in candidates:
        if c.is_file() and os.access(c, os.X_OK):
            return c.resolve()

    if platform.system() != "Linux" or platform.machine().lower() not in ("x86_64", "amd64"):
        raise RuntimeError("Auto-downloading cargo-xwin is currently supported on Linux x86_64 hosts; install cargo-xwin manually.")

    dest_dir = (cache_dir / "deps" / "cargo-xwin").resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)
    arc = download_file(CARGO_XWIN_URL, dest_dir / f"cargo-xwin-v{CARGO_XWIN_VERSION}.tar.gz")
    run(["tar", "-xzf", str(arc), "-C", str(dest_dir)])
    arc.unlink(missing_ok=True)
    bin_path = dest_dir / "cargo-xwin"
    if not bin_path.is_file():
        found = list(dest_dir.rglob("cargo-xwin"))
        if not found:
            raise FileNotFoundError("cargo-xwin binary not found after extracting archive")
        shutil.copy2(found[0], bin_path)
    os.chmod(bin_path, 0o755)
    return bin_path


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Resolve or fetch harogic-websa source and vendor dependencies."
    )
    parser.add_argument("--websa-dir", default=os.environ.get("WEBSA_DIR", ""))
    parser.add_argument("--websa-repo", default=os.environ.get("WEBSA_REPO", DEFAULT_WEBSA_REPO))
    parser.add_argument("--websa-ref", default=os.environ.get("WEBSA_REF", ""))
    parser.add_argument("--htra-sdk-dir", default=os.environ.get("HTRA_SDK_DIR", ""))
    parser.add_argument("--htra-linux-sdk-url", default=os.environ.get("HTRA_LINUX_SDK_URL", ""))
    parser.add_argument("--htra-windows-sdk-dir", default=os.environ.get("HTRA_WINDOWS_SDK_DIR", ""))
    parser.add_argument("--htra-windows-sdk-url", default=os.environ.get("HTRA_WINDOWS_SDK_URL", ""))
    parser.add_argument("--libusb-dir", default=os.environ.get("LIBUSB_DIR", ""))
    parser.add_argument("--cache-dir", default=os.environ.get("CACHE_DIR", str(DEFAULT_CACHE_DIR)))
    parser.add_argument("--ensure-websa", action="store_true")
    parser.add_argument("--ensure-sdk", choices=["linux", "windows"])
    parser.add_argument("--ensure-macos-cross", action="store_true")
    parser.add_argument("--print-summary", action="store_true")
    args = parser.parse_args()

    cache = Path(args.cache_dir).expanduser().resolve()

    if args.ensure_websa or args.print_summary:
        websa = resolve_websa(
            args.websa_dir or None,
            args.websa_repo or None,
            args.websa_ref or None,
            cache,
        )
        print(f"WEBSA_DIR={websa}")
        print(f"WEBSA_GITHUB_URL={normalize_github_url(args.websa_repo)}")

    if args.ensure_sdk == "linux" or args.print_summary:
        sdk = resolve_htra_sdk(
            "linux",
            args.htra_sdk_dir or None,
            args.htra_linux_sdk_url or None,
            cache,
        )
        print(f"HTRA_SDK_DIR={sdk}")

    if args.ensure_sdk == "windows":
        wsdk = resolve_htra_sdk(
            "windows",
            args.htra_windows_sdk_dir or None,
            args.htra_windows_sdk_url or None,
            cache,
        )
        print(f"HTRA_WINDOWS_SDK_DIR={wsdk}")

    if args.ensure_macos_cross and platform.system() == "Linux":
        sdk, rc = resolve_macos_cross(cache_dir=cache)
        print(f"MACOS_SDK_PATH={sdk}")
        print(f"RCODESIGN_BIN={rc}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
