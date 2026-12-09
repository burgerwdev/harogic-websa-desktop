(() => {
  const isZh = (navigator.language || "").toLowerCase().startsWith("zh");

  const I18N = {
    en: {
      subtitle: "RF Spectrum Analyzer · Real-Time SDR Engine",
      stage_runtime: "Runtime",
      stage_image: "OCI Cache",
      stage_sandbox: "Sandbox",
      stage_ready: "WebSA",
      native_stage_runtime: "Runtime",
      native_stage_usb: "USB & SDK",
      native_stage_engine: "Engine",
      native_stage_ready: "WebSA",
      scanning_usb: "Scanning USB…",
      usb_connected: "SAN-90 Connected",
      usb_standby: "Standby · Hot-Plug",
      usb_warn: "USB Permission",
      logs: "Logs",
      copy: "Copy",
      copied: "Copied",
      hide: "Hide",
      diag_title: "Runtime Diagnostics",
      err_title: "Startup Error",
      quit: "Quit",
      retry: "Retry Startup",
      waiting_logs: "Waiting for runtime output…",
      stages: {
        init: ["Initializing desktop runtime…", "Checking bundle integrity and system capabilities"],
        entitlement: ["Verifying Apple Hypervisor entitlement…", "Ensuring bin/websa-vm has com.apple.security.hypervisor"],
        usb: ["Scanning HAROGIC USB analyzer…", "Checking user-space IOKit / libusb access"],
        image_check: ["Checking offline OCI image cache…", "Verifying SHA-256 digest of local EROFS store"],
        image_load: [
          "First launch: building offline EROFS image cache…",
          "Optimizing DSP & 60+ decoders (one-time ~5–15s; next launch ~1s)"
        ],
        sandbox: ["Starting gvx (gVisor) sandbox & zero-copy USB bridge…", "Allocating 32 MiB shared-memory ring buffer"],
        waiting_http: ["Waiting for WebSA DSP engine…", "Connecting to local API & WebSocket server"],
        ready: ["Harogic WebSA is ready", "Opening spectrum analyzer workspace…"]
      }
    },
    zh: {
      subtitle: "实时频谱分析仪 · 高速零拷贝 SDR 引擎",
      stage_runtime: "运行环境",
      stage_image: "离线镜像",
      stage_sandbox: "安全沙盒",
      stage_ready: "分析引擎",
      native_stage_runtime: "运行环境",
      native_stage_usb: "硬件接口",
      native_stage_engine: "本地服务",
      native_stage_ready: "分析引擎",
      scanning_usb: "扫描 USB 设备…",
      usb_connected: "已检测到 SAN-90",
      usb_standby: "待机 · 支持热插拔",
      usb_warn: "USB 权限受限",
      logs: "运行日志",
      copy: "复制",
      copied: "已复制",
      hide: "收起",
      diag_title: "运行诊断日志",
      err_title: "启动失败",
      quit: "退出",
      retry: "重试启动",
      waiting_logs: "等待运行输出…",
      stages: {
        init: ["正在初始化桌面运行环境…", "校验应用组件完整性与系统虚拟化支持"],
        entitlement: ["正在校验 Apple Hypervisor 权限…", "确保 bin/websa-vm 具备 com.apple.security.hypervisor 签名"],
        usb: ["正在扫描 HAROGIC USB 频谱仪…", "检测用户态 USB 直通通道"],
        image_check: ["正在检查离线 OCI 镜像缓存…", "比对本地 EROFS 缓存哈希校验值"],
        image_load: [
          "首次启动：正在构建离线 EROFS 镜像缓存…",
          "正在优化 DSP 与全量解码器（仅首次约 5–15 秒，后续启动仅需约 1 秒）"
        ],
        sandbox: ["正在启动 gvx（gVisor）沙盒与零拷贝 USB 桥接…", "分配 32 MiB 共享内存环形缓冲区"],
        waiting_http: ["正在等待 WebSA 频谱引擎就绪…", "连接本地 HTTP / WebSocket 实时服务"],
        ready: ["Harogic WebSA 已就绪", "正在进入频谱分析工作台…"]
      }
    }
  };

  const T = isZh ? I18N.zh : I18N.en;

  const $ = (id) => document.getElementById(id);
  const shellEl = $("splash-shell");
  const platformBadgeEl = $("platform-badge");
  const subtitleEl = $("brand-subtitle");
  const usbPillEl = $("usb-pill");
  const usbLabelEl = $("usb-label");
  const teleModeEl = $("tele-mode");
  const teleEndpointEl = $("tele-endpoint");
  const teleStateEl = $("tele-state");
  const statusPrimaryEl = $("status-primary");
  const statusDetailEl = $("status-detail");
  const progressPctEl = $("progress-pct");
  const progressElapsedEl = $("progress-elapsed");
  const progressFillEl = $("progress-fill");
  const progressTrackEl = document.querySelector(".progress-track");
  const footerMetaEl = $("footer-meta");
  const drawerEl = $("drawer");
  const drawerIndicatorEl = $("drawer-indicator");
  const drawerTitleEl = $("drawer-title");
  const errorBannerEl = $("error-banner");
  const errorHeadlineEl = $("error-headline");
  const errorHintEl = $("error-hint");
  const errorActionsEl = $("error-actions");
  const logViewerEl = $("log-viewer");
  const btnClose = $("btn-close");
  const btnToggleLogs = $("btn-toggle-logs");
  const btnCopyLogs = $("btn-copy-logs");
  const btnCloseDrawer = $("btn-close-drawer");
  const btnRetry = $("btn-retry");
  const btnQuit = $("btn-quit");

  // Apply localized static labels
  subtitleEl.textContent = T.subtitle;
  usbLabelEl.textContent = T.scanning_usb;
  $("lbl-logs").textContent = T.logs;
  btnCopyLogs.textContent = T.copy;
  btnCloseDrawer.textContent = T.hide;
  drawerTitleEl.textContent = T.diag_title;
  btnQuit.textContent = T.quit;
  btnRetry.textContent = T.retry;
  logViewerEl.textContent = T.waiting_logs;
  document.querySelectorAll("[data-i18n]").forEach((el) => {
    const key = el.getAttribute("data-i18n");
    if (T[key]) el.textContent = T[key];
  });

  // Boot state & animation telemetry
  let startTime = performance.now();
  let targetProgress = 5;
  let displayProgress = 5;
  let bootError = false;
  let bootReady = false;
  let currentBackend = "vm";
  const logLines = [];

  const stageOrder = ["runtime", "image", "sandbox", "ready"];

  function applyBackendStageLabels(backend) {
    if (!backend || backend === currentBackend) return;
    currentBackend = backend;
    const labelMap =
      backend === "native"
        ? {
            runtime: T.native_stage_runtime,
            image: T.native_stage_usb,
            sandbox: T.native_stage_engine,
            ready: T.native_stage_ready
          }
        : {
            runtime: T.stage_runtime,
            image: T.stage_image,
            sandbox: T.stage_sandbox,
            ready: T.stage_ready
          };
    document.querySelectorAll(".stage-pill").forEach((el) => {
      const key = el.dataset.stage;
      const nameEl = el.querySelector(".stage-name");
      if (nameEl && labelMap[key]) {
        nameEl.textContent = labelMap[key];
      }
    });
  }

  function mapStepToPipelineStage(step) {
    if (currentBackend === "native") {
      switch (step) {
        case "init":
          return "runtime";
        case "usb":
        case "entitlement":
          return "image";
        case "sandbox":
        case "waiting_http":
          return "sandbox";
        case "ready":
          return "ready";
        default:
          return "runtime";
      }
    }
    switch (step) {
      case "init":
      case "entitlement":
      case "usb":
        return "runtime";
      case "image_check":
      case "image_load":
        return "image";
      case "sandbox":
      case "waiting_http":
        return "sandbox";
      case "ready":
        return "ready";
      default:
        return "runtime";
    }
  }

  function updateStagePills(pipelineStage, isError) {
    const curIdx = stageOrder.indexOf(pipelineStage);
    document.querySelectorAll(".stage-pill").forEach((el) => {
      const idx = stageOrder.indexOf(el.dataset.stage);
      el.classList.remove("active", "done", "error");
      if (isError && idx === curIdx) {
        el.classList.add("error");
      } else if (idx < curIdx || (pipelineStage === "ready" && idx === curIdx && !isError)) {
        el.classList.add("done");
      } else if (idx === curIdx) {
        el.classList.add("active");
      }
    });
  }

  function appendLog(line) {
    if (!line) return;
    logLines.push(line);
    if (logLines.length > 400) logLines.splice(0, logLines.length - 400);
    logViewerEl.textContent = logLines.join("\n");
    logViewerEl.scrollTop = logViewerEl.scrollHeight;
  }

  function applyBootEvent(ev) {
    if (!ev) return;

    if (ev.backend) {
      applyBackendStageLabels(ev.backend);
    }
    if (ev.platformLabel) {
      platformBadgeEl.textContent = ev.platformLabel;
    }
    if (ev.transportLabel) {
      teleModeEl.textContent = ev.transportLabel;
    }
    if (ev.endpoint) {
      teleEndpointEl.textContent = ev.endpoint;
    }
    if (ev.footerMeta) {
      footerMetaEl.textContent = ev.footerMeta;
    }

    if (ev.usbStatus) {
      usbPillEl.classList.remove("scanning", "connected", "standby", "warn");
      if (ev.usbStatus === "connected") {
        usbPillEl.classList.add("connected");
        usbLabelEl.textContent = ev.usbLabel || T.usb_connected;
      } else if (ev.usbStatus === "standby") {
        usbPillEl.classList.add("standby");
        usbLabelEl.textContent = T.usb_standby;
      } else if (ev.usbStatus === "warn") {
        usbPillEl.classList.add("warn");
        usbLabelEl.textContent = T.usb_warn;
      } else {
        usbPillEl.classList.add("scanning");
        usbLabelEl.textContent = T.scanning_usb;
      }
    }

    if (Array.isArray(ev.logs) && ev.logs.length > 0 && logLines.length === 0) {
      ev.logs.forEach(appendLog);
    }
    if (ev.logLine) {
      appendLog(ev.logLine);
    }

    if (typeof ev.percent === "number") {
      targetProgress = Math.max(targetProgress, Math.min(100, ev.percent));
    }

    if (ev.error) {
      bootError = true;
      shellEl.classList.add("has-error");
      progressFillEl.classList.add("error");
      teleStateEl.textContent = "FAULT";
      const pipe = mapStepToPipelineStage(ev.step || "sandbox");
      updateStagePills(pipe, true);

      statusPrimaryEl.textContent = T.err_title;
      statusDetailEl.textContent = ev.error;

      drawerIndicatorEl.classList.add("error");
      drawerTitleEl.textContent = T.err_title;
      errorBannerEl.hidden = false;
      errorHeadlineEl.textContent = ev.error;
      errorHintEl.textContent = ev.hint || "";
      errorActionsEl.hidden = false;
      openDrawer(true);
      return;
    }

    bootError = false;
    shellEl.classList.remove("has-error");
    progressFillEl.classList.remove("error");

    const step = ev.step || "init";
    const pipe = mapStepToPipelineStage(step);
    updateStagePills(pipe, false);

    const localized = T.stages[step];
    if (localized) {
      statusPrimaryEl.textContent = ev.titleOverride || localized[0];
      statusDetailEl.textContent = ev.detailOverride || localized[1];
    } else if (ev.titleOverride) {
      statusPrimaryEl.textContent = ev.titleOverride;
      if (ev.detailOverride) statusDetailEl.textContent = ev.detailOverride;
    }

    if (step === "ready") {
      bootReady = true;
      targetProgress = 100;
      teleStateEl.textContent = "LOCKED · READY";
    } else if (step === "image_load") {
      teleStateEl.textContent = "CACHING EROFS";
    } else if (step === "sandbox" || step === "waiting_http") {
      if (currentBackend === "native") {
        teleStateEl.textContent = "STARTING NATIVE";
      } else if ((ev.platformLabel || "").includes("WHPX")) {
        teleStateEl.textContent = "BOOTING WHPX";
      } else if ((ev.platformLabel || "").includes("HVF")) {
        teleStateEl.textContent = "BOOTING HVF";
      } else {
        teleStateEl.textContent = "BOOTING GVX";
      }
    } else {
      teleStateEl.textContent = "CHECKING";
    }
  }

  function openDrawer(show) {
    drawerEl.classList.toggle("open", show);
    drawerEl.setAttribute("aria-hidden", show ? "false" : "true");
  }

  btnToggleLogs.addEventListener("click", () => {
    openDrawer(!drawerEl.classList.contains("open"));
  });

  btnCloseDrawer.addEventListener("click", () => {
    openDrawer(false);
  });

  btnCopyLogs.addEventListener("click", async () => {
    const text = logLines.join("\n") || statusDetailEl.textContent || "";
    try {
      await navigator.clipboard.writeText(text);
      btnCopyLogs.textContent = T.copied;
      setTimeout(() => { btnCopyLogs.textContent = T.copy; }, 1400);
    } catch {
      // ignore clipboard errors in restricted contexts
    }
  });

  const tauri = window.__TAURI__;

  btnClose.addEventListener("click", () => {
    if (tauri?.core?.invoke) {
      tauri.core.invoke("cancel_and_quit").catch(() => {});
    }
  });

  btnQuit.addEventListener("click", () => {
    if (tauri?.core?.invoke) {
      tauri.core.invoke("cancel_and_quit").catch(() => {});
    }
  });

  btnRetry.addEventListener("click", () => {
    bootError = false;
    bootReady = false;
    startTime = performance.now();
    targetProgress = 5;
    displayProgress = 5;
    logLines.length = 0;
    logViewerEl.textContent = T.waiting_logs;
    errorBannerEl.hidden = true;
    errorActionsEl.hidden = true;
    drawerIndicatorEl.classList.remove("error");
    drawerTitleEl.textContent = T.diag_title;
    openDrawer(false);
    if (tauri?.core?.invoke) {
      tauri.core.invoke("retry_startup").catch(() => {});
    }
  });

  // Subscribe to Tauri events & fetch initial state to eliminate race conditions
  async function connectTauri() {
    if (!tauri?.core?.invoke || !tauri?.event?.listen) {
      return;
    }
    try {
      await tauri.event.listen("boot-update", (event) => {
        applyBootEvent(event.payload);
      });
      await tauri.event.listen("boot-log", (event) => {
        if (typeof event.payload === "string") {
          appendLog(event.payload);
        }
      });
      const initial = await tauri.core.invoke("get_boot_state");
      if (initial) {
        applyBootEvent(initial);
      }
    } catch (err) {
      appendLog("IPC init warning: " + String(err));
    }
  }
  connectTauri();

  // =========================================================================
  // High-DPI Live Animated RF Spectrum Analyzer Canvas
  // =========================================================================
  const canvas = $("rf-canvas");
  const ctx = canvas.getContext("2d");
  const NUM_BINS = 160;
  const trace = new Float32Array(NUM_BINS);
  const maxHold = new Float32Array(NUM_BINS);
  for (let i = 0; i < NUM_BINS; i++) {
    trace[i] = 0.14;
    maxHold[i] = 0.16;
  }

  let cw = 520;
  let ch = 144;
  function resizeCanvas() {
    const dpr = Math.min(window.devicePixelRatio || 1, 2.5);
    const rect = canvas.getBoundingClientRect();
    cw = Math.max(100, rect.width);
    ch = Math.max(60, rect.height);
    canvas.width = Math.round(cw * dpr);
    canvas.height = Math.round(ch * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }
  resizeCanvas();
  window.addEventListener("resize", resizeCanvas);

  // Synthesize smooth realistic RF spectrum with main carrier + sidebands + noise floor
  function gaussian(x, mu, sigma) {
    const d = (x - mu) / sigma;
    return Math.exp(-0.5 * d * d);
  }

  let lastFrameAt = 0;
  function renderFrame(now) {
    if (now - lastFrameAt < 32) {
      requestAnimationFrame(renderFrame);
      return;
    }
    lastFrameAt = now;
    const t = now * 0.001;

    // Smoothly interpolate progress display + elapsed seconds
    if (!bootError && !bootReady) {
      // Gentle creep so progress never looks frozen during one-time OCI extraction
      if (displayProgress < targetProgress) {
        displayProgress += Math.max(0.25, (targetProgress - displayProgress) * 0.12);
      } else if (displayProgress < 92) {
        displayProgress += 0.025;
      }
    } else if (bootReady) {
      displayProgress += (100 - displayProgress) * 0.25;
    }

    const shownPct = Math.min(100, Math.round(displayProgress));
    progressFillEl.style.width = `${displayProgress.toFixed(1)}%`;
    progressPctEl.textContent = `${shownPct}%`;
    progressTrackEl.setAttribute("aria-valuenow", String(shownPct));
    if (!bootError && !bootReady) {
      progressElapsedEl.textContent = `${((now - startTime) / 1000).toFixed(1)}s`;
    }

    // Update spectrum bins
    const lockFactor = Math.min(1, displayProgress / 90);
    const mainPos = 0.5 + Math.sin(t * 0.9) * 0.015 * (1 - lockFactor * 0.85);
    const leftHarmonic = 0.27 + Math.sin(t * 0.55) * 0.012;
    const rightHarmonic = 0.72 + Math.cos(t * 0.65) * 0.012;
    const sweepX = (t * 0.34) % 1.0;

    let peakVal = 0;
    let peakIdx = Math.floor(NUM_BINS / 2);

    for (let i = 0; i < NUM_BINS; i++) {
      const u = i / (NUM_BINS - 1);
      // Realistic noise floor + subtle flicker
      const n1 = Math.sin(i * 1.73 + t * 9.5) * 0.5 + Math.cos(i * 3.11 - t * 6.2) * 0.5;
      const n2 = Math.sin(i * 7.3 + t * 14.1) * 0.5;
      const floor = 0.15 + 0.045 * n1 + 0.025 * n2;

      // Primary carrier grows crisper as boot progresses
      const mainAmp = (0.34 + 0.38 * lockFactor) * (1 + 0.03 * Math.sin(t * 5.2));
      const mainPeak = mainAmp * gaussian(u, mainPos, 0.026 - 0.008 * lockFactor);

      // Sideband peaks
      const side1 = (0.24 + 0.06 * Math.sin(t * 2.1)) * gaussian(u, leftHarmonic, 0.018);
      const side2 = (0.29 + 0.05 * Math.cos(t * 1.7)) * gaussian(u, rightHarmonic, 0.02);
      const spur1 = 0.12 * gaussian(u, 0.16, 0.012) * (0.6 + 0.4 * Math.sin(t * 3.3));
      const spur2 = 0.14 * gaussian(u, 0.85, 0.015) * (0.6 + 0.4 * Math.cos(t * 2.8));

      const target = Math.min(0.88, Math.max(0.06, floor + mainPeak + side1 + side2 + spur1 + spur2));
      trace[i] = trace[i] * 0.66 + target * 0.34;
      maxHold[i] = Math.max(trace[i] + 0.02, maxHold[i] * 0.9965);

      if (trace[i] > peakVal) {
        peakVal = trace[i];
        peakIdx = i;
      }
    }

    // Clear canvas
    ctx.clearRect(0, 0, cw, ch);

    // Draw RF Graticule Grid
    ctx.save();
    ctx.strokeStyle = "rgba(34, 197, 94, 0.10)";
    ctx.lineWidth = 1;
    const rows = 4;
    const cols = 8;
    for (let r = 1; r < rows; r++) {
      const y = Math.round((ch * r) / rows) + 0.5;
      ctx.beginPath();
      ctx.moveTo(0, y);
      ctx.lineTo(cw, y);
      ctx.stroke();
    }
    for (let c = 1; c < cols; c++) {
      const x = Math.round((cw * c) / cols) + 0.5;
      ctx.beginPath();
      ctx.moveTo(x, 0);
      ctx.lineTo(x, ch);
      ctx.stroke();
    }

    // Subtle center frequency dashed line
    ctx.strokeStyle = "rgba(56, 189, 248, 0.18)";
    ctx.setLineDash([4, 4]);
    ctx.beginPath();
    ctx.moveTo(Math.round(cw * 0.5) + 0.5, 0);
    ctx.lineTo(Math.round(cw * 0.5) + 0.5, ch);
    ctx.stroke();
    ctx.setLineDash([]);

    // Soft sweeping beam while booting
    if (!bootError && !bootReady) {
      const sx = sweepX * cw;
      const beamGrad = ctx.createLinearGradient(sx - 50, 0, sx + 8, 0);
      beamGrad.addColorStop(0, "rgba(56, 189, 248, 0)");
      beamGrad.addColorStop(0.85, "rgba(56, 189, 248, 0.09)");
      beamGrad.addColorStop(1, "rgba(0, 230, 118, 0.18)");
      ctx.fillStyle = beamGrad;
      ctx.fillRect(sx - 50, 0, 58, ch);
    }

    const padTop = 24;
    const padBottom = 18;
    const plotH = ch - padTop - padBottom;
    const toY = (v) => ch - padBottom - v * plotH;

    // Draw Max-Hold ghost trace
    ctx.beginPath();
    for (let i = 0; i < NUM_BINS; i++) {
      const x = (i / (NUM_BINS - 1)) * cw;
      const y = toY(maxHold[i]);
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    }
    ctx.strokeStyle = bootError ? "rgba(251, 113, 133, 0.25)" : "rgba(56, 189, 248, 0.26)";
    ctx.lineWidth = 1.1;
    ctx.stroke();

    // Draw Area Fill under main spectrum trace
    const areaGrad = ctx.createLinearGradient(0, padTop, 0, ch);
    if (bootError) {
      areaGrad.addColorStop(0, "rgba(251, 113, 133, 0.32)");
      areaGrad.addColorStop(1, "rgba(251, 113, 133, 0.0)");
    } else {
      areaGrad.addColorStop(0, "rgba(0, 255, 106, 0.34)");
      areaGrad.addColorStop(0.6, "rgba(0, 230, 118, 0.09)");
      areaGrad.addColorStop(1, "rgba(56, 189, 248, 0.0)");
    }

    ctx.beginPath();
    ctx.moveTo(0, ch);
    for (let i = 0; i < NUM_BINS; i++) {
      const x = (i / (NUM_BINS - 1)) * cw;
      const y = toY(trace[i]);
      ctx.lineTo(x, y);
    }
    ctx.lineTo(cw, ch);
    ctx.closePath();
    ctx.fillStyle = areaGrad;
    ctx.fill();

    // Draw Primary Glowing Phosphor Spectrum Trace
    const strokeGrad = ctx.createLinearGradient(0, 0, cw, 0);
    if (bootError) {
      strokeGrad.addColorStop(0, "#f43f5e");
      strokeGrad.addColorStop(0.5, "#fb7185");
      strokeGrad.addColorStop(1, "#f43f5e");
    } else {
      strokeGrad.addColorStop(0, "#06b6d4");
      strokeGrad.addColorStop(0.3, "#00e676");
      strokeGrad.addColorStop(0.5, "#4ade80");
      strokeGrad.addColorStop(0.75, "#00ff6a");
      strokeGrad.addColorStop(1, "#38bdf8");
    }

    ctx.beginPath();
    for (let i = 0; i < NUM_BINS; i++) {
      const x = (i / (NUM_BINS - 1)) * cw;
      const y = toY(trace[i]);
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    }
    ctx.shadowColor = bootError ? "rgba(251, 113, 133, 0.7)" : "rgba(0, 255, 106, 0.72)";
    ctx.shadowBlur = 10;
    ctx.strokeStyle = strokeGrad;
    ctx.lineWidth = 2;
    ctx.lineJoin = "round";
    ctx.stroke();

    // Draw Peak Carrier Marker Diamond
    const px = (peakIdx / (NUM_BINS - 1)) * cw;
    const py = toY(peakVal);
    ctx.shadowColor = bootError ? "rgba(251, 113, 133, 0.9)" : "rgba(250, 204, 21, 0.9)";
    ctx.shadowBlur = 8;
    ctx.fillStyle = "#080d16";
    ctx.strokeStyle = bootError ? "#fb7185" : "#facc15";
    ctx.lineWidth = 1.8;
    ctx.beginPath();
    ctx.moveTo(px, py - 5.5);
    ctx.lineTo(px + 5, py);
    ctx.lineTo(px, py + 5.5);
    ctx.lineTo(px - 5, py);
    ctx.closePath();
    ctx.fill();
    ctx.stroke();

    ctx.restore();
    requestAnimationFrame(renderFrame);
  }

  requestAnimationFrame(renderFrame);
})();
