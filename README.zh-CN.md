# Harogic WebSA Desktop

[English](README.md) | **简体中文**

[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Platforms](https://img.shields.io/badge/platforms-macOS%20arm64%20%7C%20Linux%20x86__64%20%7C%20Linux%20arm64%20%7C%20Windows%20x64-informational.svg)](#平台支持)

[Harogic WebSA](https://github.com/burgerwdev/harogic-websa) 的跨平台桌面应用与三端发布工程 —— 为 HAROGIC SAN 系列 USB 实时频谱分析仪提供开箱即用的桌面体验，集成了扫频频谱（SWP）、实时余辉频谱（RTA）、宽带 SDR 接收解调与 SoapyRemote 网络共享能力。

本项目基于原生 **Tauri v2** 桌面外壳，结合 Linux 原生只读根文件系统（`bwrap`）与跨平台 gVisor `gvx` 沙箱运行时（`websa-vm` + 零拷贝 USB 共享内存桥接），无需 Docker 或手动配置运行环境即可直接使用全套数字/广播解码能力。

---

## 实机截图

以下截图均在 Apple Silicon macOS 上连接真实 HAROGIC SAN-90 硬件，运行 **Harogic WebSA Desktop v1.12.34** 实时采集。

### 扫频频谱模式（SWP — Full Span，9 kHz – 9 GHz）
![SWP 全跨度扫频频谱](docs/screenshots/zh-CN/swp-full-span.png)

### 实时频谱分析模式（RTA — 874 MHz 中心频率，25.4 MHz 带宽）
![RTA 874 MHz 25.4 MHz 带宽](docs/screenshots/zh-CN/rta-874mhz-25.4m.png)

### 宽带 SDR 接收与瀑布图（21 MHz 中心频率，3.13 MHz IQ 带宽）
![SDR 21 MHz 瀑布图](docs/screenshots/zh-CN/sdr-21mhz-waterfall.png)

---

## 平台支持

三端预编译安装包可在 [GitHub Releases](https://github.com/burgerwdev/harogic-websa-desktop/releases) 页面直接下载。

| 平台 | 运行后端 | 发布资产 | 系统要求 |
|---|---|---|---|
| **macOS（Apple Silicon, arm64）** | Apple HVF `gvx`（gVisor）沙箱（`websa-vm`）+ 零拷贝 USB SHM | `Harogic-WebSA-macOS-arm64.zip` | macOS 13+，Apple Silicon（M1–M4） |
| **Linux（x86_64）— 原生版** *(推荐)* | 宿主机原生内核 + `bwrap` 只读运行环境 | `Harogic-WebSA-Linux-x86_64.AppImage`<br>`Harogic-WebSA-Linux-x86_64.tar.zst` | x86_64 Linux，支持非特权用户命名空间与 WebKitGTK 4.1 |
| **Linux（x86_64）— gvx 沙箱版** | `gvx`（gVisor）沙箱（`websa-vm`）+ 零拷贝 USB SHM | `Harogic-WebSA-Linux-x86_64-vm.AppImage`<br>`Harogic-WebSA-Linux-x86_64-vm.tar.zst` | x86_64 Linux（适合受限命名空间或系统库差异较大的发行版） |
| **Linux（ARM64, aarch64）— 原生版** *(推荐)* | 宿主机原生内核 + `bwrap` 只读运行环境 | `Harogic-WebSA-Linux-arm64.AppImage`<br>`Harogic-WebSA-Linux-arm64.tar.zst` | ARM64 Linux（如树莓派 5、Jetson、ARM 笔记本），支持非特权用户命名空间与 WebKitGTK 4.1 |
| **Linux（ARM64, aarch64）— gvx 沙箱版** | `gvx`（gVisor）沙箱（`websa-vm`）+ 零拷贝 USB SHM | `Harogic-WebSA-Linux-arm64-vm.AppImage`<br>`Harogic-WebSA-Linux-arm64-vm.tar.zst` | ARM64 Linux（适合 `bwrap` 受限或需要更强沙箱隔离的环境） |
| **Windows（x64, amd64）** | Windows WHPX `gvx`（gVisor）沙箱（`websa-vm.exe`）+ USB 桥接 | `Harogic-WebSA-Windows-amd64.zip` | Windows 10/11 x64，开启 **Windows 虚拟机平台（WHPX）** 与 WebView2 |

所有发行包均内置完整的 `websad` DSP 引擎、WebSA 前端、神经网络音频降噪模型（ONNX Runtime）、`SoapySDRServer` / `SoapyHarogic` 以及外置解码组件（`onair-server`、`websa-dtmb`、`websa-dtmb-ffmpeg`、`gnss-sdr`、`multimon-ng`、`rtl_433`）。

### 各版本选择指南

| 使用环境 / 需求 | 推荐下载 | 说明 |
|---|---|---|
| **macOS（Apple Silicon M1–M4）** | `Harogic-WebSA-macOS-arm64.zip` | 自包含 `.app` 应用，基于 Apple HVF `gvx` 沙箱，无需 Docker 或 Homebrew。 |
| **Windows 10/11（64 位 x64）** | `Harogic-WebSA-Windows-amd64.zip` | 自包含桌面版 `.exe`，基于 WHPX `gvx` 沙箱，开箱内置全套 60+ 解码器。 |
| **Linux x86_64 桌面** *(绝大多数用户)* | `Harogic-WebSA-Linux-x86_64.AppImage` | 原生 `bwrap` 后端延迟最低、直连宿主机 USB，单文件双击/直接运行最方便。 |
| **Linux ARM64 桌面 / 开发板** *(绝大多数用户)* | `Harogic-WebSA-Linux-arm64.AppImage` | 面向 `aarch64` Linux（树莓派 5、Jetson、ARM 笔记本等）的原生 `bwrap` 单文件版本。 |
| **Linux 禁用 `bwrap`/用户命名空间** *(或需要沙箱隔离)* | `Harogic-WebSA-Linux-<arch>-vm.AppImage` | 通过 `gvx`（gVisor）沙箱运行，绕过宿主 `bwrap` 权限限制（如部分企业安全策略/容器环境）。 |
| **Linux 未安装 FUSE 或偏好手动解压部署** | `Harogic-WebSA-Linux-<arch>[-vm].tar.zst` | 普通目录归档，无需 FUSE 挂载，且内置 `usb/70-websa-analyzers.rules` 权限规则文件。 |

---

## 快速上手

### macOS（Apple Silicon）
1. 解压 `Harogic-WebSA-macOS-arm64.zip`，将 `Harogic WebSA.app` 拖入 `/Applications`（或直接原地运行）。
2. 由于发行包采用本地自签名（ad-hoc），首次启动前在终端清除一次下载隔离属性：
   ```bash
   xattr -dr com.apple.quarantine "Harogic WebSA.app"
   ```
3. 插入 HAROGIC SAN-90 并双击 **Harogic WebSA.app** 即可启动，无需 Docker Desktop 或 Homebrew。

### Linux（x86_64 / ARM64）
1. 首次使用前安装 USB udev 权限规则，允许普通用户直接访问频谱仪：
   ```bash
   sudo install -m 0644 linux/70-websa-analyzers.rules /etc/udev/rules.d/
   sudo udevadm control --reload-rules && sudo udevadm trigger
   ```
   *（该规则文件也一并打包在 `.tar.zst` 压缩包的 `usb/70-websa-analyzers.rules` 中。）*
2. 根据 CPU 架构（`x86_64` 或 `arm64`）赋予执行权限并运行 AppImage（或解压 `.tar.zst` 后运行 `./Harogic-WebSA`）：
   ```bash
   chmod +x Harogic-WebSA-Linux-x86_64.AppImage
   ./Harogic-WebSA-Linux-x86_64.AppImage
   ```

### Windows（x64）
1. 在“启用或关闭 Windows 功能”中勾选 **Windows 虚拟机平台**（Windows Hypervisor Platform），按提示重启。
2. 解压 `Harogic-WebSA-Windows-amd64.zip` 并双击运行 `Harogic-WebSA.exe`。
3. 若 `libusb` 提示无法访问设备，使用 [Zadig](https://zadig.akeo.ie/) 将 SAN-90 的 USB 接口一次性绑定为 **WinUSB** 驱动。

### 常用运行参数
- **录制与数据目录**：默认直接持久化到宿主机 `~/Harogic-WebSA/Recordings`（Windows 为 `%USERPROFILE%\Harogic-WebSA\Recordings`），可通过 `--recordings-dir <目录>` 或环境变量 `WEBSA_RECORDING_DIR` 修改。
- **无硬件体验模式**：命令行附加 `--fake` 参数即可在未连接硬件时启动界面。
- **在系统浏览器中打开**：按 `Cmd+O` / `Ctrl+O`（菜单栏 *Workspace → Open in System Browser*）。

---

## 架构概览

```mermaid
flowchart LR
    UI["Tauri v2 桌面外壳<br/>(WKWebView / WebKitGTK / WebView2)"]
    subgraph Host["宿主机"]
        Proxy["harogic-usb-proxy<br/>(libusb-1.0 零拷贝 SHM / TCP)"]
        Rec["宿主机存储<br/>~/Harogic-WebSA/Recordings"]
    end
    subgraph Runtime["执行运行时（Linux 原生 bwrap 或 websa-vm gvx 沙箱）"]
        Websad["websad (Rust DSP + HTTP/WS)"]
        SDK["HAROGIC HTRA SDK +<br/>libusb RPC Shim（gvx 模式）"]
        Dec["外置解码器与 SoapySDRServer<br/>（独立子进程隔离）"]
    end
    HW["HAROGIC SAN-90<br/>(USB 3.0)"]

    UI <-->|"HTTP / WebSocket (127.0.0.1)"| Websad
    Websad <-->|"宿主机目录绑定 (/recordings)"| Rec
    Websad <-->|"直连 USB（原生）/ SHM 桥接（虚拟机）"| SDK
    SDK <-->|"32 MiB 共享内存环 / TCP"| Proxy
    Proxy <-->|"libusb 批量/控制传输"| HW
    Websad <-->|"管道 / 本地 Socket"| Dec
```

---

## 从源码构建

构建系统不包含任何写死的本机路径。`harogic-websa` 源码、厂商 HTRA SDK、`libusb`、ONNX Runtime、`appimagetool`、`cargo-xwin` 及 macOS 交叉编译 SDK 均支持通过环境变量/本地目录指定，或自动拉取至 `.cache/` 目录。

### 环境依赖
- Python 3.10+、Go 1.24+、Rust（`cargo`）、C/C++ 编译器（`gcc`/`clang`）、`zstd`、`tar`、`patch`
- Linux 宿主机打包还需 `bwrap`（原生版）、`pkg-config` 与 `libwebkit2gtk-4.1-dev`

### 常用构建目标
```bash
# 查看所有构建目标与可配参数
make help

# 构建 macOS Apple Silicon .app 与 .zip（支持 macOS 原生构建或 Linux 交叉构建）
make macos-arm64

# 构建 Linux x86_64 / ARM64 原生版 AppImage 与 tar.zst
make linux-x86_64
make linux-arm64

# 构建 Linux x86_64 / ARM64 gvx 沙箱版 AppImage 与 tar.zst
make linux-x86_64 LINUX_BACKEND=vm
make linux-arm64 LINUX_BACKEND=vm

# 构建 Windows x64 WHPX gvx 沙箱版 zip（支持 Windows 原生或 Linux 下 cargo-xwin 交叉构建）
make windows-amd64
```

常用参数：`WEBSA_DIR`、`WEBSA_REPO`、`HTRA_SDK_DIR`、`LIBUSB_DIR`、`DECODERS_DIR`、`REBUILD_OCI=1`。

### 运行本地测试
```bash
cd usb-proxy && go test -v -race -gcflags=all=-d=checkptr=0 ./...
cd desktop/src-tauri && cargo check && cargo test
python3 -m py_compile scripts/*.py
```

---

## 开源许可与第三方声明

- **本项目自有代码**：采用 **[Apache License 2.0](LICENSE)** 许可协议。
- **第三方组件**：预编译发行包包含 Apache-2.0 / MIT / BSD / BSL / LGPL 组件，以及仅作为独立子进程运行的 GPL 外置工具（`onair-server`、`websa-dtmb`、`websa-dtmb-ffmpeg`、`gnss-sdr`、`multimon-ng`、`rtl_433`）。完整的许可清单与全文位于 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) 和 [`LICENSES/`](LICENSES/)，每次 Release 均附带精确上游版本与补丁清单 `corresponding-sources.txt`。
- **HAROGIC HTRA SDK**：厂商闭源运行库**不包含**在本 Git 源码仓库中。官方预编译 Release 资产经 HAROGIC 厂商许可随包集成以便终端用户开箱即用；第三方衍生或再分发方需自行向 HAROGIC 获取授权，或引导用户直接从 [harogic.com](https://www.harogic.com/linux-sdk/) 下载官方 SDK。
