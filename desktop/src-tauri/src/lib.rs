mod platform;
mod runtime;
mod updater;

pub use updater::installer::maybe_run_apply_helper_from_args;

use runtime::{BootObserver, BootUpdate, LaunchConfig, RuntimeProcesses};
use updater::{UpdaterManager, UpdaterSnapshot};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tauri::menu::{MenuBuilder, MenuItemBuilder, PredefinedMenuItem, SubmenuBuilder};
use tauri::webview::{DownloadEvent, NewWindowResponse, PageLoadEvent};
use tauri::window::Color;
use tauri::{AppHandle, Emitter, Manager, RunEvent, WebviewUrl, WebviewWindowBuilder, WindowEvent};

const MAX_LOG_LINES: usize = 500;

struct AppState {
    config: LaunchConfig,
    latest_boot: Mutex<BootUpdate>,
    logs: Mutex<Vec<String>>,
    processes: Arc<Mutex<RuntimeProcesses>>,
    cancelled: Arc<AtomicBool>,
    booting: AtomicBool,
    shutting_down: AtomicBool,
    service_url: Mutex<Option<String>>,
    data_dir: Mutex<Option<PathBuf>>,
    recordings_dir: Mutex<Option<PathBuf>>,
    updater: Arc<UpdaterManager>,
    auto_check_started: AtomicBool,
}

impl AppState {
    fn new(config: LaunchConfig) -> Self {
        let default_backend = if cfg!(target_os = "macos") {
            "vm"
        } else {
            "native"
        };
        let initial = BootUpdate {
            backend: default_backend.into(),
            step: "init".into(),
            percent: 5,
            platform_label: platform::platform_badge_label(default_backend),
            transport_label: if config.fake {
                "SIMULATED MODE · NO USB".into()
            } else if default_backend == "native" {
                "NATIVE HOST · DIRECT USB".into()
            } else {
                format!("ZERO-COPY SHM · {}", config.shm_size.to_uppercase())
            },
            endpoint: format!("127.0.0.1:{}", config.preferred_port),
            footer_meta: format!(
                "v{} · harogic-websa · {}",
                env!("CARGO_PKG_VERSION"),
                platform::guest_arch()
            ),
            usb_status: "scanning".into(),
            usb_label: None,
            title_override: None,
            detail_override: None,
            error: None,
            hint: None,
            logs: Vec::new(),
        };
        let state_base = config
            .state_dir
            .clone()
            .or_else(|| platform::default_state_base().ok())
            .unwrap_or_else(|| std::env::temp_dir().join("harogic-websa"));
        Self {
            config,
            latest_boot: Mutex::new(initial),
            logs: Mutex::new(Vec::new()),
            processes: Arc::new(Mutex::new(RuntimeProcesses::empty())),
            cancelled: Arc::new(AtomicBool::new(false)),
            booting: AtomicBool::new(false),
            shutting_down: AtomicBool::new(false),
            service_url: Mutex::new(None),
            data_dir: Mutex::new(None),
            recordings_dir: Mutex::new(None),
            updater: Arc::new(UpdaterManager::new(state_base)),
            auto_check_started: AtomicBool::new(false),
        }
    }

    fn shutdown_all(&self) {
        if self.shutting_down.swap(true, Ordering::SeqCst) {
            return;
        }
        self.cancelled.store(true, Ordering::SeqCst);
        self.processes.lock().unwrap().shutdown();
    }
}

struct TauriObserver {
    app: AppHandle,
}

impl BootObserver for TauriObserver {
    fn on_update(&self, update: BootUpdate) {
        let state = self.app.state::<AppState>();
        *state.latest_boot.lock().unwrap() = update.clone();
        let _ = self.app.emit("boot-update", &update);
    }

