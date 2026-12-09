(() => {
  const LANG_STORAGE_KEY = "harogic_updater_lang";
  function detectInitialLang() {
    try {
      const saved = localStorage.getItem(LANG_STORAGE_KEY);
      if (saved === "zh" || saved === "en") return saved;
    } catch {
      // ignore storage access issues
    }
    return (navigator.language || "").toLowerCase().startsWith("zh") ? "zh" : "en";
  }

  let lang = detectInitialLang();
  let isZh = lang === "zh";

  const I18N = {
    en: {
      window_title: "Software Update",
      tab_update: "Update",
      tab_settings: "Settings",
      current_prefix: "Current version",
      check_title: "Check for Updates",
      check_desc: "Keep Harogic WebSA up to date with the latest DSP engine, decoders, and stability improvements.",
      checking_title: "Checking for Updates…",
      checking_desc: "Contacting release server to check for the latest version for this platform.",
      uptodate_title: "You're Up to Date",
      uptodate_desc: "Harogic WebSA is running the latest available version.",
      check_err_title: "Update Check Failed",
      check_err_desc: "Unable to reach the update server. Check your network connection or custom feed URL.",
      btn_check_now: "Check Now",
      btn_recheck: "Check Again",
      btn_retry: "Retry",
      btn_release_page: "Release Page",
      whats_new: "Release Notes",
      no_notes: "No detailed release notes provided for this version.",
      btn_download: "Download Update",
      btn_pause: "Pause",
      btn_resume: "Resume Download",
      btn_cancel: "Cancel",
      btn_later: "Later",
      btn_skip: "Skip This Version",
      btn_restart_install: "Restart & Install",
      btn_open_folder: "Open Download Folder",
      btn_open_folder_short: "Open Folder",
      status_downloading: "Downloading update package…",
      status_paused: "Download paused (progress saved)",
      status_verifying: "Verifying SHA-256 integrity…",
      status_ready: "Update verified and ready to install",
      status_installing: "Preparing installer and restarting…",
      status_dl_error: "Download interrupted (resume supported)",
      resumed_badge: "Resumed",
      eta_prefix: "ETA",
      last_checked: "Last checked",
      never_checked: "Not checked yet",
      published: "Published",
      size_label: "Package size",
      group_behavior: "Automatic Updates",
      auto_check: "Check for updates automatically",
      auto_check_desc: "Silently check for new versions shortly after launch without interrupting your workspace.",
      auto_download: "Download updates in background",
      auto_download_desc: "Automatically download verified packages with resume support and notify when ready to install.",
      prerelease: "Include pre-release versions",
      prerelease_desc: "Receive beta and preview builds ahead of stable releases.",
      group_source: "Update Source",
      feed_url: "Custom Feed URL (Optional)",
      feed_placeholder: "Default: GitHub Releases (latest.json / API)",
      feed_hint: "Leave empty to use official GitHub Releases. Supports custom latest.json mirrors or LAN servers.",
      btn_save: "Save",
      group_storage: "Package & Cache",
      info_pkg: "Distribution",
      info_skipped: "Skipped Version",
      info_cache: "Update Cache",
      btn_restore: "Restore",
      btn_clear: "Clear",
      toast_saved: "Settings saved",
      toast_cache_cleared: "Update cache cleared",
      toast_skip_cleared: "Skipped version restored"
    },
    zh: {
      window_title: "软件更新",
      tab_update: "检查更新",
      tab_settings: "更新设置",
      current_prefix: "当前版本",
      check_title: "检查版本更新",
      check_desc: "保持 Harogic WebSA 为最新版本，获取最新 DSP 引擎、解码器与稳定性优化。",
      checking_title: "正在检查更新…",
      checking_desc: "正在连接发布源以检测适用于当前平台的最新版本。",
      uptodate_title: "已是最新版本",
      uptodate_desc: "当前运行的 Harogic WebSA 已是最新可用版本。",
      check_err_title: "检查更新失败",
      check_err_desc: "无法连接到更新服务器，请检查网络连接或自定义更新源地址。",
      btn_check_now: "立即检查",
      btn_recheck: "重新检查",
      btn_retry: "重试",
      btn_release_page: "查看发布页",
      whats_new: "本次更新简介",
      no_notes: "本次发布暂未提供详细更新说明。",
      btn_download: "立即下载更新",
      btn_pause: "暂停下载",
      btn_resume: "继续下载",
      btn_cancel: "取消",
      btn_later: "稍后再说",
      btn_skip: "跳过此版本",
      btn_restart_install: "立即重启并安装",
      btn_open_folder: "打开下载目录",
      btn_open_folder_short: "打开目录",
      status_downloading: "正在下载更新包…",
      status_paused: "下载已暂停（已保留进度，可断点续传）",
      status_verifying: "正在校验文件 SHA-256 完整性…",
      status_ready: "更新包已校验完成，随时可以安装",
      status_installing: "正在准备更新并重启应用…",
      status_dl_error: "下载中断（已保留进度，可继续续传）",
      resumed_badge: "断点续传",
      eta_prefix: "剩余",
      last_checked: "上次检查",
      never_checked: "尚未检查",
      published: "发布于",
      size_label: "安装包大小",
      group_behavior: "自动更新偏好",
      auto_check: "启动时自动检查更新",
      auto_check_desc: "启动后在后台静默检查新版本，无新版本或离线时不会打扰工作。",
      auto_download: "发现新版本时后台自动下载",
      auto_download_desc: "检测到新版本后自动支持断点续传下载，校验完成后再提醒重启安装。",
      prerelease: "接收预发布 / Beta 测试版本",
      prerelease_desc: "提前体验测试版与预览构建。",
      group_source: "更新源配置",
      feed_url: "自定义更新源地址（可选）",
      feed_placeholder: "默认：官方 GitHub Releases（支持 latest.json 与 API）",
      feed_hint: "留空使用官方 GitHub Releases；可填写国内镜像或企业内网 latest.json 地址。",
      btn_save: "保存",
      group_storage: "分发信息与缓存",
      info_pkg: "当前分发包",
      info_skipped: "已跳过版本",
      info_cache: "本地更新缓存",
      btn_restore: "恢复提醒",
      btn_clear: "清理缓存",
      toast_saved: "设置已保存",
      toast_cache_cleared: "已清理更新缓存",
      toast_skip_cleared: "已恢复版本提醒"
    }
  };

  let T = isZh ? I18N.zh : I18N.en;
  const $ = (id) => document.getElementById(id);
  const tauri = window.__TAURI__;

  function applyStaticI18n() {
    isZh = lang === "zh";
    T = isZh ? I18N.zh : I18N.en;
    document.documentElement.lang = isZh ? "zh-CN" : "en";

    $("lbl-window-title").textContent = T.window_title;
    $("lbl-tab-update").textContent = T.tab_update;
    $("lbl-tab-settings").textContent = T.tab_settings;
    $("lbl-whats-new").textContent = T.whats_new;
    $("btn-hero-releases").textContent = T.btn_release_page;
    $("lbl-group-behavior").textContent = T.group_behavior;
    $("lbl-auto-check").textContent = T.auto_check;
    $("lbl-auto-check-desc").textContent = T.auto_check_desc;
    $("lbl-auto-download").textContent = T.auto_download;
    $("lbl-auto-download-desc").textContent = T.auto_download_desc;
    $("lbl-prerelease").textContent = T.prerelease;
    $("lbl-prerelease-desc").textContent = T.prerelease_desc;
    $("lbl-group-source").textContent = T.group_source;
    $("lbl-feed-url").textContent = T.feed_url;
    $("input-feed-url").placeholder = T.feed_placeholder;
    $("lbl-feed-hint").textContent = T.feed_hint;
    $("btn-save-feed").textContent = T.btn_save;
    $("lbl-group-storage").textContent = T.group_storage;
    $("lbl-info-pkg").textContent = T.info_pkg;
    $("lbl-info-skipped").textContent = T.info_skipped;
    $("lbl-info-cache").textContent = T.info_cache;
    $("btn-clear-skipped").textContent = T.btn_restore;
    $("btn-clear-cache").textContent = T.btn_clear;
    $("btn-skip").textContent = T.btn_skip;
    $("btn-cancel-dl").textContent = T.btn_cancel;
    $("btn-open-folder").textContent = T.btn_open_folder_short;
    $("dl-resumed-pill").textContent = T.resumed_badge;

    const btnLang = $("btn-lang");
    if (btnLang) {
      btnLang.textContent = isZh ? "EN" : "中文";
      btnLang.title = isZh ? "Switch to English" : "切换为中文";
    }
  }

  applyStaticI18n();

  let currentSnap = null;
  let toastTimer = null;
  let feedInputDirty = false;

  function showToast(text) {
    const el = $("toast-msg");
    el.textContent = text;
    el.classList.add("visible");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove("visible"), 2200);
  }

  function formatBytes(bytes) {
    if (!bytes || bytes <= 0) return "0 MB";
    if (bytes < 1024 * 1024) {
      return `${(bytes / 1024).toFixed(0)} KB`;
    }
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  }

  function formatSpeed(bps) {
    if (!bps || bps <= 0) return "";
    if (bps >= 1024 * 1024) {
      return `${(bps / (1024 * 1024)).toFixed(1)} MB/s`;
    }
    return `${(bps / 1024).toFixed(0)} KB/s`;
  }

  function formatEta(secs) {
    if (typeof secs !== "number" || !Number.isFinite(secs) || secs < 0) return "";
    if (secs < 60) return `${secs}s`;
    const m = Math.floor(secs / 60);
    const s = secs % 60;
    return `${m}m ${s}s`;
  }

  function formatDate(isoOrEpoch) {
    if (!isoOrEpoch) return "";
    const d = typeof isoOrEpoch === "number" ? new Date(isoOrEpoch * 1000) : new Date(isoOrEpoch);
    if (Number.isNaN(d.getTime())) return String(isoOrEpoch);
    return d.toLocaleDateString(isZh ? "zh-CN" : "en-US", {
      year: "numeric",
      month: "short",
      day: "numeric"
    });
  }

  function formatDateTime(epochSecs) {
    if (!epochSecs) return T.never_checked;
    const d = new Date(epochSecs * 1000);
    if (Number.isNaN(d.getTime())) return T.never_checked;
    return d.toLocaleString(isZh ? "zh-CN" : "en-US", {
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit"
    });
  }

  // Safe lightweight Markdown renderer for Release Notes (no raw HTML injection)
  function escapeHtml(s) {
    return s
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function renderInlineMd(line) {
    let out = escapeHtml(line);
    // Inline code
    out = out.replace(/`([^`]+)`/g, "<code>$1</code>");
    // Bold
    out = out.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    // Markdown links [text](https://...)
    out = out.replace(
      /\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g,
      '<a href="$2" data-ext-url="$2">$1</a>'
    );
    return out;
  }

  function renderMarkdown(md) {
    const raw = (md || "").trim();
    if (!raw) {
      return `<p style="color:#64748b">${escapeHtml(T.no_notes)}</p>`;
    }
    const lines = raw.replace(/\r\n/g, "\n").split("\n");
    const html = [];
    let inList = false;

    const closeList = () => {
      if (inList) {
        html.push("</ul>");
        inList = false;
      }
    };

    for (const rawLine of lines) {
      const line = rawLine.trim();
      if (!line) {
        closeList();
        continue;
      }
      if (/^#{1,4}\s+/.test(line)) {
        closeList();
        const text = line.replace(/^#{1,4}\s+/, "");
        html.push(`<h4>${renderInlineMd(text)}</h4>`);
      } else if (/^[-*•]\s+/.test(line)) {
        if (!inList) {
          html.push("<ul>");
          inList = true;
        }
        const text = line.replace(/^[-*•]\s+/, "");
        html.push(`<li>${renderInlineMd(text)}</li>`);
      } else {
        closeList();
        html.push(`<p>${renderInlineMd(line)}</p>`);
      }
    }
    closeList();
    return html.join("");
  }

  function switchTab(tab) {
    const isSettings = tab === "settings";
    $("tab-update").classList.toggle("active", !isSettings);
    $("tab-update").setAttribute("aria-selected", String(!isSettings));
    $("tab-settings").classList.toggle("active", isSettings);
    $("tab-settings").setAttribute("aria-selected", String(isSettings));
    $("panel-update").hidden = isSettings;
    $("panel-settings").hidden = !isSettings;

    // Footer buttons only shown on Update tab when a release is active
    renderFooter(currentSnap);
  }

  function renderFooter(snap) {
    const isSettings = $("tab-settings").classList.contains("active");
    const btnSkip = $("btn-skip");
    const btnCancel = $("btn-cancel-dl");
    const btnOpenFolder = $("btn-open-folder");
    const btnSecondary = $("btn-secondary");
    const btnPrimary = $("btn-primary");

    btnSkip.hidden = true;
    btnCancel.hidden = true;
    btnOpenFolder.hidden = true;
    btnSecondary.hidden = true;
    btnPrimary.hidden = true;
    btnPrimary.disabled = false;
    btnSecondary.disabled = false;

    if (!snap || isSettings || !snap.release) {
      return;
    }

    const st = snap.status;
    const canSelfReplace = Boolean(snap.target && snap.target.canSelfReplace);

    if (st === "available") {
      btnSkip.hidden = false;
      btnSecondary.hidden = false;
      btnSecondary.textContent = T.btn_later;
      btnSecondary.dataset.action = "close";
      btnPrimary.hidden = false;
      btnPrimary.textContent = T.btn_download;
      btnPrimary.dataset.action = "download";
    } else if (st === "downloading") {
      btnCancel.hidden = false;
      btnPrimary.hidden = false;
      btnPrimary.textContent = T.btn_pause;
      btnPrimary.dataset.action = "pause";
    } else if (st === "paused") {
      btnCancel.hidden = false;
      btnSecondary.hidden = false;
      btnSecondary.textContent = T.btn_later;
      btnSecondary.dataset.action = "close";
      btnPrimary.hidden = false;
      btnPrimary.textContent = T.btn_resume;
      btnPrimary.dataset.action = "download";
    } else if (st === "verifying") {
      btnPrimary.hidden = false;
      btnPrimary.textContent = T.status_verifying;
      btnPrimary.disabled = true;
    } else if (st === "installing") {
      btnPrimary.hidden = false;
      btnPrimary.textContent = T.status_installing;
      btnPrimary.disabled = true;
    } else if (st === "ready") {
      btnSecondary.hidden = false;
      btnSecondary.textContent = T.btn_later;
      btnSecondary.dataset.action = "close";
      if (canSelfReplace) {
        btnOpenFolder.hidden = false;
        btnPrimary.hidden = false;
        btnPrimary.textContent = T.btn_restart_install;
        btnPrimary.dataset.action = "install";
      } else {
        btnPrimary.hidden = false;
        btnPrimary.textContent = T.btn_open_folder;
        btnPrimary.dataset.action = "open-folder";
      }
    } else if (st === "error") {
      if (snap.downloadedBytes > 0) {
        btnCancel.hidden = false;
      }
      btnSecondary.hidden = false;
      btnSecondary.textContent = T.btn_later;
      btnSecondary.dataset.action = "close";
      btnPrimary.hidden = false;
      btnPrimary.textContent = snap.downloadedBytes > 0 ? T.btn_resume : T.btn_retry;
      btnPrimary.dataset.action = "download";
    }
  }

  function renderSnapshot(snap) {
    if (!snap) return;
    currentSnap = snap;

    // Header
    $("lbl-current-ver").textContent = `${T.current_prefix} v${snap.currentVersion}`;
    if (snap.target) {
      $("target-badge").textContent = snap.target.displayLabel;
      $("val-info-pkg").textContent = `${snap.target.displayLabel} (${snap.target.assetFilename})`;
    }

    // Tab indicator dot
    const hasUpdateBadge = Boolean(
      snap.release && ["available", "downloading", "paused", "verifying", "ready"].includes(snap.status)
    );
    $("update-dot").hidden = !hasUpdateBadge;

    // Settings panel sync
    if (snap.settings) {
      $("chk-auto-check").checked = Boolean(snap.settings.autoCheck);
      $("chk-auto-download").checked = Boolean(snap.settings.autoDownload);
      $("chk-prerelease").checked = Boolean(snap.settings.includePrereleases);
      if (!feedInputDirty) {
        $("input-feed-url").value = snap.settings.customFeedUrl || "";
      }
      if (snap.settings.skippedVersion) {
        $("row-skipped").hidden = false;
        $("val-info-skipped").textContent = `v${snap.settings.skippedVersion}`;
      } else {
        $("row-skipped").hidden = true;
      }
    }
    $("val-info-cache").textContent = formatBytes(snap.cacheBytes || 0);

    // Sync active tab when explicitly changed from native menu
    if (snap.activeTab === "settings" && !$("tab-settings").classList.contains("active")) {
      switchTab("settings");
    } else if (snap.activeTab === "update" && !$("tab-update").classList.contains("active")) {
      switchTab("update");
    }

    // Update panel: Release View vs Hero Card
    const showRelease = Boolean(snap.release);
    $("hero-card").hidden = showRelease;
    $("release-view").hidden = !showRelease;

    if (!showRelease) {
      const iconWrap = $("hero-icon-wrap");
      const spinner = $("hero-spinner");
      const svgOk = $("hero-svg-ok");
      const svgIdle = $("hero-svg-idle");
      const svgErr = $("hero-svg-err");
      const errBox = $("hero-error-box");
      const btnHeroCheck = $("btn-hero-check");

      iconWrap.classList.remove("ok", "err");
      spinner.hidden = true;
      svgOk.hidden = true;
      svgIdle.hidden = true;
      svgErr.hidden = true;
      errBox.hidden = true;
      btnHeroCheck.disabled = false;

      if (snap.status === "checking") {
        spinner.hidden = false;
        $("hero-title").textContent = T.checking_title;
        $("hero-desc").textContent = T.checking_desc;
        btnHeroCheck.textContent = T.checking_title;
        btnHeroCheck.disabled = true;
      } else if (snap.status === "up_to_date") {
        iconWrap.classList.add("ok");
        svgOk.hidden = false;
        $("hero-title").textContent = T.uptodate_title;
        $("hero-desc").textContent = T.uptodate_desc;
        btnHeroCheck.textContent = T.btn_recheck;
      } else if (snap.status === "error") {
        iconWrap.classList.add("err");
        svgErr.hidden = false;
        $("hero-title").textContent = T.check_err_title;
        $("hero-desc").textContent = T.check_err_desc;
        errBox.hidden = false;
        errBox.textContent = snap.error || "";
        btnHeroCheck.textContent = T.btn_retry;
      } else {
        svgIdle.hidden = false;
        $("hero-title").textContent = T.check_title;
        $("hero-desc").textContent = T.check_desc;
        btnHeroCheck.textContent = T.btn_check_now;
      }

      const lastChecked = snap.settings ? formatDateTime(snap.settings.lastCheckedAt) : T.never_checked;
      $("hero-meta").textContent = `v${snap.currentVersion} · ${T.last_checked}: ${lastChecked}`;
    } else {
      const rel = snap.release;
      $("ver-current").textContent = `v${snap.currentVersion}`;
      $("ver-remote").textContent = `v${rel.version}`;
      $("ver-prerelease").hidden = !rel.prerelease;
      $("lbl-asset-name").textContent = rel.assetName || "";

      const metaParts = [];
      if (rel.publishedAt) metaParts.push(`${T.published} ${formatDate(rel.publishedAt)}`);
      if (rel.size) metaParts.push(`${T.size_label}: ${formatBytes(rel.size)}`);
      $("ver-meta-line").textContent = metaParts.join(" · ");

      const notesText = (isZh && rel.notesZh) ? rel.notesZh : rel.notesEn;
      $("notes-body").innerHTML = renderMarkdown(notesText);

      // Progress box
      const st = snap.status;
      const showProgress =
        ["downloading", "paused", "verifying", "ready", "installing"].includes(st) ||
        (st === "error" && snap.downloadedBytes > 0);
      $("progress-card").hidden = !showProgress;

      if (showProgress) {
        const fill = $("dl-fill");
        const shimmer = $("dl-shimmer");
        fill.classList.remove("paused", "error");
        shimmer.classList.remove("stopped");

        const pct = Math.max(0, Math.min(100, Number(snap.percent) || 0));
        fill.style.width = `${pct.toFixed(1)}%`;
        $("dl-pct").textContent = `${Math.round(pct)}%`;
        $("dl-resumed-pill").hidden = !(snap.resumed && st === "downloading");

        const totalStr = snap.totalBytes ? formatBytes(snap.totalBytes) : "—";
        $("dl-bytes").textContent = `${formatBytes(snap.downloadedBytes)} / ${totalStr}`;

        if (st === "downloading") {
          $("dl-status-text").textContent = T.status_downloading;
          const speedStr = formatSpeed(snap.speedBps);
          const etaStr = formatEta(snap.etaSeconds);
          $("dl-speed").textContent = [speedStr, etaStr ? `${T.eta_prefix} ${etaStr}` : ""]
            .filter(Boolean)
            .join(" · ");
        } else if (st === "paused") {
          fill.classList.add("paused");
          shimmer.classList.add("stopped");
          $("dl-status-text").textContent = T.status_paused;
          $("dl-speed").textContent = "";
        } else if (st === "verifying") {
          $("dl-status-text").textContent = T.status_verifying;
          $("dl-speed").textContent = "SHA-256";
        } else if (st === "ready") {
          shimmer.classList.add("stopped");
          $("dl-status-text").textContent = T.status_ready;
          $("dl-speed").textContent = "SHA-256 ✓";
        } else if (st === "installing") {
          $("dl-status-text").textContent = T.status_installing;
          $("dl-speed").textContent = "";
        } else if (st === "error") {
          fill.classList.add("error");
          shimmer.classList.add("stopped");
          $("dl-status-text").textContent = T.status_dl_error;
          $("dl-speed").textContent = "";
        }
      }

      // Error banner & readonly notice
      const errBanner = $("release-error-banner");
      if (snap.error) {
        errBanner.hidden = false;
        errBanner.textContent = snap.error;
      } else {
        errBanner.hidden = true;
      }

      const roBanner = $("readonly-banner");
      if (snap.target && !snap.target.canSelfReplace && snap.target.readonlyReason) {
        roBanner.hidden = false;
        roBanner.textContent = snap.target.readonlyReason;
      } else {
        roBanner.hidden = true;
      }
    }

    renderFooter(snap);
  }

  function invoke(cmd, args) {
    if (!tauri?.core?.invoke) return Promise.resolve(null);
    return tauri.core.invoke(cmd, args || {});
  }

  // Tab switching
  $("tab-update").addEventListener("click", () => {
    switchTab("update");
    invoke("updater_set_tab", { tab: "update" }).catch(() => {});
  });
  $("tab-settings").addEventListener("click", () => {
    switchTab("settings");
    invoke("updater_set_tab", { tab: "settings" }).catch(() => {});
  });

  // Language toggle (ZH <-> EN)
  $("btn-lang").addEventListener("click", () => {
    lang = lang === "zh" ? "en" : "zh";
    try {
      localStorage.setItem(LANG_STORAGE_KEY, lang);
    } catch {
      // ignore storage errors
    }
    applyStaticI18n();
    if (currentSnap) {
      renderSnapshot(currentSnap);
    }
  });

  // Close window
  $("btn-close").addEventListener("click", () => {
    invoke("updater_close_window").catch(() => {});
  });

  // Hero & Release buttons
  $("btn-hero-check").addEventListener("click", () => {
    invoke("updater_check_now").catch(() => {});
  });
  $("btn-hero-releases").addEventListener("click", () => {
    invoke("updater_open_release_page").catch(() => {});
  });
  $("btn-release-page").addEventListener("click", () => {
    invoke("updater_open_release_page").catch(() => {});
  });

  // External link clicks inside release notes
  $("notes-body").addEventListener("click", (e) => {
    const link = e.target.closest("a[data-ext-url]");
    if (link) {
      e.preventDefault();
      invoke("updater_open_external_url", { url: link.dataset.extUrl }).catch(() => {});
    }
  });

  // Footer actions
  $("btn-skip").addEventListener("click", () => {
    invoke("updater_skip_version").catch(() => {});
  });
  $("btn-cancel-dl").addEventListener("click", () => {
    invoke("updater_cancel_download").catch(() => {});
  });
  $("btn-open-folder").addEventListener("click", () => {
    invoke("updater_reveal_downloaded").catch(() => {});
  });
  $("btn-secondary").addEventListener("click", (e) => {
    if (e.currentTarget.dataset.action === "close") {
      invoke("updater_close_window").catch(() => {});
    }
  });
  $("btn-primary").addEventListener("click", (e) => {
    const action = e.currentTarget.dataset.action;
    if (action === "download") {
      invoke("updater_start_download").catch(() => {});
    } else if (action === "pause") {
      invoke("updater_pause_download").catch(() => {});
    } else if (action === "install") {
      invoke("updater_install_and_restart").catch(() => {});
    } else if (action === "open-folder") {
      invoke("updater_reveal_downloaded").catch(() => {});
    }
  });

  // Settings persistence
  async function persistSettings(showFeedback) {
    const autoCheck = $("chk-auto-check").checked;
    const autoDownload = $("chk-auto-download").checked;
    const includePrereleases = $("chk-prerelease").checked;
    const customFeedUrl = $("input-feed-url").value.trim();
    feedInputDirty = false;
    await invoke("updater_update_settings", {
      autoCheck,
      autoDownload,
      includePrereleases,
      customFeedUrl
    });
    if (showFeedback) {
      showToast(T.toast_saved);
    }
  }

  $("chk-auto-check").addEventListener("change", () => persistSettings(true).catch(() => {}));
  $("chk-auto-download").addEventListener("change", () => persistSettings(true).catch(() => {}));
  $("chk-prerelease").addEventListener("change", () => persistSettings(true).catch(() => {}));
  $("input-feed-url").addEventListener("input", () => {
    feedInputDirty = true;
  });
  $("btn-save-feed").addEventListener("click", () => persistSettings(true).catch(() => {}));
  $("input-feed-url").addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      persistSettings(true).catch(() => {});
    }
  });

  $("btn-clear-skipped").addEventListener("click", async () => {
    await invoke("updater_clear_skipped_version").catch(() => {});
    showToast(T.toast_skip_cleared);
  });

  $("btn-clear-cache").addEventListener("click", async () => {
    try {
      await invoke("updater_clear_cache");
      showToast(T.toast_cache_cleared);
    } catch (err) {
      showToast(String(err));
    }
  });

  // Subscribe to Tauri state updates
  async function init() {
    if (!tauri?.core?.invoke || !tauri?.event?.listen) return;
    try {
      await tauri.event.listen("updater-state-changed", (ev) => {
        renderSnapshot(ev.payload);
      });
      await tauri.event.listen("updater-install-error", (ev) => {
        const banner = $("release-error-banner");
        banner.hidden = false;
        banner.textContent = String(ev.payload || "Install failed");
      });
      const initial = await tauri.core.invoke("updater_get_snapshot");
      if (initial) {
        renderSnapshot(initial);
      }
    } catch (err) {
      console.error("Updater IPC error:", err);
    }
  }

  init();
})();
