#[cfg(unix)]
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
#[cfg(unix)]
use std::time::{Duration, Instant};

#[cfg(windows)]
use std::os::windows::process::CommandExt;

#[cfg(unix)]
use std::os::unix::fs::PermissionsExt;
#[cfg(unix)]
use std::os::unix::process::CommandExt;

#[derive(Debug, Clone)]
pub struct UsbScanResult {
    /// "connected", "standby", or "warn"
    pub status: &'static str,
    pub label: Option<String>,
    pub detail: String,
    pub blocking_error: Option<(String, String)>,
}

#[derive(Debug, Clone)]
pub struct ResolvedBinaries {
    pub vm_runner: PathBuf,
    pub usb_proxy: PathBuf,
}

#[derive(Debug, Clone)]
pub struct RuntimeError {
    pub step: &'static str,
    pub message: String,
    pub hint: String,
}

impl RuntimeError {
    pub fn new(step: &'static str, message: impl Into<String>, hint: impl Into<String>) -> Self {
        Self {
            step,
            message: message.into(),
            hint: hint.into(),
        }
    }
}

pub fn exe_name(base: &str) -> String {
    if cfg!(windows) {
        format!("{base}.exe")
    } else {
        base.to_string()
    }
}

pub fn guest_arch() -> &'static str {
    match std::env::consts::ARCH {
        "aarch64" => "arm64",
        "x86_64" => "amd64",
        other => other,
    }
}

pub fn default_transport() -> &'static str {
    if cfg!(windows) {
        "tcp"
    } else {
        "shm"
    }
}

pub fn platform_badge_label(backend: &str) -> String {
    let os_arch = if cfg!(all(target_os = "macos", target_arch = "aarch64")) {
        "Apple Silicon"
    } else if cfg!(target_os = "macos") {
        "macOS"
    } else if cfg!(all(target_os = "linux", target_arch = "aarch64")) {
        "Linux ARM64"
    } else if cfg!(target_os = "linux") {
        "Linux x86_64"
    } else if cfg!(all(target_os = "windows", target_arch = "aarch64")) {
        "Windows ARM64"
    } else {
        "Windows x64"
    };

    match backend {
        "native" => format!("{os_arch} · Native"),
        _ if cfg!(target_os = "macos") => format!("{os_arch} · HVF VM"),
        _ if cfg!(target_os = "windows") => format!("{os_arch} · WHPX VM"),
        _ => format!("{os_arch} · gvx"),
    }
}

pub fn home_dir() -> Option<PathBuf> {
    #[cfg(windows)]
    {
        std::env::var_os("USERPROFILE").map(PathBuf::from)
    }
    #[cfg(not(windows))]
    {
        std::env::var_os("HOME").map(PathBuf::from)
    }
}

pub fn default_state_base() -> Result<PathBuf, RuntimeError> {
    #[cfg(target_os = "windows")]
    {
        if let Some(base) = std::env::var_os("LOCALAPPDATA") {
            return Ok(PathBuf::from(base).join("Harogic-WebSA"));
        }
    }
    #[cfg(target_os = "macos")]
    {
        if let Some(home) = home_dir() {
            return Ok(home
                .join("Library")
                .join("Application Support")
                .join("Harogic-WebSA"));
        }
    }
    #[cfg(target_os = "linux")]
    {
        if let Some(xdg) = std::env::var_os("XDG_DATA_HOME") {
            if !xdg.is_empty() {
                return Ok(PathBuf::from(xdg).join("harogic-websa-desktop"));
            }
        }
        if let Some(home) = home_dir() {
            return Ok(home.join(".local").join("share").join("harogic-websa-desktop"));
        }
    }
    Err(RuntimeError::new(
        "init",
        "Unable to determine user data directory",
        "Set HOME / XDG_DATA_HOME or pass --state-dir.",
    ))
}

pub fn default_recordings_dir() -> Result<PathBuf, RuntimeError> {
    if let Some(env_dir) = std::env::var_os("WEBSA_RECORDING_DIR") {
        if !env_dir.is_empty() {
            return Ok(PathBuf::from(env_dir));
        }
    }
    if let Some(home) = home_dir() {
        return Ok(home.join("Harogic-WebSA").join("Recordings"));
    }
    default_state_base().map(|p| p.join("recordings"))
}