    fn on_log(&self, line: String) {
        let state = self.app.state::<AppState>();
        {
            let mut logs = state.logs.lock().unwrap();
            logs.push(line.clone());
            if logs.len() > MAX_LOG_LINES {
                let excess = logs.len() - MAX_LOG_LINES;
                logs.drain(0..excess);
            }
        }
        let _ = self.app.emit("boot-log", &line);
    }
}

#[tauri::command]
fn get_boot_state(state: tauri::State<'_, AppState>) -> BootUpdate {
    let mut snapshot = state.latest_boot.lock().unwrap().clone();
    snapshot.logs = state.logs.lock().unwrap().clone();
    snapshot
}

#[tauri::command]
fn cancel_and_quit(app: AppHandle, state: tauri::State<'_, AppState>) {
    state.shutdown_all();
    app.exit(0);
}

#[tauri::command]
fn retry_startup(app: AppHandle) {
    start_boot_sequence(app);
}

#[tauri::command]
fn updater_get_snapshot(state: tauri::State<'_, AppState>) -> UpdaterSnapshot {
    state.updater.snapshot()
}

#[tauri::command]
fn updater_set_tab(app: AppHandle, state: tauri::State<'_, AppState>, tab: String) {
    state.updater.set_active_tab(&app, &tab);
}

#[tauri::command]
fn updater_check_now(app: AppHandle, state: tauri::State<'_, AppState>) {
    state.updater.check_for_updates(app, false, None);
}

#[tauri::command]
fn updater_start_download(app: AppHandle, state: tauri::State<'_, AppState>) {
    state.updater.start_download(app, None);
}

#[tauri::command]
fn updater_pause_download(state: tauri::State<'_, AppState>) {
    state.updater.pause_download();
}

#[tauri::command]
fn updater_cancel_download(app: AppHandle, state: tauri::State<'_, AppState>) {
    state.updater.cancel_download(&app);
}

#[tauri::command]
fn updater_skip_version(app: AppHandle, state: tauri::State<'_, AppState>) -> UpdaterSnapshot {
    state.updater.skip_current_release(&app)
}

#[tauri::command]
fn updater_clear_skipped_version(
    app: AppHandle,
    state: tauri::State<'_, AppState>,
) -> UpdaterSnapshot {
    state.updater.clear_skipped_version(&app)
}

#[tauri::command]
fn updater_update_settings(
    app: AppHandle,
    state: tauri::State<'_, AppState>,
    auto_check: bool,
    auto_download: bool,
    include_prereleases: bool,
    custom_feed_url: String,
) -> UpdaterSnapshot {
    state.updater.update_settings(
        &app,
        auto_check,
        auto_download,
        include_prereleases,
        custom_feed_url,
    )
}

#[tauri::command]
fn updater_clear_cache(
    app: AppHandle,
    state: tauri::State<'_, AppState>,
) -> Result<UpdaterSnapshot, String> {
    state.updater.clear_cache(&app)
}

#[tauri::command]
fn updater_open_release_page(state: tauri::State<'_, AppState>) {
    state.updater.open_release_page();
}

#[tauri::command]
fn updater_open_external_url(url: String) {
    let trimmed = url.trim();
    if trimmed.starts_with("https://") || trimmed.starts_with("http://") {
        platform::open_url(trimmed);
    }
}

#[tauri::command]
fn updater_reveal_downloaded(state: tauri::State<'_, AppState>) {
    state.updater.reveal_downloaded_folder();
}

#[tauri::command]
fn updater_close_window(app: AppHandle) {
    if let Some(win) = app.get_webview_window("updater") {
        let _ = win.close();
    }
}

#[tauri::command]
fn updater_install_and_restart(app: AppHandle) {
    let app_bg = app.clone();
    std::thread::spawn(move || {
        let state = app_bg.state::<AppState>();
        let staged = match state.updater.stage_for_install(&app_bg) {
            Ok(s) => s,
            Err(_) => return,
        };
        // Stop backend runtimes cleanly so USB handles and file locks are released before replacement
        state.shutdown_all();
        if let Err(err) = updater::installer::spawn_apply_relay(&staged) {
            let _ = app_bg.emit("updater-install-error", err);
            return;
        }
        app_bg.exit(0);
    });
}

