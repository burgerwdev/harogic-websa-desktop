#!/usr/bin/env python3
"""Generate static OTA update manifest (latest.json) from built dist/ artifacts.

Scans dist/ for packaged Harogic WebSA release archives (.AppImage, .tar.zst, .zip)
and their SHA-256 checksums, then writes dist/latest.json compatible with the
built-in Rust updater (and usable with GitHub Releases or any static HTTP/CDN mirror).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
from pathlib import Path
from typing import Optional

from pkg_common import DEFAULT_DIST_DIR, REPO_ROOT, sha256_file

DEFAULT_GITHUB_DESKTOP_REPO = "burgerwdev/harogic-websa-desktop"

# Map canonical dist/ filenames -> target tuple keys expected by updater::target
ARTIFACT_TARGET_MAP: dict[str, str] = {
    "Harogic-WebSA-macOS-arm64.zip": "darwin-arm64-vm-app",
    "Harogic-WebSA-Windows-amd64.zip": "windows-amd64-vm-zip",
    "Harogic-WebSA-Windows-arm64.zip": "windows-arm64-vm-zip",
    "Harogic-WebSA-Linux-x86_64.AppImage": "linux-x86_64-native-appimage",
    "Harogic-WebSA-Linux-x86_64.tar.zst": "linux-x86_64-native-tar",
    "Harogic-WebSA-Linux-x86_64-vm.AppImage": "linux-x86_64-vm-appimage",
    "Harogic-WebSA-Linux-x86_64-vm.tar.zst": "linux-x86_64-vm-tar",
    "Harogic-WebSA-Linux-arm64.AppImage": "linux-arm64-native-appimage",
    "Harogic-WebSA-Linux-arm64.tar.zst": "linux-arm64-native-tar",
    "Harogic-WebSA-Linux-arm64-vm.AppImage": "linux-arm64-vm-appimage",
    "Harogic-WebSA-Linux-arm64-vm.tar.zst": "linux-arm64-vm-tar",
}


def detect_desktop_version() -> str:
    cargo_toml = REPO_ROOT / "desktop" / "src-tauri" / "Cargo.toml"
    if cargo_toml.is_file():
        text = cargo_toml.read_text(encoding="utf-8")
        m = re.search(r'(?m)^version\s*=\s*"([^"]+)"', text)
        if m:
            return m.group(1).strip()
    return "1.12.35"


def read_or_compute_sha256(artifact: Path) -> str:
    sidecar = artifact.parent / f"{artifact.name}.sha256"
    if sidecar.is_file():
        token = sidecar.read_text(encoding="utf-8").strip().split()[0]
        if len(token) == 64 and all(c in "0123456789abcdefABCDEF" for c in token):
            return token.lower()
    return sha256_file(artifact)


def build_manifest(
    dist_dir: Path,
    version: str,
    base_url: str,
    mirror_base_urls: list[str],
    release_url: str,
    notes_en: str,
    notes_zh: Optional[str],
    prerelease: bool,
) -> dict:
    clean_ver = version.lstrip("vV")
    tag = f"v{clean_ver}"
    base = base_url.rstrip("/")
    mirrors = [m.rstrip("/") for m in mirror_base_urls if m.strip()]

    targets: dict[str, dict] = {}
    for filename, target_key in ARTIFACT_TARGET_MAP.items():
        artifact = dist_dir / filename
        if not artifact.is_file():
            continue
        digest = read_or_compute_sha256(artifact)
        size = artifact.stat().st_size
        entry: dict = {
            "filename": filename,
            "url": f"{base}/{filename}",
            "sha256": digest,
            "size": size,
        }
        if mirrors:
            entry["mirrors"] = [f"{m}/{filename}" for m in mirrors]
        targets[target_key] = entry

    notes: dict | str
    if notes_zh:
        notes = {"en": notes_en, "zh-CN": notes_zh}
    else:
        notes = notes_en

    return {
        "schema_version": 1,
        "version": clean_ver,
        "tag": tag,
        "released_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "release_url": release_url,
        "prerelease": prerelease,
        "notes": notes,
        "targets": targets,
    }


def main() -> None:
    default_ver = detect_desktop_version()
    parser = argparse.ArgumentParser(
        description="Generate dist/latest.json OTA update manifest from dist/ release artifacts."
    )
    parser.add_argument("--dist-dir", default=os.environ.get("DIST_DIR", str(DEFAULT_DIST_DIR)))
    parser.add_argument("--version", default=os.environ.get("RELEASE_VERSION", default_ver))
    parser.add_argument(
        "--repo",
        default=os.environ.get("GITHUB_REPO", DEFAULT_GITHUB_DESKTOP_REPO),
        help="GitHub owner/repo used to construct default download & release URLs.",
    )
    parser.add_argument(
        "--base-url",
        default=os.environ.get("UPDATE_BASE_URL", ""),
        help="Primary base download URL (default: GitHub Releases tag download URL).",
    )
    parser.add_argument(
        "--mirror-base-url",
        action="append",
        default=[],
        help="Optional fallback mirror base URL (repeatable).",
    )
    parser.add_argument("--notes", default="", help="English release notes (Markdown).")
    parser.add_argument("--notes-file", default="", help="Path to English Markdown release notes file.")
    parser.add_argument("--notes-zh", default="", help="Chinese release notes (Markdown).")
    parser.add_argument("--notes-zh-file", default="", help="Path to Chinese Markdown release notes file.")
    parser.add_argument("--prerelease", action="store_true")
    parser.add_argument("--out", default="", help="Output path (default: <dist-dir>/latest.json).")
    args = parser.parse_args()

    dist_dir = Path(args.dist_dir).expanduser().resolve()
    if not dist_dir.is_dir():
        raise FileNotFoundError(f"Distribution directory not found: {dist_dir}")

    clean_ver = args.version.strip().lstrip("vV")
    tag = f"v{clean_ver}"
    base_url = (
        args.base_url.strip()
        or f"https://github.com/{args.repo}/releases/download/{tag}"
    )
    release_url = f"https://github.com/{args.repo}/releases/tag/{tag}"

    notes_en = args.notes.strip()
    if args.notes_file:
        notes_en = Path(args.notes_file).expanduser().read_text(encoding="utf-8").strip()
    if not notes_en:
        notes_en = f"### Harogic WebSA {tag}\n\n- Updated cross-platform desktop release package."

    notes_zh: Optional[str] = args.notes_zh.strip() or None
    if args.notes_zh_file:
        notes_zh = Path(args.notes_zh_file).expanduser().read_text(encoding="utf-8").strip()

    manifest = build_manifest(
        dist_dir=dist_dir,
        version=clean_ver,
        base_url=base_url,
        mirror_base_urls=args.mirror_base_url,
        release_url=release_url,
        notes_en=notes_en,
        notes_zh=notes_zh,
        prerelease=args.prerelease,
    )

    if not manifest["targets"]:
        raise RuntimeError(f"No recognized release archives found in {dist_dir}")

    out_path = Path(args.out).expanduser().resolve() if args.out else (dist_dir / "latest.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    print(f"Generated OTA manifest: {out_path}")
    print(f"  Version: {manifest['version']} ({len(manifest['targets'])} targets)")
    for key, entry in sorted(manifest["targets"].items()):
        sz_mib = entry["size"] / 1048576
        print(f"  - {key:32s} {entry['filename']} ({sz_mib:.1f} MiB)")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
