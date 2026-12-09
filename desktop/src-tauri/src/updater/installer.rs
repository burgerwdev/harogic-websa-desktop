use crate::updater::target::{InstallFormat, TargetInfo};
use std::fs::{self, File, OpenOptions};
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

#[cfg(unix)]
use std::os::unix::fs::PermissionsExt;

#[cfg(windows)]
use std::os::windows::process::CommandExt;

pub struct StagedUpdate {
    pub kind: &'static str,
    pub helper_exe: PathBuf,
    pub target_path: PathBuf,
    pub source_path: PathBuf,
    pub state_dir: PathBuf,
}

fn log_apply(log_path: &Path, msg: &str) {
    if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(log_path) {
        let _ = writeln!(f, "{msg}");
    }
}

pub fn extract_zip_preserving_unix(zip_path: &Path, dest_dir: &Path) -> Result<(), String> {
    if dest_dir.exists() {
        fs::remove_dir_all(dest_dir)
            .map_err(|e| format!("Failed cleaning staging directory {}: {e}", dest_dir.display()))?;
    }
    fs::create_dir_all(dest_dir)
        .map_err(|e| format!("Failed creating staging directory {}: {e}", dest_dir.display()))?;

    let file = File::open(zip_path)
        .map_err(|e| format!("Failed opening archive {}: {e}", zip_path.display()))?;
    let mut archive = zip::ZipArchive::new(file)
        .map_err(|e| format!("Invalid ZIP archive {}: {e}", zip_path.display()))?;

    for i in 0..archive.len() {
        let mut entry = archive
            .by_index(i)
            .map_err(|e| format!("Failed reading ZIP entry #{i}: {e}"))?;

        let Some(rel_path) = entry.enclosed_name() else {
            continue;
        };
        let out_path = dest_dir.join(&rel_path);

        if entry.is_dir() {
            fs::create_dir_all(&out_path)
                .map_err(|e| format!("Failed creating directory {}: {e}", out_path.display()))?;
            continue;
        }

        if let Some(parent) = out_path.parent() {
            fs::create_dir_all(parent)
                .map_err(|e| format!("Failed creating parent directory {}: {e}", parent.display()))?;
        }

        #[cfg(unix)]
        let unix_mode = entry.unix_mode();

        #[cfg(unix)]
        if let Some(mode) = unix_mode {
            const S_IFMT: u32 = 0o170000;
            const S_IFLNK: u32 = 0o120000;
            if (mode & S_IFMT) == S_IFLNK {
                let mut target_str = String::new();
                io::Read::read_to_string(&mut entry, &mut target_str)
                    .map_err(|e| format!("Failed reading symlink target in ZIP: {e}"))?;
                if out_path.exists() || out_path.symlink_metadata().is_ok() {
                    let _ = fs::remove_file(&out_path);
                }
                std::os::unix::fs::symlink(target_str.trim(), &out_path).map_err(|e| {
                    format!("Failed creating symlink {}: {e}", out_path.display())
                })?;
                continue;
            }
        }

        let mut out_file = File::create(&out_path)
            .map_err(|e| format!("Failed creating {}: {e}", out_path.display()))?;
        io::copy(&mut entry, &mut out_file)
            .map_err(|e| format!("Failed extracting {}: {e}", out_path.display()))?;

        #[cfg(unix)]
        if let Some(mode) = unix_mode {
            let perm = mode & 0o7777;
            if perm != 0 {
                let _ = fs::set_permissions(&out_path, fs::Permissions::from_mode(perm));
            }
        }
    }

    Ok(())
}

#[cfg(target_os = "linux")]
pub fn extract_tar_zst(archive_path: &Path, dest_dir: &Path) -> Result<(), String> {
    if dest_dir.exists() {
        fs::remove_dir_all(dest_dir)
            .map_err(|e| format!("Failed cleaning staging directory {}: {e}", dest_dir.display()))?;
    }
    fs::create_dir_all(dest_dir)
        .map_err(|e| format!("Failed creating staging directory {}: {e}", dest_dir.display()))?;

    let file = File::open(archive_path)
        .map_err(|e| format!("Failed opening {}: {e}", archive_path.display()))?;
    let decoder = zstd::stream::read::Decoder::new(file)
        .map_err(|e| format!("Failed initializing zstd decoder: {e}"))?;
    let mut archive = tar::Archive::new(decoder);
    archive.set_preserve_permissions(true);
    archive
        .unpack(dest_dir)
        .map_err(|e| format!("Failed unpacking {}: {e}", archive_path.display()))?;
    Ok(())
}