#[cfg(target_os = "linux")]
fn configure_floating_window(win: &tauri::WebviewWindow, parent: Option<&tauri::WebviewWindow>) {
    use gtk::prelude::GtkWindowExt;
    if let Ok(gtk_win) = win.gtk_window() {
        // Hint X11/XWayland tiling WMs (e.g. bspwm, i3) to float while keeping keyboard/pointer
        // interactivity for the close button, diagnostics drawer, and retry actions.
        gtk_win.set_type_hint(gtk::gdk::WindowTypeHint::Dialog);
        if let Some(parent_win) = parent {
            if let Ok(parent_gtk) = parent_win.gtk_window() {
                gtk_win.set_transient_for(Some(&parent_gtk));
            }
        }
    }
}

#[cfg(not(target_os = "linux"))]
fn configure_floating_window(_win: &tauri::WebviewWindow, _parent: Option<&tauri::WebviewWindow>) {}

fn open_updater_window(app: &AppHandle, tab: &str, trigger_check: bool) {
    let state = app.state::<AppState>();
    state.updater.set_active_tab(app, tab);

    if let Some(win) = app.get_webview_window("updater") {
        let _ = win.unminimize();
        let _ = win.show();
        let _ = win.set_focus();
    } else {
        let builder = WebviewWindowBuilder::new(app, "updater", WebviewUrl::App("updater.html".into()))
            .title("Harogic WebSA · Software Update")
            .inner_size(560.0, 560.0)
            .min_inner_size(560.0, 560.0)
            .max_inner_size(560.0, 560.0)
            .resizable(false)
            .maximizable(false)
            .minimizable(true)
            .decorations(false)
            .transparent(true)
            .shadow(true)
            .center()
            .visible(false);
        if let Ok(win) = builder.build() {
            let main_win = app.get_webview_window("main");
            configure_floating_window(&win, main_win.as_ref());
            let _ = win.show();
            let _ = win.set_focus();
        }
    }

    if trigger_check {
        let cur_status = state.updater.snapshot().status;
        if !matches!(
            cur_status.as_str(),
            "checking" | "downloading" | "verifying" | "installing" | "ready" | "paused"
        ) {
            state.updater.check_for_updates(app.clone(), false, None);
        }
    }
}

fn unique_download_path(dir: &Path, suggested: &Path) -> PathBuf {
    let fname = suggested
        .file_name()
        .map(|s| s.to_os_string())
        .unwrap_or_else(|| "websa-export.bin".into());
    let candidate = dir.join(&fname);
    if !candidate.exists() {
        return candidate;
    }
    let stem = suggested
        .file_stem()
        .and_then(|s| s.to_str())
        .unwrap_or("websa-export");
    let ext = suggested.extension().and_then(|s| s.to_str());
    for n in 1..1000 {
        let alt = match ext {
            Some(e) if !e.is_empty() => format!("{stem} ({n}).{e}"),
            _ => format!("{stem} ({n})"),
        };
        let p = dir.join(alt);
        if !p.exists() {
            return p;
        }
    }
    candidate
}

