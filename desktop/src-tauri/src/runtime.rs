use crate::platform::{self, RuntimeError};
use serde::Serialize;
use sha2::{Digest, Sha256};
use std::fs::{self, File};
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

const IMAGE_REF: &str = "harogic-websa:latest";

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BackendKind {
    Vm,
    NativeBwrap,
    NativeDirect,
}

impl BackendKind {
    pub fn mode_tag(self) -> &'static str {
        match self {
            BackendKind::Vm => "vm",
            BackendKind::NativeBwrap | BackendKind::NativeDirect => "native",
        }
    }
}

#[derive(Debug, Clone)]
pub struct LaunchConfig {
    pub preferred_port: u16,
    pub cpus: String,
    pub memory: String,
    pub state_dir: Option<PathBuf>,
    pub recordings_dir: Option<PathBuf>,
    pub bundle_dir_override: Option<PathBuf>,
    pub backend_pref: String,
    pub transport: String,
    pub shm_size: String,
    pub fake: bool,
    pub verbose: bool,
}

impl LaunchConfig {
    pub fn from_env_and_args() -> Self {
        let mut cfg = Self {
            preferred_port: 8080,
            cpus: "0".into(),
            memory: "4g".into(),
            state_dir: None,
            recordings_dir: std::env::var_os("WEBSA_RECORDING_DIR")
                .filter(|v| !v.is_empty())
                .map(PathBuf::from),
            bundle_dir_override: std::env::var_os("HAROGIC_BUNDLE_DIR").map(PathBuf::from),
            backend_pref: std::env::var("HAROGIC_BACKEND").unwrap_or_else(|_| "auto".into()),
            transport: "auto".into(),
            shm_size: "32m".into(),
            fake: false,
            verbose: false,
        };

        let args: Vec<String> = std::env::args().skip(1).collect();
        let mut i = 0;
        while i < args.len() {
            let a = &args[i];
            let next = |idx: &mut usize| -> Option<String> {
                if *idx + 1 < args.len() {
                    *idx += 1;
                    Some(args[*idx].clone())
                } else {
                    None
                }
            };
            match a.as_str() {
                "--port" => {
                    if let Some(v) = next(&mut i) {
                        if let Ok(p) = v.parse::<u16>() {
                            if p > 0 {
                                cfg.preferred_port = p;
                            }
                        }
                    }
                }
                "--cpus" => {
                    if let Some(v) = next(&mut i) {
                        cfg.cpus = v;
                    }
                }
                "--memory" => {
                    if let Some(v) = next(&mut i) {
                        cfg.memory = v;
                    }
                }
                "--state-dir" => {
                    if let Some(v) = next(&mut i) {
                        cfg.state_dir = Some(PathBuf::from(v));
                    }
                }
                "--recordings-dir" => {
                    if let Some(v) = next(&mut i) {
                        cfg.recordings_dir = Some(PathBuf::from(v));
                    }
                }
                "--bundle-dir" => {
                    if let Some(v) = next(&mut i) {
                        cfg.bundle_dir_override = Some(PathBuf::from(v));
                    }
                }
                "--backend" => {
                    if let Some(v) = next(&mut i) {
                        cfg.backend_pref = v;
                    }
                }
                "--transport" => {
                    if let Some(v) = next(&mut i) {
                        cfg.transport = v;
                    }
                }
                "--shm-size" => {
                    if let Some(v) = next(&mut i) {
                        cfg.shm_size = v;
                    }
                }
                "--fake" => cfg.fake = true,
                "--verbose" | "-v" => cfg.verbose = true,
                _ => {}
            }
            i += 1;
        }
        cfg
    }
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct BootUpdate {
    pub backend: String,
    pub step: String,
    pub percent: u8,
    pub platform_label: String,
    pub transport_label: String,
    pub endpoint: String,
    pub footer_meta: String,
    pub usb_status: String,
    pub usb_label: Option<String>,
    pub title_override: Option<String>,
    pub detail_override: Option<String>,
    pub error: Option<String>,
    pub hint: Option<String>,
    pub logs: Vec<String>,
}

pub struct RuntimeProcesses {
    pub main_proc: Option<Child>,
    pub usb_proxy: Option<Child>,
    pub unix_sock: Option<PathBuf>,
}

impl RuntimeProcesses {
    pub fn empty() -> Self {
        Self {
            main_proc: None,
            usb_proxy: None,
            unix_sock: None,
        }
    }

