#!/usr/bin/env python3
"""Build slim headless OnAir 3.3.0 server (onair-server) for Harogic WebSA.

Compiles upstream OnAir v3.3.0's server/web/* (WebHub, WebServer, web_decoders.cpp),
core/src/net/remote_api.cpp, and the exact upstream decoder DSP sources (ADS-B, AIS,
APRS/AX.25, FT4/FT8/WSPR/SSTV/RTTY, Meteor LRPT, CW, FM/RDS, Marine WEFAX) plus the
no_std libonair_rs.a crate, backed by a direct rtl_tcp IQ host instead of the 40 MiB
monolithic GUI/TV/Whisper/FFmpeg/Hamlib/Soapy Engine.

Result: ~1.4 MiB stripped (~0.63 MiB zstd-19) vs 43.9 MiB + 9.6 MiB libhamlib.so.4
(~15.5 MiB zstd-19), with zero extra shared libraries beyond libstdc++/libm/libc.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from fetch_deps import download_file
from pkg_common import DEFAULT_BUILD_DIR, DEFAULT_CACHE_DIR, strip_elf

ONAIR_VERSION = "3.3.0"
ONAIR_SRC_URL = f"https://github.com/adswill/OnAir/releases/download/v{ONAIR_VERSION}/onair-{ONAIR_VERSION}-source.tar.gz"

SLIM_MAIN_CPP = r"""
#include "dect2/net/remote_api.h"
#include "server_config.h"
#include "web/web_config.h"
#include "web/web_decoders.h"
#include "web/web_hub.h"
#include "web/web_server.h"
#include <arpa/inet.h>
#include <atomic>
#include <cerrno>
#include <chrono>
#include <cmath>
#include <complex>
#include <csignal>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <mutex>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <string>
#include <sys/socket.h>
#include <thread>
#include <unistd.h>
#include <vector>

static std::atomic<bool> gQuit{false};
static void onSignal(int) { gQuit = true; }

namespace {

bool sendAll(int fd, const void* buf, size_t n) {
    const uint8_t* p = static_cast<const uint8_t*>(buf);
    while (n > 0) {
        ssize_t w = ::send(fd, p, n, MSG_NOSIGNAL);
        if (w <= 0) {
            if (w < 0 && errno == EINTR) continue;
            return false;
        }
        p += w;
        n -= (size_t)w;
    }
    return true;
}

bool recvAll(int fd, void* buf, size_t n) {
    uint8_t* p = static_cast<uint8_t*>(buf);
    while (n > 0) {
        ssize_t r = ::recv(fd, p, n, 0);
        if (r <= 0) {
            if (r < 0 && errno == EINTR) continue;
            return false;
        }
        p += r;
        n -= (size_t)r;
    }
    return true;
}

class SlimHost : public dect2::RemoteApiHost {
public:
    explicit SlimHost(onair_server::ConfigFile& cfg) : cfg_(cfg) {
        freqHz_ = std::llround(cfg_.num("freq_mhz", 100.0) * 1e6);
        rateHz_ = std::llround(cfg_.num("rate_msps", 0.25) * 1e6);
        gainDb_ = cfg_.num("gain_db", 0.0);
        modeId_ = cfg_.get("mode", "fm");
        std::string nr = cfg_.get("net_radio");
        if (!nr.empty()) {
            size_t c1 = nr.find(',');
            size_t c2 = (c1 != std::string::npos) ? nr.find(',', c1 + 1) : std::string::npos;
            if (c1 != std::string::npos && c2 != std::string::npos) {
                host_ = nr.substr(c1 + 1, c2 - c1 - 1);
                port_ = std::atoi(nr.substr(c2 + 1).c_str());
            }
        }
        serial_ = host_ + ":" + std::to_string(port_);
        devName_ = cfg_.get("device");
        if (devName_.empty()) devName_ = "rtl_tcp " + serial_ + " (network)";
    }

    ~SlimHost() override { shutdown(); }

    void setWebHub(onair_web::WebHub* hub) {
        std::lock_guard<std::mutex> lk(mu_);
        hub_ = hub;
    }

    void shutdown() {
        std::string err;
        stop(err);
    }

