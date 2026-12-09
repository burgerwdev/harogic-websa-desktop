# Harogic WebSA Cross-Platform Release Build System
# Portable across build hosts: no hardcoded user paths, auto-resolves harogic-websa and vendor SDKs.

.DEFAULT_GOAL := help
SHELL := /usr/bin/env bash

PYTHON ?= python3

# Source repository configuration
WEBSA_DIR ?=
WEBSA_REPO ?= https://github.com/burgerwdev/harogic-websa.git
WEBSA_REF ?=
WEBSA_GITHUB_URL ?=

# Backend selection (macOS uses gvx + Tauri; Linux defaults to native, Windows defaults to vm)
BACKEND ?=
LINUX_BACKEND ?= $(if $(BACKEND),$(BACKEND),native)
LINUX_FORMAT ?= all
WIN_BACKEND ?= $(if $(BACKEND),$(BACKEND),vm)

# Vendor dependencies (specify local paths or leave empty to auto-download from official vendor URLs)
HTRA_SDK_DIR ?=
HTRA_LINUX_SDK_URL ?=
HTRA_WINDOWS_SDK_DIR ?=
HTRA_WINDOWS_SDK_URL ?=
LIBUSB_DIR ?=
ORT_DIR ?=
DECODERS_DIR ?=
ROOTFS_DIR ?=
ARM64_EXT4 ?=
WINDOWS_WEBSAD_BIN ?=
APPIMAGETOOL_BIN ?=

# Optional macOS cross-compilation overrides (used on Linux hosts; auto-downloaded into CACHE_DIR if unset)
MACOS_SDK_PATH ?=
APPLE_CODESIGN_TOOL ?=

# Output and cache directories
BUILD_DIR ?= $(CURDIR)/build
DIST_DIR ?= $(CURDIR)/dist
CACHE_DIR ?= $(CURDIR)/.cache

# Build flags (set to 1 to enable)
REBUILD_OCI ?= 0
SKIP_TAURI_BUILD ?= 0

# Targets built by `make all`
ALL_TARGETS ?= macos-arm64 linux-x86_64 linux-arm64 windows-amd64 windows-arm64

COMMON_ENV := \
	WEBSA_DIR="$(WEBSA_DIR)" \
	WEBSA_REPO="$(WEBSA_REPO)" \
	WEBSA_REF="$(WEBSA_REF)" \
	WEBSA_GITHUB_URL="$(WEBSA_GITHUB_URL)" \
	HTRA_SDK_DIR="$(HTRA_SDK_DIR)" \
	HTRA_LINUX_SDK_URL="$(HTRA_LINUX_SDK_URL)" \
	HTRA_WINDOWS_SDK_DIR="$(HTRA_WINDOWS_SDK_DIR)" \
	HTRA_WINDOWS_SDK_URL="$(HTRA_WINDOWS_SDK_URL)" \
	LIBUSB_DIR="$(LIBUSB_DIR)" \
	ORT_DIR="$(ORT_DIR)" \
	DECODERS_DIR="$(DECODERS_DIR)" \
	ROOTFS_DIR="$(ROOTFS_DIR)" \
	ARM64_EXT4="$(ARM64_EXT4)" \
	WINDOWS_WEBSAD_BIN="$(WINDOWS_WEBSAD_BIN)" \
	APPIMAGETOOL_BIN="$(APPIMAGETOOL_BIN)" \
	LINUX_FORMAT="$(LINUX_FORMAT)" \
	MACOS_SDK_PATH="$(MACOS_SDK_PATH)" \
	APPLE_CODESIGN_TOOL="$(APPLE_CODESIGN_TOOL)" \
	BUILD_DIR="$(BUILD_DIR)" \
	DIST_DIR="$(DIST_DIR)" \
	CACHE_DIR="$(CACHE_DIR)"