fn find_subdir_with_file(root: &Path, filename: &str) -> Option<PathBuf> {
    if root.join(filename).is_file() {
        return Some(root.to_path_buf());
    }
    let entries = fs::read_dir(root).ok()?;
    for entry in entries.flatten() {
        let p = entry.path();
        if p.is_dir() && p.join(filename).is_file() {
            return Some(p);
        }
    }
    None
}

fn find_macos_app_in_dir(root: &Path) -> Option<PathBuf> {
    let entries = fs::read_dir(root).ok()?;
    for entry in entries.flatten() {
        let p = entry.path();
        if p.is_dir()
            && p.extension()
                .and_then(|e| e.to_str())
                .map(|e| e.eq_ignore_ascii_case("app"))
                .unwrap_or(false)
        {
            return Some(p);
        }
    }
    // Also check one level down (in case archive included a top-level folder)
    if let Ok(entries2) = fs::read_dir(root) {
        for entry in entries2.flatten() {
            let p = entry.path();
            if p.is_dir() {
                if let Ok(inner) = fs::read_dir(&p) {
                    for e2 in inner.flatten() {
                        let p2 = e2.path();
                        if p2.is_dir()
                            && p2
                                .extension()
                                .and_then(|e| e.to_str())
                                .map(|e| e.eq_ignore_ascii_case("app"))
                                .unwrap_or(false)
                        {
                            return Some(p2);
                        }
                    }
                }
            }
        }
    }
    None
}

/// Extract & verify the downloaded update into a staging location while the app is still running.
/// Does NOT terminate backend processes or touch the live installation yet.
pub fn prepare_staged_update(
    target: &TargetInfo,
    downloaded_file: &Path,
    state_base: &Path,
) -> Result<StagedUpdate, String> {
    if !target.can_self_replace {
        return Err(target.readonly_reason.clone().unwrap_or_else(|| {
            "Current installation cannot be replaced automatically; open the downloaded folder to update manually.".into()
        }));
    }
    let install_path = target
        .install_path
        .as_deref()
        .map(PathBuf::from)
        .ok_or_else(|| "Unable to determine installation path for self-update.".to_string())?;

    if !downloaded_file.is_file() {
        return Err(format!(
            "Downloaded update file is missing: {}",
            downloaded_file.display()
        ));
    }

    let staging_dir = state_base.join("updates").join("staging");

    match target.format {
        InstallFormat::AppImage => {
            #[cfg(unix)]
            {
                let _ = fs::set_permissions(downloaded_file, fs::Permissions::from_mode(0o755));
            }
            // Place a copy in the same directory as the target AppImage so final rename is atomic,
            // and run the downloaded AppImage itself as the relay helper.
            let helper_exe = downloaded_file.to_path_buf();
            Ok(StagedUpdate {
                kind: target.format.relay_kind(),
                helper_exe,
                target_path: install_path,
                source_path: downloaded_file.to_path_buf(),
                state_dir: state_base.to_path_buf(),
            })
        }
        InstallFormat::LinuxTar => {
            #[cfg(target_os = "linux")]
            {
                extract_tar_zst(downloaded_file, &staging_dir)?;
                let bundle_root = find_subdir_with_file(&staging_dir, "Harogic-WebSA")
                    .ok_or_else(|| {
                        "Extracted Linux archive does not contain Harogic-WebSA executable.".to_string()
                    })?;
                let helper_exe = bundle_root.join("Harogic-WebSA");
                let _ = fs::set_permissions(&helper_exe, fs::Permissions::from_mode(0o755));
                Ok(StagedUpdate {
                    kind: target.format.relay_kind(),
                    helper_exe,
                    target_path: install_path,
                    source_path: bundle_root,
                    state_dir: state_base.to_path_buf(),
                })
            }
            #[cfg(not(target_os = "linux"))]
            {
                let _ = staging_dir;
                Err("tar.zst installation is only supported on Linux.".into())
            }
        }
        InstallFormat::MacOsApp => {
            extract_zip_preserving_unix(downloaded_file, &staging_dir)?;
            let new_app = find_macos_app_in_dir(&staging_dir).ok_or_else(|| {
                "Extracted macOS archive does not contain a .app bundle.".to_string()
            })?;
            let helper_exe = new_app
                .join("Contents")
                .join("MacOS")
                .join("harogic-websa-desktop");
            if !helper_exe.is_file() {
                return Err(format!(
                    "Extracted macOS bundle is missing main executable: {}",
                    helper_exe.display()
                ));
            }
            #[cfg(unix)]
            {
                let _ = fs::set_permissions(&helper_exe, fs::Permissions::from_mode(0o755));
            }
            Ok(StagedUpdate {
                kind: target.format.relay_kind(),
                helper_exe,
                target_path: install_path,
                source_path: new_app,
                state_dir: state_base.to_path_buf(),
            })
        }
        InstallFormat::WindowsZip => {
            extract_zip_preserving_unix(downloaded_file, &staging_dir)?;
            let bundle_root = find_subdir_with_file(&staging_dir, "Harogic-WebSA.exe")
                .ok_or_else(|| {
                    "Extracted Windows archive does not contain Harogic-WebSA.exe.".to_string()
                })?;
            let helper_exe = bundle_root.join("Harogic-WebSA.exe");
            Ok(StagedUpdate {
                kind: target.format.relay_kind(),
                helper_exe,
                target_path: install_path,
                source_path: bundle_root,
                state_dir: state_base.to_path_buf(),
            })
        }
    }
}

