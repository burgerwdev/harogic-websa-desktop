use crate::updater::feed::{build_http_client, ReleaseInfo};
use reqwest::header::{CONTENT_LENGTH, CONTENT_RANGE, ETAG, IF_RANGE, LAST_MODIFIED, RANGE};
use reqwest::StatusCode;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::fs::{self, File, OpenOptions};
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU8, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

pub const CTRL_RUN: u8 = 0;
pub const CTRL_PAUSE: u8 = 1;
pub const CTRL_CANCEL: u8 = 2;

#[derive(Debug, Clone, Serialize, Deserialize)]
struct PartMeta {
    url: String,
    etag: Option<String>,
    last_modified: Option<String>,
    total_bytes: Option<u64>,
    expected_sha256: Option<String>,
}

#[derive(Debug, Clone)]
pub struct DownloadProgress {
    pub downloaded_bytes: u64,
    pub total_bytes: Option<u64>,
    pub speed_bps: u64,
    pub eta_seconds: Option<u64>,
    pub resumed: bool,
}

#[derive(Debug, Clone)]
pub enum DownloadOutcome {
    Completed {
        path: PathBuf,
        #[allow(dead_code)]
        sha256: String,
        total_bytes: u64,
    },
    Paused {
        downloaded_bytes: u64,
        total_bytes: Option<u64>,
    },
    Cancelled,
}

pub fn updates_root(state_base: &Path) -> PathBuf {
    state_base.join("updates")
}

pub fn version_dir(state_base: &Path, version: &str) -> PathBuf {
    let safe_ver: String = version
        .chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || matches!(c, '.' | '-' | '_') {
                c
            } else {
                '_'
            }
        })
        .collect();
    updates_root(state_base).join(safe_ver)
}

pub fn sha256_file(path: &Path) -> Result<String, String> {
    let mut f = File::open(path).map_err(|e| format!("Failed opening {}: {e}", path.display()))?;
    let mut hasher = Sha256::new();
    let mut buf = [0u8; 64 * 1024];
    loop {
        let n = f
            .read(&mut buf)
            .map_err(|e| format!("Failed reading {}: {e}", path.display()))?;
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
    }
    Ok(hasher
        .finalize()
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect())
}

fn parse_content_range(header_val: &str) -> Option<(u64, u64, Option<u64>)> {
    // Format: "bytes 100-199/500" or "bytes 100-199/*"
    let rest = header_val.trim().strip_prefix("bytes ")?;
    let (range_part, total_part) = rest.split_once('/')?;
    let (start_s, end_s) = range_part.split_once('-')?;
    let start = start_s.trim().parse::<u64>().ok()?;
    let end = end_s.trim().parse::<u64>().ok()?;
    let total = if total_part.trim() == "*" {
        None
    } else {
        total_part.trim().parse::<u64>().ok()
    };
    Some((start, end, total))
}

fn read_part_meta(path: &Path) -> Option<PartMeta> {
    let raw = fs::read_to_string(path).ok()?;
    serde_json::from_str(&raw).ok()
}

fn write_part_meta(path: &Path, meta: &PartMeta) {
    if let Ok(raw) = serde_json::to_string_pretty(meta) {
        let _ = fs::write(path, raw);
    }
}

pub fn existing_partial_progress(state_base: &Path, release: &ReleaseInfo) -> Option<(u64, Option<u64>)> {
    let dir = version_dir(state_base, &release.version);
    let final_path = dir.join(&release.asset_name);
    if final_path.is_file() {
        let sz = fs::metadata(&final_path).ok()?.len();
        return Some((sz, Some(sz)));
    }
    let part_path = dir.join(format!("{}.part", release.asset_name));
    if part_path.is_file() {
        let sz = fs::metadata(&part_path).ok()?.len();
        let meta_path = dir.join(format!("{}.part.meta.json", release.asset_name));
        let total = read_part_meta(&meta_path)
            .and_then(|m| m.total_bytes)
            .or(release.size);
        if sz > 0 {
            return Some((sz, total));
        }
    }
    None
}