    pub fn shutdown(&mut self) {
        if let Some(mut proc) = self.main_proc.take() {
            platform::stop_child_gracefully(&mut proc);
        }
        if let Some(mut proxy) = self.usb_proxy.take() {
            platform::stop_child_gracefully(&mut proxy);
        }
        if let Some(sock) = self.unix_sock.take() {
            let _ = fs::remove_file(sock);
        }
    }
}

pub struct BootSuccess {
    pub url: String,
    pub port: u16,
    pub data_dir: PathBuf,
    pub recordings_dir: PathBuf,
    pub bundle_dir: PathBuf,
    pub backend: BackendKind,
    pub state_base: PathBuf,
}

pub trait BootObserver: Send + Sync {
    fn on_update(&self, update: BootUpdate);
    fn on_log(&self, line: String);
}

fn has_vm_bundle(dir: &Path) -> bool {
    dir.join("bin").join(platform::exe_name("websa-vm")).is_file()
        && dir
            .join("image")
            .join(format!("harogic-websa-linux-{}.oci.tar", platform::guest_arch()))
            .is_file()
}

fn has_native_bwrap_bundle(dir: &Path) -> bool {
    cfg!(target_os = "linux")
        && dir.join("rootfs").join("app").join("websad").is_file()
        && dir.join("rootfs").join("usr").join("bin").join("bwrap").is_file()
}

fn has_native_direct_bundle(dir: &Path) -> bool {
    dir.join("bin").join(platform::exe_name("websad")).is_file()
}

fn detect_backend_in(dir: &Path, pref: &str) -> Option<BackendKind> {
    let pref = pref.trim().to_ascii_lowercase();
    match pref.as_str() {
        "vm" => {
            if has_vm_bundle(dir) {
                Some(BackendKind::Vm)
            } else {
                None
            }
        }
        "native" => {
            if has_native_bwrap_bundle(dir) {
                Some(BackendKind::NativeBwrap)
            } else if has_native_direct_bundle(dir) {
                Some(BackendKind::NativeDirect)
            } else {
                None
            }
        }
        _ => {
            // Auto-detect: prefer native bundle if packaged natively, else VM sandbox.
            if has_native_bwrap_bundle(dir) {
                Some(BackendKind::NativeBwrap)
            } else if has_native_direct_bundle(dir) {
                Some(BackendKind::NativeDirect)
            } else if has_vm_bundle(dir) {
                Some(BackendKind::Vm)
            } else {
                None
            }
        }
    }
}

pub fn resolve_bundle(
    cfg: &LaunchConfig,
    resource_dir: Option<&Path>,
) -> Result<(PathBuf, BackendKind), RuntimeError> {
    let mut candidates: Vec<PathBuf> = Vec::new();
    if let Some(ref ov) = cfg.bundle_dir_override {
        candidates.push(ov.clone());
    }
    if let Some(appdir) = std::env::var_os("APPDIR") {
        let ad = PathBuf::from(appdir);
        candidates.push(ad.join("usr").join("share").join("harogic-websa"));
        candidates.push(ad);
    }
    if let Some(res) = resource_dir {
        candidates.push(res.to_path_buf());
    }
    if let Ok(exe) = std::env::current_exe() {
        let exe = fs::canonicalize(&exe).unwrap_or(exe);
        if let Some(exe_dir) = exe.parent() {
            candidates.push(exe_dir.to_path_buf());
            // macOS .app: Contents/MacOS/<bin> -> Contents/Resources
            if let Some(contents) = exe_dir.parent() {
                candidates.push(contents.join("Resources"));
            }
            // Dev mode convenience: desktop/src-tauri/target/{debug,release} -> ../../dist/<bundle>
            let mut cur = Some(exe_dir);
            for _ in 0..5 {
                if let Some(p) = cur {
                    let dist = p.join("dist");
                    if dist.is_dir() {
                        #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
                        {
                            candidates.push(
                                dist.join("Harogic-WebSA-macOS-arm64")
                                    .join("Harogic WebSA.app")
                                    .join("Contents")
                                    .join("Resources"),
                            );
                        }
                        #[cfg(all(target_os = "linux", target_arch = "x86_64"))]
                        {
                            candidates.push(dist.join("Harogic-WebSA-Linux-x86_64"));
                            candidates.push(dist.join("Harogic-WebSA-Linux-x86_64-vm"));
                        }
                        #[cfg(all(target_os = "linux", target_arch = "aarch64"))]
                        {
                            candidates.push(dist.join("Harogic-WebSA-Linux-arm64"));
                            candidates.push(dist.join("Harogic-WebSA-Linux-arm64-vm"));
                        }
                        #[cfg(all(target_os = "windows", target_arch = "x86_64"))]
                        {
                            candidates.push(dist.join("Harogic-WebSA-Windows-amd64"));
                        }
                        #[cfg(all(target_os = "windows", target_arch = "aarch64"))]
                        {
                            candidates.push(dist.join("Harogic-WebSA-Windows-arm64"));
                        }
                    }
                    cur = p.parent();
                }
            }
        }
    }

    for c in &candidates {
        if let Some(kind) = detect_backend_in(c, &cfg.backend_pref) {
            return Ok((c.clone(), kind));
        }
    }

    let searched = candidates
        .iter()
        .map(|p| p.display().to_string())
        .collect::<Vec<_>>()
        .join(", ");
    Err(RuntimeError::new(
        "init",
        "Could not locate bundled WebSA runtime components",
        format!(
            "Expected either native runtime (rootfs/app/websad or bin/{}) or VM runtime (bin/{} + image/harogic-websa-linux-{}.oci.tar). Checked: {searched}",
            platform::exe_name("websad"),
            platform::exe_name("websa-vm"),
            platform::guest_arch()
        ),
    ))
}

fn is_port_truly_free(port: u16) -> bool {
    if port == 0 {
        return false;
    }
    // 1. Active connect probe catches dual-stack / SO_REUSEPORT / macOS-Windows 0.0.0.0 listeners
    //    that might otherwise allow a secondary 127.0.0.1 bind.
    let v4_addr = std::net::SocketAddr::from(([127, 0, 0, 1], port));
    if TcpStream::connect_timeout(&v4_addr, Duration::from_millis(60)).is_ok() {
        return false;
    }
    let v6_addr = std::net::SocketAddr::from(([0, 0, 0, 0, 0, 0, 0, 1], port));
    if TcpStream::connect_timeout(&v6_addr, Duration::from_millis(60)).is_ok() {
        return false;
    }
    // 2. Bind both 127.0.0.1 and 0.0.0.0 to ensure neither loopback nor wildcard is occupied.
    let Ok(ln_lo) = TcpListener::bind(("127.0.0.1", port)) else {
        return false;
    };
    drop(ln_lo);
    if TcpListener::bind(("0.0.0.0", port)).is_err() {
        return false;
    }
    true
}

fn pick_available_port(preferred: u16, observer: &Arc<dyn BootObserver>) -> Result<u16, RuntimeError> {
    if preferred > 0 {
        if is_port_truly_free(preferred) {
            return Ok(preferred);
        }
        // Try clean sequential ports near the preferred port first (e.g., 8081..=8099).
        for offset in 1..=20u16 {
            if let Some(cand) = preferred.checked_add(offset) {
                if is_port_truly_free(cand) {
                    observer.on_log(format!(
                        "Port {preferred} is already in use; automatically switched to free port {cand}."
                    ));
                    return Ok(cand);
                }
            }
        }
    }
    // Fallback: ask the OS for an ephemeral free loopback port.
    let ln = TcpListener::bind(("127.0.0.1", 0)).map_err(|e| {
        RuntimeError::new(
            "init",
            format!("Unable to bind local loopback port: {e}"),
            "Check local firewall or loopback network configuration.",
        )
    })?;
    let port = ln.local_addr().map(|a| a.port()).unwrap_or(0);
    drop(ln);
    if preferred > 0 && port != preferred {
        observer.on_log(format!(
            "Port {preferred} is already in use; automatically switched to ephemeral port {port}."
        ));
    }
    Ok(port)
}

fn generate_hex_token() -> String {
    #[cfg(unix)]
    {
        let mut bytes = [0u8; 16];
        if let Ok(mut f) = File::open("/dev/urandom") {
            if f.read_exact(&mut bytes).is_ok() {
                return bytes.iter().map(|b| format!("{b:02x}")).collect();
            }
        }
    }
    let mut hasher = Sha256::new();
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    hasher.update(nanos.to_le_bytes());
    hasher.update(std::process::id().to_le_bytes());
    let digest = hasher.finalize();
    digest[..16].iter().map(|b| format!("{b:02x}")).collect()
}

fn sha256_file(path: &Path) -> std::io::Result<String> {
    let mut file = File::open(path)?;
    let mut hasher = Sha256::new();
    let mut buf = vec![0u8; 1024 * 1024];
    loop {
        let n = file.read(&mut buf)?;
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
    }
    Ok(hasher.finalize().iter().map(|b| format!("{b:02x}")).collect())
}

fn http_check_ready(port: u16) -> Result<(), String> {
    let addr = std::net::SocketAddr::from(([127, 0, 0, 1], port));
    let mut stream = TcpStream::connect_timeout(&addr, Duration::from_millis(350))
        .map_err(|e| format!("connect 127.0.0.1:{port}: {e}"))?;
    let _ = stream.set_read_timeout(Some(Duration::from_millis(2000)));
    let _ = stream.set_write_timeout(Some(Duration::from_millis(350)));
    // Probe lock-free `GET /` (index.html) rather than `/api/state`, which acquires
    // `app.state.lock()` and can stall >1.5s while the SAN-90 opens or completes its
    // first sweep inside gvx systrap.
    let req = format!(
        "GET / HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n"
    );
    stream
        .write_all(req.as_bytes())
        .map_err(|e| format!("write GET /: {e}"))?;
    let mut buf = [0u8; 256];
    let n = stream
        .read(&mut buf)
        .map_err(|e| format!("read GET /: {e}"))?;
    if n == 0 {
        return Err("EOF before HTTP response headers".into());
    }
    let header = String::from_utf8_lossy(&buf[..n]);
    if header.starts_with("HTTP/1.1 200") || header.starts_with("HTTP/1.0 200") {
        Ok(())
    } else {
        let first_line = header.lines().next().unwrap_or("<empty>").trim();
        Err(format!("unexpected HTTP status: {first_line}"))
    }
}

fn spawn_pipe_logger<R: Read + Send + 'static>(
    reader: R,
    prefix: &'static str,
    observer: Arc<dyn BootObserver>,
) {
    std::thread::spawn(move || {
        let br = BufReader::new(reader);
        for line in br.lines().map_while(Result::ok) {
            let trimmed = line.trim_end();
            if !trimmed.is_empty() {
                observer.on_log(format!("{prefix}{trimmed}"));
            }
        }
    });
}