EXTRA_FLAGS :=
ifeq ($(REBUILD_OCI),1)
EXTRA_FLAGS += --rebuild-oci
endif
ifeq ($(SKIP_TAURI_BUILD),1)
EXTRA_FLAGS += --skip-tauri-build
endif

.PHONY: help deps oci-amd64 oci-arm64 \
	macos-arm64 linux-x86_64 linux-x86_64-appimage linux-arm64 linux-arm64-appimage windows-amd64 windows-arm64 \
	all all-vm release-manifest clean distclean

help:
	@echo "Harogic WebSA Cross-Platform Packager"
	@echo "====================================="
	@echo ""
	@echo "Release Targets:"
	@echo "  make macos-arm64           Build macOS Apple Silicon .app + .zip (HVF gvx + Tauri)"
	@echo "  make linux-x86_64          Build Linux x86_64 .AppImage + .tar.zst (default: native + Tauri)"
	@echo "  make linux-x86_64-appimage Build Linux x86_64 single-file .AppImage only"
	@echo "  make linux-arm64           Build Linux ARM64 .AppImage + .tar.zst (default: native + Tauri)"
	@echo "  make linux-arm64-appimage  Build Linux ARM64 single-file .AppImage only"
	@echo "  make windows-amd64         Build Windows x64 .zip (default: WHPX gvx + Tauri)"
	@echo "  make windows-arm64         Build Windows ARM64 .zip (default: WHPX gvx + Tauri)"
	@echo "  make all                   Build all targets in ALL_TARGETS using configured backends"
	@echo "  make all-vm                Build all 5 platform bundles using gvx sandbox backend"
	@echo "  make release-manifest      Generate dist/latest.json OTA update manifest from dist/"
	@echo ""
	@echo "Utility & Cleanup Targets:"
	@echo "  make deps                  Resolve/fetch harogic-websa and vendor HTRA SDK"
	@echo "  make oci-amd64             Build slimmed linux/amd64 offline OCI image"
	@echo "  make oci-arm64             Build slimmed linux/arm64 offline OCI image"
	@echo "  make clean                 Remove intermediate build artifacts and staged directories"
	@echo "  make distclean             Remove build/, dist/, Rust target/, and downloaded .cache/"
	@echo ""
	@echo "Configurable Parameters:"
	@echo "  WEBSA_DIR=<path>           Local harogic-websa checkout (default: ../harogic-websa, else clone WEBSA_REPO)"
	@echo "  WEBSA_REPO=<url>           Remote Git URL for harogic-websa (default: $(WEBSA_REPO))"
	@echo "  WEBSA_REF=<ref>            Optional Git branch, tag, or commit when cloning"
	@echo "  WEBSA_GITHUB_URL=<url>     GitHub URL written into UI 'Source' links (no source tarball bundled)"
	@echo "  LINUX_BACKEND=native|vm    Linux packaging backend (default: native)"
	@echo "  LINUX_FORMAT=all|appimage|tar Linux output format (default: all)"
	@echo "  WIN_BACKEND=vm|native      Windows packaging backend (default: vm)"
	@echo "  BACKEND=native|vm          Override both LINUX_BACKEND and WIN_BACKEND"
	@echo "  HTRA_SDK_DIR=<path>        Local HAROGIC Linux SDK dir (default: /opt/htraapi, else auto-download)"
	@echo "  HTRA_LINUX_SDK_URL=<url>   Override HAROGIC Linux SDK download URL"
	@echo "  HTRA_WINDOWS_SDK_DIR=<p>   Local HAROGIC Windows SDK dir (else auto-download)"
	@echo "  HTRA_WINDOWS_SDK_URL=<u>   Override HAROGIC Windows SDK download URL"
	@echo "  LIBUSB_DIR=<path>          Local libusb runtime dir (default: auto-resolve / auto-build into .cache/deps/libusb)"
	@echo "  WINDOWS_WEBSAD_BIN=<path>  Path to Windows-native websad.exe (for WIN_BACKEND=native)"
	@echo "  REBUILD_OCI=1              Force rebuilding slimmed OCI image archives"
	@echo "  SKIP_TAURI_BUILD=1         Reuse previously compiled Tauri desktop binary"
	@echo ""
	@echo "Examples:"
	@echo "  make macos-arm64"
	@echo "  make linux-x86_64"
	@echo "  make linux-x86_64 LINUX_BACKEND=vm"
	@echo "  make windows-amd64"
	@echo "  make macos-arm64 WEBSA_REPO=https://github.com/your-org/harogic-websa.git HTRA_SDK_DIR=/opt/htraapi"
	@echo "  make all LINUX_BACKEND=native WIN_BACKEND=vm"

