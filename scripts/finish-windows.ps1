# Finalize Harogic-WebSA-Windows bundle on Windows (or windows-latest CI runner):
# Compiles the native ~40 KB bin\harogic-usb-proxy.exe against libusb-1.0 (WinUSB backend).
#
# Prerequisites (MSYS2 UCRT64 / CLANG64 / MINGW64):
#   pacman -S --noconfirm mingw-w64-ucrt-x86_64-gcc mingw-w64-ucrt-x86_64-libusb pkgconf
# (For Windows ARM64, use CLANGARM64: mingw-w64-clang-aarch64-clang mingw-w64-clang-aarch64-libusb)

$ErrorActionPreference = "Stop"
$BundleDir = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$SrcFile = Join-Path $BundleDir "src\usb-bridge\host_usb_proxy.c"
$OutExe = Join-Path $BundleDir "bin\harogic-usb-proxy.exe"

$cc = Get-Command gcc -ErrorAction SilentlyContinue
if (-not $cc) { $cc = Get-Command clang -ErrorAction SilentlyContinue }
if (-not $cc) {
    Write-Error "No MinGW gcc/clang found on PATH. Run from MSYS2 UCRT64/CLANGARM64 shell."
    exit 1
}

$cflags = (& pkg-config --cflags libusb-1.0) -split '\s+' | Where-Object { $_ }
$libs   = (& pkg-config --libs --static libusb-1.0) -split '\s+' | Where-Object { $_ }

Write-Host "==> Building $OutExe with $($cc.Source)..."
$args = @("-O2", "-Wall", "-Wextra", "-o", $OutExe, $SrcFile) + $cflags + @("-Wl,-Bstatic") + $libs + @("-Wl,-Bdynamic", "-lws2_32", "-lpthread")
& $cc.Source @args
if ($LASTEXITCODE -ne 0) {
    # Fallback to dynamic libusb link if static archive is unavailable
    $libsDyn = (& pkg-config --libs libusb-1.0) -split '\s+' | Where-Object { $_ }
    $args = @("-O2", "-Wall", "-Wextra", "-o", $OutExe, $SrcFile) + $cflags + $libsDyn + @("-lws2_32", "-lpthread")
    & $cc.Source @args
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

Write-Host "DONE! Run: .\Harogic-WebSA.exe --check-usb  or  .\Harogic-WebSA.exe"