pub fn existing_verified_artifact(state_base: &Path, release: &ReleaseInfo) -> Option<(PathBuf, u64)> {
    let dir = version_dir(state_base, &release.version);
    let final_path = dir.join(&release.asset_name);
    if !final_path.is_file() {
        return None;
    }
    let size = fs::metadata(&final_path).ok()?.len();
    if let Some(expected_size) = release.size {
        if size != expected_size {
            return None;
        }
    }
    if let Some(ref want_sha) = release.sha256 {
        let got = sha256_file(&final_path).ok()?;
        if !got.eq_ignore_ascii_case(want_sha) {
            let _ = fs::remove_file(&final_path);
            return None;
        }
    }
    Some((final_path, size))
}

pub fn clear_download_for_release(state_base: &Path, release: &ReleaseInfo) {
    let dir = version_dir(state_base, &release.version);
    let _ = fs::remove_file(dir.join(format!("{}.part", release.asset_name)));
    let _ = fs::remove_file(dir.join(format!("{}.part.meta.json", release.asset_name)));
}

pub fn download_release_resumable<FProg, FVerify>(
    state_base: &Path,
    release: &ReleaseInfo,
    control: Arc<AtomicU8>,
    on_progress: FProg,
    on_verifying: FVerify,
) -> Result<DownloadOutcome, String>
where
    FProg: Fn(DownloadProgress),
    FVerify: Fn(),
{
    let dir = version_dir(state_base, &release.version);
    fs::create_dir_all(&dir)
        .map_err(|e| format!("Failed creating updates directory {}: {e}", dir.display()))?;

    let final_path = dir.join(&release.asset_name);
    let part_path = dir.join(format!("{}.part", release.asset_name));
    let meta_path = dir.join(format!("{}.part.meta.json", release.asset_name));

    // Fast path: already downloaded and verified previously
    if final_path.is_file() {
        on_verifying();
        let file_size = fs::metadata(&final_path).map(|m| m.len()).unwrap_or(0);
        let size_ok = release.size.map(|s| s == file_size).unwrap_or(file_size > 0);
        let got_sha = sha256_file(&final_path)?;
        let sha_ok = release
            .sha256
            .as_deref()
            .map(|w| w.eq_ignore_ascii_case(&got_sha))
            .unwrap_or(true);
        if size_ok && sha_ok {
            return Ok(DownloadOutcome::Completed {
                path: final_path,
                sha256: got_sha,
                total_bytes: file_size,
            });
        }
        let _ = fs::remove_file(&final_path);
    }

    // Build candidate URLs (primary + mirrors)
    let mut urls = vec![release.download_url.clone()];
    for m in &release.mirrors {
        if !m.trim().is_empty() && !urls.contains(m) {
            urls.push(m.clone());
        }
    }

    let client = build_http_client(0)?; // No hard total timeout on large downloads; connect_timeout applies.
    let mut last_err = String::from("No download URL available");

    for url in urls {
        match download_from_url(
            &client,
            &url,
            release,
            &part_path,
            &meta_path,
            &final_path,
            &control,
            &on_progress,
            &on_verifying,
        ) {
            Ok(outcome) => return Ok(outcome),
            Err(err) => {
                last_err = err;
                // Do not try next mirror if user paused or cancelled
                if control.load(Ordering::SeqCst) != CTRL_RUN {
                    break;
                }
            }
        }
    }

    Err(last_err)
}