fn wait_for_http_ready(
    port: u16,
    t0: Instant,
    data_dir: PathBuf,
    recordings_dir: PathBuf,
    processes: &Arc<Mutex<RuntimeProcesses>>,
    cancelled: &Arc<AtomicBool>,
    observer: &Arc<dyn BootObserver>,
    state: &mut BootUpdate,
    backend_hint: &str,
) -> Result<BootSuccess, RuntimeError> {
    state.step = "waiting_http".into();
    state.percent = 84;
    observer.on_update(state.clone());

    let deadline = Instant::now() + Duration::from_secs(60);
    let mut last_probe_log = Instant::now();
    let mut last_probe_err = String::new();
    while Instant::now() < deadline {
        if cancelled.load(Ordering::SeqCst) {
            processes.lock().unwrap().shutdown();
            return Err(RuntimeError::new("waiting_http", "Startup cancelled", ""));
        }

        {
            let mut guard = processes.lock().unwrap();
            if let Some(ref mut proc) = guard.main_proc {
                if let Ok(Some(exit_status)) = proc.try_wait() {
                    guard.main_proc = None;
                    guard.shutdown();
                    return Err(RuntimeError::new(
                        "sandbox",
                        format!("WebSA runtime exited unexpectedly ({exit_status})"),
                        backend_hint,
                    ));
                }
            }
        }

        match http_check_ready(port) {
            Ok(()) => {
                let elapsed = t0.elapsed().as_secs_f64();
                let url = format!("http://127.0.0.1:{port}/");
                observer.on_log(format!("Harogic WebSA ready in {elapsed:.2}s -> {url}"));

                state.step = "ready".into();
                state.percent = 100;
                observer.on_update(state.clone());

                return Ok(BootSuccess {
                    url,
                    port,
                    data_dir,
                    recordings_dir,
                    bundle_dir: PathBuf::new(),
                    backend: BackendKind::Vm,
                    state_base: PathBuf::new(),
                });
            }
            Err(err) => {
                last_probe_err = err;
                if last_probe_log.elapsed() >= Duration::from_secs(5) {
                    observer.on_log(format!("Still waiting for HTTP readiness: {last_probe_err}"));
                    last_probe_log = Instant::now();
                }
            }
        }

        std::thread::sleep(Duration::from_millis(120));
    }

    processes.lock().unwrap().shutdown();
    let detail = if last_probe_err.is_empty() {
        "Timed out waiting for WebSA engine to respond on localhost".to_string()
    } else {
        format!("Timed out waiting for WebSA engine to respond on localhost ({last_probe_err})")
    };
    Err(RuntimeError::new(
        "waiting_http",
        detail,
        "Inspect the runtime logs below and retry startup.",
    ))
}

#[cfg(target_os = "linux")]
fn linux_ld_so_name() -> &'static str {
    if cfg!(target_arch = "aarch64") {
        "ld-linux-aarch64.so.1"
    } else {
        "ld-linux-x86-64.so.2"
    }
}