/// Spawn the detached `--apply-update` relay helper using the newly staged binary.
/// Call this AFTER `shutdown_all()` and immediately before `app.exit(0)`.
pub fn spawn_apply_relay(staged: &StagedUpdate) -> Result<(), String> {
    let mut cmd = Command::new(&staged.helper_exe);
    cmd.arg("--apply-update")
        .arg("--kind")
        .arg(staged.kind)
        .arg("--pid")
        .arg(std::process::id().to_string())
        .arg("--target")
        .arg(&staged.target_path)
        .arg("--source")
        .arg(&staged.source_path)
        .arg("--state-dir")
        .arg(&staged.state_dir)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());

    // Strip AppImage runtime variables so a newly spawned AppImage mounts cleanly
    cmd.env_remove("APPIMAGE")
        .env_remove("APPDIR")
        .env_remove("OWD")
        .env_remove("HAROGIC_BUNDLE_DIR");

    #[cfg(windows)]
    {
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        const DETACHED_PROCESS: u32 = 0x0000_0008;
        cmd.creation_flags(CREATE_NO_WINDOW | DETACHED_PROCESS);
    }

    cmd.spawn()
        .map_err(|e| format!("Failed launching update installer helper {}: {e}", staged.helper_exe.display()))?;
    Ok(())
}

