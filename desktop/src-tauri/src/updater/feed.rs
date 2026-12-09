use crate::updater::target::TargetInfo;
use crate::updater::UpdaterSettings;
use semver::Version;
use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::time::Duration;

pub const DEFAULT_GITHUB_REPO: &str = "burgerwdev/harogic-websa-desktop";
pub const DEFAULT_MANIFEST_URL: &str =
    "https://github.com/burgerwdev/harogic-websa-desktop/releases/latest/download/latest.json";

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ReleaseInfo {
    pub version: String,
    pub tag: String,
    pub published_at: Option<String>,
    pub release_url: String,
    pub notes_en: String,
    pub notes_zh: Option<String>,
    pub prerelease: bool,
    pub asset_name: String,
    pub download_url: String,
    pub mirrors: Vec<String>,
    pub sha256: Option<String>,
    pub size: Option<u64>,
    pub source_kind: String,
}

#[derive(Debug, Clone)]
pub enum CheckOutcome {
    UpToDate { latest_version: String },
    UpdateAvailable(ReleaseInfo),
}

#[derive(Debug, Deserialize)]
#[serde(untagged)]
enum NotesField {
    Plain(String),
    Localized {
        #[serde(rename = "en")]
        en: Option<String>,
        #[serde(rename = "zh-CN", alias = "zh")]
        zh: Option<String>,
    },
}

#[derive(Debug, Deserialize)]
struct ManifestTarget {
    url: String,
    #[serde(default)]
    mirrors: Vec<String>,
    sha256: Option<String>,
    size: Option<u64>,
    filename: Option<String>,
}

#[derive(Debug, Deserialize)]
struct StaticManifest {
    version: String,
    tag: Option<String>,
    released_at: Option<String>,
    published_at: Option<String>,
    release_url: Option<String>,
    #[serde(default)]
    prerelease: bool,
    notes: Option<NotesField>,
    targets: HashMap<String, ManifestTarget>,
}

#[derive(Debug, Deserialize)]
struct GhAsset {
    name: String,
    browser_download_url: String,
    size: u64,
}

#[derive(Debug, Deserialize)]
struct GhRelease {
    tag_name: String,
    name: Option<String>,
    body: Option<String>,
    html_url: String,
    published_at: Option<String>,
    #[serde(default)]
    draft: bool,
    #[serde(default)]
    prerelease: bool,
    #[serde(default)]
    assets: Vec<GhAsset>,
}

pub fn parse_semver(raw: &str) -> Option<Version> {
    let trimmed = raw.trim().trim_start_matches(['v', 'V']);
    if let Ok(v) = Version::parse(trimmed) {
        return Some(v);
    }
    // Gracefully parse 2-part versions like "1.13" as "1.13.0"
    let parts: Vec<&str> = trimmed.split('.').collect();
    if parts.len() == 2 {
        return Version::parse(&format!("{}.{}.0", parts[0], parts[1])).ok();
    }
    None
}

pub fn is_newer_version(remote: &str, current: &str) -> bool {
    match (parse_semver(remote), parse_semver(current)) {
        (Some(r), Some(c)) => r > c,
        _ => remote.trim_start_matches(['v', 'V']) != current.trim_start_matches(['v', 'V']),
    }
}

pub fn build_http_client(timeout_secs: u64) -> Result<reqwest::blocking::Client, String> {
    let ua = format!("Harogic-WebSA/{}", env!("CARGO_PKG_VERSION"));
    let mut builder = reqwest::blocking::Client::builder()
        .user_agent(ua)
        .connect_timeout(Duration::from_secs(10));
    if timeout_secs > 0 {
        builder = builder.timeout(Duration::from_secs(timeout_secs));
    }
    builder
        .build()
        .map_err(|e| format!("Failed initializing HTTP client: {e}"))
}

fn extract_sha256_text(text: &str) -> Option<String> {
    let token = text.split_whitespace().next()?;
    if token.len() == 64 && token.chars().all(|c| c.is_ascii_hexdigit()) {
        Some(token.to_ascii_lowercase())
    } else {
        None
    }
}