    std::string statusJson() override {
        std::lock_guard<std::mutex> lk(mu_);
        char buf[1024];
        snprintf(buf, sizeof(buf),
            "{\"running\":%s,\"wanted\":%s,\"device\":\"%s\",\"deviceKind\":\"native\",\"deviceIndex\":0,"
            "\"mode\":\"%s\",\"frequencyHz\":%.0f,\"sampleRateHz\":%.0f,\"gainDb\":%.2f,"
            "\"gainMinDb\":0,\"gainMaxDb\":49.6,\"droppedSamples\":%llu,\"sampleLossPct\":0.0}",
            running_.load() ? "true" : "false",
            wanted_.load() ? "true" : "false",
            onair_web::jsonEsc(devName_).c_str(),
            onair_web::jsonEsc(modeId_).c_str(),
            (double)freqHz_,
            (double)rateHz_,
            gainDb_,
            (unsigned long long)dropped_.load());
        return buf;
    }

    std::string devicesJson() override {
        std::lock_guard<std::mutex> lk(mu_);
        char buf[1024];
        snprintf(buf, sizeof(buf),
            "[{\"index\":0,\"name\":\"%s\",\"board\":\"rtltcp\",\"kind\":\"native\","
            "\"serial\":\"%s\",\"selected\":true,\"gainMinDb\":0,\"gainMaxDb\":49.6}]",
            onair_web::jsonEsc(devName_).c_str(),
            onair_web::jsonEsc(serial_).c_str());
        return buf;
    }

    std::string modesJson() override { return "[{\"id\":\"fm\",\"name\":\"FM\",\"family\":0}]"; }
    std::string telemetryJson(uint64_t& seq) override { seq = 1; return "{\"running\":false,\"available\":false}"; }
    std::string spectrumJson(int, uint64_t& seq) override { seq = 0; return "{}"; }

    bool start(int, std::string& err) override {
        std::lock_guard<std::mutex> lk(mu_);
        if (running_.load()) { err = "already running"; return false; }
        if (port_ <= 0) { err = "missing rtl_tcp port"; return false; }

        int fd = ::socket(AF_INET, SOCK_STREAM, 0);
        if (fd < 0) { err = "socket failed"; return false; }
        int one = 1;
        setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
        struct timeval tv{5, 0};
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

        struct sockaddr_in sa{};
        sa.sin_family = AF_INET;
        sa.sin_port = htons((uint16_t)port_);
        if (inet_pton(AF_INET, host_.c_str(), &sa.sin_addr) != 1) {
            ::close(fd);
            err = "invalid host";
            return false;
        }
        if (::connect(fd, (struct sockaddr*)&sa, sizeof(sa)) != 0) {
            ::close(fd);
            err = "rtl_tcp connect failed";
            return false;
        }
        uint8_t greet[12];
        if (!recvAll(fd, greet, 12)) {
            ::close(fd);
            err = "rtl_tcp greeting failed";
            return false;
        }
        auto sendCmd = [&](uint8_t op, uint32_t val) -> bool {
            uint8_t cmd[5] = {
                op,
                (uint8_t)((val >> 24) & 0xFF),
                (uint8_t)((val >> 16) & 0xFF),
                (uint8_t)((val >> 8) & 0xFF),
                (uint8_t)(val & 0xFF)
            };
            return sendAll(fd, cmd, 5);
        };
        if (!sendCmd(0x02, (uint32_t)rateHz_) || !sendCmd(0x01, (uint32_t)freqHz_)) {
            ::close(fd);
            err = "rtl_tcp command send failed";
            return false;
        }

        sock_ = fd;
        stopReq_.store(false);
        wanted_.store(true);
        running_.store(true);
        dropped_.store(0);
        reader_ = std::thread([this, fd]() { readLoop(fd); });
        return true;
    }

    bool stop(std::string&) override {
        wanted_.store(false);
        stopReq_.store(true);
        int fd = -1;
        {
            std::lock_guard<std::mutex> lk(mu_);
            fd = sock_;
            sock_ = -1;
        }
        if (fd >= 0) ::shutdown(fd, SHUT_RDWR);
        if (reader_.joinable()) reader_.join();
        if (fd >= 0) ::close(fd);
        running_.store(false);
        return true;
    }

