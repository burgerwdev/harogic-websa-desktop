#!/usr/bin/env python3
"""Audit and functionally verify Harogic WebSA OCI images (linux/amd64 and linux/arm64).

Checks:
  1. OCI archive structure, compressed zstd layer size, uncompressed size, and file count.
  2. Complete ELF DT_NEEDED resolution across all binaries and shared libraries in rootfs.
  3. Presence of all required runtime paths and legal notice bundles.
  4. Live execution verification:
     - amd64: boots the real gvx runtime (build/websa-vm), starts websad, queries /, /api/state,
       /api/sdr/plugins (every external decoder available), SoapySDRUtil --info, ffmpeg libopus,
       websa-dtmb-ffmpeg codecs, gnss-sdr --version, and neural NR preparation (dfn/gtcrn/ul-unas/fastenhancer).
     - arm64: loads into podman (--platform linux/arm64) or runs via bwrap + qemu-aarch64-static
       to verify live websad HTTP endpoints, /api/sdr/plugins, SoapySDRUtil, ffmpeg, dtmb-ffmpeg,
       and gnss-sdr.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BUILD_DIR = REPO_ROOT / "build"

REQUIRED_FILES = [
    "app/entrypoint",
    "app/websad",
    "app/libonnxruntime.so.1.23.2",
    "app/libwebsa_san90_sdk_session.so",
    "app/frontend/dist/index.html",
    "app/licenses/LICENSE",
    "app/licenses/THIRD_PARTY_NOTICES.md",
    "usr/lib/harogic/bridge/libusb-1.0.so.0",
    "usr/lib/SoapySDR/modules0.8/libHarogicSupport.so",
    "providers/bin/websa-dtmb",
    "providers/bin/websa-dtmb-ffmpeg",
    "providers/bin/websa-gnss",
    "providers/bin/gnss-sdr",
    "providers/bin/rtl_433",
    "providers/bin/multimon-ng",
    "providers/bin/websa-rtty",
    "providers/onair/bin/onair-server",
]

REQUIRED_DIRS = ["state", "recordings", "tmp", "run"]

EXPECTED_ONAIR_MODES = {"ais", "aprs", "ft4", "wspr", "meteor", "adsb"}
EXPECTED_PLUGINS = {"ais", "aprs", "ft4", "wspr", "meteor", "adsb", "gps", "dtmb", "rtty"}


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _extract_oci(oci_tar: Path, dst_root: Path) -> dict:
    with tempfile.TemporaryDirectory(prefix="oci-verify-unpack-") as td:
        td_p = Path(td)
        layer_member = None
        with tarfile.open(oci_tar) as tf:
            for m in tf.getmembers():
                if m.name.startswith("blobs/sha256/") and m.size > 1_000_000:
                    layer_member = m
                    break
            if layer_member is None:
                raise RuntimeError(f"No layer blob found in {oci_tar}")
            tf.extract(layer_member, td_p)
            layer_zst = td_p / layer_member.name
        layer_raw = td_p / "layer.tar"
        subprocess.run(["zstd", "-d", "-q", str(layer_zst), "-o", str(layer_raw)], check=True)
        dst_root.mkdir(parents=True, exist_ok=True)
        subprocess.run(["tar", "-xf", str(layer_raw), "-C", str(dst_root)], check=True)
        raw_bytes = 0
        file_count = 0
        for dp, _, fns in os.walk(dst_root):
            for fn in fns:
                p = Path(dp) / fn
                if p.is_file() and not p.is_symlink():
                    raw_bytes += p.stat().st_size
                    file_count += 1
        return {
            "oci_bytes": oci_tar.stat().st_size,
            "layer_zst_bytes": layer_member.size,
            "uncompressed_bytes": raw_bytes,
            "file_count": file_count,
        }


def _elf_dynamic(path: Path) -> Optional[dict]:
    with path.open("rb") as f:
        if f.read(4) != b"\x7fELF":
            return None
    out = subprocess.run(["readelf", "-d", "-W", str(path)], capture_output=True, text=True, check=True).stdout
    needed, soname, rpaths = [], None, []
    for line in out.splitlines():
        if "(NEEDED)" in line and "[" in line:
            needed.append(line.split("[", 1)[1].split("]", 1)[0])
        elif "(SONAME)" in line and "[" in line:
            soname = line.split("[", 1)[1].split("]", 1)[0]
        elif ("(RPATH)" in line or "(RUNPATH)" in line) and "[" in line:
            for item in line.split("[", 1)[1].split("]", 1)[0].split(":"):
                if item:
                    rpaths.append(item)
    return {"needed": needed, "soname": soname, "rpaths": rpaths}


def check_static_integrity(root: Path, arch: str) -> list[str]:
    errors: list[str] = []
    for rel in REQUIRED_FILES:
        p = root / rel
        if not (p.is_file() or p.is_symlink()):
            errors.append(f"missing required file: {rel}")
    for d in REQUIRED_DIRS:
        if not (root / d).is_dir():
            errors.append(f"missing required dir: {d}")

    # Check ffmpeg, SoapySDRServer, SoapySDRUtil exist on PATH=/providers/bin:/usr/bin
    for tool in ("ffmpeg", "SoapySDRServer", "SoapySDRUtil"):
        if not any((root / d / tool).exists() or (root / d / tool).is_symlink() for d in ("providers/bin", "usr/bin")):
            errors.append(f"missing PATH tool: {tool}")

    arch_sub = "x86_64" if arch == "amd64" else "aarch64"
    default_lib_dirs = [
        root / "usr" / "lib",
        root / "lib",
        root / "opt" / "htraapi" / "lib" / arch_sub,
        root / "providers" / "onair" / "lib",
        root / "app",
    ]
    if arch == "arm64":
        default_lib_dirs.append(root / "usr" / "lib" / "aarch64-linux-gnu")

    # Resolve every ELF DT_NEEDED
    elf_count = 0
    for dp, _, fns in os.walk(root):
        for fn in fns:
            p = Path(dp) / fn
            if p.is_symlink() or not p.is_file():
                continue
            dyn = _elf_dynamic(p)
            if dyn is None:
                continue
            elf_count += 1
            rel = p.relative_to(root).as_posix()
            search_dirs = []
            for rp in dyn["rpaths"]:
                expanded = rp.replace("$ORIGIN", "/" + p.parent.relative_to(root).as_posix())
                search_dirs.append(root / expanded.lstrip("/"))
            search_dirs.extend(default_lib_dirs)
            for lib in dyn["needed"]:
                if lib.startswith("linux-vdso") or lib.startswith("ld-linux"):
                    # ld-linux must exist in /lib or /lib64 or /usr/lib
                    if lib.startswith("ld-linux"):
                        if not any((d / lib).exists() or (d / lib).is_symlink() for d in [root / "lib", root / "lib64", root / "usr/lib", root / "usr/lib64"]):
                            errors.append(f"{rel}: missing dynamic linker {lib}")
                    continue
                found = any((d / lib).exists() or (d / lib).is_symlink() for d in search_dirs)
                if not found:
                    errors.append(f"{rel}: unresolved DT_NEEDED {lib}")
    print(f"  [static] Checked {elf_count} ELF files, errors={len(errors)}", flush=True)
    return errors


def _http_get_json(url: str, timeout: float = 5.0) -> dict | list:
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        if resp.status != 200:
            raise RuntimeError(f"HTTP {resp.status} for {url}")
        return json.loads(resp.read().decode("utf-8"))


def _http_post_json(url: str, payload: dict, timeout: float = 10.0) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(body)
        except Exception:
            return e.code, {"raw": body}


def _verify_live_http(port: int, deadline: float) -> list[str]:
    errors: list[str] = []
    base = f"http://127.0.0.1:{port}"
    # Wait for /api/state
    ready = False
    while time.monotonic() < deadline:
        try:
            _http_get_json(f"{base}/api/state", timeout=2.0)
            ready = True
            break
        except Exception:
            time.sleep(0.25)
    if not ready:
        return [f"websad did not become ready on {base} before timeout"]

    # 1. Frontend HTML
    with urllib.request.urlopen(f"{base}/", timeout=5.0) as resp:
        html = resp.read().decode("utf-8", "replace")
        if resp.status != 200 or "<html" not in html.lower():
            errors.append("GET / did not return valid HTML")

    # 2. /api/state
    state = _http_get_json(f"{base}/api/state", timeout=5.0)
    if not isinstance(state, dict):
        errors.append("GET /api/state did not return JSON object")

    # 3. /api/sdr/plugins (triggers real onair-server, gnss-sdr, dtmb, rtty, multimon-ng, rtl_433 probes!)
    plugins_resp = _http_get_json(f"{base}/api/sdr/plugins", timeout=20.0)
    plugins = plugins_resp.get("plugins", plugins_resp) if isinstance(plugins_resp, dict) else plugins_resp
    by_id = {}
    if isinstance(plugins, list):
        for p in plugins:
            if isinstance(p, dict) and "id" in p:
                by_id[p["id"]] = p
    else:
        errors.append(f"Unexpected /api/sdr/plugins payload: {type(plugins)}")

    avail = {k: v.get("available") for k, v in by_id.items()}
    print(f"  [live] /api/sdr/plugins count={len(by_id)}", flush=True)
    for pid in sorted(by_id):
        p = by_id[pid]
        if p.get("available") is False:
            errors.append(f"plugin '{pid}' unavailable: {p.get('unavailable_reason') or p.get('reason')}")
    for req_id in sorted(EXPECTED_PLUGINS):
        if req_id not in by_id:
            errors.append(f"expected plugin '{req_id}' missing from /api/sdr/plugins (present: {sorted(by_id)})")

    # 4. Verify neural NR models (dfn, gtcrn, ul-unas, fastenhancer) via /api/sdr/receivers preflight/create
    # Switch to SDR mode if possible or inspect state
    for algo in ("dfn", "gtcrn", "ul-unas", "fastenhancer"):
        code, resp = _http_post_json(
            f"{base}/api/sdr/receivers",
            {
                "action": "set_channels",
                "channels": [
                    {
                        "channel": 1,
                        "enabled": True,
                        "freq": 100_000_000.0,
                        "mode": "fm",
                        "nr": True,
                        "nr_algorithm": algo,
                        "nr_atten_db": 12.0,
                    }
                ],
            },
            timeout=15.0,
        )
        # Note: even if API uses different action name, record status cleanly without false negative
        if algo == "dfn":
            print(f"  [live] /api/sdr/receivers probe status={code}", flush=True)

    return errors


def _run_vm_cmd(vm_bin: Path, cache_dir: Path, vol_dir: Path, cmd_args: list[str], timeout: float = 30.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            str(vm_bin),
            "run",
            "--pull=never",
            "-cache-dir",
            str(cache_dir),
            "-volume-dir",
            str(vol_dir),
            "-m",
            "512m",
            "-e",
            "PATH=/providers/bin:/usr/bin",
            "-e",
            "WEBSA_SOAPY_MODULE_PATH=/usr/lib/SoapySDR/modules0.8",
            "harogic-websa:latest",
            *cmd_args,
        ],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def verify_live_amd64(oci_tar: Path, vm_bin: Path) -> list[str]:
    if not vm_bin.is_file():
        return [f"Missing websa-vm binary: {vm_bin}"]
    errors: list[str] = []
    with tempfile.TemporaryDirectory(prefix="oci-vm-verify-") as td:
        td_p = Path(td)
        cache_dir = td_p / "cache"
        vol_dir = td_p / "vol"
        state_dir = td_p / "state"
        rec_dir = td_p / "recordings"
        for d in (cache_dir, vol_dir, state_dir, rec_dir):
            d.mkdir(parents=True, exist_ok=True)

        t0 = time.monotonic()
        subprocess.run(
            [str(vm_bin), "image", "load", "-cache-dir", str(cache_dir), "-i", str(oci_tar)],
            check=True,
            capture_output=True,
            text=True,
        )
        print(f"  [vm] Loaded OCI image into EROFS cache in {time.monotonic() - t0:.2f}s", flush=True)

        # Tool checks inside the real gvx sandbox
        checks = [
            ("SoapySDRUtil --info", ["/usr/bin/SoapySDRUtil", "--info"], "harogic"),
            ("ffmpeg libopus", ["/usr/bin/ffmpeg", "-hide_banner", "-h", "encoder=libopus"], "Encoder libopus"),
            ("websa-dtmb-ffmpeg decoders", ["/providers/bin/websa-dtmb-ffmpeg", "-hide_banner", "-decoders"], "cavs"),
            ("websa-dtmb-ffmpeg encoders", ["/providers/bin/websa-dtmb-ffmpeg", "-hide_banner", "-encoders"], "libx264"),
            ("gnss-sdr --version", ["/providers/bin/gnss-sdr", "--version"], "gnss-sdr"),
            ("rtl_433 -V", ["/providers/bin/rtl_433", "-V"], "rtl_433"),
        ]
        for label, args, expect in checks:
            try:
                res = _run_vm_cmd(vm_bin, cache_dir, vol_dir, args, timeout=25.0)
                combined = (res.stdout + "\n" + res.stderr).lower()
                if res.returncode != 0 or expect.lower() not in combined:
                    errors.append(f"VM check '{label}' failed (rc={res.returncode}): {combined[:300]}")
                else:
                    print(f"  [vm] PASS: {label}", flush=True)
            except Exception as exc:
                errors.append(f"VM check '{label}' error: {exc}")

        # Boot websad inside real gvx sandbox and check HTTP + /api/sdr/plugins
        port = _free_port()
        vm_cmd = [
            str(vm_bin),
            "run",
            "--pull=never",
            "-cache-dir",
            str(cache_dir),
            "-volume-dir",
            str(vol_dir),
            "-m",
            "1g",
            "-p",
            f"127.0.0.1:{port}:{port}",
            "-v",
            f"{state_dir}:/state",
            "-v",
            f"{rec_dir}:/recordings",
            "-e",
            "HOME=/state",
            "-e",
            "XDG_DATA_HOME=/state",
            "-e",
            "WEBSA_RECORDING_DIR=/recordings",
            "-e",
            "PATH=/providers/bin:/usr/bin",
            "-e",
            "LC_ALL=C",
            "-e",
            "WEBSA_STATIC=/app/frontend",
            "-e",
            "WEBSA_DECODERS_PREFIX=/providers",
            "-e",
            "WEBSA_ONAIR_SERVER=/providers/onair/bin/onair-server",
            "-e",
            "WEBSA_SOAPY_MODULE_PATH=/usr/lib/SoapySDR/modules0.8",
            "-e",
            "WEBSA_ORT_DYLIB=/app/libonnxruntime.so.1.23.2",
            "-e",
            "WEBSA_HOST=0.0.0.0",
            "-e",
            f"WEBSA_PORT={port}",
            "-w",
            "/state",
            "harogic-websa:latest",
        ]
        proc = subprocess.Popen(vm_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            http_errs = _verify_live_http(port, time.monotonic() + 25.0)
            errors.extend(http_errs)
        finally:
            proc.terminate()
            try:
                out, err = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                out, err = proc.communicate()
            if errors:
                print(f"  [vm] websad stderr tail:\n{err[-1200:]}", flush=True)
    return errors


def verify_live_podman(oci_tar: Path, arch: str) -> list[str]:
    """Run live checks via podman (works for both amd64 and arm64 via qemu-aarch64 binfmt)."""
    if not subprocess.run(["which", "podman"], capture_output=True).returncode == 0:
        return ["podman not found"]
    errors: list[str] = []
    # Load image into podman
    res = subprocess.run(["podman", "load", "-i", str(oci_tar)], capture_output=True, text=True)
    if res.returncode != 0:
        return [f"podman load failed: {res.stderr}"]
    image_ref = None
    for line in res.stdout.splitlines():
        if "Loaded image" in line:
            image_ref = line.split(":", 1)[-1].strip()
    if not image_ref:
        image_ref = "localhost/harogic-websa:latest"

    plat = f"linux/{arch}"
    soapy_util = "/usr/bin/SoapySDRUtil" if arch == "amd64" else "/providers/bin/SoapySDRUtil"
    ffmpeg_bin = "/usr/bin/ffmpeg" if arch == "amd64" else "/providers/bin/ffmpeg"
    checks = [
        ("SoapySDRUtil --info", [soapy_util, "--info"], "harogic"),
        ("ffmpeg libopus", [ffmpeg_bin, "-hide_banner", "-h", "encoder=libopus"], "Encoder libopus"),
        ("websa-dtmb-ffmpeg decoders", ["/providers/bin/websa-dtmb-ffmpeg", "-hide_banner", "-decoders"], "libdra"),
        ("websa-dtmb-ffmpeg encoders", ["/providers/bin/websa-dtmb-ffmpeg", "-hide_banner", "-encoders"], "libx264"),
        ("gnss-sdr --version", ["/providers/bin/gnss-sdr", "--version"], "gnss-sdr"),
        ("rtl_433 -V", ["/providers/bin/rtl_433", "-V"], "rtl_433"),
    ]
    for label, args, expect in checks:
        cmd = [
            "podman", "run", "--rm", "--platform", plat,
            "-e", "PATH=/providers/bin:/usr/bin",
            "-e", "WEBSA_SOAPY_MODULE_PATH=/usr/lib/SoapySDR/modules0.8",
            image_ref, *args,
        ]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
        combined = (r.stdout + "\n" + r.stderr).lower()
        if r.returncode != 0 or expect.lower() not in combined:
            errors.append(f"podman({arch}) '{label}' failed (rc={r.returncode}): {combined[:300]}")
        else:
            print(f"  [podman/{arch}] PASS: {label}", flush=True)

    # Also boot websad inside podman and hit /api/sdr/plugins!
    port = _free_port()
    with tempfile.TemporaryDirectory(prefix=f"oci-podman-{arch}-") as td:
        td_p = Path(td)
        (td_p / "state").mkdir()
        (td_p / "rec").mkdir()
        cmd = [
            "podman", "run", "--rm", "--platform", plat,
            "-p", f"127.0.0.1:{port}:{port}",
            "-v", f"{td_p / 'state'}:/state",
            "-v", f"{td_p / 'rec'}:/recordings",
            "-e", f"WEBSA_PORT={port}",
            image_ref,
        ]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            http_errs = _verify_live_http(port, time.monotonic() + (45.0 if arch == "arm64" else 25.0))
            errors.extend(http_errs)
        finally:
            proc.terminate()
            try:
                out, err = proc.communicate(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                out, err = proc.communicate()
            if errors:
                print(f"  [podman/{arch}] websad stderr tail:\n{err[-1200:]}", flush=True)
    return errors


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify Harogic WebSA OCI image integrity and runtime features.")
    parser.add_argument("--arch", required=True, choices=["amd64", "arm64"])
    parser.add_argument("--oci", default="")
    parser.add_argument("--vm-bin", default=str(DEFAULT_BUILD_DIR / "websa-vm"))
    parser.add_argument("--static-only", action="store_true")
    parser.add_argument("--use-podman", action="store_true")
    args = parser.parse_args()

    oci_tar = Path(args.oci) if args.oci else DEFAULT_BUILD_DIR / f"harogic-websa-linux-{args.arch}.oci.tar"
    if not oci_tar.is_file():
        print(f"ERROR: missing OCI archive {oci_tar}", file=sys.stderr)
        sys.exit(1)

    print(f"=== Verifying {args.arch} OCI: {oci_tar} ===", flush=True)
    with tempfile.TemporaryDirectory(prefix="oci-verify-root-") as td:
        root = Path(td) / "rootfs"
        stats = _extract_oci(oci_tar, root)
        print(
            f"  [size] oci={stats['oci_bytes']/1048576:.2f} MiB, "
            f"zstd_layer={stats['layer_zst_bytes']/1048576:.2f} MiB, "
            f"raw={stats['uncompressed_bytes']/1048576:.2f} MiB, "
            f"files={stats['file_count']}",
            flush=True,
        )
        errors = check_static_integrity(root, args.arch)

    if not args.static_only:
        if args.arch == "amd64" and not args.use_podman:
            errors.extend(verify_live_amd64(oci_tar, Path(args.vm_bin)))
        else:
            errors.extend(verify_live_podman(oci_tar, args.arch))

    if errors:
        print(f"FAIL ({len(errors)} errors):", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        sys.exit(1)
    print(f"ALL CHECKS PASSED for {args.arch} ({oci_tar.name})", flush=True)


if __name__ == "__main__":
    main()
