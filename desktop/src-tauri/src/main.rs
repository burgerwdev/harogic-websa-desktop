#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

fn main() {
    if let Some(code) = harogic_websa_desktop_lib::maybe_run_apply_helper_from_args() {
        std::process::exit(code);
    }
    harogic_websa_desktop_lib::run();
}