    bool setMode(int, const std::string& sub, std::string&) override { modeId_ = sub; return true; }
    bool setFrequencyHz(double hz, std::string&) override { freqHz_ = std::llround(hz); return true; }
    bool setSampleRateHz(double hz, std::string&) override { rateHz_ = std::llround(hz); return true; }
    bool setGainDb(double db, std::string&) override { gainDb_ = db; return true; }
    std::string indexHtml() override { return "<html><body>onair-server slim</body></html>"; }
    bool spectrumBinary(int, uint64_t&, std::string&) override { return false; }
    int audioOpen(int) override { return -1; }
    bool audioRead(int, std::string&) override { return false; }
    void audioClose(int) override {}
    int handleExtra(const std::string&, const std::string&, const std::map<std::string, dect2::JsonVal>&, std::string&) override { return 0; }

private:
    void readLoop(int fd) {
        float lut[256];
        for (int i = 0; i < 256; ++i) lut[i] = ((float)i - 127.4f) / 128.0f;
        std::vector<uint8_t> raw(32768);
        std::vector<std::complex<float>> iq;
        int carry = -1;
        while (!stopReq_.load()) {
            ssize_t r = ::recv(fd, raw.data(), raw.size(), 0);
            if (r < 0) {
                if (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK) continue;
                break;
            }
            if (r == 0) break;
            size_t pos = 0;
            iq.clear();
            if (carry >= 0 && r > 0) {
                iq.emplace_back(lut[carry], lut[raw[0]]);
                carry = -1;
                pos = 1;
            }
            size_t avail = (size_t)r - pos;
            size_t pairs = avail / 2;
            iq.reserve(iq.size() + pairs);
            for (size_t i = 0; i < pairs; ++i) {
                iq.emplace_back(lut[raw[pos + 2*i]], lut[raw[pos + 2*i + 1]]);
            }
            if (avail & 1) carry = raw[pos + pairs * 2];
            if (!iq.empty()) {
                onair_web::WebHub* h = nullptr;
                {
                    std::lock_guard<std::mutex> lk(mu_);
                    h = hub_;
                }
                if (h) h->pushIq(iq.data(), iq.size(), (double)freqHz_, (double)rateHz_);
            }
        }
        running_.store(false);
    }

    onair_server::ConfigFile& cfg_;
    std::mutex mu_;
    onair_web::WebHub* hub_ = nullptr;
    std::string host_ = "127.0.0.1";
    int port_ = 0;
    std::string serial_, devName_, modeId_;
    int64_t freqHz_ = 100000000;
    int64_t rateHz_ = 250000;
    double gainDb_ = 0.0;
    int sock_ = -1;
    std::atomic<bool> running_{false}, wanted_{false}, stopReq_{false};
    std::atomic<uint64_t> dropped_{0};
    std::thread reader_;
};

} // namespace

int main(int argc, char** argv) {
    setvbuf(stdout, nullptr, _IOLBF, 4096);
    std::string path = onair_server::defaultConfigPath();
    for (int i = 1; i < argc; i++) {
        std::string a = argv[i];
        if (a == "--help" || a == "-h") { printf("onair-server %s (slim)\n", ONAIR_SERVER_VERSION); return 0; }
        if (a == "--version") { printf("onair-server %s\n", ONAIR_SERVER_VERSION); return 0; }
        if (a == "--config" && i + 1 < argc) path = argv[++i];
    }
    onair_server::ConfigFile cfg;
    cfg.load(path);

    dect2::RemoteApiConfig api;
    api.on = true;
    api.port = (int)cfg.num("port", 8765);
    api.lan = cfg.flag("lan", false);
    api.token = cfg.get("token");

    bool madeAdmin = false;
    onair_web::WebSettings webCfg = onair_web::loadWebSettings(cfg, madeAdmin);

    SlimHost host(cfg);
    dect2::RemoteApiServer server(host);
    if (!server.configure(api)) {
        fprintf(stderr, "onair-server: %s\n", server.status().lastError.c_str());
        return 1;
    }

    std::unique_ptr<onair_web::WebHub> hub;
    std::unique_ptr<onair_web::WebServer> web;
    if (webCfg.on) {
        hub.reset(new onair_web::WebHub);
        hub->setLimits(webCfg.limits);
        hub->policy().load(cfg);
        { std::vector<std::string> rw; hub->ranges().load(cfg, &rw); }
        hub->setLogIp(webCfg.logIp);
        hub->setServerInfo(webCfg.name, webCfg.location, webCfg.antenna);
        onair_web::registerWebDecoders(*hub);
        hub->start();
        host.setWebHub(hub.get());
        web.reset(new onair_web::WebServer(*hub));
        if (!web->start(webCfg.server)) {
            fprintf(stderr, "onair-server: OnAir Web: %s\n", web->status().lastError.c_str());
            return 1;
        }
    }

    signal(SIGINT, onSignal);
    signal(SIGTERM, onSignal);
#ifdef SIGPIPE
    signal(SIGPIPE, SIG_IGN);
#endif
    while (!gQuit) {
        if (hub) hub->tick();
        for (int i = 0; i < 10 && !gQuit; i++) std::this_thread::sleep_for(std::chrono::milliseconds(100));
    }
    if (web) web->stop();
    host.setWebHub(nullptr);
    if (hub) hub->stop();
    host.shutdown();
    return 0;
}
"""

SLIM_STUBS_CPP = r"""
#include "dect2/adsb/adsb_feedin.h"
#include "dect2/audio/audioout.h"
#include "dect2/automation/engine.h"
#include "dect2/hfdig/hfdig_freedv.h"
#include "dect2/hfdig/hfdig_hamdrm.h"
#include "dect2/net/feed_targets.h"
#include "dect2/net/feeds.h"
#include "dect2/net/pskreporter.h"
#include "dect2/net/wsprnet.h"
#include "dect2/source/rotator.h"
#include "web/web_json.h"