fn boot_native_bwrap(
    cfg: &LaunchConfig,
    bundle_dir: &Path,
    port: u16,
    data_dir: PathBuf,
    recordings_dir: PathBuf,
    t0: Instant,
    processes: Arc<Mutex<RuntimeProcesses>>,
    cancelled: Arc<AtomicBool>,
    observer: Arc<dyn BootObserver>,
    state: &mut BootUpdate,
) -> Result<BootSuccess, RuntimeError> {
    #[cfg(not(target_os = "linux"))]
    {
        let _ = (
            cfg,
            bundle_dir,
            port,
            data_dir,
            recordings_dir,
            t0,
            processes,
            cancelled,
            observer,
            state,
        );
        return Err(RuntimeError::new(
            "sandbox",
            "bwrap native runtime is only supported on Linux",
            "",
        ));
    }

    #[cfg(target_os = "linux")]
    {
        state.step = "sandbox".into();
        state.percent = 65;
        state.title_override = Some("Starting native Linux WebSA engine…".into());
        state.detail_override = Some("Binding host recordings directory & USB bus".into());
        observer.on_update(state.clone());

        let root = bundle_dir.join("rootfs");
        let libs = root.join("usr").join("lib");
        let ld_so = libs.join(linux_ld_so_name());
        let bwrap = root.join("usr").join("bin").join("bwrap");
        let data_canon = fs::canonicalize(&data_dir).unwrap_or_else(|_| data_dir.clone());
        let rec_canon = fs::canonicalize(&recordings_dir).unwrap_or_else(|_| recordings_dir.clone());

        let mut cmd = if ld_so.is_file() {
            let mut c = Command::new(&ld_so);
            c.env_remove("LD_PRELOAD")
                .env_remove("LD_AUDIT")
                .env_remove("LD_LIBRARY_PATH")
                .arg("--library-path")
                .arg(&libs)
                .arg(&bwrap);
            c
        } else {
            Command::new(&bwrap)
        };

        // Use `--die-with-parent` together with a dedicated long-lived owner thread!
        // On Linux, `PR_SET_PDEATHSIG` tracks the spawning OS thread, not the parent process.
        // By spawning `bwrap` on a dedicated thread that stays alive until shutdown/exit,
        // `bwrap` never dies prematurely when `boot_runtime` returns, AND the kernel still
        // guarantees `bwrap` + `/app/websad` are reaped immediately even if the desktop app
        // is killed via external SIGTERM or SIGKILL.
        cmd.args(["--die-with-parent", "--ro-bind"])
            .arg(&root)
            .arg("/")
            .args([
                "--dev", "/dev", "--proc", "/proc", "--ro-bind", "/sys", "/sys", "--tmpfs", "/tmp",
                "--bind",
            ])
            .arg(&data_canon)
            .arg("/state")
            .arg("--bind")
            .arg(&rec_canon)
            .arg("/recordings");

        if !cfg.fake {
            cmd.args([
                "--dev-bind-try",
                "/dev/bus/usb",
                "/dev/bus/usb",
                "--ro-bind-try",
                "/run/udev",
                "/run/udev",
            ]);
        }
        cmd.args([
            "--ro-bind-try",
            "/run/dbus/system_bus_socket",
            "/run/dbus/system_bus_socket",
        ]);
        cmd.args([
            "--clearenv",
            "--setenv",
            "HOME",
            "/state",
            "--setenv",
            "XDG_DATA_HOME",
            "/state",
            "--setenv",
            "WEBSA_RECORDING_DIR",
            "/recordings",
            "--setenv",
            "PATH",
            "/providers/bin:/usr/bin",
            "--setenv",
            "LC_ALL",
            "C",
            "--setenv",
            "WEBSA_STATIC",
            "/app/frontend",
            "--setenv",
            "WEBSA_DECODERS_PREFIX",
            "/providers",
            "--setenv",
            "WEBSA_ONAIR_SERVER",
            "/providers/onair/bin/onair-server",
            "--setenv",
            "WEBSA_SOAPY_MODULE_PATH",
            "/usr/lib/SoapySDR/modules0.8",
            "--setenv",
            "WEBSA_ORT_DYLIB",
            "/app/libonnxruntime.so.1.23.2",
            "--setenv",
            "WEBSA_HOST",
            "127.0.0.1",
            "--setenv",
            "WEBSA_PORT",
        ])
        .arg(port.to_string());

        if !cfg.fake {
            cmd.args([
                "--setenv",
                "WEBSA_RUST_IQS_SHIM",
                "/app/libwebsa_san90_sdk_session.so",
            ]);
        }

        cmd.args(["--chdir", "/state", "--", "/app/websad"]);
        cmd.stdout(Stdio::piped()).stderr(Stdio::piped());
        platform::configure_background_command(&mut cmd);

        observer.on_log(format!(
            "Launching native Linux websad (port={port}, recordings={})",
            rec_canon.display()
        ));

        let (tx, rx) = std::sync::mpsc::sync_channel::<Result<(), std::io::Error>>(1);
        let cancel_watch = cancelled.clone();
        let procs_watch = processes.clone();
        let obs_watch = observer.clone();
        std::thread::Builder::new()
            .name("bwrap-parent-guard".into())
            .spawn(move || {
                match cmd.spawn() {
                    Ok(mut child) => {
                        if let Some(out) = child.stdout.take() {
                            spawn_pipe_logger(out, "[websad] ", obs_watch.clone());
                        }
                        if let Some(err) = child.stderr.take() {
                            spawn_pipe_logger(err, "[websad] ", obs_watch);
                        }
                        procs_watch.lock().unwrap().main_proc = Some(child);
                        let _ = tx.send(Ok(()));
                    }
                    Err(e) => {
                        let _ = tx.send(Err(e));
                        return;
                    }
                }
                // Keep this spawning thread alive while bwrap is running so Linux PR_SET_PDEATHSIG
                // only triggers if the entire desktop process exits/crashes.
                while !cancel_watch.load(Ordering::SeqCst) {
                    let still_running = {
                        let mut guard = procs_watch.lock().unwrap();
                        if let Some(ref mut proc) = guard.main_proc {
                            !matches!(proc.try_wait(), Ok(Some(_)))
                        } else {
                            false
                        }
                    };
                    if !still_running {
                        break;
                    }
                    std::thread::sleep(Duration::from_millis(250));
                }
            })
            .map_err(|e| {
                RuntimeError::new(
                    "sandbox",
                    format!("Failed to spawn bwrap guard thread: {e}"),
                    "",
                )
            })?;

        rx.recv()
            .map_err(|e| RuntimeError::new("sandbox", format!("bwrap guard channel error: {e}"), ""))?
            .map_err(|e| {
                RuntimeError::new(
                    "sandbox",
                    format!("Failed to launch native websad via bwrap: {e}"),
                    "Ensure unprivileged user namespaces are enabled on this Linux host, or rebuild with LINUX_BACKEND=vm.",
                )
            })?;

        wait_for_http_ready(
            port,
            t0,
            data_dir,
            recordings_dir,
            &processes,
            &cancelled,
            &observer,
            state,
            "Inspect the [websad] logs below. Verify unprivileged user namespaces (bwrap) and USB udev rules.",
        )
    }
}

