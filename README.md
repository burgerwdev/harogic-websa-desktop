# Harogic WebSA Desktop

**English** | [简体中文](README.zh-CN.md)

[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Platforms](https://img.shields.io/badge/platforms-macOS%20arm64%20%7C%20Linux%20x86__64%20%7C%20Linux%20arm64%20%7C%20Windows%20x64-informational.svg)](#platform-support)

Cross-platform desktop application and release packaging for [Harogic WebSA](https://github.com/burgerwdev/harogic-websa) — a real-time RF spectrum analyzer, real-time persistence analyzer (RTA), wideband SDR receiver, and SoapyRemote server for HAROGIC SAN-series USB analyzers.

Built with a native **Tauri v2** desktop shell, self-contained Linux native (`bwrap`) and gVisor-based `gvx` sandbox (`websa-vm` + zero-copy USB SHM) runtimes, and full out-of-the-box digital/broadcast decoder support.

---

## Screenshots

Captured directly from a live HAROGIC SAN-90 running **Harogic WebSA Desktop v1.12.34** on Apple Silicon macOS.

### Sweep Spectrum Mode (Full Span, 9 kHz – 9 GHz)
![Sweep Spectrum Mode Full Span](docs/screenshots/swp-full-span.png)

### Real-Time Spectrum Analyzer (RTA — 874 MHz Center, 25.4 MHz Span)
![RTA Mode 874 MHz 25.4 MHz Span](docs/screenshots/rta-874mhz-25.4m.png)

### Wideband SDR Mode with Waterfall (21 MHz Center, 3.13 MHz IQ Bandwidth)
![SDR Mode 21 MHz Waterfall](docs/screenshots/sdr-21mhz-waterfall.png)

---

## Platform Support

Prebuilt packages are published on the [GitHub Releases](https://github.com/burgerwdev/harogic-websa-desktop/releases) page.

| Platform | Runtime Backend | Release Assets | Requirements |
|---|---|---|---|
| **macOS (Apple Silicon, arm64)** | Apple HVF `gvx` (gVisor) sandbox (`websa-vm`) + zero-copy USB SHM | `Harogic-WebSA-macOS-arm64.zip` | macOS 13+, Apple Silicon (M1–M4) |
| **Linux (x86_64) — Native** *(recommended)* | Host Linux kernel + `bwrap` read-only rootfs | `Harogic-WebSA-Linux-x86_64.AppImage`<br>`Harogic-WebSA-Linux-x86_64.tar.zst` | x86_64 Linux with unprivileged user namespaces & WebKitGTK 4.1 |
| **Linux (x86_64) — gvx** | `gvx` (gVisor) sandbox (`websa-vm`) + zero-copy USB SHM | `Harogic-WebSA-Linux-x86_64-vm.AppImage`<br>`Harogic-WebSA-Linux-x86_64-vm.tar.zst` | x86_64 Linux (useful when host namespaces or distro libs differ) |
| **Linux (ARM64, aarch64) — Native** *(recommended)* | Host Linux kernel + `bwrap` read-only rootfs | `Harogic-WebSA-Linux-arm64.AppImage`<br>`Harogic-WebSA-Linux-arm64.tar.zst` | ARM64 Linux (e.g., Raspberry Pi 5, Jetson, ARM laptops) with user namespaces & WebKitGTK 4.1 |
| **Linux (ARM64, aarch64) — gvx** | `gvx` (gVisor) sandbox (`websa-vm`) + zero-copy USB SHM | `Harogic-WebSA-Linux-arm64-vm.AppImage`<br>`Harogic-WebSA-Linux-arm64-vm.tar.zst` | ARM64 Linux (useful when `bwrap` is restricted or sandbox isolation is preferred) |
| **Windows (x64, amd64)** | Windows WHPX `gvx` (gVisor) sandbox (`websa-vm.exe`) + USB bridge | `Harogic-WebSA-Windows-amd64.zip` | Windows 10/11 x64 with **Windows Hypervisor Platform (WHPX)** & WebView2 |

All packages include the full `websad` DSP backend, WebSA frontend, neural noise-reduction models (ONNX Runtime), `SoapySDRServer` / `SoapyHarogic`, and companion decoders (`onair-server`, `websa-dtmb`, `websa-dtmb-ffmpeg`, `gnss-sdr`, `multimon-ng`, `rtl_433`).

### Which Package Should I Choose?

| Your Environment / Need | Recommended Download | Why |
|---|---|---|
| **macOS on Apple Silicon (M1–M4)** | `Harogic-WebSA-macOS-arm64.zip` | Self-contained `.app` bundle using Apple HVF `gvx` sandbox; no Docker or Homebrew needed. |
| **Windows 10/11 (64-bit x86_64)** | `Harogic-WebSA-Windows-amd64.zip` | Self-contained desktop `.exe` with WHPX `gvx` sandbox and all 60+ decoders out of the box. |
| **Linux x86_64 desktop** *(most users)* | `Harogic-WebSA-Linux-x86_64.AppImage` | Native `bwrap` backend gives lowest latency, direct host USB, and single-file portability. |
| **Linux ARM64 desktop / SBC** *(most users)* | `Harogic-WebSA-Linux-arm64.AppImage` | Native `bwrap` backend built for `aarch64` Linux (Raspberry Pi 5, Jetson, ARM laptops). |
| **Linux where `bwrap` / user namespaces are blocked** *(or strict sandbox wanted)* | `Harogic-WebSA-Linux-<arch>-vm.AppImage` | Runs inside the `gvx` (gVisor) sandbox (`websa-vm`), avoiding `bwrap` namespace restrictions. |
| **Linux without FUSE, or preferring manual unpack** | `Harogic-WebSA-Linux-<arch>[-vm].tar.zst` | Plain directory archive (no FUSE mount required) and includes `usb/70-websa-analyzers.rules`. |

---

## Quick Start

### macOS (Apple Silicon)
1. Extract `Harogic-WebSA-macOS-arm64.zip` and move `Harogic WebSA.app` to `/Applications` (or run in place).
2. Because release builds are ad-hoc signed, clear the download quarantine attribute once:
   ```bash
   xattr -dr com.apple.quarantine "Harogic WebSA.app"
   ```
3. Connect your HAROGIC SAN-90 and double-click **Harogic WebSA.app**. No Docker Desktop or Homebrew installation is required.

### Linux (x86_64 / ARM64)
1. Install the USB udev rule once so non-root users can open HAROGIC analyzers:
   ```bash
   sudo install -m 0644 linux/70-websa-analyzers.rules /etc/udev/rules.d/
   sudo udevadm control --reload-rules && sudo udevadm trigger
   ```
   *(The rule file is also bundled under `usb/70-websa-analyzers.rules` inside `.tar.zst` releases.)*
2. Run the AppImage for your CPU architecture (`x86_64` or `arm64`) or extract the `.tar.zst` archive:
   ```bash
   chmod +x Harogic-WebSA-Linux-x86_64.AppImage
   ./Harogic-WebSA-Linux-x86_64.AppImage
   ```

### Windows (x64)
1. Enable **Windows Hypervisor Platform** in *Turn Windows features on or off* and reboot if prompted.
2. Extract `Harogic-WebSA-Windows-amd64.zip` and launch `Harogic-WebSA.exe`.
3. If the SAN-90 is not detected by `libusb`, bind its USB interface once to **WinUSB** using [Zadig](https://zadig.akeo.ie/).

### Useful Runtime Options
- **Recordings directory**: Persisted on the host at `~/Harogic-WebSA/Recordings` (`%USERPROFILE%\Harogic-WebSA\Recordings` on Windows). Override via `--recordings-dir <path>` or `WEBSA_RECORDING_DIR`.
- **Hardware-free preview**: Launch with `--fake` to inspect the workspace without hardware attached.
- **Open in external browser**: Press `Cmd+O` / `Ctrl+O` (*Workspace → Open in System Browser*).

---

## Architecture

```mermaid
flowchart LR
    UI["Tauri v2 Desktop Shell<br/>(WKWebView / WebKitGTK / WebView2)"]
    subgraph Host["Host OS"]
        Proxy["harogic-usb-proxy<br/>(libusb-1.0, zero-copy SHM / TCP)"]
        Rec["Host Storage<br/>~/Harogic-WebSA/Recordings"]
    end
    subgraph Runtime["Execution Runtime (Native bwrap or websa-vm gvx sandbox)"]
        Websad["websad (Rust DSP + HTTP/WS)"]
        SDK["HAROGIC HTRA SDK +<br/>libusb RPC Shim (gvx mode)"]
        Dec["Companion Decoders &amp; SoapySDRServer<br/>(isolated child processes)"]
    end
    HW["HAROGIC SAN-90<br/>(USB 3.0)"]

    UI <-->|"HTTP / WebSocket (127.0.0.1)"| Websad
    Websad <-->|"Host bind mount (/recordings)"| Rec
    Websad <-->|"Direct USB (Native) / SHM Bridge (VM)"| SDK
    SDK <-->|"32 MiB SHM ring / TCP"| Proxy
    Proxy <-->|"libusb bulk + control"| HW
    Websad <-->|"Pipes / Localhost sockets"| Dec
```

---

## Building from Source

The build system contains no hardcoded machine paths. Dependencies (`harogic-websa`, vendor HTRA SDK, `libusb`, ONNX Runtime, `appimagetool`, `cargo-xwin`, and Linux→macOS cross-SDK) are resolved from local paths/environment variables or fetched automatically into `.cache/`.

### Prerequisites
- Python 3.10+, Go 1.24+, Rust (`cargo`), C/C++ compiler (`gcc`/`clang`), `zstd`, `tar`, `patch`
- Linux host packaging additionally uses `bwrap` (for native Linux edition), `pkg-config`, and `libwebkit2gtk-4.1-dev`

### Common Targets
```bash
# View all targets and configurable variables
make help

# Build macOS Apple Silicon .app + .zip (works natively on macOS or cross-compiled from Linux)
make macos-arm64

# Build Linux x86_64 / ARM64 native AppImage + tar.zst
make linux-x86_64
make linux-arm64

# Build Linux x86_64 / ARM64 gvx sandbox AppImage + tar.zst
make linux-x86_64 LINUX_BACKEND=vm
make linux-arm64 LINUX_BACKEND=vm

# Build Windows x64 WHPX gvx zip (works natively on Windows or via cargo-xwin on Linux)
make windows-amd64
```

Key overrides: `WEBSA_DIR`, `WEBSA_REPO`, `HTRA_SDK_DIR`, `LIBUSB_DIR`, `DECODERS_DIR`, `REBUILD_OCI=1`.

### Running Tests
```bash
cd usb-proxy && go test -v -race -gcflags=all=-d=checkptr=0 ./...
cd desktop/src-tauri && cargo check && cargo test
python3 -m py_compile scripts/*.py
```

---

## Licensing & Legal Notices

- **Project source code**: Licensed under the **[Apache License 2.0](LICENSE)**.
- **Third-party components**: Prebuilt bundles combine Apache-2.0 / MIT / BSD / BSL / LGPL components with standalone GPL companion executables (`onair-server`, `websa-dtmb`, `websa-dtmb-ffmpeg`, `gnss-sdr`, `multimon-ng`, `rtl_433`) invoked solely as separate child processes. Full attributions and license texts are provided in [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) and [`LICENSES/`](LICENSES/), and exact upstream revisions/patches are published in `corresponding-sources.txt` with every release.
- **HAROGIC HTRA SDK**: Proprietary vendor runtime libraries are **not** stored in this Git repository. Official binary releases include the HAROGIC runtime libraries with vendor authorization for out-of-the-box hardware support. Downstream redistributors must obtain their own authorization from HAROGIC or download the SDK directly from [harogic.com](https://www.harogic.com/linux-sdk/).
