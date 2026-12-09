use crate::runtime::BackendKind;
use serde::{Deserialize, Serialize};
use std::fs;
use std::path::{Path, PathBuf};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "kebab-case")]
pub enum InstallFormat {
    AppImage,
    LinuxTar,
    MacOsApp,
    WindowsZip,
}

impl InstallFormat {
    pub fn as_str(self) -> &'static str {
        match self {
            InstallFormat::AppImage => "appimage",
            InstallFormat::LinuxTar => "tar",
            InstallFormat::MacOsApp => "app",
            InstallFormat::WindowsZip => "zip",
        }
    }

    pub fn relay_kind(self) -> &'static str {
        match self {
            InstallFormat::AppImage => "appimage",
            InstallFormat::LinuxTar => "linux-tar",
            InstallFormat::MacOsApp => "macos-app",
            InstallFormat::WindowsZip => "windows-zip",
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct BundleMeta {
    pub version: Option<String>,
    pub target: Option<String>,
    pub os: Option<String>,
    pub arch: Option<String>,
    pub backend: Option<String>,
    pub format: Option<String>,
    pub asset_filename: Option<String>,
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct TargetInfo {
    pub target_key: String,
    pub display_label: String,
    pub os: String,
    pub arch: String,
    pub backend: String,
    pub format: InstallFormat,
    pub asset_filename: String,
    pub install_path: Option<String>,
    pub can_self_replace: bool,
    pub readonly_reason: Option<String>,
}

pub fn read_bundle_meta(bundle_dir: &Path) -> Option<BundleMeta> {
    let p = bundle_dir.join("bundle-meta.json");
    let raw = fs::read_to_string(p).ok()?;
    serde_json::from_str(&raw).ok()
}

fn canonical_os() -> &'static str {
    if cfg!(target_os = "macos") {
        "darwin"
    } else if cfg!(target_os = "windows") {
        "windows"
    } else {
        "linux"
    }
}

fn canonical_arch() -> &'static str {
    if cfg!(target_os = "linux") {
        match std::env::consts::ARCH {
            "aarch64" => "arm64",
            "x86_64" => "x86_64",
            other => other,
        }
    } else {
        match std::env::consts::ARCH {
            "aarch64" => "arm64",
            "x86_64" => "amd64",
            other => other,
        }
    }
}

pub fn canonical_asset_filename(os: &str, arch: &str, backend: &str, format: InstallFormat) -> String {
    match (os, arch, backend, format) {
        ("darwin", a, _, InstallFormat::MacOsApp) => format!("Harogic-WebSA-macOS-{a}.zip"),
        ("windows", a, _, InstallFormat::WindowsZip) => format!("Harogic-WebSA-Windows-{a}.zip"),
        ("linux", a, "vm", InstallFormat::AppImage) => format!("Harogic-WebSA-Linux-{a}-vm.AppImage"),
        ("linux", a, "vm", InstallFormat::LinuxTar) => format!("Harogic-WebSA-Linux-{a}-vm.tar.zst"),
        ("linux", a, _, InstallFormat::AppImage) => format!("Harogic-WebSA-Linux-{a}.AppImage"),
        ("linux", a, _, InstallFormat::LinuxTar) => format!("Harogic-WebSA-Linux-{a}.tar.zst"),
        _ => format!("Harogic-WebSA-{os}-{arch}.zip"),
    }
}

fn display_label_for(os: &str, arch: &str, backend: &str, format: InstallFormat) -> String {
    match (os, arch, backend, format) {
        ("darwin", "arm64", _, _) => "macOS Apple Silicon · App".into(),
        ("darwin", a, _, _) => format!("macOS {a} · App"),
        ("windows", "amd64", "vm", _) => "Windows x64 · WHPX Portable".into(),
        ("windows", "arm64", "vm", _) => "Windows ARM64 · WHPX Portable".into(),
        ("windows", a, _, _) => format!("Windows {a} · Portable"),
        ("linux", a, "vm", InstallFormat::AppImage) => format!("Linux {a} · VM · AppImage"),
        ("linux", a, "vm", InstallFormat::LinuxTar) => format!("Linux {a} · VM · Portable"),
        ("linux", a, _, InstallFormat::AppImage) => format!("Linux {a} · Native · AppImage"),
        ("linux", a, _, InstallFormat::LinuxTar) => format!("Linux {a} · Native · Portable"),
        _ => format!("{os} {arch}"),
    }
}

fn is_dir_writable(dir: &Path) -> bool {
    if !dir.is_dir() {
        return false;
    }
    let probe = dir.join(format!(".harogic-update-probe-{}", std::process::id()));
    match fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&probe)
    {
        Ok(_) => {
            let _ = fs::remove_file(&probe);
            true
        }
        Err(_) => false,
    }
}

fn looks_like_dev_build(exe: &Path) -> bool {
    let s = exe.to_string_lossy();
    (s.contains("/target/debug/")
        || s.contains("/target/release/")
        || s.contains("\\target\\debug\\")
        || s.contains("\\target\\release\\"))
        && std::env::var_os("HAROGIC_UPDATE_ALLOW_DEV").is_none()
}

fn find_macos_app_root(exe: &Path) -> Option<PathBuf> {
    for anc in exe.ancestors() {
        if anc
            .extension()
            .and_then(|e| e.to_str())
            .map(|e| e.eq_ignore_ascii_case("app"))
            .unwrap_or(false)
        {
            return Some(anc.to_path_buf());
        }
    }
    None
}