fn boot_native_direct(
    cfg: &LaunchConfig,
    bundle_dir: &Path,
    port: u16,
    data_dir: PathBuf,
    recordings_dir: PathBuf,
    t0: Instant,
    processes: Arc<Mutex<RuntimeProcesses>>,
    cancelled: Arc<AtomicBool>,
    observer: Arc<dyn BootObserver>,
    state: &mut BootUpdate,
) -> Result<BootSuccess, RuntimeError> {
    state.step = "sandbox".into();
    state.percent = 65;
    state.title_override = Some("Starting native WebSA engine…".into());
    state.detail_override = Some("Using host storage directory for recordings".into());
    observer.on_update(state.clone());

    let websad = bundle_dir.join("bin").join(platform::exe_name("websad"));
    let frontend = bundle_dir.join("frontend");
    let providers = bundle_dir.join("providers");
    let sdk_dir = bundle_dir.join("sdk");

    let mut cmd = Command::new(&websad);
    cmd.current_dir(&data_dir)
        .env("WEBSA_HOST", "127.0.0.1")
        .env("WEBSA_PORT", port.to_string())
        .env("WEBSA_STATIC", &frontend)
        .env("WEBSA_RECORDING_DIR", &recordings_dir);

    if providers.is_dir() {
        cmd.env("WEBSA_DECODERS_PREFIX", &providers);
        let onair = providers
            .join("onair")
            .join("bin")
            .join(platform::exe_name("onair-server"));
        if onair.is_file() {
            cmd.env("WEBSA_ONAIR_SERVER", onair);
        }
    }

    let ort_name = if cfg!(windows) {
        "onnxruntime.dll"
    } else {
        "libonnxruntime.so.1.23.2"
    };
    let ort_path = bundle_dir.join("bin").join(ort_name);
    if ort_path.is_file() {
        cmd.env("WEBSA_ORT_DYLIB", ort_path);
    }

    if !cfg.fake {
        let shim_name = if cfg!(windows) {
            "websa_san90_sdk_session.dll"
        } else {
            "libwebsa_san90_sdk_session.so"
        };
        let shim_path = bundle_dir.join("bin").join(shim_name);
        if shim_path.is_file() {
            cmd.env("WEBSA_RUST_IQS_SHIM", shim_path);
        }
    }

    // Ensure vendor SDK shared libraries / DLLs are discoverable at runtime
    if sdk_dir.is_dir() {
        #[cfg(windows)]
        {
            let cur_path = std::env::var_os("PATH").unwrap_or_default();
            let mut paths = vec![bundle_dir.join("bin"), sdk_dir.clone()];
            paths.extend(std::env::split_paths(&cur_path));
            if let Ok(joined) = std::env::join_paths(paths) {
                cmd.env("PATH", joined);
            }
        }
        #[cfg(target_os = "linux")]
        {
            let cur_ld = std::env::var_os("LD_LIBRARY_PATH").unwrap_or_default();
            let mut paths = vec![bundle_dir.join("bin"), sdk_dir.clone()];
            paths.extend(std::env::split_paths(&cur_ld));
            if let Ok(joined) = std::env::join_paths(paths) {
                cmd.env("LD_LIBRARY_PATH", joined);
            }
        }
    }

    cmd.stdout(Stdio::piped()).stderr(Stdio::piped());
    platform::configure_background_command(&mut cmd);

    observer.on_log(format!(
        "Launching native {} (port={port}, recordings={})",
        websad.display(),
        recordings_dir.display()
    ));

    let mut child = cmd.spawn().map_err(|e| {
        RuntimeError::new(
            "sandbox",
            format!("Failed to launch native websad: {e}"),
            "Verify bundled runtime binaries and vendor SDK libraries are present.",
        )
    })?;
    if let Some(out) = child.stdout.take() {
        spawn_pipe_logger(out, "[websad] ", observer.clone());
    }
    if let Some(err) = child.stderr.take() {
        spawn_pipe_logger(err, "[websad] ", observer.clone());
    }
    processes.lock().unwrap().main_proc = Some(child);

    wait_for_http_ready(
        port,
        t0,
        data_dir,
        recordings_dir,
        &processes,
        &cancelled,
        &observer,
        state,
        "Inspect the [websad] logs below for missing SDK DLLs/libraries or USB errors.",
    )
}

