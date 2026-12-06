#!/usr/bin/env python3
"""Reproducible builder for patched SoapySDRServer and SoapyHarogic driver.

Builds:
  - SoapySDRServer (SoapyRemote 0.5.2 + patches/soapyremote-active-mtu.patch)
  - libHarogicSupport.so (HAROGIC-Technologies/soapy-htra@762dbfa1512c705e1d8b86e820b06e8a10e08a92
    + harogic-websa/tools/soapy-htra-stream-format.patch)
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from fetch_deps import download_file, resolve_htra_sdk, resolve_websa
from pkg_common import DEFAULT_BUILD_DIR, DEFAULT_CACHE_DIR, DEFAULT_WEBSA_REPO, REPO_ROOT, run, strip_elf

SOAPY_REMOTE_VERSION = "0.5.2"
SOAPY_REMOTE_URL = f"https://github.com/pothosware/SoapyRemote/archive/refs/tags/soapy-remote-{SOAPY_REMOTE_VERSION}.tar.gz"


def build_soapy_harogic_amd64(websa_dir: Path, htra_sdk_dir: Path, out_so: Path, cache_dir: Path) -> Path:
    """Build patched x86_64 libHarogicSupport.so using harogic-websa/tools/build-soapy.sh."""
    script = websa_dir / "tools" / "build-soapy.sh"
    if not script.is_file():
        raise FileNotFoundError(f"Missing {script}")
    with tempfile.TemporaryDirectory(prefix="soapy-harogic-") as td:
        prefix = Path(td) / "prefix"
        env = os.environ.copy()
        env["SOAPY_SRC_CACHE"] = str((cache_dir / "deps" / "soapy-htra").resolve())
        run(["bash", str(script), "--sdk-root", str(htra_sdk_dir), "--prefix", str(prefix)], env=env)
        built = prefix / "lib" / "SoapySDR" / "modules0.8" / "libHarogicSupport.so"
        if not built.is_file():
            raise FileNotFoundError(f"Expected built module at {built}")
        out_so.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(built, out_so)
        strip_elf(out_so, shared=True)
        os.chmod(out_so, 0o755)
        return out_so


def build_soapy_remote_server_amd64(out_bin: Path, cache_dir: Path) -> Path:
    """Build patched x86_64 SoapySDRServer with active-MTU fix."""
    patch_file = REPO_ROOT / "patches" / "soapyremote-active-mtu.patch"
    arc = cache_dir / "deps" / f"soapy-remote-{SOAPY_REMOTE_VERSION}.tar.gz"
    if not arc.is_file():
        download_file(SOAPY_REMOTE_URL, arc)

    with tempfile.TemporaryDirectory(prefix="soapy-remote-") as td:
        td_path = Path(td)
        run(["tar", "-xzf", str(arc), "-C", str(td_path)])
        src = td_path / f"SoapyRemote-soapy-remote-{SOAPY_REMOTE_VERSION}"
        if patch_file.is_file():
            with patch_file.open("rb") as pf:
                subprocess.run(["patch", "--batch", "-p1", "-d", str(src)], stdin=pf, check=True)
        bld = td_path / "build"
        run(["cmake", "-S", str(src), "-B", str(bld), "-DCMAKE_BUILD_TYPE=Release"])
        run(["cmake", "--build", str(bld), "--target", "SoapySDRServer", "-j"])
        built = bld / "server" / "SoapySDRServer"
        if not built.is_file():
            raise FileNotFoundError(f"Expected SoapySDRServer at {built}")
        out_bin.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(built, out_bin)
        strip_elf(out_bin, shared=False)
        os.chmod(out_bin, 0o755)
        return out_bin


def main() -> None:
    parser = argparse.ArgumentParser(description="Build patched SoapySDRServer and libHarogicSupport.so (x86_64).")
    parser.add_argument("--websa-dir", default=os.environ.get("WEBSA_DIR", ""))
    parser.add_argument("--websa-repo", default=os.environ.get("WEBSA_REPO", DEFAULT_WEBSA_REPO))
    parser.add_argument("--htra-sdk-dir", default=os.environ.get("HTRA_SDK_DIR", ""))
    parser.add_argument("--build-dir", default=os.environ.get("BUILD_DIR", str(DEFAULT_BUILD_DIR)))
    parser.add_argument("--cache-dir", default=os.environ.get("CACHE_DIR", str(DEFAULT_CACHE_DIR)))
    parser.add_argument("--driver-only", action="store_true")
    parser.add_argument("--server-only", action="store_true")
    args = parser.parse_args()

    build_dir = Path(args.build_dir).expanduser().resolve()
    cache_dir = Path(args.cache_dir).expanduser().resolve()

    if not args.server_only:
        websa_dir = resolve_websa(args.websa_dir or None, args.websa_repo or None, cache_dir=cache_dir)
        htra_sdk = resolve_htra_sdk("linux", sdk_dir=args.htra_sdk_dir or None, cache_dir=cache_dir)
        so = build_soapy_harogic_amd64(
            websa_dir, htra_sdk, build_dir / "linux-amd64" / "libHarogicSupport.so", cache_dir
        )
        print(f"Built {so}")

    if not args.driver_only:
        srv = build_soapy_remote_server_amd64(build_dir / "SoapySDRServer", cache_dir)
        print(f"Built {srv}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