pub fn detect_target(bundle_dir: Option<&Path>, backend: Option<BackendKind>) -> TargetInfo {
    let meta = bundle_dir.and_then(read_bundle_meta);
    let os = meta
        .as_ref()
        .and_then(|m| m.os.clone())
        .unwrap_or_else(|| canonical_os().to_string());
    let arch = meta
        .as_ref()
        .and_then(|m| m.arch.clone())
        .unwrap_or_else(|| canonical_arch().to_string());

    let backend_str = backend
        .map(|b| b.mode_tag().to_string())
        .or_else(|| meta.as_ref().and_then(|m| m.backend.clone()))
        .unwrap_or_else(|| {
            if cfg!(target_os = "macos") || cfg!(target_os = "windows") {
                "vm".to_string()
            } else {
                "native".to_string()
            }
        });

    let appimage_env = std::env::var_os("APPIMAGE")
        .filter(|v| !v.is_empty())
        .map(PathBuf::from);

    let format = if cfg!(target_os = "macos") {
        InstallFormat::MacOsApp
    } else if cfg!(target_os = "windows") {
        InstallFormat::WindowsZip
    } else if appimage_env.is_some() {
        InstallFormat::AppImage
    } else if let Some(fmt) = meta.as_ref().and_then(|m| m.format.as_deref()) {
        if fmt.eq_ignore_ascii_case("appimage") {
            InstallFormat::AppImage
        } else {
            InstallFormat::LinuxTar
        }
    } else {
        InstallFormat::LinuxTar
    };

    let target_key = format!("{os}-{arch}-{backend_str}-{}", format.as_str());
    let asset_filename = meta
        .as_ref()
        .and_then(|m| m.asset_filename.clone())
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| canonical_asset_filename(&os, &arch, &backend_str, format));
    let display_label = display_label_for(&os, &arch, &backend_str, format);

    let (install_path, can_self_replace, readonly_reason) = resolve_install_location(format, appimage_env);

    TargetInfo {
        target_key,
        display_label,
        os,
        arch,
        backend: backend_str,
        format,
        asset_filename,
        install_path: install_path.map(|p| p.to_string_lossy().into_owned()),
        can_self_replace,
        readonly_reason,
    }
}

fn resolve_install_location(
    format: InstallFormat,
    appimage_env: Option<PathBuf>,
) -> (Option<PathBuf>, bool, Option<String>) {
    let exe = std::env::current_exe()
        .ok()
        .map(|p| fs::canonicalize(&p).unwrap_or(p));

    if let Some(ref e) = exe {
        if looks_like_dev_build(e) {
            return (
                None,
                false,
                Some("Running from a development build directory. Download will save the package for manual inspection.".into()),
            );
        }
    }

    match format {
        InstallFormat::AppImage => {
            let Some(path) = appimage_env else {
                return (
                    None,
                    false,
                    Some("APPIMAGE path is unavailable; install manually after download.".into()),
                );
            };
            let parent_writable = path.parent().map(is_dir_writable).unwrap_or(false);
            if !parent_writable {
                return (
                    Some(path),
                    false,
                    Some("The AppImage directory is read-only. You can still download the update and replace it manually.".into()),
                );
            }
            (Some(path), true, None)
        }
        InstallFormat::MacOsApp => {
            let Some(app_root) = exe.as_deref().and_then(find_macos_app_root) else {
                return (
                    None,
                    false,
                    Some("Not running from a macOS .app bundle; open the downloaded archive to install manually.".into()),
                );
            };
            let path_str = app_root.to_string_lossy();
            if path_str.contains("/AppTranslocation/") || path_str.starts_with("/Volumes/") {
                return (
                    Some(app_root),
                    false,
                    Some("App is running from a read-only macOS quarantine/DMG location. Move Harogic WebSA.app to /Applications to enable in-place auto-updates.".into()),
                );
            }
            let parent_writable = app_root.parent().map(is_dir_writable).unwrap_or(false);
            if !parent_writable {
                return (
                    Some(app_root),
                    false,
                    Some("Current application folder requires administrator permission. Download the update and drag Harogic WebSA.app to replace.".into()),
                );
            }
            (Some(app_root), true, None)
        }
        InstallFormat::LinuxTar | InstallFormat::WindowsZip => {
            let Some(dir) = exe.as_deref().and_then(|p| p.parent()).map(Path::to_path_buf) else {
                return (
                    None,
                    false,
                    Some("Unable to locate current installation directory.".into()),
                );
            };
            if !is_dir_writable(&dir) {
                return (
                    Some(dir),
                    false,
                    Some("Current installation directory is read-only. Download the update and extract it manually.".into()),
                );
            }
            (Some(dir), true, None)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn canonical_filenames_match_dist_layout() {
        assert_eq!(
            canonical_asset_filename("darwin", "arm64", "vm", InstallFormat::MacOsApp),
            "Harogic-WebSA-macOS-arm64.zip"
        );
        assert_eq!(
            canonical_asset_filename("windows", "amd64", "vm", InstallFormat::WindowsZip),
            "Harogic-WebSA-Windows-amd64.zip"
        );
        assert_eq!(
            canonical_asset_filename("linux", "x86_64", "native", InstallFormat::AppImage),
            "Harogic-WebSA-Linux-x86_64.AppImage"
        );
        assert_eq!(
            canonical_asset_filename("linux", "x86_64", "native", InstallFormat::LinuxTar),
            "Harogic-WebSA-Linux-x86_64.tar.zst"
        );
        assert_eq!(
            canonical_asset_filename("linux", "arm64", "vm", InstallFormat::AppImage),
            "Harogic-WebSA-Linux-arm64-vm.AppImage"
        );
        assert_eq!(
            canonical_asset_filename("linux", "arm64", "vm", InstallFormat::LinuxTar),
            "Harogic-WebSA-Linux-arm64-vm.tar.zst"
        );
    }
}