#[allow(clippy::too_many_arguments)]
fn download_from_url<FProg, FVerify>(
    client: &reqwest::blocking::Client,
    url: &str,
    release: &ReleaseInfo,
    part_path: &Path,
    meta_path: &Path,
    final_path: &Path,
    control: &Arc<AtomicU8>,
    on_progress: &FProg,
    on_verifying: &FVerify,
) -> Result<DownloadOutcome, String>
where
    FProg: Fn(DownloadProgress),
    FVerify: Fn(),
{
    let mut existing_meta = read_part_meta(meta_path);
    let mut offset = if part_path.is_file() {
        fs::metadata(part_path).map(|m| m.len()).unwrap_or(0)
    } else {
        0
    };

    // If expected SHA-256 changed, invalidate stale .part file
    if let Some(ref meta) = existing_meta {
        if meta.expected_sha256 != release.sha256 {
            let _ = fs::remove_file(part_path);
            let _ = fs::remove_file(meta_path);
            existing_meta = None;
            offset = 0;
        }
    }

    // Check if the partial file already reached expected full size
    let expected_total = existing_meta
        .as_ref()
        .and_then(|m| m.total_bytes)
        .or(release.size);
    if offset > 0 && expected_total == Some(offset) {
        return finalize_download(part_path, meta_path, final_path, release, offset, on_verifying);
    }

    let mut req = client.get(url);
    if offset > 0 {
        req = req.header(RANGE, format!("bytes={offset}-"));
        if let Some(ref meta) = existing_meta {
            if let Some(ref etag) = meta.etag {
                req = req.header(IF_RANGE, etag.as_str());
            } else if let Some(ref lm) = meta.last_modified {
                req = req.header(IF_RANGE, lm.as_str());
            }
        }
    }

    let mut resp = req
        .send()
        .map_err(|e| format!("Network error while downloading update: {e}"))?;

    let status = resp.status();

    // Handle 416 Range Not Satisfiable (either already complete or stale offset)
    if status == StatusCode::RANGE_NOT_SATISFIABLE {
        let _ = fs::remove_file(part_path);
        let _ = fs::remove_file(meta_path);
        offset = 0;
        resp = client
            .get(url)
            .send()
            .map_err(|e| format!("Network error restarting download: {e}"))?;
    }

    let status = resp.status();
    if !status.is_success() {
        return Err(format!("Download failed with HTTP {}", status.as_u16()));
    }

    let etag = resp
        .headers()
        .get(ETAG)
        .and_then(|v| v.to_str().ok())
        .map(|s| s.to_string());
    let last_modified = resp
        .headers()
        .get(LAST_MODIFIED)
        .and_then(|v| v.to_str().ok())
        .map(|s| s.to_string());
    let content_len = resp
        .headers()
        .get(CONTENT_LENGTH)
        .and_then(|v| v.to_str().ok())
        .and_then(|s| s.parse::<u64>().ok());

    let (mut downloaded, total_bytes, resumed, mut file) =
        if offset > 0 && status == StatusCode::PARTIAL_CONTENT {
            let range_info = resp
                .headers()
                .get(CONTENT_RANGE)
                .and_then(|v| v.to_str().ok())
                .and_then(parse_content_range);

            let valid_resume = range_info
                .map(|(start, _, _)| start == offset)
                .unwrap_or(true);

            if valid_resume {
                let total = range_info
                    .and_then(|(_, _, t)| t)
                    .or_else(|| content_len.map(|cl| offset + cl))
                    .or(release.size);
                let f = OpenOptions::new()
                    .create(true)
                    .append(true)
                    .open(part_path)
                    .map_err(|e| format!("Failed opening partial download file: {e}"))?;
                (offset, total, true, f)
            } else {
                // Unexpected range start -> restart cleanly from 0
                let total = content_len.or(release.size);
                let f = OpenOptions::new()
                    .create(true)
                    .write(true)
                    .truncate(true)
                    .open(part_path)
                    .map_err(|e| format!("Failed creating download file: {e}"))?;
                (0, total, false, f)
            }
        } else {
            // 200 OK (full body from byte 0)
            let total = content_len.or(release.size);
            let f = OpenOptions::new()
                .create(true)
                .write(true)
                .truncate(true)
                .open(part_path)
                .map_err(|e| format!("Failed creating download file: {e}"))?;
            (0, total, false, f)
        };

    let meta = PartMeta {
        url: url.to_string(),
        etag,
        last_modified,
        total_bytes,
        expected_sha256: release.sha256.clone(),
    };
    write_part_meta(meta_path, &meta);

    on_progress(DownloadProgress {
        downloaded_bytes: downloaded,
        total_bytes,
        speed_bps: 0,
        eta_seconds: None,
        resumed,
    });

    let mut buf = vec![0u8; 64 * 1024];
    let mut last_emit = Instant::now();
    let mut window_start = Instant::now();
    let mut window_bytes: u64 = 0;
    let mut ema_speed: f64 = 0.0;

    loop {
        match control.load(Ordering::SeqCst) {
            CTRL_PAUSE => {
                let _ = file.flush();
                write_part_meta(meta_path, &meta);
                return Ok(DownloadOutcome::Paused {
                    downloaded_bytes: downloaded,
                    total_bytes,
                });
            }
            CTRL_CANCEL => {
                drop(file);
                let _ = fs::remove_file(part_path);
                let _ = fs::remove_file(meta_path);
                return Ok(DownloadOutcome::Cancelled);
            }
            _ => {}
        }

        let n = resp
            .read(&mut buf)
            .map_err(|e| format!("Download interrupted (progress saved for resume): {e}"))?;
        if n == 0 {
            break;
        }
        file.write_all(&buf[..n])
            .map_err(|e| format!("Failed writing update data to disk: {e}"))?;
        downloaded += n as u64;
        window_bytes += n as u64;

        let now = Instant::now();
        if now.duration_since(last_emit) >= Duration::from_millis(120) {
            let dt = now.duration_since(window_start).as_secs_f64();
            if dt >= 0.25 {
                let inst_speed = (window_bytes as f64) / dt;
                ema_speed = if ema_speed <= 0.0 {
                    inst_speed
                } else {
                    ema_speed * 0.65 + inst_speed * 0.35
                };
                window_start = now;
                window_bytes = 0;
            }
            let speed_bps = ema_speed.max(0.0) as u64;
            let eta_seconds = total_bytes.and_then(|tot| {
                if speed_bps > 0 && tot >= downloaded {
                    Some((tot - downloaded) / speed_bps)
                } else {
                    None
                }
            });
            on_progress(DownloadProgress {
                downloaded_bytes: downloaded,
                total_bytes,
                speed_bps,
                eta_seconds,
                resumed,
            });
            last_emit = now;
        }
    }

    file.flush()
        .map_err(|e| format!("Failed flushing downloaded file: {e}"))?;
    drop(file);

    if let Some(tot) = total_bytes {
        if downloaded < tot {
            return Err(format!(
                "Download ended early ({downloaded}/{tot} bytes). Click Resume to continue."
            ));
        }
    }

    on_progress(DownloadProgress {
        downloaded_bytes: downloaded,
        total_bytes: total_bytes.or(Some(downloaded)),
        speed_bps: ema_speed.max(0.0) as u64,
        eta_seconds: Some(0),
        resumed,
    });

    finalize_download(part_path, meta_path, final_path, release, downloaded, on_verifying)
}