fn open_main_workspace(app: &AppHandle, url_str: &str, port: u16) -> Result<(), String> {
    let parsed_url: tauri::Url = url_str
        .parse()
        .map_err(|e| format!("Invalid local URL {url_str}: {e}"))?;

    let app_for_load = app.clone();
    let app_for_nav = app.clone();
    let handoff_done = Arc::new(AtomicBool::new(false));
    let handoff_for_load = handoff_done.clone();

    let main_win = WebviewWindowBuilder::new(app, "main", WebviewUrl::External(parsed_url))
        .title("Harogic WebSA")
        .inner_size(1440.0, 900.0)
        .min_inner_size(1024.0, 680.0)
        .center()
        .resizable(true)
        .visible(false)
        .background_color(Color(11, 15, 23, 255))
        .on_page_load(move |window, payload| {
            if matches!(payload.event(), PageLoadEvent::Finished)
                && !handoff_for_load.swap(true, Ordering::SeqCst)
            {
                let _ = window.show();
                let _ = window.set_focus();
                if let Some(splash) = app_for_load.get_webview_window("splash") {
                    let _ = splash.close();
                }
            }
        })
        .on_navigation(move |url| {
            let scheme = url.scheme();
            if scheme == "about" || scheme == "blob" || scheme == "data" {
                return true;
            }
            let host = url.host_str().unwrap_or("");
            let is_local = (host == "127.0.0.1" || host == "localhost")
                && url.port().unwrap_or(80) == port;
            if is_local {
                return true;
            }
            // Open external links (docs, source, credits) in the system browser
            let _ = &app_for_nav;
            platform::open_url(url.as_str());
            false
        })
        .on_new_window(move |url, _features| {
            platform::open_url(url.as_str());
            NewWindowResponse::Deny
        })
        .on_download(|_window, event| {
            if let DownloadEvent::Requested { destination, .. } = event {
                let dl_dir = platform::downloads_dir();
                *destination = unique_download_path(&dl_dir, destination);
            }
            true
        })
        .build()
        .map_err(|e| format!("Failed creating main window: {e}"))?;

    #[cfg(not(target_os = "macos"))]
    if let Ok(menu) = build_app_menu(app) {
        let _ = main_win.set_menu(menu);
    }

    // Safety fallback: show main window and close splash even if a subresource delays PageLoadEvent::Finished
    let app_fallback = app.clone();
    let main_fallback = main_win.clone();
    std::thread::spawn(move || {
        std::thread::sleep(Duration::from_millis(2200));
        if !handoff_done.swap(true, Ordering::SeqCst) {
            let _ = main_fallback.show();
            let _ = main_fallback.set_focus();
            if let Some(splash) = app_fallback.get_webview_window("splash") {
                let _ = splash.close();
            }
        }
    });

    Ok(())
}

fn start_boot_sequence(app: AppHandle) {
    let state = app.state::<AppState>();
    if state.booting.swap(true, Ordering::SeqCst) {
        return;
    }
    state.cancelled.store(false, Ordering::SeqCst);
    state.shutting_down.store(false, Ordering::SeqCst);
    state.processes.lock().unwrap().shutdown();
    state.logs.lock().unwrap().clear();

    let cfg = state.config.clone();
    let processes = state.processes.clone();
    let cancelled = state.cancelled.clone();
    let resource_dir = app.path().resource_dir().ok();
    let observer = Arc::new(TauriObserver { app: app.clone() });

    std::thread::spawn(move || {
        let result = runtime::boot_runtime(
            &cfg,
            resource_dir.as_deref(),
            processes,
            cancelled.clone(),
            observer.clone(),
        );

        let state = app.state::<AppState>();
        state.booting.store(false, Ordering::SeqCst);

        match result {
            Ok(ok) => {
                *state.service_url.lock().unwrap() = Some(ok.url.clone());
                *state.data_dir.lock().unwrap() = Some(ok.data_dir);
                *state.recordings_dir.lock().unwrap() = Some(ok.recordings_dir);
                state
                    .updater
                    .update_runtime_context(&ok.bundle_dir, ok.backend, ok.state_base);
                if !state.auto_check_started.swap(true, Ordering::SeqCst) {
                    let notify: Arc<dyn Fn(&AppHandle) + Send + Sync> = Arc::new(|app_h| {
                        let app_ui = app_h.clone();
                        let _ = app_h.run_on_main_thread(move || {
                            open_updater_window(&app_ui, "update", false);
                        });
                    });
                    state
                        .updater
                        .schedule_startup_auto_check(app.clone(), notify);
                }
                // Let the user see the 100% locked spectrum flash briefly (~320ms) before opening main workspace
                std::thread::sleep(Duration::from_millis(320));
                if cancelled.load(Ordering::SeqCst) {
                    return;
                }
                let app_ui = app.clone();
                let url = ok.url.clone();
                let port = ok.port;
                let _ = app.run_on_main_thread(move || {
                    if let Err(err_msg) = open_main_workspace(&app_ui, &url, port) {
                        let mut cur = app_ui.state::<AppState>().latest_boot.lock().unwrap().clone();
                        cur.error = Some(err_msg);
                        cur.hint = Some(format!("You can still open {url} directly in your browser."));
                        *app_ui.state::<AppState>().latest_boot.lock().unwrap() = cur.clone();
                        let _ = app_ui.emit("boot-update", &cur);
                    }
                });
            }
            Err(err) => {
                if cancelled.load(Ordering::SeqCst) {
                    return;
                }
                observer.on_log(format!("ERROR [{}]: {}", err.step, err.message));
                let mut cur = state.latest_boot.lock().unwrap().clone();
                cur.step = err.step.into();
                cur.error = Some(err.message);
                cur.hint = if err.hint.is_empty() {
                    None
                } else {
                    Some(err.hint)
                };
                observer.on_update(cur);
            }
        }
    });
}

