pub mod downloader;
pub mod feed;
pub mod installer;
pub mod target;

use crate::platform;
use crate::runtime::BackendKind;
use downloader::{DownloadOutcome, CTRL_CANCEL, CTRL_PAUSE, CTRL_RUN};
use feed::{CheckOutcome, ReleaseInfo};
use serde::{Deserialize, Serialize};
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU8, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{SystemTime, UNIX_EPOCH};
use target::TargetInfo;
use tauri::{AppHandle, Emitter};

pub const CURRENT_VERSION: &str = env!("CARGO_PKG_VERSION");

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct UpdaterSettings {
    #[serde(default = "default_true")]
    pub auto_check: bool,
    #[serde(default)]
    pub auto_download: bool,
    #[serde(default)]
    pub include_prereleases: bool,
    #[serde(default)]
    pub custom_feed_url: String,
    #[serde(default)]
    pub skipped_version: Option<String>,
    #[serde(default)]
    pub last_checked_at: Option<u64>,
}

fn default_true() -> bool {
    true
}

impl Default for UpdaterSettings {
    fn default() -> Self {
        Self {
            auto_check: true,
            auto_download: false,
            include_prereleases: false,
            custom_feed_url: String::new(),
            skipped_version: None,
            last_checked_at: None,
        }
    }
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct UpdaterSnapshot {
    pub status: String,
    pub current_version: String,
    pub target: TargetInfo,
    pub settings: UpdaterSettings,
    pub release: Option<ReleaseInfo>,
    pub downloaded_bytes: u64,
    pub total_bytes: Option<u64>,
    pub percent: f64,
    pub speed_bps: u64,
    pub eta_seconds: Option<u64>,
    pub resumed: bool,
    pub downloaded_path: Option<String>,
    pub error: Option<String>,
    pub message: Option<String>,
    pub active_tab: String,
    pub cache_bytes: u64,
}

struct UpdaterInner {
    state_base: PathBuf,
    snapshot: UpdaterSnapshot,
}

pub struct UpdaterManager {
    inner: Mutex<UpdaterInner>,
    checking: AtomicBool,
    downloading: AtomicBool,
    download_ctrl: Arc<AtomicU8>,
}

fn now_unix_secs() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

fn settings_file(state_base: &Path) -> PathBuf {
    state_base.join("updater-settings.json")
}

fn load_settings(state_base: &Path) -> UpdaterSettings {
    let p = settings_file(state_base);
    let Ok(raw) = fs::read_to_string(p) else {
        return UpdaterSettings::default();
    };
    serde_json::from_str(&raw).unwrap_or_default()
}

fn save_settings(state_base: &Path, settings: &UpdaterSettings) {
    let _ = fs::create_dir_all(state_base);
    if let Ok(raw) = serde_json::to_string_pretty(settings) {
        let _ = fs::write(settings_file(state_base), raw);
    }
}

impl UpdaterManager {
    pub fn new(state_base: PathBuf) -> Self {
        let settings = load_settings(&state_base);
        let target = target::detect_target(None, None);
        let cache_bytes = downloader::dir_size_bytes(&downloader::updates_root(&state_base));
        let snapshot = UpdaterSnapshot {
            status: "idle".into(),
            current_version: CURRENT_VERSION.into(),
            target,
            settings,
            release: None,
            downloaded_bytes: 0,
            total_bytes: None,
            percent: 0.0,
            speed_bps: 0,
            eta_seconds: None,
            resumed: false,
            downloaded_path: None,
            error: None,
            message: None,
            active_tab: "update".into(),
            cache_bytes,
        };
        Self {
            inner: Mutex::new(UpdaterInner {
                state_base,
                snapshot,
            }),
            checking: AtomicBool::new(false),
            downloading: AtomicBool::new(false),
            download_ctrl: Arc::new(AtomicU8::new(CTRL_RUN)),
        }
    }

    pub fn update_runtime_context(&self, bundle_dir: &Path, backend: BackendKind, state_base: PathBuf) {
        let mut guard = self.inner.lock().unwrap();
        if guard.state_base != state_base {
            guard.state_base = state_base.clone();
            guard.snapshot.settings = load_settings(&state_base);
        }
        guard.snapshot.target = target::detect_target(Some(bundle_dir), Some(backend));
        guard.snapshot.cache_bytes =
            downloader::dir_size_bytes(&downloader::updates_root(&guard.state_base));
    }