fn finalize_download<FVerify>(
    part_path: &Path,
    meta_path: &Path,
    final_path: &Path,
    release: &ReleaseInfo,
    downloaded: u64,
    on_verifying: &FVerify,
) -> Result<DownloadOutcome, String>
where
    FVerify: Fn(),
{
    on_verifying();
    let got_sha = sha256_file(part_path)?;
    if let Some(ref want_sha) = release.sha256 {
        if !got_sha.eq_ignore_ascii_case(want_sha) {
            let _ = fs::remove_file(part_path);
            let _ = fs::remove_file(meta_path);
            return Err(format!(
                "Integrity verification failed (SHA-256 mismatch: expected {}, got {}). Corrupted cache was cleared; please retry.",
                &want_sha[..12.min(want_sha.len())],
                &got_sha[..12.min(got_sha.len())]
            ));
        }
    }

    if final_path.exists() {
        let _ = fs::remove_file(final_path);
    }
    fs::rename(part_path, final_path)
        .map_err(|e| format!("Failed finalizing downloaded package: {e}"))?;
    let _ = fs::remove_file(meta_path);

    Ok(DownloadOutcome::Completed {
        path: final_path.to_path_buf(),
        sha256: got_sha,
        total_bytes: downloaded,
    })
}

pub fn dir_size_bytes(path: &Path) -> u64 {
    if !path.exists() {
        return 0;
    }
    let mut total = 0u64;
    let Ok(entries) = fs::read_dir(path) else {
        return 0;
    };
    for entry in entries.flatten() {
        let p = entry.path();
        if let Ok(md) = fs::symlink_metadata(&p) {
            if md.is_file() {
                total = total.saturating_add(md.len());
            } else if md.is_dir() {
                total = total.saturating_add(dir_size_bytes(&p));
            }
        }
    }
    total
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{BufRead, BufReader};
    use std::net::TcpListener;
    use std::sync::atomic::AtomicBool;

    fn spawn_range_test_server(payload: Vec<u8>) -> (String, Arc<AtomicBool>) {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let stop = Arc::new(AtomicBool::new(false));
        let stop_srv = stop.clone();

        std::thread::spawn(move || {
            listener.set_nonblocking(false).ok();
            while !stop_srv.load(Ordering::SeqCst) {
                let Ok((mut stream, _)) = listener.accept() else {
                    break;
                };
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                let mut req_line = String::new();
                if reader.read_line(&mut req_line).is_err() {
                    continue;
                }
                let mut range_start: Option<usize> = None;
                loop {
                    let mut line = String::new();
                    if reader.read_line(&mut line).unwrap_or(0) == 0 || line == "\r\n" {
                        break;
                    }
                    let lower = line.to_ascii_lowercase();
                    if let Some(rest) = lower.strip_prefix("range: bytes=") {
                        if let Some((s, _)) = rest.trim().split_once('-') {
                            range_start = s.parse::<usize>().ok();
                        }
                    }
                }

                let total = payload.len();
                if let Some(start) = range_start {
                    if start < total {
                        let slice = &payload[start..];
                        let header = format!(
                            "HTTP/1.1 206 Partial Content\r\nContent-Length: {}\r\nContent-Range: bytes {}-{}/{}\r\nETag: \"test-etag\"\r\nConnection: close\r\n\r\n",
                            slice.len(),
                            start,
                            total - 1,
                            total
                        );
                        let _ = stream.write_all(header.as_bytes());
                        for chunk in slice.chunks(8192) {
                            if stream.write_all(chunk).is_err() {
                                break;
                            }
                            std::thread::sleep(Duration::from_millis(12));
                        }
                    } else {
                        let _ = stream.write_all(b"HTTP/1.1 416 Range Not Satisfiable\r\nConnection: close\r\n\r\n");
                    }
                } else {
                    let header = format!(
                        "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nETag: \"test-etag\"\r\nConnection: close\r\n\r\n",
                        total
                    );
                    let _ = stream.write_all(header.as_bytes());
                    for chunk in payload.chunks(8192) {
                        if stream.write_all(chunk).is_err() {
                            break;
                        }
                        std::thread::sleep(Duration::from_millis(12));
                    }
                }
            }
        });

        (format!("http://127.0.0.1:{}/pkg.bin", addr.port()), stop)
    }

    #[test]
    fn resumable_download_pauses_and_resumes_with_sha256_check() {
        let payload: Vec<u8> = (0..(256 * 1024)).map(|i| (i % 251) as u8).collect();
        let mut h = Sha256::new();
        h.update(&payload);
        let expected_sha: String = h.finalize().iter().map(|b| format!("{b:02x}")).collect();

        let (url, stop) = spawn_range_test_server(payload.clone());
        let tmp = std::env::temp_dir().join(format!("harogic-ota-dl-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&tmp);

        let release = ReleaseInfo {
            version: "1.99.0".into(),
            tag: "v1.99.0".into(),
            published_at: None,
            release_url: "https://example.com".into(),
            notes_en: "Test".into(),
            notes_zh: None,
            prerelease: false,
            asset_name: "pkg.bin".into(),
            download_url: url,
            mirrors: Vec::new(),
            sha256: Some(expected_sha.clone()),
            size: Some(payload.len() as u64),
            source_kind: "manifest".into(),
        };

        // First run: pause after receiving at least 32 KiB
        let ctrl = Arc::new(AtomicU8::new(CTRL_RUN));
        let ctrl_cb = ctrl.clone();
        let outcome1 = download_release_resumable(
            &tmp,
            &release,
            ctrl.clone(),
            move |p| {
                if p.downloaded_bytes >= 32 * 1024 {
                    ctrl_cb.store(CTRL_PAUSE, Ordering::SeqCst);
                }
            },
            || {},
        )
        .unwrap();

        let paused_bytes = match outcome1 {
            DownloadOutcome::Paused { downloaded_bytes, .. } => downloaded_bytes,
            other => panic!("expected Paused, got {other:?}"),
        };
        assert!(paused_bytes >= 32 * 1024 && paused_bytes < payload.len() as u64);

        // Second run: resume and complete!
        ctrl.store(CTRL_RUN, Ordering::SeqCst);
        let saw_resume = Arc::new(AtomicBool::new(false));
        let saw_resume_cb = saw_resume.clone();
        let outcome2 = download_release_resumable(
            &tmp,
            &release,
            ctrl,
            move |p| {
                if p.resumed {
                    saw_resume_cb.store(true, Ordering::SeqCst);
                }
            },
            || {},
        )
        .unwrap();

        match outcome2 {
            DownloadOutcome::Completed { path, sha256, total_bytes } => {
                assert!(path.is_file());
                assert_eq!(sha256, expected_sha);
                assert_eq!(total_bytes, payload.len() as u64);
                assert!(saw_resume.load(Ordering::SeqCst));
            }
            other => panic!("expected Completed, got {other:?}"),
        }

        stop.store(true, Ordering::SeqCst);
        let _ = fs::remove_dir_all(&tmp);
    }
}