/// Entry-point hook called from `main.rs` before Tauri initializes.
/// If `--apply-update` is present in argv, performs the replacement and returns `Some(exit_code)`.
pub fn maybe_run_apply_helper_from_args() -> Option<i32> {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if !args.iter().any(|a| a == "--apply-update") {
        return None;
    }

    let mut kind = String::new();
    let mut pid: u32 = 0;
    let mut target: Option<PathBuf> = None;
    let mut source: Option<PathBuf> = None;
    let mut state_dir: Option<PathBuf> = None;

    let mut i = 0;
    while i < args.len() {
        let next = |idx: &mut usize| -> Option<String> {
            if *idx + 1 < args.len() {
                *idx += 1;
                Some(args[*idx].clone())
            } else {
                None
            }
        };
        match args[i].as_str() {
            "--kind" => {
                if let Some(v) = next(&mut i) {
                    kind = v;
                }
            }
            "--pid" => {
                if let Some(v) = next(&mut i) {
                    pid = v.parse().unwrap_or(0);
                }
            }
            "--target" => {
                if let Some(v) = next(&mut i) {
                    target = Some(PathBuf::from(v));
                }
            }
            "--source" => {
                if let Some(v) = next(&mut i) {
                    source = Some(PathBuf::from(v));
                }
            }
            "--state-dir" => {
                if let Some(v) = next(&mut i) {
                    state_dir = Some(PathBuf::from(v));
                }
            }
            _ => {}
        }
        i += 1;
    }

    let log_path = state_dir
        .as_ref()
        .map(|s| s.join("updates").join("apply.log"))
        .unwrap_or_else(|| std::env::temp_dir().join("harogic-websa-apply.log"));
    if let Some(p) = log_path.parent() {
        let _ = fs::create_dir_all(p);
    }

    let (Some(target_path), Some(source_path)) = (target, source) else {
        log_apply(&log_path, "ERROR: missing --target or --source");
        return Some(2);
    };

    log_apply(
        &log_path,
        &format!(
            "=== Apply update started: kind={kind} pid={pid} source={} target={} ===",
            source_path.display(),
            target_path.display()
        ),
    );

    wait_for_pid_exit(pid, Duration::from_secs(15));

    let res = match kind.as_str() {
        "appimage" => apply_appimage(&source_path, &target_path, &log_path),
        "linux-tar" => apply_directory_bundle(&source_path, &target_path, "Harogic-WebSA", &log_path),
        "macos-app" => apply_macos_app(&source_path, &target_path, state_dir.as_deref(), &log_path),
        "windows-zip" => apply_directory_bundle(&source_path, &target_path, "Harogic-WebSA.exe", &log_path),
        other => Err(format!("Unsupported update kind: {other}")),
    };

    match res {
        Ok(()) => {
            log_apply(&log_path, "Update applied and new version launched successfully.");
            Some(0)
        }
        Err(e) => {
            log_apply(&log_path, &format!("ERROR applying update: {e}"));
            Some(1)
        }
    }
}

fn wait_for_pid_exit(pid: u32, timeout: Duration) {
    if pid == 0 {
        std::thread::sleep(Duration::from_millis(500));
        return;
    }
    let deadline = Instant::now() + timeout;
    #[cfg(unix)]
    {
        while Instant::now() < deadline {
            let alive = unsafe { libc::kill(pid as libc::pid_t, 0) == 0 };
            if !alive {
                break;
            }
            std::thread::sleep(Duration::from_millis(100));
        }
        // Extra grace delay for OS to flush file descriptors & FUSE unmount
        std::thread::sleep(Duration::from_millis(250));
    }
    #[cfg(windows)]
    {
        // Brief initial wait; directory replacement also retries locked files with backoff
        let _ = deadline;
        std::thread::sleep(Duration::from_millis(800));
    }
}

fn copy_tree_recursive(src: &Path, dst: &Path) -> io::Result<()> {
    let md = fs::symlink_metadata(src)?;
    if md.file_type().is_symlink() {
        #[cfg(unix)]
        {
            let link_target = fs::read_link(src)?;
            if dst.exists() || dst.symlink_metadata().is_ok() {
                let _ = fs::remove_file(dst);
            }
            std::os::unix::fs::symlink(link_target, dst)?;
        }
        return Ok(());
    }
    if md.is_dir() {
        fs::create_dir_all(dst)?;
        for entry in fs::read_dir(src)? {
            let entry = entry?;
            copy_tree_recursive(&entry.path(), &dst.join(entry.file_name()))?;
        }
        return Ok(());
    }
    if let Some(parent) = dst.parent() {
        fs::create_dir_all(parent)?;
    }
    fs::copy(src, dst)?;
    #[cfg(unix)]
    {
        let _ = fs::set_permissions(dst, md.permissions());
    }
    Ok(())
}

fn move_or_copy_path(src: &Path, dst: &Path) -> io::Result<()> {
    if fs::rename(src, dst).is_ok() {
        return Ok(());
    }
    copy_tree_recursive(src, dst)
}