    pub fn snapshot(&self) -> UpdaterSnapshot {
        let mut guard = self.inner.lock().unwrap();
        guard.snapshot.cache_bytes =
            downloader::dir_size_bytes(&downloader::updates_root(&guard.state_base));
        guard.snapshot.clone()
    }

    pub fn set_active_tab(&self, app: &AppHandle, tab: &str) {
        let snap = {
            let mut guard = self.inner.lock().unwrap();
            guard.snapshot.active_tab = if tab == "settings" {
                "settings".into()
            } else {
                "update".into()
            };
            guard.snapshot.clone()
        };
        let _ = app.emit("updater-state-changed", &snap);
    }

    fn emit_snapshot(&self, app: &AppHandle, mutator: impl FnOnce(&mut UpdaterInner)) -> UpdaterSnapshot {
        let snap = {
            let mut guard = self.inner.lock().unwrap();
            mutator(&mut guard);
            guard.snapshot.cache_bytes =
                downloader::dir_size_bytes(&downloader::updates_root(&guard.state_base));
            guard.snapshot.clone()
        };
        let _ = app.emit("updater-state-changed", &snap);
        snap
    }

    pub fn update_settings(
        &self,
        app: &AppHandle,
        auto_check: bool,
        auto_download: bool,
        include_prereleases: bool,
        custom_feed_url: String,
    ) -> UpdaterSnapshot {
        self.emit_snapshot(app, |inner| {
            inner.snapshot.settings.auto_check = auto_check;
            inner.snapshot.settings.auto_download = auto_download;
            inner.snapshot.settings.include_prereleases = include_prereleases;
            inner.snapshot.settings.custom_feed_url = custom_feed_url.trim().to_string();
            save_settings(&inner.state_base, &inner.snapshot.settings);
        })
    }

    pub fn skip_current_release(&self, app: &AppHandle) -> UpdaterSnapshot {
        self.emit_snapshot(app, |inner| {
            if let Some(ref rel) = inner.snapshot.release {
                inner.snapshot.settings.skipped_version = Some(rel.version.clone());
                save_settings(&inner.state_base, &inner.snapshot.settings);
            }
            inner.snapshot.status = "up_to_date".into();
            inner.snapshot.message = Some("Version skipped".into());
        })
    }

    pub fn clear_skipped_version(&self, app: &AppHandle) -> UpdaterSnapshot {
        self.emit_snapshot(app, |inner| {
            inner.snapshot.settings.skipped_version = None;
            save_settings(&inner.state_base, &inner.snapshot.settings);
        })
    }

    pub fn clear_cache(&self, app: &AppHandle) -> Result<UpdaterSnapshot, String> {
        if self.downloading.load(Ordering::SeqCst) {
            return Err("Cannot clear cache while a download is in progress.".into());
        }
        let snap = self.emit_snapshot(app, |inner| {
            let dir = downloader::updates_root(&inner.state_base);
            let _ = fs::remove_dir_all(&dir);
            inner.snapshot.downloaded_bytes = 0;
            inner.snapshot.percent = 0.0;
            inner.snapshot.speed_bps = 0;
            inner.snapshot.eta_seconds = None;
            inner.snapshot.resumed = false;
            inner.snapshot.downloaded_path = None;
            if matches!(inner.snapshot.status.as_str(), "ready" | "paused") {
                inner.snapshot.status = if inner.snapshot.release.is_some() {
                    "available".into()
                } else {
                    "idle".into()
                };
            }
        });
        Ok(snap)
    }