fn release_from_manifest(
    manifest: StaticManifest,
    target: &TargetInfo,
) -> Result<ReleaseInfo, String> {
    let entry = manifest
        .targets
        .get(&target.target_key)
        .or_else(|| {
            // Secondary lookup by asset filename
            manifest.targets.values().find(|t| {
                t.filename.as_deref() == Some(target.asset_filename.as_str())
                    || t.url.ends_with(&format!("/{}", target.asset_filename))
            })
        })
        .ok_or_else(|| {
            format!(
                "Update manifest v{} does not contain a package for this platform ({}).",
                manifest.version, target.target_key
            )
        })?;

    let clean_ver = manifest
        .version
        .trim()
        .trim_start_matches(['v', 'V'])
        .to_string();
    let tag = manifest
        .tag
        .unwrap_or_else(|| format!("v{clean_ver}"));
    let release_url = manifest.release_url.unwrap_or_else(|| {
        format!("https://github.com/{DEFAULT_GITHUB_REPO}/releases/tag/{tag}")
    });

    let (notes_en, notes_zh) = match manifest.notes {
        Some(NotesField::Plain(s)) => (s, None),
        Some(NotesField::Localized { en, zh }) => {
            let en_text = en
                .or_else(|| zh.clone())
                .unwrap_or_default();
            (en_text, zh)
        }
        None => (String::new(), None),
    };

    let asset_name = entry
        .filename
        .clone()
        .filter(|s| !s.is_empty())
        .or_else(|| {
            entry
                .url
                .rsplit('/')
                .next()
                .map(|s| s.split('?').next().unwrap_or(s).to_string())
        })
        .unwrap_or_else(|| target.asset_filename.clone());

    Ok(ReleaseInfo {
        version: clean_ver,
        tag,
        published_at: manifest.released_at.or(manifest.published_at),
        release_url,
        notes_en,
        notes_zh,
        prerelease: manifest.prerelease,
        asset_name,
        download_url: entry.url.clone(),
        mirrors: entry.mirrors.clone(),
        sha256: entry
            .sha256
            .as_deref()
            .and_then(extract_sha256_text),
        size: entry.size,
        source_kind: "manifest".into(),
    })
}

fn release_from_github(
    client: &reqwest::blocking::Client,
    gh: GhRelease,
    target: &TargetInfo,
) -> Result<ReleaseInfo, String> {
    let asset = gh
        .assets
        .iter()
        .find(|a| a.name == target.asset_filename)
        .ok_or_else(|| {
            format!(
                "GitHub release {} does not contain asset {}",
                gh.tag_name, target.asset_filename
            )
        })?;

    // Best-effort fetch of matching .sha256 sidecar file published alongside the asset
    let sha_name = format!("{}.sha256", asset.name);
    let sha256 = gh
        .assets
        .iter()
        .find(|a| a.name == sha_name)
        .and_then(|sha_asset| {
            client
                .get(&sha_asset.browser_download_url)
                .send()
                .ok()
                .filter(|r| r.status().is_success())
                .and_then(|r| r.text().ok())
                .and_then(|t| extract_sha256_text(&t))
        });

    let clean_ver = gh
        .tag_name
        .trim()
        .trim_start_matches(['v', 'V'])
        .to_string();
    let notes = gh
        .body
        .unwrap_or_default()
        .trim()
        .to_string();
    let notes_en = if notes.is_empty() {
        gh.name.unwrap_or_else(|| format!("Release {}", gh.tag_name))
    } else {
        notes
    };

    Ok(ReleaseInfo {
        version: clean_ver,
        tag: gh.tag_name,
        published_at: gh.published_at,
        release_url: gh.html_url,
        notes_en,
        notes_zh: None,
        prerelease: gh.prerelease,
        asset_name: asset.name.clone(),
        download_url: asset.browser_download_url.clone(),
        mirrors: Vec::new(),
        sha256,
        size: Some(asset.size),
        source_kind: "github-release".into(),
    })
}