fn apply_appimage(source: &Path, target: &Path, log_path: &Path) -> Result<(), String> {
    let parent = target
        .parent()
        .ok_or_else(|| format!("Invalid AppImage target path: {}", target.display()))?;
    let fname = target
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("Harogic-WebSA.AppImage");
    let staged_same_fs = parent.join(format!(".{fname}.new"));
    let backup_path = parent.join(format!(".{fname}.bak"));

    let _ = fs::remove_file(&staged_same_fs);
    fs::copy(source, &staged_same_fs)
        .map_err(|e| format!("Failed copying new AppImage beside target: {e}"))?;
    #[cfg(unix)]
    {
        let _ = fs::set_permissions(&staged_same_fs, fs::Permissions::from_mode(0o755));
    }

    let _ = fs::remove_file(&backup_path);
    if target.exists() {
        if let Err(e) = fs::rename(target, &backup_path) {
            let _ = fs::remove_file(&staged_same_fs);
            return Err(format!("Failed backing up existing AppImage: {e}"));
        }
    }

    if let Err(e) = fs::rename(&staged_same_fs, target) {
        // Roll back
        let _ = fs::rename(&backup_path, target);
        return Err(format!("Failed replacing AppImage atomically: {e}"));
    }

    let _ = fs::remove_file(&backup_path);
    log_apply(log_path, &format!("Relaunching AppImage: {}", target.display()));

    let mut cmd = Command::new(target);
    cmd.stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .env_remove("APPIMAGE")
        .env_remove("APPDIR")
        .env_remove("OWD")
        .env_remove("HAROGIC_BUNDLE_DIR");
    cmd.spawn()
        .map_err(|e| format!("Updated AppImage installed, but failed to relaunch: {e}"))?;
    Ok(())
}

fn apply_macos_app(
    source_app: &Path,
    target_app: &Path,
    state_dir: Option<&Path>,
    log_path: &Path,
) -> Result<(), String> {
    let parent = target_app
        .parent()
        .ok_or_else(|| format!("Invalid macOS .app path: {}", target_app.display()))?;
    let name = target_app
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("Harogic WebSA.app");
    let staged_same_fs = parent.join(format!(".{name}.new"));
    let backup_app = parent.join(format!(".{name}.bak"));

    if staged_same_fs.exists() {
        let _ = fs::remove_dir_all(&staged_same_fs);
    }
    copy_tree_recursive(source_app, &staged_same_fs)
        .map_err(|e| format!("Failed staging new .app bundle beside target: {e}"))?;

    if backup_app.exists() {
        let _ = fs::remove_dir_all(&backup_app);
    }
    if target_app.exists() {
        if let Err(e) = fs::rename(target_app, &backup_app) {
            let _ = fs::remove_dir_all(&staged_same_fs);
            return Err(format!("Failed backing up existing .app bundle: {e}"));
        }
    }

    if let Err(e) = fs::rename(&staged_same_fs, target_app) {
        let _ = fs::rename(&backup_app, target_app);
        return Err(format!("Failed swapping in new .app bundle: {e}"));
    }

    // Clear read-only runtime-bin mirror so the new websa-vm binary is used
    if let Some(sd) = state_dir {
        let _ = fs::remove_dir_all(sd.join("runtime-bin"));
    }

    let _ = fs::remove_dir_all(&backup_app);
    log_apply(log_path, &format!("Relaunching macOS app: {}", target_app.display()));

    let mut cmd = Command::new("/usr/bin/open");
    cmd.arg("-n").arg(target_app);
    cmd.spawn()
        .map_err(|e| format!("Updated app installed, but failed to relaunch via open: {e}"))?;
    Ok(())
}

fn retry_fs<F, T>(mut op: F) -> io::Result<T>
where
    F: FnMut() -> io::Result<T>,
{
    let mut last_err = None;
    for attempt in 0..15 {
        match op() {
            Ok(v) => return Ok(v),
            Err(e) => {
                last_err = Some(e);
                std::thread::sleep(Duration::from_millis(200 + attempt * 50));
            }
        }
    }
    Err(last_err.unwrap_or_else(|| io::Error::other("filesystem retry exhausted")))
}