    pub fn check_for_updates(
        self: &Arc<Self>,
        app: AppHandle,
        silent: bool,
        on_update_ready_to_notify: Option<Arc<dyn Fn(&AppHandle) + Send + Sync>>,
    ) {
        if self.checking.swap(true, Ordering::SeqCst) {
            return;
        }
        if self.downloading.load(Ordering::SeqCst) {
            self.checking.store(false, Ordering::SeqCst);
            return;
        }

        let (target, settings, state_base) = {
            let guard = self.inner.lock().unwrap();
            (
                guard.snapshot.target.clone(),
                guard.snapshot.settings.clone(),
                guard.state_base.clone(),
            )
        };

        if !silent {
            self.emit_snapshot(&app, |inner| {
                inner.snapshot.status = "checking".into();
                inner.snapshot.error = None;
                inner.snapshot.message = None;
            });
        }

        let mgr = self.clone();
        std::thread::spawn(move || {
            let outcome = feed::check_latest_release(&target, &settings, CURRENT_VERSION);
            let checked_at = now_unix_secs();

            match outcome {
                Ok(CheckOutcome::UpToDate { latest_version }) => {
                    mgr.emit_snapshot(&app, |inner| {
                        inner.snapshot.settings.last_checked_at = Some(checked_at);
                        save_settings(&inner.state_base, &inner.snapshot.settings);
                        if !silent || inner.snapshot.status == "checking" {
                            inner.snapshot.status = "up_to_date".into();
                            inner.snapshot.release = None;
                            inner.snapshot.error = None;
                            inner.snapshot.message = Some(format!("v{latest_version}"));
                        }
                    });
                }
                Ok(CheckOutcome::UpdateAvailable(release)) => {
                    let is_skipped = settings
                        .skipped_version
                        .as_deref()
                        .map(|s| s == release.version)
                        .unwrap_or(false);

                    // Inspect whether artifact is already fully downloaded or partially cached
                    let existing_ready = downloader::existing_verified_artifact(&state_base, &release);
                    let existing_part = if existing_ready.is_none() {
                        downloader::existing_partial_progress(&state_base, &release)
                    } else {
                        None
                    };

                    mgr.emit_snapshot(&app, |inner| {
                        inner.snapshot.settings.last_checked_at = Some(checked_at);
                        save_settings(&inner.state_base, &inner.snapshot.settings);
                        inner.snapshot.release = Some(release.clone());
                        inner.snapshot.error = None;
                        inner.snapshot.message = None;
                        inner.snapshot.speed_bps = 0;
                        inner.snapshot.eta_seconds = None;

                        if let Some((path, size)) = existing_ready.clone() {
                            inner.snapshot.status = "ready".into();
                            inner.snapshot.downloaded_bytes = size;
                            inner.snapshot.total_bytes = Some(size);
                            inner.snapshot.percent = 100.0;
                            inner.snapshot.downloaded_path =
                                Some(path.to_string_lossy().into_owned());
                        } else if let Some((got, tot)) = existing_part {
                            inner.snapshot.status = "paused".into();
                            inner.snapshot.downloaded_bytes = got;
                            inner.snapshot.total_bytes = tot;
                            inner.snapshot.percent = tot
                                .filter(|&t| t > 0)
                                .map(|t| ((got as f64) / (t as f64) * 100.0).min(99.9))
                                .unwrap_or(0.0);
                            inner.snapshot.downloaded_path = None;
                        } else {
                            inner.snapshot.status = "available".into();
                            inner.snapshot.downloaded_bytes = 0;
                            inner.snapshot.total_bytes = release.size;
                            inner.snapshot.percent = 0.0;
                            inner.snapshot.downloaded_path = None;
                        }
                    });

                    let should_notify = !silent || !is_skipped;
                    if silent && should_notify {
                        if settings.auto_download && existing_ready.is_none() {
                            // Silently auto-download in the background, then pop UI when ready
                            mgr.checking.store(false, Ordering::SeqCst);
                            mgr.start_download(app.clone(), on_update_ready_to_notify);
                            return;
                        } else if let Some(notify) = on_update_ready_to_notify {
                            notify(&app);
                        }
                    }
                }
                Err(err) => {
                    if !silent {
                        mgr.emit_snapshot(&app, |inner| {
                            inner.snapshot.status = "error".into();
                            inner.snapshot.error = Some(err);
                        });
                    }
                }
            }

            mgr.checking.store(false, Ordering::SeqCst);
        });
    }