fn build_app_menu(app: &AppHandle) -> tauri::Result<tauri::menu::Menu<tauri::Wry>> {
    let open_browser = MenuItemBuilder::with_id("open-browser", "Open in System Browser")
        .accelerator("CmdOrCtrl+O")
        .build(app)?;
    let reload_page = MenuItemBuilder::with_id("reload-workspace", "Reload Workspace")
        .accelerator("CmdOrCtrl+R")
        .build(app)?;
    let open_recordings = MenuItemBuilder::with_id("open-recordings-dir", "Open Recordings Folder")
        .build(app)?;
    let open_data = MenuItemBuilder::with_id("open-data-dir", "Open App Data Folder")
        .build(app)?;
    let check_updates = MenuItemBuilder::with_id("check-updates", "Check for Updates…")
        .build(app)?;
    let update_settings = MenuItemBuilder::with_id("update-settings", "Update Settings…")
        .build(app)?;
    let quit_item = MenuItemBuilder::with_id("quit-websa", "Quit Harogic WebSA")
        .accelerator("CmdOrCtrl+Q")
        .build(app)?;

    #[cfg(target_os = "macos")]
    let app_submenu = SubmenuBuilder::new(app, "Harogic WebSA")
        .item(&PredefinedMenuItem::about(app, Some("About Harogic WebSA"), None)?)
        .item(&check_updates)
        .item(&update_settings)
        .separator()
        .item(&PredefinedMenuItem::hide(app, None)?)
        .item(&PredefinedMenuItem::hide_others(app, None)?)
        .item(&PredefinedMenuItem::show_all(app, None)?)
        .separator()
        .item(&quit_item)
        .build()?;

    #[allow(unused_mut)]
    let mut workspace_builder = SubmenuBuilder::new(app, "Workspace")
        .item(&open_browser)
        .item(&reload_page)
        .separator()
        .item(&open_recordings)
        .item(&open_data);
    #[cfg(not(target_os = "macos"))]
    {
        workspace_builder = workspace_builder
            .separator()
            .item(&check_updates)
            .item(&update_settings)
            .separator()
            .item(&quit_item);
    }
    let workspace_submenu = workspace_builder.build()?;

    let edit_submenu = SubmenuBuilder::new(app, "Edit")
        .item(&PredefinedMenuItem::undo(app, None)?)
        .item(&PredefinedMenuItem::redo(app, None)?)
        .separator()
        .item(&PredefinedMenuItem::cut(app, None)?)
        .item(&PredefinedMenuItem::copy(app, None)?)
        .item(&PredefinedMenuItem::paste(app, None)?)
        .item(&PredefinedMenuItem::select_all(app, None)?)
        .build()?;

    let window_submenu = SubmenuBuilder::new(app, "Window")
        .item(&PredefinedMenuItem::minimize(app, None)?)
        .item(&PredefinedMenuItem::fullscreen(app, None)?)
        .separator()
        .item(&PredefinedMenuItem::close_window(app, None)?)
        .build()?;

    #[allow(unused_mut)]
    let mut builder = MenuBuilder::new(app);
    #[cfg(target_os = "macos")]
    {
        builder = builder.item(&app_submenu);
    }
    builder
        .item(&workspace_submenu)
        .item(&edit_submenu)
        .item(&window_submenu)
        .build()
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let config = LaunchConfig::from_env_and_args();
    let app_state = AppState::new(config);

    let app = tauri::Builder::default()
        .manage(app_state)
        .invoke_handler(tauri::generate_handler![
            get_boot_state,
            cancel_and_quit,
            retry_startup,
            updater_get_snapshot,
            updater_set_tab,
            updater_check_now,
            updater_start_download,
            updater_pause_download,
            updater_cancel_download,
            updater_install_and_restart,
            updater_skip_version,
            updater_clear_skipped_version,
            updater_update_settings,
            updater_clear_cache,
            updater_open_release_page,
            updater_open_external_url,
            updater_reveal_downloaded,
            updater_close_window
        ])
        .setup(|app| {
            if let Some(splash) = app.get_webview_window("splash") {
                configure_floating_window(&splash, None);
                let _ = splash.show();
            }
            if let Ok(menu) = build_app_menu(app.handle()) {
                #[cfg(target_os = "macos")]
                let _ = app.set_menu(menu);
                #[cfg(not(target_os = "macos"))]
                let _ = menu;
            }
            start_boot_sequence(app.handle().clone());
            Ok(())
        })
        .on_menu_event(|app, event| {
            let state = app.state::<AppState>();
            match event.id().as_ref() {
                "open-browser" => {
                    if let Some(url) = state.service_url.lock().unwrap().clone() {
                        platform::open_url(&url);
                    }
                }
                "reload-workspace" => {
                    if let Some(main) = app.get_webview_window("main") {
                        let _ = main.eval("window.location.reload()");
                    }
                }
                "open-recordings-dir" => {
                    let dir = state
                        .recordings_dir
                        .lock()
                        .unwrap()
                        .clone()
                        .or_else(|| platform::default_recordings_dir().ok());
                    if let Some(d) = dir {
                        platform::open_folder(&d);
                    }
                }
                "open-data-dir" => {
                    let dir = state
                        .data_dir
                        .lock()
                        .unwrap()
                        .clone()
                        .or_else(|| platform::default_state_base().ok().map(|p| p.join("data")));
                    if let Some(d) = dir {
                        platform::open_folder(&d);
                    }
                }
                "check-updates" => {
                    open_updater_window(app, "update", true);
                }
                "update-settings" => {
                    open_updater_window(app, "settings", false);
                }
                "quit-websa" => {
                    state.shutdown_all();
                    app.exit(0);
                }
                _ => {}
            }
        })
        .on_window_event(|window, event| {
            if let WindowEvent::CloseRequested { .. } = event {
                let label = window.label();
                let app = window.app_handle();
                if label == "main" {
                    // Closing the main SDR workspace shuts down websa-vm cleanly so USB is released.
                    app.state::<AppState>().shutdown_all();
                    app.exit(0);
                } else if label == "splash" && app.get_webview_window("main").is_none() {
                    // User closed splash before main workspace opened -> cancel boot and quit.
                    app.state::<AppState>().shutdown_all();
                    app.exit(0);
                }
            }
        })
        .build(tauri::generate_context!())
        .expect("failed to build Harogic WebSA Tauri application");

    app.run(|app_handle, event| {
        if let RunEvent::Exit = event {
            app_handle.state::<AppState>().shutdown_all();
        }
    });
}