namespace dect2 {

std::string jsonEscape(const std::string& s) { return onair_web::jsonEsc(s); }

struct AudioOut::Impl {};
AudioOut::AudioOut() = default;
AudioOut::~AudioOut() = default;
bool AudioOut::start(int) { return false; }
int AudioOut::write(const float*, int) { return 0; }
void AudioOut::flush() {}
void AudioOut::setVolume(float) {}
void AudioOut::setMuted(bool) {}
void AudioOut::setStartThreshold(int) {}
int AudioOut::bufferedFrames() const { return 0; }
bool AudioOut::playing() const { return false; }

struct Rotator::Impl {};
Rotator::Rotator() = default;
Rotator::~Rotator() = default;
Rotator& Rotator::get() { static Rotator r; return r; }
std::string Rotator::apiStatusJson() const { return "{}"; }
void Rotator::gotoAzEl(double, double) {}
void Rotator::stop() {}
void Rotator::park() {}

struct AdsbFeedIn::Impl {};
AdsbFeedIn::AdsbFeedIn() = default;
AdsbFeedIn::~AdsbFeedIn() = default;
std::vector<AdsbSourceInfo> AdsbFeedIn::info() const { return {}; }
void AdsbFeedIn::stop() {}

struct FeedTargets::Impl {};
FeedTargets::FeedTargets() = default;
FeedTargets& FeedTargets::get() { static FeedTargets f; return f; }
bool FeedTargets::wantAdsb() const { return false; }
bool FeedTargets::wantAis() const { return false; }

struct Feeds::Impl {};
Feeds::Feeds() = default;
Feeds::~Feeds() = default;
Feeds& Feeds::get() { static Feeds f; return f; }
void Feeds::adsb(const FeedAdsbFrame&) {}
void Feeds::ais(const std::vector<std::string>&) {}
void Feeds::aprs(const std::vector<uint8_t>&, const std::string&, const std::string&, const std::string&, const std::string&, bool) {}
void Feeds::kiss(const uint8_t*, size_t) {}

struct PskReporter::Impl {};
PskReporter::PskReporter() = default;
PskReporter::~PskReporter() = default;
PskReporter& PskReporter::get() { static PskReporter p; return p; }
void PskReporter::spot(const char*, double, float, const std::string&, const std::string&, double) {}

namespace pskr {
bool sendsInText(const std::string&, const std::string&) { return false; }
} // namespace pskr

struct WsprNet::Impl {};
WsprNet::WsprNet() = default;
WsprNet::~WsprNet() = default;
WsprNet& WsprNet::get() { static WsprNet w; return w; }
void WsprNet::spot(double, float, float, const std::string&, const std::string&, int, double, double) {}

std::unique_ptr<HfdigFreedv> makeFreedvDecoder() { return nullptr; }
void HfdigFreedv::setSpeechOut(std::function<void(const float*, size_t)>) {}
void HfdigFreedv::telemetry(HfdigFreedvTelemetry&) const {}

std::unique_ptr<HfdigHamdrm> makeHamdrmDecoder() { return nullptr; }
void HfdigHamdrm::setHistory(std::vector<std::shared_ptr<const HamdrmFile>>) {}
void HfdigHamdrm::setLogCallback(std::function<void(const std::string&)>) {}
void HfdigHamdrm::telemetry(HfdigHamdrmTelemetry&) const {}

namespace automation {
struct Engine::Impl {};
Engine::Engine() = default;
Engine::~Engine() = default;
Engine& global() { static Engine e; return e; }
void Engine::submit(Event&&) {}
} // namespace automation

} // namespace dect2
"""

STATIC_SRCS = [
    "server/server_config.cpp",
    "server/web/web_json.cpp",
    "server/web/web_proto.cpp",
    "server/web/web_dsp.cpp",
    "server/web/web_policy.cpp",
    "server/web/web_ranges.cpp",
    "server/web/web_hub.cpp",
    "server/web/web_server.cpp",
    "server/web/web_config.cpp",
    "server/web/web_decoders.cpp",
    "core/src/net/remote_api.cpp",
    "core/src/net/api_policy.cpp",
    "core/src/net/net_proto_rs.cpp",
    "core/src/net/tls_conn.cpp",
    "core/src/dsp/dsp_compat.cpp",
    "core/src/dsp/exact_resampler.cpp",
    "core/src/dsp/resampler.cpp",
    "core/src/dsp/spectrum.cpp",
    "core/src/dsp/gpu_ldpc_stub.cpp",
    "core/src/dsp/gpu_viterbi_stub.cpp",
    "core/src/engine/channelizer.cpp",
    "core/src/engine/widespan.cpp",
    "core/src/geo/passes.cpp",
    "core/src/common/inflate.cpp",
    "core/src/common/png.cpp",
    "core/src/common/text_charset.cpp",
    "core/src/common/text_charset_rs.cpp",
    "core/src/common/threadpool.cpp",
    "core/src/fec/fec_proto.cpp",
    "core/src/fec/fec_proto_rs.cpp",
    "core/src/adsb/adsb_demod.cpp",
    "core/src/adsb/adsb_msg.cpp",
    "core/src/adsb/adsb_msg_rs.cpp",
    "core/src/adsb/adsb_reg.cpp",
    "core/src/adsb/adsb_rx.cpp",
    "core/src/adsb/adsb_track.cpp",
    "core/src/ais/ais_gen.cpp",
    "core/src/ais/ais_phy.cpp",
    "core/src/ais/ais_proto.cpp",
    "core/src/ais/ais_proto_rs.cpp",
    "core/src/ais/ais_rx.cpp",
    "core/src/ais/ais_sat.cpp",
    "core/src/packet/packet_aprs_full.cpp",
    "core/src/packet/packet_aprs_rs.cpp",
    "core/src/packet/packet_ax25.cpp",
    "core/src/packet/packet_ax25_rs.cpp",
    "core/src/packet/packet_demod.cpp",
    "core/src/packet/packet_rx.cpp",
    "core/src/meteor/meteor_proto.cpp",
    "core/src/meteor/meteor_rx.cpp",
    "core/src/cw/cw_chain.cpp",
    "core/src/cw/cw_decoder.cpp",
    "core/src/cw/cw_fist.cpp",
    "core/src/cw/cw_lm.cpp",
    "core/src/cw/cw_morse.cpp",
    "core/src/cw/cw_rx.cpp",
    "core/src/fm/fm_rbds.cpp",
    "core/src/fm/fm_rds.cpp",
    "core/src/fm/fm_rx.cpp",
    "core/src/fm/fm_tmc.cpp",
    "core/src/fm/fm_tone.cpp",
    "core/src/marine/marine_fax.cpp",
    "core/src/marine/marine_dsp.cpp",
    "core/src/marine/marine_mmsi.cpp",
    "core/src/marine/marine_wefax_stations.cpp",
]


def build_slim_onair(
    arch: str,
    out_bin: Path,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    cxx: str = "",
    rust_lib: Path | None = None,
) -> Path:
    arch = "amd64" if arch in ("amd64", "x86_64") else "arm64"
    arc = cache_dir / "deps" / f"onair-{ONAIR_VERSION}-source.tar.gz"
    if not arc.is_file():
        download_file(ONAIR_SRC_URL, arc)

    if not cxx:
        cxx = "g++" if arch == "amd64" else "aarch64-linux-gnu-g++"

    with tempfile.TemporaryDirectory(prefix=f"onair-slim-{arch}-") as td:
        td_p = Path(td)
        subprocess.run(["tar", "-xzf", str(arc), "-C", str(td_p)], check=True)
        root = td_p / f"onair-{ONAIR_VERSION}"
        bld = td_p / "build"
        objs_dir = bld / "objs"
        objs_dir.mkdir(parents=True, exist_ok=True)

        if rust_lib is None:
            rust_target = "x86_64-unknown-linux-gnu" if arch == "amd64" else "aarch64-unknown-linux-gnu"
            rs_target_dir = cache_dir / f"onair-rs-{arch}"
            env = os.environ.copy()
            env["CARGO_TARGET_DIR"] = str(rs_target_dir)
            cmd = [
                "cargo",
                "build",
                "--release",
                "--manifest-path",
                str(root / "rust" / "Cargo.toml"),
                "-p",
                "onair",
                "--features",
                "bare",
                "--target",
                rust_target,
            ]
            subprocess.run(cmd, env=env, check=True)
            rust_lib = rs_target_dir / rust_target / "release" / "libonair_rs.a"

        main_cpp = bld / "slim_main.cpp"
        stubs_cpp = bld / "slim_stubs.cpp"
        main_cpp.write_text(SLIM_MAIN_CPP, encoding="utf-8")
        stubs_cpp.write_text(SLIM_STUBS_CPP, encoding="utf-8")

        srcs: list[Path] = [main_cpp, stubs_cpp] + [root / s for s in STATIC_SRCS]
        for p in sorted((root / "core/src/hfdig").glob("*.cpp")):
            if "_gen.cpp" in p.name or "freedv" in p.name or "hamdrm" in p.name:
                continue
            srcs.append(p)

        cflags = [
            cxx,
            "-std=c++20",
            "-Os",
            "-DNDEBUG",
            "-ffunction-sections",
            "-fdata-sections",
            "-pthread",
            "-DDECT2_PORTABLE",
            f'-DONAIR_SERVER_VERSION="{ONAIR_VERSION}"',
            f"-I{root / 'core/include'}",
            f"-I{root / 'server'}",
            f"-I{root / 'core/src'}",
            f"-I{root / 'third_party'}",
            "-w",
        ]

        def compile_one(idx_src: tuple[int, Path]) -> Path:
            idx, src_p = idx_src
            obj = objs_dir / f"{idx:03d}_{src_p.stem}.o"
            res = subprocess.run([*cflags, "-c", str(src_p), "-o", str(obj)], capture_output=True, text=True)
            if res.returncode != 0:
                raise RuntimeError(f"Failed compiling {src_p}:\n{res.stderr}")
            return obj

        with concurrent.futures.ThreadPoolExecutor(max_workers=os.cpu_count() or 8) as ex:
            objs = list(ex.map(compile_one, enumerate(srcs)))

        out_bin.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [cxx, "-Wl,--gc-sections", "-pthread", *(str(o) for o in objs), str(rust_lib), "-lm", "-o", str(out_bin)],
            check=True,
        )
        strip_elf(out_bin, shared=False)
        os.chmod(out_bin, 0o755)
        print(f"Built slim {arch} onair-server: {out_bin} ({out_bin.stat().st_size / 1048576:.2f} MiB)", flush=True)
        return out_bin


def main() -> None:
    parser = argparse.ArgumentParser(description="Build slim headless onair-server for WebSA.")
    parser.add_argument("--arch", required=True, choices=["amd64", "x86_64", "arm64", "aarch64"])
    parser.add_argument("--output", default="")
    parser.add_argument("--cxx", default="")
    parser.add_argument("--rust-lib", default="")
    parser.add_argument("--cache-dir", default=str(DEFAULT_CACHE_DIR))
    args = parser.parse_args()

    arch = "amd64" if args.arch in ("amd64", "x86_64") else "arm64"
    out = Path(args.output) if args.output else DEFAULT_BUILD_DIR / f"linux-{arch}" / "onair-server"
    build_slim_onair(
        arch=arch,
        out_bin=out,
        cache_dir=Path(args.cache_dir).resolve(),
        cxx=args.cxx,
        rust_lib=Path(args.rust_lib).resolve() if args.rust_lib else None,
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