    pub fn start_download(
        self: &Arc<Self>,
        app: AppHandle,
        on_completed_notify: Option<Arc<dyn Fn(&AppHandle) + Send + Sync>>,
    ) {
        if self.downloading.swap(true, Ordering::SeqCst) {
            return;
        }
        self.download_ctrl.store(CTRL_RUN, Ordering::SeqCst);

        let (release, state_base) = {
            let guard = self.inner.lock().unwrap();
            let Some(rel) = guard.snapshot.release.clone() else {
                self.downloading.store(false, Ordering::SeqCst);
                return;
            };
            (rel, guard.state_base.clone())
        };

        self.emit_snapshot(&app, |inner| {
            inner.snapshot.status = "downloading".into();
            inner.snapshot.error = None;
            inner.snapshot.message = None;
        });

        let mgr = self.clone();
        let ctrl = self.download_ctrl.clone();
        std::thread::spawn(move || {
            let mgr_prog = mgr.clone();
            let app_prog = app.clone();
            let mgr_ver = mgr.clone();
            let app_ver = app.clone();

            let result = downloader::download_release_resumable(
                &state_base,
                &release,
                ctrl,
                move |p| {
                    let pct = p
                        .total_bytes
                        .filter(|&t| t > 0)
                        .map(|t| ((p.downloaded_bytes as f64) / (t as f64) * 100.0).min(100.0))
                        .unwrap_or(0.0);
                    mgr_prog.emit_snapshot(&app_prog, |inner| {
                        inner.snapshot.status = "downloading".into();
                        inner.snapshot.downloaded_bytes = p.downloaded_bytes;
                        inner.snapshot.total_bytes = p.total_bytes;
                        inner.snapshot.percent = pct;
                        inner.snapshot.speed_bps = p.speed_bps;
                        inner.snapshot.eta_seconds = p.eta_seconds;
                        inner.snapshot.resumed = p.resumed;
                    });
                },
                move || {
                    mgr_ver.emit_snapshot(&app_ver, |inner| {
                        inner.snapshot.status = "verifying".into();
                        inner.snapshot.percent = 100.0;
                        inner.snapshot.speed_bps = 0;
                        inner.snapshot.eta_seconds = Some(0);
                    });
                },
            );

            match result {
                Ok(DownloadOutcome::Completed {
                    path,
                    total_bytes,
                    ..
                }) => {
                    mgr.emit_snapshot(&app, |inner| {
                        inner.snapshot.status = "ready".into();
                        inner.snapshot.downloaded_bytes = total_bytes;
                        inner.snapshot.total_bytes = Some(total_bytes);
                        inner.snapshot.percent = 100.0;
                        inner.snapshot.speed_bps = 0;
                        inner.snapshot.eta_seconds = Some(0);
                        inner.snapshot.downloaded_path = Some(path.to_string_lossy().into_owned());
                        inner.snapshot.error = None;
                    });
                    if let Some(notify) = on_completed_notify {
                        notify(&app);
                    }
                }
                Ok(DownloadOutcome::Paused {
                    downloaded_bytes,
                    total_bytes,
                }) => {
                    let pct = total_bytes
                        .filter(|&t| t > 0)
                        .map(|t| ((downloaded_bytes as f64) / (t as f64) * 100.0).min(99.9))
                        .unwrap_or(0.0);
                    mgr.emit_snapshot(&app, |inner| {
                        inner.snapshot.status = "paused".into();
                        inner.snapshot.downloaded_bytes = downloaded_bytes;
                        inner.snapshot.total_bytes = total_bytes;
                        inner.snapshot.percent = pct;
                        inner.snapshot.speed_bps = 0;
                        inner.snapshot.eta_seconds = None;
                    });
                }
                Ok(DownloadOutcome::Cancelled) => {
                    mgr.emit_snapshot(&app, |inner| {
                        inner.snapshot.status = "available".into();
                        inner.snapshot.downloaded_bytes = 0;
                        inner.snapshot.percent = 0.0;
                        inner.snapshot.speed_bps = 0;
                        inner.snapshot.eta_seconds = None;
                        inner.snapshot.resumed = false;
                        inner.snapshot.downloaded_path = None;
                    });
                }
                Err(err) => {
                    // Preserve partial download state so clicking Retry/Resume continues from offset
                    let partial = downloader::existing_partial_progress(&state_base, &release);
                    mgr.emit_snapshot(&app, |inner| {
                        inner.snapshot.status = "error".into();
                        inner.snapshot.speed_bps = 0;
                        inner.snapshot.eta_seconds = None;
                        inner.snapshot.error = Some(err);
                        if let Some((got, tot)) = partial {
                            inner.snapshot.downloaded_bytes = got;
                            inner.snapshot.total_bytes = tot;
                            inner.snapshot.percent = tot
                                .filter(|&t| t > 0)
                                .map(|t| ((got as f64) / (t as f64) * 100.0).min(99.9))
                                .unwrap_or(0.0);
                        }
                    });
                }
            }

            mgr.downloading.store(false, Ordering::SeqCst);
        });
    }