pub fn boot_runtime(
    cfg: &LaunchConfig,
    resource_dir: Option<&Path>,
    processes: Arc<Mutex<RuntimeProcesses>>,
    cancelled: Arc<AtomicBool>,
    observer: Arc<dyn BootObserver>,
) -> Result<BootSuccess, RuntimeError> {
    let t0 = Instant::now();
    let (bundle_dir, backend) = resolve_bundle(cfg, resource_dir)?;

    let mut transport = cfg.transport.trim().to_ascii_lowercase();
    if transport.is_empty() || transport == "auto" {
        transport = platform::default_transport().to_string();
    }
    if cfg!(windows) && transport != "tcp" {
        transport = "tcp".to_string();
    }

    let transport_label = if cfg.fake {
        "SIMULATED MODE · NO USB".to_string()
    } else if backend != BackendKind::Vm {
        "NATIVE HOST · DIRECT USB".to_string()
    } else if transport == "shm" {
        format!("ZERO-COPY SHM · {}", cfg.shm_size.to_uppercase())
    } else {
        format!("USB BRIDGE · {}", transport.to_uppercase())
    };
    let footer_meta = if backend == BackendKind::Vm {
        format!(
            "v{} · vm · {} · {} · mem {}",
            env!("CARGO_PKG_VERSION"),
            platform::guest_arch(),
            if cfg.fake { "sim" } else { transport.as_str() },
            cfg.memory
        )
    } else {
        format!(
            "v{} · native · {} · {}",
            env!("CARGO_PKG_VERSION"),
            platform::guest_arch(),
            if cfg.fake { "sim" } else { "direct-usb" }
        )
    };

    let mut state = BootUpdate {
        backend: backend.mode_tag().into(),
        step: "init".into(),
        percent: 8,
        platform_label: platform::platform_badge_label(backend.mode_tag()),
        transport_label,
        endpoint: format!("127.0.0.1:{}", cfg.preferred_port),
        footer_meta,
        usb_status: "scanning".into(),
        usb_label: None,
        title_override: None,
        detail_override: None,
        error: None,
        hint: None,
        logs: Vec::new(),
    };
    observer.on_update(state.clone());
    observer.on_log(format!(
        "Bundle resources: {} (backend={})",
        bundle_dir.display(),
        backend.mode_tag()
    ));

    let state_base = match &cfg.state_dir {
        Some(p) => p.clone(),
        None => platform::default_state_base()?,
    };
    let recordings_dir = match &cfg.recordings_dir {
        Some(p) => p.clone(),
        None => platform::default_recordings_dir()?,
    };
    let cache_dir = state_base.join("vm-cache");
    let vol_dir = state_base.join("vm-volumes");
    let data_dir = state_base.join("data");
    for d in [&cache_dir, &vol_dir, &data_dir, &recordings_dir] {
        fs::create_dir_all(d).map_err(|e| {
            RuntimeError::new(
                "init",
                format!("Failed creating directory {}: {e}", d.display()),
                "Check filesystem write permissions for application data & recordings storage.",
            )
        })?;
    }
    observer.on_log(format!(
        "Host recordings directory: {}",
        recordings_dir.display()
    ));

    let port = pick_available_port(cfg.preferred_port, &observer)?;
    state.endpoint = format!("127.0.0.1:{port}");
    observer.on_update(state.clone());

    if cancelled.load(Ordering::SeqCst) {
        return Err(RuntimeError::new("init", "Startup cancelled", ""));
    }

    // Scan USB analyzer across all backends
    state.step = "usb".into();
    state.percent = 24;
    observer.on_update(state.clone());

    if cfg.fake {
        state.usb_status = "standby".into();
        state.usb_label = Some("Simulated".into());
        observer.on_log("Running in --fake simulated hardware mode.".to_string());
    } else {
        let usb = platform::scan_usb();
        observer.on_log(usb.detail.clone());
        state.usb_status = usb.status.into();
        state.usb_label = usb.label;
        if let Some((err_msg, err_hint)) = usb.blocking_error {
            observer.on_update(state.clone());
            return Err(RuntimeError::new("usb", err_msg, err_hint));
        }
    }
    observer.on_update(state.clone());

    if cancelled.load(Ordering::SeqCst) {
        return Err(RuntimeError::new("usb", "Startup cancelled", ""));
    }

    // Dispatch to Native backend if packaged natively
    match backend {
        BackendKind::NativeBwrap => {
            return boot_native_bwrap(
                cfg,
                &bundle_dir,
                port,
                data_dir,
                recordings_dir,
                t0,
                processes,
                cancelled,
                observer,
                &mut state,
            )
            .map(|mut ok| {
                ok.bundle_dir = bundle_dir;
                ok.backend = backend;
                ok.state_base = state_base;
                ok
            });
        }
        BackendKind::NativeDirect => {
            return boot_native_direct(
                cfg,
                &bundle_dir,
                port,
                data_dir,
                recordings_dir,
                t0,
                processes,
                cancelled,
                observer,
                &mut state,
            )
            .map(|mut ok| {
                ok.bundle_dir = bundle_dir;
                ok.backend = backend;
                ok.state_base = state_base;
                ok
            });
        }
        BackendKind::Vm => {}
    }

    // gvx Backend: verify entitlements/binaries
    state.step = "entitlement".into();
    state.percent = 28;
    observer.on_update(state.clone());

    let obs_for_log = observer.clone();
    let bins = platform::prepare_runtime_binaries(&bundle_dir, &state_base, cfg.fake, &move |m| {
        obs_for_log.on_log(m.to_string());
    })?;

    // Verify & load OCI image into EROFS cache once (keyed by tar SHA-256)
    let image_tar = bundle_dir
        .join("image")
        .join(format!("harogic-websa-linux-{}.oci.tar", platform::guest_arch()));
    if !image_tar.is_file() {
        return Err(RuntimeError::new(
            "image_check",
            format!("Missing offline OCI image: {}", image_tar.display()),
            "Re-extract the complete Harogic WebSA package.",
        ));
    }

    state.step = "image_check".into();
    state.percent = 34;
    observer.on_update(state.clone());

    let want_sha = sha256_file(&image_tar).map_err(|e| {
        RuntimeError::new(
            "image_check",
            format!("Failed reading OCI archive: {e}"),
            "Ensure the bundled OCI image file is readable.",
        )
    })?;
    let stamp_path = cache_dir.join(".harogic-loaded.sha256");
    let cached_ok = fs::read_to_string(&stamp_path)
        .map(|s| s.trim() == want_sha)
        .unwrap_or(false);

    if !cached_ok {
        state.step = "image_load".into();
        state.percent = 42;
        observer.on_update(state.clone());
        if stamp_path.is_file() {
            observer.on_log(
                "Detected updated OCI image; clearing stale EROFS cache before reload..."
                    .to_string(),
            );
            let _ = fs::remove_dir_all(&cache_dir);
            let _ = fs::create_dir_all(&cache_dir);
        } else {
            observer.on_log(
                "First launch: compiling offline OCI image into local EROFS cache...".to_string(),
            );
        }

        let load_t0 = Instant::now();
        let mut cmd = Command::new(&bins.vm_runner);
        cmd.args(["image", "load", "-cache-dir"])
            .arg(&cache_dir)
            .arg("-i")
            .arg(&image_tar)
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        platform::configure_background_command(&mut cmd);

        let mut child = cmd.spawn().map_err(|e| {
            RuntimeError::new(
                "image_load",
                format!("Failed launching websa-vm image load: {e}"),
                "On macOS, ensure Gatekeeper quarantine is cleared (xattr -dr com.apple.quarantine).",
            )
        })?;
        if let Some(out) = child.stdout.take() {
            spawn_pipe_logger(out, "[image] ", observer.clone());
        }
        if let Some(err) = child.stderr.take() {
            spawn_pipe_logger(err, "[image] ", observer.clone());
        }

        loop {
            if cancelled.load(Ordering::SeqCst) {
                platform::stop_child_gracefully(&mut child);
                return Err(RuntimeError::new("image_load", "Startup cancelled", ""));
            }
            match child.try_wait() {
                Ok(Some(status)) => {
                    if !status.success() {
                        return Err(RuntimeError::new(
                            "image_load",
                            format!("Offline OCI image load failed (exit {status})"),
                            "Check the runtime logs below and verify free disk space.",
                        ));
                    }
                    break;
                }
                Ok(None) => std::thread::sleep(Duration::from_millis(100)),
                Err(e) => {
                    return Err(RuntimeError::new(
                        "image_load",
                        format!("Error waiting for websa-vm image load: {e}"),
                        "",
                    ));
                }
            }
        }

        fs::write(&stamp_path, format!("{want_sha}\n")).map_err(|e| {
            RuntimeError::new(
                "image_load",
                format!("Failed writing OCI cache stamp: {e}"),
                "",
            )
        })?;
        observer.on_log(format!(
            "OCI image cached in {:.2}s",
            load_t0.elapsed().as_secs_f64()
        ));
    } else {
        observer.on_log("Offline OCI EROFS cache is up to date.".to_string());
    }

    if cancelled.load(Ordering::SeqCst) {
        return Err(RuntimeError::new("sandbox", "Startup cancelled", ""));
    }

    // Optional external USB proxy in unix/tcp fallback mode (shm mode spawns proxy via websa-vm directly)
    let mut sock_path: Option<PathBuf> = None;
    let mut tcp_port: u16 = 0;
    let mut token = String::new();

    if !cfg.fake && transport != "shm" {
        token = generate_hex_token();
        let mut p_cmd = Command::new(&bins.usb_proxy);
        if transport == "unix" {
            let sp = std::env::temp_dir().join(format!("harogic-usb-{}.sock", std::process::id()));
            let _ = fs::remove_file(&sp);
            p_cmd.arg("--unix").arg(&sp).arg("--token").arg(&token);
            sock_path = Some(sp);
        } else {
            tcp_port = pick_available_port(0, &observer)?;
            p_cmd
                .arg("--tcp")
                .arg(format!("127.0.0.1:{tcp_port}"))
                .arg("--token")
                .arg(&token);
        }
        if cfg.verbose {
            p_cmd.arg("-v");
        }
        p_cmd.stdout(Stdio::piped()).stderr(Stdio::piped());
        platform::configure_background_command(&mut p_cmd);

        let mut p_child = p_cmd.spawn().map_err(|e| {
            RuntimeError::new(
                "sandbox",
                format!("Failed to start harogic-usb-proxy: {e}"),
                "Verify bin/harogic-usb-proxy and libusb are present.",
            )
        })?;
        if let Some(out) = p_child.stdout.take() {
            spawn_pipe_logger(out, "[usb] ", observer.clone());
        }
        if let Some(err) = p_child.stderr.take() {
            spawn_pipe_logger(err, "[usb] ", observer.clone());
        }
        {
            let mut guard = processes.lock().unwrap();
            guard.usb_proxy = Some(p_child);
            guard.unix_sock = sock_path.clone();
        }

        let deadline = Instant::now() + Duration::from_secs(3);
        let mut proxy_ready = false;
        while Instant::now() < deadline {
            if let Some(ref sp) = sock_path {
                if sp.exists() {
                    proxy_ready = true;
                    break;
                }
            } else if TcpStream::connect_timeout(
                &std::net::SocketAddr::from(([127, 0, 0, 1], tcp_port)),
                Duration::from_millis(100),
            )
            .is_ok()
            {
                proxy_ready = true;
                break;
            }
            std::thread::sleep(Duration::from_millis(25));
        }
        if !proxy_ready {
            processes.lock().unwrap().shutdown();
            return Err(RuntimeError::new(
                "sandbox",
                "Host USB proxy did not become ready",
                "Inspect the [usb] logs below for libusb initialization errors.",
            ));
        }
    }

    // Boot gvx sandbox with explicit host bind volume for recordings!
    state.step = "sandbox".into();
    state.percent = 68;
    observer.on_update(state.clone());

    let mut vm_cmd = Command::new(&bins.vm_runner);
    vm_cmd.args(["run", "--pull=never", "-cache-dir"]);
    vm_cmd.arg(&cache_dir);
    vm_cmd.arg("-volume-dir").arg(&vol_dir);
    vm_cmd.args([
        "-m",
        &cfg.memory,
        "--tune",
        "memory.guard.poll_interval=250ms",
        "--tune",
        "memory.cgroup.poll_interval=100ms",
        "--tune",
        "memory.cgroup.idle_poll_interval=250ms",
        "-p",
        &format!("127.0.0.1:{port}:{port}"),
        "--auto-publish",
        "--auto-publish-addr",
        "auto",
        "-v",
        &format!("{}:/state", data_dir.display()),
        "-v",
        &format!("{}:/recordings", recordings_dir.display()),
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
        &format!("WEBSA_PORT={port}"),
        "-w",
        "/state",
    ]);

    if !cfg.cpus.is_empty() && cfg.cpus != "0" {
        vm_cmd.args([
            "--cpus",
            &cfg.cpus,
            "-e",
            &format!("OMP_NUM_THREADS={}", cfg.cpus),
        ]);
    } else {
        vm_cmd.args(["-e", "OMP_NUM_THREADS=2"]);
    }

    if !cfg.fake {
        vm_cmd.args([
            "-e",
            "WEBSA_RUST_IQS_SHIM=/app/libwebsa_san90_sdk_session.so",
        ]);
        match transport.as_str() {
            "shm" => {
                vm_cmd
                    .arg("-usb-shm-helper")
                    .arg(&bins.usb_proxy)
                    .arg("-usb-shm-size")
                    .arg(&cfg.shm_size)
                    .args(["-e", "HAROGIC_USB_BRIDGE=shm:///dev/harogic-usb-shm"]);
                if cfg.verbose {
                    vm_cmd.arg("-usb-shm-verbose");
                }
            }
            "unix" => {
                if let Some(ref sp) = sock_path {
                    vm_cmd.args([
                        "--unix-forward",
                        &format!("/run/harogic-usb.sock={}", sp.display()),
                        "-e",
                        "HAROGIC_USB_BRIDGE=unix:///run/harogic-usb.sock",
                        "-e",
                        &format!("HAROGIC_USB_TOKEN={token}"),
                    ]);
                }
            }
            "tcp" => {
                vm_cmd.args([
                    "-e",
                    &format!("HAROGIC_USB_BRIDGE=tcp://10.0.2.2:{tcp_port}"),
                    "-e",
                    &format!("HAROGIC_USB_TOKEN={token}"),
                ]);
            }
            _ => {}
        }
    }

    vm_cmd.arg(IMAGE_REF);
    vm_cmd.stdout(Stdio::piped()).stderr(Stdio::piped());
    platform::configure_background_command(&mut vm_cmd);

    observer.on_log(format!(
        "Launching websa-vm ({transport}, port={port}, mem={}, recordings={})...",
        cfg.memory,
        recordings_dir.display()
    ));

    #[cfg(target_os = "linux")]
    {
        use std::os::unix::process::CommandExt;
        // Ensure websa-vm receives SIGTERM if the desktop process is killed via SIGINT/SIGTERM/SIGKILL.
        unsafe {
            vm_cmd.pre_exec(|| {
                libc::prctl(libc::PR_SET_PDEATHSIG, libc::SIGTERM);
                Ok(())
            });
        }
        let (tx, rx) = std::sync::mpsc::sync_channel::<Result<(), std::io::Error>>(1);
        let cancel_watch = cancelled.clone();
        let procs_watch = processes.clone();
        let obs_watch = observer.clone();
        std::thread::Builder::new()
            .name("gvx-parent-guard".into())
            .spawn(move || {
                match vm_cmd.spawn() {
                    Ok(mut vm_child) => {
                        if let Some(out) = vm_child.stdout.take() {
                            spawn_pipe_logger(out, "[vm] ", obs_watch.clone());
                        }
                        if let Some(err) = vm_child.stderr.take() {
                            spawn_pipe_logger(err, "[vm] ", obs_watch);
                        }
                        procs_watch.lock().unwrap().main_proc = Some(vm_child);
                        let _ = tx.send(Ok(()));
                    }
                    Err(e) => {
                        let _ = tx.send(Err(e));
                        return;
                    }
                }
                while !cancel_watch.load(Ordering::SeqCst) {
                    let still_running = {
                        let mut guard = procs_watch.lock().unwrap();
                        if let Some(ref mut proc) = guard.main_proc {
                            !matches!(proc.try_wait(), Ok(Some(_)))
                        } else {
                            false
                        }
                    };
                    if !still_running {
                        break;
                    }
                    std::thread::sleep(Duration::from_millis(250));
                }
            })
            .map_err(|e| {
                processes.lock().unwrap().shutdown();
                RuntimeError::new(
                    "sandbox",
                    format!("Failed to spawn gvx guard thread: {e}"),
                    "",
                )
            })?;

        rx.recv()
            .map_err(|e| {
                processes.lock().unwrap().shutdown();
                RuntimeError::new("sandbox", format!("gvx guard channel error: {e}"), "")
            })?
            .map_err(|e| {
                processes.lock().unwrap().shutdown();
                RuntimeError::new(
                    "sandbox",
                    format!("Failed to launch gvx sandbox: {e}"),
                    "Verify bin/websa-vm is executable and inspect the runtime logs below.",
                )
            })?;
    }

    #[cfg(not(target_os = "linux"))]
    {
        let mut vm_child = vm_cmd.spawn().map_err(|e| {
            processes.lock().unwrap().shutdown();
            RuntimeError::new(
                "sandbox",
                format!("Failed to launch gvx sandbox: {e}"),
                "On Apple Silicon macOS, verify Hypervisor.framework access and Gatekeeper permissions.",
            )
        })?;

        if let Some(out) = vm_child.stdout.take() {
            spawn_pipe_logger(out, "[vm] ", observer.clone());
        }
        if let Some(err) = vm_child.stderr.take() {
            spawn_pipe_logger(err, "[vm] ", observer.clone());
        }
        processes.lock().unwrap().main_proc = Some(vm_child);
    }

    let hint = if cfg!(target_os = "macos") {
        "Ensure macOS 13+ Apple Silicon Hypervisor.framework is available and quarantine attributes are cleared."
    } else {
        "Inspect the [vm] log output below for details."
    };

    wait_for_http_ready(
        port,
        t0,
        data_dir,
        recordings_dir,
        &processes,
        &cancelled,
        &observer,
        &mut state,
        hint,
    )
    .map(|mut ok| {
        ok.bundle_dir = bundle_dir;
        ok.backend = backend;
        ok.state_base = state_base;
        ok
    })
}