deps:
	@$(COMMON_ENV) $(PYTHON) scripts/fetch_deps.py --print-summary --ensure-websa --ensure-sdk linux

oci-amd64:
	@$(COMMON_ENV) $(PYTHON) scripts/build_oci.py --arch amd64

oci-arm64:
	@$(COMMON_ENV) $(PYTHON) scripts/build_oci.py --arch arm64

macos-arm64:
	@$(COMMON_ENV) $(PYTHON) scripts/package_macos.py $(EXTRA_FLAGS)

linux-x86_64:
	@$(COMMON_ENV) $(PYTHON) scripts/package_linux.py --arch x86_64 --backend "$(LINUX_BACKEND)" --format "$(LINUX_FORMAT)" $(EXTRA_FLAGS)

linux-x86_64-appimage:
	@$(COMMON_ENV) $(PYTHON) scripts/package_linux.py --arch x86_64 --backend "$(LINUX_BACKEND)" --format appimage $(EXTRA_FLAGS)

linux-arm64:
	@$(COMMON_ENV) $(PYTHON) scripts/package_linux.py --arch arm64 --backend "$(LINUX_BACKEND)" --format "$(LINUX_FORMAT)" $(EXTRA_FLAGS)

linux-arm64-appimage:
	@$(COMMON_ENV) $(PYTHON) scripts/package_linux.py --arch arm64 --backend "$(LINUX_BACKEND)" --format appimage $(EXTRA_FLAGS)

windows-amd64:
	@$(COMMON_ENV) $(PYTHON) scripts/package_windows.py --arch amd64 --backend "$(WIN_BACKEND)" $(EXTRA_FLAGS)

windows-arm64:
	@$(COMMON_ENV) $(PYTHON) scripts/package_windows.py --arch arm64 --backend "$(WIN_BACKEND)" $(EXTRA_FLAGS)

all:
	@for t in $(ALL_TARGETS); do \
		echo ""; \
		echo "==================== Building $$t ===================="; \
		$(MAKE) --no-print-directory "$$t"; \
	done

all-vm:
	@$(MAKE) --no-print-directory all LINUX_BACKEND=vm WIN_BACKEND=vm

release-manifest:
	@$(COMMON_ENV) $(PYTHON) scripts/gen_update_manifest.py

clean:
	@echo "Cleaning intermediate build artifacts and staged directories..."
	@rm -rf "$(CURDIR)/desktop/src-tauri/target"
	@find "$(DIST_DIR)" -mindepth 1 -maxdepth 1 -type d -exec rm -rf {} + 2>/dev/null || true
	@rm -f "$(BUILD_DIR)/harogic-websa-linux-amd64.oci.tar" "$(BUILD_DIR)/harogic-websa-linux-arm64.oci.tar"
	@echo "Clean complete. Release archives in $(DIST_DIR) were preserved (use 'make distclean' to remove all)."

distclean:
	@echo "Removing build/, dist/, Rust target/, and .cache/..."
	@rm -rf "$(BUILD_DIR)" "$(DIST_DIR)" "$(CURDIR)/desktop/src-tauri/target" "$(CACHE_DIR)"
	@echo "Distclean complete."