    pub fn pause_download(&self) {
        if self.downloading.load(Ordering::SeqCst) {
            self.download_ctrl.store(CTRL_PAUSE, Ordering::SeqCst);
        }
    }

    pub fn cancel_download(&self, app: &AppHandle) {
        if self.downloading.load(Ordering::SeqCst) {
            self.download_ctrl.store(CTRL_CANCEL, Ordering::SeqCst);
            return;
        }
        // Not actively downloading, but may be paused with a .part file
        let (state_base, release) = {
            let guard = self.inner.lock().unwrap();
            (guard.state_base.clone(), guard.snapshot.release.clone())
        };
        if let Some(rel) = release {
            downloader::clear_download_for_release(&state_base, &rel);
        }
        self.emit_snapshot(app, |inner| {
            if inner.snapshot.release.is_some() {
                inner.snapshot.status = "available".into();
            } else {
                inner.snapshot.status = "idle".into();
            }
            inner.snapshot.downloaded_bytes = 0;
            inner.snapshot.percent = 0.0;
            inner.snapshot.speed_bps = 0;
            inner.snapshot.eta_seconds = None;
            inner.snapshot.resumed = false;
            inner.snapshot.downloaded_path = None;
            inner.snapshot.error = None;
        });
    }

    pub fn stage_for_install(&self, app: &AppHandle) -> Result<installer::StagedUpdate, String> {
        let (target, downloaded_path, state_base) = {
            let guard = self.inner.lock().unwrap();
            (
                guard.snapshot.target.clone(),
                guard.snapshot.downloaded_path.clone(),
                guard.state_base.clone(),
            )
        };
        let path_str = downloaded_path
            .ok_or_else(|| "No downloaded update package is ready to install.".to_string())?;

        self.emit_snapshot(app, |inner| {
            inner.snapshot.status = "installing".into();
            inner.snapshot.error = None;
        });

        match installer::prepare_staged_update(&target, Path::new(&path_str), &state_base) {
            Ok(staged) => Ok(staged),
            Err(err) => {
                self.emit_snapshot(app, |inner| {
                    inner.snapshot.status = "ready".into();
                    inner.snapshot.error = Some(err.clone());
                });
                Err(err)
            }
        }
    }

    pub fn open_release_page(&self) {
        let url = {
            let guard = self.inner.lock().unwrap();
            guard
                .snapshot
                .release
                .as_ref()
                .map(|r| r.release_url.clone())
                .unwrap_or_else(|| {
                    format!("https://github.com/{}/releases", feed::DEFAULT_GITHUB_REPO)
                })
        };
        platform::open_url(&url);
    }

    pub fn reveal_downloaded_folder(&self) {
        let dir = {
            let guard = self.inner.lock().unwrap();
            guard
                .snapshot
                .downloaded_path
                .as_deref()
                .and_then(|p| Path::new(p).parent().map(Path::to_path_buf))
                .unwrap_or_else(|| downloader::updates_root(&guard.state_base))
        };
        let _ = fs::create_dir_all(&dir);
        platform::open_folder(&dir);
    }

    pub fn schedule_startup_auto_check(
        self: &Arc<Self>,
        app: AppHandle,
        on_notify: Arc<dyn Fn(&AppHandle) + Send + Sync>,
    ) {
        if std::env::var("HAROGIC_DISABLE_UPDATE")
            .map(|v| v == "1" || v.eq_ignore_ascii_case("true"))
            .unwrap_or(false)
        {
            return;
        }
        let auto_check = self.inner.lock().unwrap().snapshot.settings.auto_check;
        if !auto_check {
            return;
        }
        let mgr = self.clone();
        std::thread::spawn(move || {
            // Wait until the workspace has settled before silently probing in the background
            std::thread::sleep(std::time::Duration::from_secs(4));
            if !mgr.inner.lock().unwrap().snapshot.settings.auto_check {
                return;
            }
            mgr.check_for_updates(app, true, Some(on_notify));
        });
    }
}
