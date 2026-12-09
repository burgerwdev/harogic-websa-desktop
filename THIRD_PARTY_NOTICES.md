# Third-Party Notices & License Compliance

All original code in **`harogic-websa-desktop`** (the Rust Tauri desktop shell, USB bridge / zero-copy SHM proxy, container entrypoint, patches, and build scripts) is licensed under the **[Apache License 2.0](LICENSE)**.

Prebuilt release packages aggregate `harogic-websa` with open-source companion tools and proprietary vendor runtime libraries. Each third-party component retains its original copyright, license, and notices; full license texts are included in [`LICENSES/`](LICENSES/).

## Open-Source Components

| Component | License | Integration | Upstream / Notes |
|---|---|---|---|
| **harogic-websa** (`websad`, frontend, DSP core) | Apache-2.0 | Primary RF analyzer & SDR engine | <https://github.com/burgerwdev/harogic-websa> |
| **Tauri v2** | Apache-2.0 / MIT | Native desktop shell & WebView | <https://github.com/tauri-apps/tauri> |
| **gvx runtime (`z.gfire.dev/gvx`)** | Apache-2.0 | Embedded Go gVisor-based sandbox runtime (`websa-vm`) with local patches | <https://z.gfire.dev/gvx> (see [`patches/README.md`](patches/README.md)) |
| **ebitengine/purego** | Apache-2.0 | Zero-CGo dynamic library loading in `harogic-usb-proxy` | <https://github.com/ebitengine/purego> |
| **libusb 1.0.30** | LGPL-2.1-or-later | Dynamically loaded (`libusb-1.0.0.dylib` / `libusb-1.0.dll` / `libusb-1.0.so.0`) | <https://github.com/libusb/libusb/releases/tag/v1.0.30> |
| **SoapySDR & SoapyRemote 0.5.2** | BSL-1.0 | Network SDR server (`SoapySDRServer`) with active-MTU patch | <https://github.com/pothosware/SoapyRemote> |
| **SoapyHarogic (`libHarogicSupport.so`)** | LGPL-2.1-or-later | Loadable SoapySDR plugin with stream-format patch | <https://github.com/HAROGIC-Technologies/soapy-htra> (rev `762dbfa1`) |
| **ONNX Runtime 1.23.2** | MIT | Dynamically loaded neural noise-reduction runtime | <https://github.com/microsoft/onnxruntime/releases/tag/v1.23.2> |
| **Fraunhofer FDK AAC** | Fraunhofer FDK AAC | Linked by `websad` / WASM for DRM AAC/xHE-AAC; **no patent license granted** | <https://github.com/mstorsjo/fdk-aac> (see [`LICENSES/FDK-AAC-NOTICE.txt`](LICENSES/FDK-AAC-NOTICE.txt)) |
| **DeepFilterNet, GTCRN, UL-UNAS, FastEnhancer** | MIT / Apache-2.0 | Neural audio noise reduction models & crates | See `harogic-websa/THIRD_PARTY_NOTICES.md` |
| **LXGW WenKai fonts** | SIL OFL-1.1 | Bundled UI webfont subset | <https://github.com/lxgw/LxgwWenKai> |
| **AD1C `cty.dat`** | MIT | Amateur radio callsign prefix database | <https://www.country-files.com/> |
| **bubblewrap (`bwrap`)** | LGPL-2.0-or-later | Linux native edition read-only rootfs sandbox | <https://github.com/containers/bubblewrap> |
| **Opus 1.5.2 (`libopus.so.0`)** | BSD-3-Clause | Audio codec for Ogg Opus recording export (built without DRED/OSCE weights) | <https://opus-codec.org/> |
| **FFTW 3.3.10 (`libfftw3f.so.3`)** | GPL-2.0-or-later | AVX2/FMA single-precision FFT backend loaded via `usb-bridge/mkl_fftw_shim.c` in slimmed Linux x86_64 packages | <https://www.fftw.org/> |
| **OnAir & `websa-dtmb`** | GPL-3.0-or-later | Standalone companion processes (IPC/pipe/HTTP only) | <https://github.com/onair-sdr/onair> (full notices in `providers/onair/`) |
| **FFmpeg 7.1.2 + AVS+/DRA + x264 (`websa-dtmb-ffmpeg`)** | GPL-2.0-or-later | Standalone on-demand DTMB transcoder process (no `--enable-nonfree`) | <https://ffmpeg.org/> |
| **gnss-sdr** | GPL-3.0-or-later | Standalone GNSS receiver process | <https://github.com/gnss-sdr/gnss-sdr> |
| **multimon-ng** | GPL-2.0-or-later | Standalone pager/digital decoder process | <https://github.com/EliasOenal/multimon-ng> |
| **rtl_433** | GPL-2.0-or-later | Standalone ISM band sensor decoder process | <https://github.com/merbanan/rtl_433> |

All GPL-licensed decoders (`onair-server`, `websa-dtmb`, `websa-dtmb-ffmpeg`, `gnss-sdr`, `multimon-ng`, `rtl_433`) execute strictly as independent child processes communicating with `websad` over pipes or localhost sockets. Exact upstream versions, Git commits, and patch provenance are published with each release in `corresponding-sources.txt`.

## Proprietary Vendor Runtime Libraries

| Component | Terms & Redistribution Scope |
|---|---|
| **HAROGIC HTRA SDK** (`libhtraapi.so.0`, `libDigitalSigDemod.so`, `htrausb.conf`) | Proprietary libraries copyrighted by HAROGIC Technologies. **Not committed to this Git source repository.** Included in official `harogic-websa-desktop` binary releases with HAROGIC's authorization so end users can connect SAN-90 hardware out of the box. Third-party forks or downstream redistributors must obtain their own authorization from HAROGIC or fetch the official SDK directly from <https://www.harogic.com/linux-sdk/> / <https://www.harogic.com/windows-sdk/>. |
| **Intel oneAPI MKL (`libmkl.so`, `libiomp5.so`)** | Shipped alongside the upstream HAROGIC Linux x86_64 SDK under the Intel Simplified Software License (ISSL). Slimmed Linux x86_64 release packages replace Intel MKL with `usb-bridge/mkl_fftw_shim.c` (Apache-2.0) + AVX2/FMA FFTW 3.3.10 + GNU `libgomp`. |
| **Arm RAL (`libarmral.so`)** | Shipped alongside the HAROGIC Linux ARM64 SDK under Apache-2.0. |