fn fetch_from_custom_url(
    client: &reqwest::blocking::Client,
    url: &str,
    target: &TargetInfo,
    include_prereleases: bool,
) -> Result<ReleaseInfo, String> {
    let resp = client
        .get(url)
        .header("Accept", "application/json")
        .send()
        .map_err(|e| format!("Failed connecting to update server: {e}"))?;
    let status = resp.status();
    if !status.is_success() {
        return Err(format!("Update server returned HTTP {}", status.as_u16()));
    }
    let body = resp
        .text()
        .map_err(|e| format!("Failed reading update feed response: {e}"))?;

    // Try static manifest first
    if let Ok(manifest) = serde_json::from_str::<StaticManifest>(&body) {
        return release_from_manifest(manifest, target);
    }
    // Try single GitHub release JSON
    if let Ok(gh) = serde_json::from_str::<GhRelease>(&body) {
        return release_from_github(client, gh, target);
    }
    // Try GitHub releases list JSON
    if let Ok(list) = serde_json::from_str::<Vec<GhRelease>>(&body) {
        return pick_best_github_release(client, list, target, include_prereleases);
    }

    Err("Unrecognized update feed format (expected latest.json manifest or GitHub Releases API JSON).".into())
}

fn pick_best_github_release(
    client: &reqwest::blocking::Client,
    releases: Vec<GhRelease>,
    target: &TargetInfo,
    include_prereleases: bool,
) -> Result<ReleaseInfo, String> {
    let mut best: Option<(Version, GhRelease)> = None;
    for rel in releases {
        if rel.draft {
            continue;
        }
        if rel.prerelease && !include_prereleases {
            continue;
        }
        if !rel.assets.iter().any(|a| a.name == target.asset_filename) {
            continue;
        }
        let Some(ver) = parse_semver(&rel.tag_name) else {
            continue;
        };
        let is_better = best
            .as_ref()
            .map(|(best_ver, _)| ver > *best_ver)
            .unwrap_or(true);
        if is_better {
            best = Some((ver, rel));
        }
    }
    let (_, chosen) = best.ok_or_else(|| {
        format!(
            "No published release contains a package for {} ({}).",
            target.display_label, target.asset_filename
        )
    })?;
    release_from_github(client, chosen, target)
}

fn fetch_default_official(
    client: &reqwest::blocking::Client,
    target: &TargetInfo,
    include_prereleases: bool,
) -> Result<ReleaseInfo, String> {
    // 1. For stable releases, try static latest.json on GitHub Releases first (no API rate limit).
    if !include_prereleases {
        if let Ok(resp) = client
            .get(DEFAULT_MANIFEST_URL)
            .header("Accept", "application/json")
            .send()
        {
            if resp.status().is_success() {
                if let Ok(text) = resp.text() {
                    if let Ok(manifest) = serde_json::from_str::<StaticManifest>(&text) {
                        if let Ok(rel) = release_from_manifest(manifest, target) {
                            return Ok(rel);
                        }
                    }
                }
            }
        }

        // 2. Fallback to GitHub Releases API /releases/latest (works out-of-the-box with existing release assets).
        let api_url = format!("https://api.github.com/repos/{DEFAULT_GITHUB_REPO}/releases/latest");
        let resp = client
            .get(&api_url)
            .header("Accept", "application/vnd.github+json")
            .send()
            .map_err(|e| format!("Failed reaching GitHub Releases: {e}"))?;
        if resp.status().is_success() {
            let gh: GhRelease = resp
                .json()
                .map_err(|e| format!("Failed parsing GitHub release metadata: {e}"))?;
            return release_from_github(client, gh, target);
        }
        let code = resp.status().as_u16();
        return Err(format!("GitHub Releases returned HTTP {code}"));
    }

    // Pre-release opt-in: query recent releases list and pick the highest semver with a matching asset
    let api_url = format!("https://api.github.com/repos/{DEFAULT_GITHUB_REPO}/releases?per_page=10");
    let resp = client
        .get(&api_url)
        .header("Accept", "application/vnd.github+json")
        .send()
        .map_err(|e| format!("Failed reaching GitHub Releases: {e}"))?;
    if !resp.status().is_success() {
        return Err(format!(
            "GitHub Releases returned HTTP {}",
            resp.status().as_u16()
        ));
    }
    let list: Vec<GhRelease> = resp
        .json()
        .map_err(|e| format!("Failed parsing GitHub releases list: {e}"))?;
    pick_best_github_release(client, list, target, true)
}