pub fn downloads_dir() -> PathBuf {
    if let Some(home) = home_dir() {
        let dl = home.join("Downloads");
        if dl.is_dir() {
            return dl;
        }
        return home;
    }
    std::env::temp_dir()
}

pub fn configure_background_command(cmd: &mut Command) {
    // Detach stdin from any controlling TTY so placing the child in its own
    // background process group (`process_group(0)`) never triggers SIGTTIN
    // when runtimes like `websa-vm` (gvx) attach guest stdin from a terminal.
    cmd.stdin(Stdio::null());
    #[cfg(windows)]
    {
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
    #[cfg(unix)]
    {
        // Place child (e.g. websa-vm + its harogic-usb-proxy helper) in its own process group
        // so graceful SIGTERM and fallback SIGKILL cleanly terminate the entire subtree.
        cmd.process_group(0);
    }
}

pub fn open_url(url: &str) {
    #[cfg(target_os = "macos")]
    {
        let _ = Command::new("/usr/bin/open").arg(url).spawn();
    }
    #[cfg(target_os = "linux")]
    {
        let _ = Command::new("xdg-open").arg(url).spawn();
    }
    #[cfg(target_os = "windows")]
    {
        let mut cmd = Command::new("cmd");
        cmd.args(["/C", "start", "", url]);
        configure_background_command(&mut cmd);
        let _ = cmd.spawn();
    }
}

pub fn open_folder(path: &Path) {
    #[cfg(target_os = "macos")]
    {
        let _ = Command::new("/usr/bin/open").arg(path).spawn();
    }
    #[cfg(target_os = "linux")]
    {
        let _ = Command::new("xdg-open").arg(path).spawn();
    }
    #[cfg(target_os = "windows")]
    {
        let _ = Command::new("explorer").arg(path).spawn();
    }
}

pub fn stop_child_gracefully(child: &mut Child) {
    #[cfg(unix)]
    {
        let pid = child.id() as libc::pid_t;
        if pid > 0 {
            unsafe {
                // Signal the entire process group first, then direct PID as safety net.
                libc::kill(-pid, libc::SIGTERM);
                libc::kill(pid, libc::SIGTERM);
            }
        }
        let deadline = Instant::now() + Duration::from_millis(2500);
        while Instant::now() < deadline {
            match child.try_wait() {
                Ok(Some(_)) => {
                    if pid > 0 {
                        unsafe {
                            libc::kill(-pid, libc::SIGKILL);
                        }
                    }
                    return;
                }
                Ok(None) => std::thread::sleep(Duration::from_millis(50)),
                Err(_) => break,
            }
        }
        if pid > 0 {
            unsafe {
                libc::kill(-pid, libc::SIGKILL);
            }
        }
        let _ = child.kill();
        let _ = child.wait();
    }
    #[cfg(not(unix))]
    {
        let _ = child.kill();
        let _ = child.wait();
    }
}

pub fn scan_usb() -> UsbScanResult {
    #[cfg(target_os = "macos")]
    {
        let out = Command::new("/usr/sbin/ioreg")
            .args(["-p", "IOUSB", "-l", "-w", "0"])
            .output();
        match out {
            Ok(o) => {
                let s = String::from_utf8_lossy(&o.stdout);
                // HAROGIC VID 0x367f = 13951, VID 0x6430 = 25648
                if s.contains("\"idVendor\" = 13951") || s.contains("\"idVendor\" = 25648") {
                    UsbScanResult {
                        status: "connected",
                        label: Some("SAN-90 Connected".into()),
                        detail: "HAROGIC USB analyzer detected on macOS IOKit USB bus".into(),
                        blocking_error: None,
                    }
                } else {
                    UsbScanResult {
                        status: "standby",
                        label: None,
                        detail: "No HAROGIC USB analyzer detected yet (hot-plug supported)".into(),
                        blocking_error: None,
                    }
                }
            }
            Err(e) => UsbScanResult {
                status: "standby",
                label: None,
                detail: format!("IOKit USB scan skipped: {e}"),
                blocking_error: None,
            },
        }
    }

    #[cfg(target_os = "linux")]
    {
        let mut found = Vec::new();
        if let Ok(entries) = fs::read_dir("/sys/bus/usb/devices") {
            for entry in entries.flatten() {
                let dir = entry.path();
                let Ok(vid) = fs::read_to_string(dir.join("idVendor")) else {
                    continue;
                };
                let vid = vid.trim().to_ascii_lowercase();
                if vid != "367f" && vid != "6430" {
                    continue;
                }
                let bus: u32 = fs::read_to_string(dir.join("busnum"))
                    .ok()
                    .and_then(|v| v.trim().parse().ok())
                    .unwrap_or(0);
                let dev: u32 = fs::read_to_string(dir.join("devnum"))
                    .ok()
                    .and_then(|v| v.trim().parse().ok())
                    .unwrap_or(0);
                let node = format!("/dev/bus/usb/{bus:03}/{dev:03}");
                let rw = fs::OpenOptions::new().read(true).write(true).open(&node).is_ok();
                found.push((node, rw));
            }
        }
        if found.is_empty() {
            UsbScanResult {
                status: "standby",
                label: None,
                detail: "No HAROGIC USB analyzer detected yet (hot-plug supported)".into(),
                blocking_error: None,
            }
        } else if found.iter().any(|(_, rw)| *rw) {
            UsbScanResult {
                status: "connected",
                label: Some("SAN-90 Connected".into()),
                detail: format!("HAROGIC USB analyzer ready at {}", found[0].0),
                blocking_error: None,
            }
        } else {
            let node = found[0].0.clone();
            UsbScanResult {
                status: "warn",
                label: None,
                detail: format!("Found HAROGIC analyzer at {node} without read/write permission"),
                blocking_error: Some((
                    format!("USB permission denied on {node}"),
                    format!(
                        "Install udev rules (70-websa-analyzers.rules) or run: sudo setfacl -m u:$USER:rw {node}"
                    ),
                )),
            }
        }
    }

    #[cfg(target_os = "windows")]
    {
        let mut cmd = Command::new("powershell");
        cmd.args([
            "-NoProfile",
            "-Command",
            "Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -match 'VID_367F|VID_6430' } | Select-Object -First 1 -ExpandProperty InstanceId",
        ]);
        configure_background_command(&mut cmd);
        match cmd.output() {
            Ok(o) if !String::from_utf8_lossy(&o.stdout).trim().is_empty() => UsbScanResult {
                status: "connected",
                label: Some("SAN-90 Connected".into()),
                detail: "HAROGIC USB analyzer detected on Windows PnP".into(),
                blocking_error: None,
            },
            _ => UsbScanResult {
                status: "standby",
                label: None,
                detail: "No HAROGIC USB analyzer detected yet (bind WinUSB via Zadig if needed)".into(),
                blocking_error: None,
            },
        }
    }
}

#[cfg(target_os = "macos")]
fn has_hypervisor_entitlement(path: &Path) -> bool {
    let Ok(out) = Command::new("/usr/bin/codesign")
        .args(["-d", "--entitlements", ":-"])
        .arg(path)
        .output()
    else {
        return false;
    };
    if !out.status.success() {
        return false;
    }
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    stdout.contains("com.apple.security.hypervisor")
        || stderr.contains("com.apple.security.hypervisor")
}

#[cfg(target_os = "macos")]
fn copy_if_changed(src: &Path, dst: &Path) -> std::io::Result<()> {
    let src_meta = fs::metadata(src)?;
    if let Ok(dst_meta) = fs::metadata(dst) {
        if dst_meta.len() == src_meta.len()
            && dst_meta.modified().ok() == src_meta.modified().ok()
        {
            return Ok(());
        }
    }
    fs::copy(src, dst)?;
    let _ = fs::set_permissions(dst, fs::Permissions::from_mode(0o755));
    Ok(())
}

pub fn prepare_runtime_binaries(
    bundle_dir: &Path,
    state_dir: &Path,
    fake: bool,
    log: &dyn Fn(&str),
) -> Result<ResolvedBinaries, RuntimeError> {
    let vm_src = bundle_dir.join("bin").join(exe_name("websa-vm"));
    let proxy_src = bundle_dir.join("bin").join(exe_name("harogic-usb-proxy"));

    if !vm_src.is_file() {
        return Err(RuntimeError::new(
            "init",
            format!("Missing runtime binary: {}", vm_src.display()),
            "Verify the application bundle is complete and was not partially extracted.",
        ));
    }
    if !fake && !proxy_src.is_file() {
        return Err(RuntimeError::new(
            "init",
            format!("Missing USB proxy binary: {}", proxy_src.display()),
            "Verify bin/harogic-usb-proxy is present inside the application resources.",
        ));
    }

    #[cfg(target_os = "macos")]
    {
        if has_hypervisor_entitlement(&vm_src) {
            log("Verified com.apple.security.hypervisor entitlement on bundled bin/websa-vm.");
            return Ok(ResolvedBinaries {
                vm_runner: vm_src,
                usb_proxy: proxy_src,
            });
        }

        let ent_path = bundle_dir.join("macos").join("entitlements.plist");
        if !ent_path.is_file() {
            return Err(RuntimeError::new(
                "entitlement",
                format!("Missing {}", ent_path.display()),
                "entitlements.plist is required to grant Apple Hypervisor.framework access.",
            ));
        }

        log("Applying com.apple.security.hypervisor ad-hoc entitlement to bin/websa-vm...");
        let in_place = Command::new("/usr/bin/codesign")
            .args(["--force", "--sign", "-", "--entitlements"])
            .arg(&ent_path)
            .arg(&vm_src)
            .output();
        if let Ok(o) = in_place {
            if o.status.success() && has_hypervisor_entitlement(&vm_src) {
                log("Signed bundled bin/websa-vm in place successfully.");
                return Ok(ResolvedBinaries {
                    vm_runner: vm_src,
                    usb_proxy: proxy_src,
                });
            }
        }

        // App bundle is likely read-only (e.g. /Applications or macOS App Translocation).
        // Mirror runtime binaries into writable Application Support and codesign there.
        log("App bundle is read-only; staging signed runtime into Application Support...");
        let runtime_bin = state_dir.join("runtime-bin");
        fs::create_dir_all(&runtime_bin).map_err(|e| {
            RuntimeError::new(
                "entitlement",
                format!("Cannot create {}: {e}", runtime_bin.display()),
                "Check write permissions for ~/Library/Application Support/Harogic-WebSA.",
            )
        })?;

        let vm_dst = runtime_bin.join("websa-vm");
        let proxy_dst = runtime_bin.join("harogic-usb-proxy");
        let libusb_src = bundle_dir.join("bin").join("libusb-1.0.0.dylib");
        let libusb_dst = runtime_bin.join("libusb-1.0.0.dylib");

        copy_if_changed(&vm_src, &vm_dst).map_err(|e| {
            RuntimeError::new("entitlement", format!("Failed staging websa-vm: {e}"), "")
        })?;
        if proxy_src.is_file() {
            copy_if_changed(&proxy_src, &proxy_dst).map_err(|e| {
                RuntimeError::new(
                    "entitlement",
                    format!("Failed staging harogic-usb-proxy: {e}"),
                    "",
                )
            })?;
        }
        if libusb_src.is_file() {
            copy_if_changed(&libusb_src, &libusb_dst).map_err(|e| {
                RuntimeError::new(
                    "entitlement",
                    format!("Failed staging libusb-1.0.0.dylib: {e}"),
                    "",
                )
            })?;
        }

        let sign_out = Command::new("/usr/bin/codesign")
            .args(["--force", "--sign", "-", "--entitlements"])
            .arg(&ent_path)
            .arg(&vm_dst)
            .output()
            .map_err(|e| {
                RuntimeError::new(
                    "entitlement",
                    format!("Failed executing /usr/bin/codesign: {e}"),
                    "Ensure macOS system codesign utility is available.",
                )
            })?;
        if !sign_out.status.success() {
            let msg = String::from_utf8_lossy(&sign_out.stderr);
            return Err(RuntimeError::new(
                "entitlement",
                format!("codesign websa-vm failed: {}", msg.trim()),
                "Try running: xattr -dr com.apple.quarantine \"Harogic WebSA.app\"",
            ));
        }

        return Ok(ResolvedBinaries {
            vm_runner: vm_dst,
            usb_proxy: proxy_dst,
        });
    }

    #[cfg(not(target_os = "macos"))]
    {
        let _ = (state_dir, log);
        #[cfg(unix)]
        {
            // Ensure executable bit in case archive extraction stripped permissions
            let _ = fs::set_permissions(&vm_src, fs::Permissions::from_mode(0o755));
            if proxy_src.is_file() {
                let _ = fs::set_permissions(&proxy_src, fs::Permissions::from_mode(0o755));
            }
        }
        Ok(ResolvedBinaries {
            vm_runner: vm_src,
            usb_proxy: proxy_src,
        })
    }
}
