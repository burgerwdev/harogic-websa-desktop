# Patches

This directory holds minimal, reproducible patches applied automatically at build time to upstream dependencies without vendoring upstream repositories.

| Patch | Upstream Target | License | Purpose |
|---|---|---|---|
| `vm-vdso-and-hvf-vtimer.patch` | `z.gfire.dev/gvx@v0.30.10042026113000` | Apache-2.0 | Fixes Apple Silicon HVF virtual timer frequency initialization and VDSO parameter page allocation for high-rate DSP timers. |
| `vm-udp-auto-publish.patch` | `z.gfire.dev/gvx@v0.30.10042026113000` | Apache-2.0 | Extends `--auto-publish` to forward dynamically bound guest UDP/TCP ports (required for SoapyRemote IQ data channels and OnAir streams). |
| `soapyremote-active-mtu.patch` | `pothosware/SoapyRemote@soapy-remote-0.5.2` | BSL-1.0 | Refreshes stream MTU after `activateStream()` so remote IQ transfers match the active hardware packet size. |
| `onair-dtmb-arm64-neon.patch` | `onair-sdr/onair@2da80af5` | GPL-3.0-or-later | Adds ARM64 NEON SIMD acceleration to DTMB LDPC decoding (~4.46x speedup, bit-exact across code rates 0.4 / 0.6 / 0.8). |

Additional driver/companion patches (`soapy-htra-stream-format.patch`, DTMB centered-input/FFTW/player-threads patches) live in the upstream [`harogic-websa`](https://github.com/burgerwdev/harogic-websa) repository and are consumed directly by the build scripts.