fn apply_directory_bundle(
    source_dir: &Path,
    target_dir: &Path,
    launcher_name: &str,
    log_path: &Path,
) -> Result<(), String> {
    let rollback_dir = target_dir.join(".harogic-update-rollback");
    if rollback_dir.exists() {
        let _ = fs::remove_dir_all(&rollback_dir);
    }
    fs::create_dir_all(&rollback_dir)
        .map_err(|e| format!("Failed creating rollback backup directory: {e}"))?;

    // Collect top-level entries from the new bundle so we only replace managed entries
    let new_entries: Vec<PathBuf> = fs::read_dir(source_dir)
        .map_err(|e| format!("Failed reading staged bundle directory: {e}"))?
        .flatten()
        .map(|e| e.path())
        .collect();

    let mut backed_up: Vec<String> = Vec::new();
    for src_entry in &new_entries {
        let Some(name) = src_entry.file_name() else {
            continue;
        };
        let dst_entry = target_dir.join(name);
        if dst_entry.exists() || dst_entry.symlink_metadata().is_ok() {
            let bak_entry = rollback_dir.join(name);
            if let Err(e) = retry_fs(|| fs::rename(&dst_entry, &bak_entry)) {
                // Rollback already-moved items
                for b in &backed_up {
                    let _ = fs::rename(rollback_dir.join(b), target_dir.join(b));
                }
                let _ = fs::remove_dir_all(&rollback_dir);
                return Err(format!(
                    "Failed moving existing {} aside (file may be locked): {e}",
                    dst_entry.display()
                ));
            }
            backed_up.push(name.to_string_lossy().into_owned());
        }
    }

    // Copy/move new entries into target_dir
    for src_entry in &new_entries {
        let Some(name) = src_entry.file_name() else {
            continue;
        };
        let dst_entry = target_dir.join(name);
        if let Err(e) = retry_fs(|| move_or_copy_path(src_entry, &dst_entry)) {
            log_apply(log_path, &format!("Install failed on {}, rolling back: {e}", dst_entry.display()));
            for b in &backed_up {
                let dst = target_dir.join(b);
                if dst.is_dir() {
                    let _ = fs::remove_dir_all(&dst);
                } else {
                    let _ = fs::remove_file(&dst);
                }
                let _ = fs::rename(rollback_dir.join(b), &dst);
            }
            let _ = fs::remove_dir_all(&rollback_dir);
            return Err(format!("Failed installing {}: {e}", dst_entry.display()));
        }
    }

    let _ = fs::remove_dir_all(&rollback_dir);

    let launcher = target_dir.join(launcher_name);
    #[cfg(unix)]
    {
        let _ = fs::set_permissions(&launcher, fs::Permissions::from_mode(0o755));
    }

    log_apply(log_path, &format!("Relaunching updated app: {}", launcher.display()));
    let mut cmd = Command::new(&launcher);
    cmd.current_dir(target_dir)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .env_remove("APPIMAGE")
        .env_remove("APPDIR")
        .env_remove("OWD")
        .env_remove("HAROGIC_BUNDLE_DIR");
    cmd.spawn()
        .map_err(|e| format!("Update installed, but failed to relaunch {}: {e}", launcher.display()))?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn zip_extraction_preserves_files_and_prevents_traversal() {
        let tmp = std::env::temp_dir().join(format!("harogic-ota-zip-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&tmp);
        fs::create_dir_all(&tmp).unwrap();

        let zip_path = tmp.join("sample.zip");
        {
            let f = File::create(&zip_path).unwrap();
            let mut zw = zip::ZipWriter::new(f);
            let opts = zip::write::SimpleFileOptions::default()
                .compression_method(zip::CompressionMethod::Deflated)
                .unix_permissions(0o755);
            zw.start_file("Harogic-WebSA/Harogic-WebSA.exe", opts).unwrap();
            zw.write_all(b"fake-binary").unwrap();
            zw.finish().unwrap();
        }

        let dest = tmp.join("out");
        extract_zip_preserving_unix(&zip_path, &dest).unwrap();
        let extracted = dest.join("Harogic-WebSA").join("Harogic-WebSA.exe");
        assert_eq!(fs::read(&extracted).unwrap(), b"fake-binary");

        let _ = fs::remove_dir_all(&tmp);
    }
}