pub fn check_latest_release(
    target: &TargetInfo,
    settings: &UpdaterSettings,
    current_version: &str,
) -> Result<CheckOutcome, String> {
    let client = build_http_client(20)?;

    let env_override = std::env::var("HAROGIC_UPDATE_URL")
        .ok()
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty());

    let custom_url = env_override.or_else(|| {
        let s = settings.custom_feed_url.trim();
        if s.is_empty() {
            None
        } else {
            Some(s.to_string())
        }
    });

    let release = match custom_url {
        Some(url) => fetch_from_custom_url(&client, &url, target, settings.include_prereleases)?,
        None => fetch_default_official(&client, target, settings.include_prereleases)?,
    };

    if is_newer_version(&release.version, current_version) {
        Ok(CheckOutcome::UpdateAvailable(release))
    } else {
        Ok(CheckOutcome::UpToDate {
            latest_version: release.version,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::updater::target::InstallFormat;

    fn sample_target() -> TargetInfo {
        TargetInfo {
            target_key: "linux-x86_64-native-appimage".into(),
            display_label: "Linux x86_64 · Native · AppImage".into(),
            os: "linux".into(),
            arch: "x86_64".into(),
            backend: "native".into(),
            format: InstallFormat::AppImage,
            asset_filename: "Harogic-WebSA-Linux-x86_64.AppImage".into(),
            install_path: Some("/tmp/Harogic-WebSA.AppImage".into()),
            can_self_replace: true,
            readonly_reason: None,
        }
    }

    #[test]
    fn semver_comparison_handles_prefixes_and_prereleases() {
        assert!(is_newer_version("1.12.36", "1.12.35"));
        assert!(is_newer_version("v1.13.0", "1.12.35"));
        assert!(!is_newer_version("1.12.35", "1.12.35"));
        assert!(!is_newer_version("1.12.34", "1.12.35"));
        assert!(is_newer_version("1.13.0-beta.1", "1.12.35"));
        assert!(is_newer_version("1.13.0", "1.13.0-beta.1"));
    }

    #[test]
    fn parses_static_manifest_with_localized_notes() {
        let json = r#"{
            "version": "1.13.0",
            "released_at": "2026-12-10T08:00:00Z",
            "notes": {
                "en": "Faster startup and improved RTA rendering.",
                "zh-CN": "更快的启动速度与更流畅的实时频谱渲染。"
            },
            "targets": {
                "linux-x86_64-native-appimage": {
                    "url": "https://example.com/Harogic-WebSA-Linux-x86_64.AppImage",
                    "sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
                    "size": 61209080
                }
            }
        }"#;
        let manifest: StaticManifest = serde_json::from_str(json).unwrap();
        let rel = release_from_manifest(manifest, &sample_target()).unwrap();
        assert_eq!(rel.version, "1.13.0");
        assert_eq!(rel.tag, "v1.13.0");
        assert_eq!(rel.notes_en, "Faster startup and improved RTA rendering.");
        assert_eq!(
            rel.notes_zh.as_deref(),
            Some("更快的启动速度与更流畅的实时频谱渲染。")
        );
        assert_eq!(rel.size, Some(61209080));
        assert_eq!(rel.asset_name, "Harogic-WebSA-Linux-x86_64.AppImage");
    }
}
