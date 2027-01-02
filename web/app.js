(() => {
  "use strict";

  const TOKEN = document.querySelector('meta[name="sdvr-token"]').content;
  const $ = (selector) => document.querySelector(selector);
  const $$ = (selector) => Array.from(document.querySelectorAll(selector));

  const STAGE_KO = {
    queued: "대기",
    prepare: "안전 확인",
    imaging: "카드 이미지 생성",
    hash: "이미지 SHA-256 검증",
    analyze: "분석 준비",
    directory: "디렉터리 분석",
    carving: "미할당 영역 카빙",
    reassembly: "조각 재조립",
    decode: "디코딩·손상 분류",
    dedupe: "중복 정리",
    report: "포렌식 리포트",
    complete: "완료",
    paused: "중단됨",
    error: "오류",
  };
  const ORIGIN_KO = {
    existing: "기존 파일",
    directory: "삭제 기록",
    carved: "카빙",
    reassembled: "재조립",
  };
  const KIND_KO = { video: "영상", image: "사진", audio: "음성", document: "문서", other: "기타" };
  const STATUS_KO = { healthy: "정상", partial: "일부 손상", failed: "손상", pending: "분석 중" };
  const ANALYSIS_STAGES = new Set(["directory", "carving", "reassembly", "decode", "dedupe", "report"]);

  const state = {
    devices: [],
    deviceId: null,
    imageRoot: "",
    recoveryRoot: "",
    tools: {},
    destOk: false,
    destSeq: 0,
    incompleteSessions: [],
    recentSessions: [],
    currentView: "home",
    jobId: null,
    jobTimer: null,
    currentJob: null,
    liveItems: [],
    lastLiveAt: 0,
    liveLoading: false,
    pausedMeta: null,
    passwordAction: null,
    sessionId: null,
    session: null,
    stats: null,
    items: [],
    selected: new Set(),
    loadSeq: 0,
    recoveryDone: null,
    deviceTimer: null,
  };

  function esc(value) {
    return String(value ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");
  }

  function formatBytes(value) {
    let number = Number(value || 0);
    const units = ["B", "KB", "MB", "GB", "TB"];
    let index = 0;
    while (number >= 1024 && index < units.length - 1) {
      number /= 1024;
      index += 1;
    }
    return index === 0 ? `${Math.round(number)} B` : `${number.toFixed(number >= 100 ? 0 : 1)} ${units[index]}`;
  }

  function formatDate(value) {
    if (!value) return "날짜 없음";
    return String(value).slice(0, 16).replace("T", " ");
  }

  function formatDuration(seconds) {
    if (seconds === null || seconds === undefined || Number.isNaN(Number(seconds))) return "";
    const total = Math.max(0, Math.floor(Number(seconds)));
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    return h > 0 ? `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}` : `${m}:${String(s).padStart(2, "0")}`;
  }

  function mediaUrl(path, params = {}) {
    const search = new URLSearchParams(params);
    search.set("t", TOKEN);
    return `${path}?${search.toString()}`;
  }

  async function api(path, options = {}) {
    const { method = "GET", body = null } = options;
    const headers = { "X-SDVR-Token": TOKEN };
    let payload;
    if (body !== null) {
      headers["Content-Type"] = "application/json";
      payload = JSON.stringify(body);
    }
    let response;
    try {
      response = await fetch(path, { method, headers, body: payload });
    } catch (error) {
      throw new Error("로컬 앱 서버에 연결할 수 없습니다.");
    }
    let data = {};
    try {
      data = await response.json();
    } catch (error) {
      data = {};
    }
    if (!response.ok) {
      throw new Error(data.error || `요청 실패 (${response.status})`);
    }
    return data;
  }

  function nativeBridge() {
    return window.sdvrBridge && window.sdvrBridge.available ? window.sdvrBridge : null;
  }

  function notifyNative(title, body) {
    try {
      nativeBridge()?.notify(title, body);
    } catch (error) {
      // Notifications are optional; recovery must continue if the native hook fails.
    }
  }

  function setNativeProgress(value) {
    try {
      nativeBridge()?.setProgress(value);
    } catch (error) {
      // Dock progress is optional.
    }
  }

  async function chooseFolder(purpose, defaultPath) {
    const bridge = nativeBridge();
    if (bridge && typeof bridge.pickFolder === "function") {
      const path = await bridge.pickFolder(purpose, defaultPath || "");
      return { path };
    }
    return api("/api/pick-folder", { method: "POST", body: { purpose } });
  }

  let toastTimer = null;
  function toast(message, isError = false) {
    const node = $("#toast");
    node.textContent = message;
    node.classList.toggle("error", isError);
    node.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { node.hidden = true; }, isError ? 7000 : 4200);
  }

  function setBusy(visible, text = "처리 중…") {
    $("#busyText").textContent = text;
    $("#busyOverlay").hidden = !visible;
  }

  function showView(name) {
    state.currentView = name;
    $("#homeView").hidden = name !== "home";
    $("#progressView").hidden = name !== "progress";
    $("#resultsView").hidden = name !== "results";
  }

  function requiredToolsReady() {
    return Boolean(state.tools.ddrescue && state.tools.ffmpeg && state.tools.ffprobe);
  }

  function renderToolStatus() {
    const container = $("#toolStatus");
    const chips = [
      ["ddrescue", "ddrescue", true],
      ["ffmpeg", "ffmpeg", true],
      ["로컬 AI", "vision", false],
    ];
    container.innerHTML = chips.map(([label, key, required]) => {
      const ok = Boolean(state.tools[key]);
      const cls = ok ? "chip ok" : (required ? "chip warn" : "chip");
      return `<span class="${cls}">${label} ${ok ? "준비" : "없음"}</span>`;
    }).join("");
    const warning = $("#toolWarning");
    const missing = [];
    if (!state.tools.ddrescue) missing.push("ddrescue");
    if (!state.tools.ffmpeg) missing.push("ffmpeg");
    if (!state.tools.ffprobe) missing.push("ffprobe");
    if (missing.length) {
      warning.textContent = `필수 도구가 앱에 포함되지 않았습니다: ${missing.join(", ")}. 앱을 다시 빌드하거나 설치된 도구를 확인하세요.`;
      warning.hidden = false;
    } else {
      warning.hidden = true;
    }
    if (!state.tools.vision) {
      const note = document.createElement("span");
      note.className = "chip";
      note.textContent = "장면 검색 제한";
      container.appendChild(note);
    }
  }

  function renderDevices() {
    const area = $("#deviceArea");
    if (!state.devices.length) {
      area.innerHTML = `<div class="empty-soft">SD 카드를 찾지 못했습니다.<br>리더기에 카드를 꽂고 <b>다시 감지</b>를 누르세요.</div>`;
      state.deviceId = null;
      updateStartButton();
      return;
    }
    if (!state.devices.some((item) => item.device_id === state.deviceId)) {
      state.deviceId = state.devices[0].device_id;
    }
    area.innerHTML = state.devices.map((device) => {
      const selected = device.device_id === state.deviceId;
      const badges = [];
      if (device.builtin_sd) badges.push('<span class="badge blue">내장 SD 슬롯</span>');
      badges.push(`<span class="badge">${esc(device.bus_protocol || "unknown")}</span>`);
      return `
        <div class="device-card ${selected ? "selected" : ""}" data-device="${esc(device.device_id)}" role="button" tabindex="0">
          <div class="device-icon" aria-hidden="true">SD</div>
          <div class="device-main">
            <div class="device-name">${esc(device.media_name || device.device_id)}</div>
            <div class="device-sub">${esc(device.device_id)} · ${esc(formatBytes(device.capacity_bytes))} · ${Number(device.capacity_bytes).toLocaleString()} bytes</div>
            <div class="tag-row" style="margin-top:7px">${badges.join("")}</div>
          </div>
        </div>`;
    }).join("");
  }

  function updateStartButton() {
    const button = $("#startBtn");
    button.disabled = !(state.deviceId && state.destOk && requiredToolsReady());
  }

  async function checkDestination(showToast = false) {
    if (!state.deviceId || !state.imageRoot) {
      state.destOk = false;
      updateStartButton();
      return false;
    }
    const seq = ++state.destSeq;
    const line = $("#destCheck");
    line.className = "check-line muted";
    line.textContent = "저장 공간과 안전 규칙을 확인하는 중…";
    try {
      const result = await api("/api/check-destination", {
        method: "POST",
        body: { device_id: state.deviceId, root_dir: state.imageRoot },
      });
      if (seq !== state.destSeq) return false;
      state.destOk = true;
      line.className = "check-line ok";
      line.textContent = `저장 공간 충분 · 필요 ${formatBytes(result.required_bytes)} · 여유 ${formatBytes(result.free_bytes)}`;
      updateStartButton();
      return true;
    } catch (error) {
      if (seq !== state.destSeq) return false;
      state.destOk = false;
      line.className = "check-line warning";
      line.textContent = error.message;
      updateStartButton();
      if (showToast) toast(error.message, true);
      return false;
    }
  }

  async function refreshDevices(silent = false) {
    try {
      const data = await api("/api/devices");
      state.devices = data.devices || [];
      if (state.currentView === "home") {
        renderDevices();
        await checkDestination();
      }
      if (data.device_error && !silent) toast(`카드 감지 오류: ${data.device_error}`, true);
    } catch (error) {
      if (!silent) toast(error.message, true);
    }
  }

  function sessionTitle(meta) {
    return (meta.source && meta.source.media_name) || meta.id || "세션";
  }

  function renderResumePanel() {
    const panel = $("#resumePanel");
    const list = $("#resumeList");
    if (!state.incompleteSessions.length) {
      panel.hidden = true;
      list.innerHTML = "";
      return;
    }
    panel.hidden = false;
    list.innerHTML = state.incompleteSessions.map((session) => {
      const percent = Math.round((session.progress || 0) * 100);
      return `<div class="resume-item">
        <div>
          <div class="resume-title">${esc(sessionTitle(session))}</div>
          <div class="muted">${esc(session.status || "")} · ${percent}% · ${esc(session.message || "")}</div>
        </div>
        <button class="primary small" type="button" data-resume-session="${esc(session.id)}">이어하기</button>
      </div>`;
    }).join("");
  }

  function renderRecentSessions() {
    const container = $("#recentSessions");
    if (!state.recentSessions.length) {
      container.innerHTML = `<div class="empty-soft">아직 완료된 복구 세션이 없습니다.</div>`;
      return;
    }
    container.innerHTML = state.recentSessions.slice(0, 8).map((session) => {
      const complete = session.status === "complete";
      const percent = Math.round((session.progress || 0) * 100);
      return `<div class="recent-card">
        <div class="row"><strong>${esc(sessionTitle(session))}</strong><span class="badge ${complete ? "ok" : "warn"}">${complete ? "완료" : esc(session.status || "진행")}</span></div>
        <div class="muted">${esc(formatDate(session.created_at))} · ${esc(session.source?.device_id || "")}</div>
        <div class="row">
          <span class="muted">${percent}%${complete ? " · 결과 준비" : ""}</span>
          ${complete
            ? `<button class="ghost small" type="button" data-open-session="${esc(session.id)}">결과 열기</button>`
            : `<button class="ghost small" type="button" data-resume-session="${esc(session.id)}">이어하기</button>`}
        </div>
      </div>`;
    }).join("");
  }

  function applyBootstrap(data) {
    state.devices = data.devices || [];
    state.tools = data.tools || {};
    state.imageRoot = data.settings?.image_root || data.defaults?.image_root || "";
    state.recoveryRoot = data.settings?.recovery_root || data.defaults?.recovery_root || "";
    state.incompleteSessions = data.incomplete_sessions || [];
    state.recentSessions = data.recent_sessions || [];
    renderToolStatus();
    renderDevices();
    $("#imageRootLabel").textContent = state.imageRoot;
    $("#recoveryRootLabel").textContent = state.recoveryRoot || "폴더를 선택하세요";
    renderResumePanel();
    renderRecentSessions();
    updateStartButton();
    checkDestination();
  }

  async function loadBootstrap() {
    setBusy(true, "카드를 확인하는 중…");
    try {
      const data = await api("/api/bootstrap");
      applyBootstrap(data);
    } catch (error) {
      toast(error.message, true);
    } finally {
      setBusy(false);
    }
  }

  async function pickImageRoot() {
    try {
      const result = await chooseFolder("image", state.imageRoot);
      state.imageRoot = result.path;
      $("#imageRootLabel").textContent = state.imageRoot;
      await checkDestination(true);
    } catch (error) {
      if (!error.message.includes("취소")) toast(error.message, true);
    }
  }

  async function pickRecoveryRoot() {
    try {
      const result = await chooseFolder("recovery", state.recoveryRoot);
      state.recoveryRoot = result.path;
      $("#recoveryRootLabel").textContent = state.recoveryRoot;
      return true;
    } catch (error) {
      if (!error.message.includes("취소")) toast(error.message, true);
      return false;
    }
  }

  function openPasswordDialog(action) {
    state.passwordAction = action;
    const dialog = $("#passwordDialog");
    $("#passwordError").hidden = true;
    $("#passwordError").textContent = "";
    $("#passwordInput").value = "";
    $("#passwordSubmit").disabled = false;
    $("#passwordHelp").textContent = action.type === "resume"
      ? "이미지 생성을 이어하려면 macOS 관리자 암호를 한 번 입력합니다. 암호는 저장하지 않습니다."
      : "카드 원본을 읽기 위해 macOS 암호를 한 번 입력합니다. 암호는 저장하지 않습니다.";
    $("#passwordSubmit").textContent = action.type === "resume" ? "이어하기" : "확인하고 시작";
    dialog.showModal();
    setTimeout(() => $("#passwordInput").focus(), 30);
  }

  async function submitPassword(event) {
    event.preventDefault();
    const action = state.passwordAction;
    if (!action) return;
    const password = $("#passwordInput").value;
    const errorBox = $("#passwordError");
    if (!password) {
      errorBox.textContent = "암호를 입력하세요.";
      errorBox.hidden = false;
      return;
    }
    $("#passwordSubmit").disabled = true;
    try {
      let job;
      if (action.type === "start") {
        job = await api("/api/start", {
          method: "POST",
          body: { device_id: state.deviceId, root_dir: state.imageRoot, password },
        });
      } else {
        const body = { session_id: action.sessionId };
        if (action.needsPassword) body.password = password;
        job = await api("/api/resume", { method: "POST", body });
      }
      $("#passwordDialog").close();
      $("#passwordInput").value = "";
      state.passwordAction = null;
      startJobPolling(job);
    } catch (error) {
      errorBox.textContent = error.message;
      errorBox.hidden = false;
    } finally {
      $("#passwordSubmit").disabled = false;
    }
  }

  async function resumeSession(sessionId) {
    const meta = state.incompleteSessions.find((item) => item.id === sessionId)
      || state.recentSessions.find((item) => item.id === sessionId);
    if (meta && meta.image_coverage_complete) {
      try {
        setBusy(true, "분석을 이어하는 중…");
        const job = await api("/api/resume", { method: "POST", body: { session_id: sessionId } });
        startJobPolling(job);
      } catch (error) {
        toast(error.message, true);
      } finally {
        setBusy(false);
      }
      return;
    }
    openPasswordDialog({ type: "resume", sessionId, needsPassword: true });
  }

  function stopJobPolling() {
    if (state.jobTimer) {
      clearInterval(state.jobTimer);
      state.jobTimer = null;
    }
  }

  function startJobPolling(job) {
    stopJobPolling();
    state.jobId = job.id;
    state.currentJob = job;
    state.liveItems = [];
    state.lastLiveAt = 0;
    state.pausedMeta = null;
    $("#liveGrid").innerHTML = "";
    $("#liveSection").hidden = true;
    $("#resumeJobBtn").hidden = true;
    $("#backHomeBtn").hidden = true;
    $("#cancelJobBtn").hidden = false;
    $("#cancelJobBtn").disabled = false;
    showView("progress");
    updateProgress(job);
    pollJob();
    state.jobTimer = setInterval(pollJob, 750);
  }

  function updateProgress(job) {
    const fraction = Math.max(0, Math.min(1, Number(job.progress || 0)));
    const percent = Math.round(fraction * 100);
    $("#progressFill").style.width = `${percent}%`;
    $("#progressPercent").textContent = `${percent}%`;
    $("#progressStage").textContent = STAGE_KO[job.stage] || job.stage || "준비";
    $("#progressMessage").textContent = job.message || "";
    $("#progressTitle").textContent = job.status === "paused"
      ? "복구를 이어할 수 있습니다"
      : job.status === "error" ? "복구가 중단되었습니다" : "카드를 복구하는 중";
    $("#progressEyebrow").textContent = job.status === "paused"
      ? "중단됨"
      : job.status === "error" ? "오류" : "진행 중";
    const running = ["queued", "running", "cancelling"].includes(job.status);
    setNativeProgress(running ? percent : null);
    $("#cancelJobBtn").hidden = !running;
    $("#cancelJobBtn").disabled = job.status === "cancelling" || Boolean(job.cancel_requested);
    $("#cancelJobBtn").textContent = job.status === "cancelling" ? "중단하는 중…" : "중단";
    const analysis = ANALYSIS_STAGES.has(job.stage);
    const live = running && analysis && job.session_id;
    $("#liveSection").hidden = !live;
    if (live) {
      $("#liveGrid").dataset.sessionId = job.session_id;
      $("#liveCount").textContent = state.liveItems.length ? `${state.liveItems.length}개 표시` : "찾는 대로 추가됩니다";
    }
  }

  async function loadLiveItems(sessionId) {
    if (state.liveLoading) return;
    state.liveLoading = true;
    try {
      const data = await api(`/api/items?session_id=${encodeURIComponent(sessionId)}&recent=1&limit=12`);
      state.liveItems = data.items || [];
      state.lastLiveAt = Date.now();
      const grid = $("#liveGrid");
      grid.dataset.sessionId = sessionId;
      grid.innerHTML = state.liveItems.map((item) => itemCard(item, true, sessionId)).join("");
      $("#liveCount").textContent = state.liveItems.length
        ? `최근 ${state.liveItems.length}개 · 계속 추가됩니다`
        : "찾는 대로 추가됩니다";
    } catch (error) {
      // Session database may not exist for the first second after imaging starts.
    } finally {
      state.liveLoading = false;
    }
  }

  async function pollJob() {
    if (!state.jobId) return;
    try {
      const job = await api(`/api/jobs/${encodeURIComponent(state.jobId)}`);
      state.currentJob = job;
      updateProgress(job);
      if (job.status === "running" && ANALYSIS_STAGES.has(job.stage) && job.session_id) {
        if (Date.now() - state.lastLiveAt > 1300) loadLiveItems(job.session_id);
      }
      if (job.status === "complete") {
        stopJobPolling();
        state.jobId = null;
        state.currentJob = null;
        setNativeProgress(null);
        toast("분석이 완료되었습니다.");
        notifyNative("복구 완료", "분석이 완료되었습니다. 결과를 확인하세요.");
        await openSession(job.session_id);
        return;
      }
      if (job.status === "paused" || job.status === "error") {
        stopJobPolling();
        setNativeProgress(null);
        $("#resumeJobBtn").hidden = false;
        $("#backHomeBtn").hidden = false;
        $("#resumeJobBtn").textContent = job.status === "paused" ? "이어하기" : "다시 시도";
        state.pausedMeta = null;
        if (job.session_id) {
          try {
            const data = await api(`/api/session?session_id=${encodeURIComponent(job.session_id)}`);
            state.pausedMeta = data.session;
            if (data.session.image_coverage_complete) {
              $("#resumeJobBtn").textContent = "분석 이어하기";
            }
          } catch (error) {
            state.pausedMeta = null;
          }
        }
        if (job.status === "error" && job.error) {
          toast(job.error, true);
          notifyNative("복구 오류", job.error);
        } else {
          notifyNative(
            "복구 중단됨",
            "작업이 중단되었습니다. 앱에서 이어하기로 계속할 수 있습니다.",
          );
        }
      }
    } catch (error) {
      // A single transient poll failure should not abort the job.
    }
  }

  async function cancelJob() {
    if (!state.jobId) return;
    $("#cancelJobBtn").disabled = true;
    $("#cancelJobBtn").textContent = "중단하는 중…";
    try {
      await api(`/api/jobs/${encodeURIComponent(state.jobId)}/cancel`, { method: "POST", body: {} });
    } catch (error) {
      toast(error.message, true);
      $("#cancelJobBtn").disabled = false;
    }
  }

  async function resumePausedJob() {
    const job = state.currentJob;
    if (!job || !job.session_id) {
      goHome();
      return;
    }
    let meta = state.pausedMeta;
    if (!meta) {
      try {
        const data = await api(`/api/session?session_id=${encodeURIComponent(job.session_id)}`);
        meta = data.session;
      } catch (error) {
        toast("이 세션을 찾지 못했습니다. 첫 화면으로 돌아갑니다.", true);
        goHome();
        return;
      }
    }
    if (meta.image_coverage_complete) {
      try {
        setBusy(true, "분석을 이어하는 중…");
        const nextJob = await api("/api/resume", {
          method: "POST",
          body: { session_id: job.session_id },
        });
        startJobPolling(nextJob);
      } catch (error) {
        toast(error.message, true);
      } finally {
        setBusy(false);
      }
    } else {
      openPasswordDialog({ type: "resume", sessionId: job.session_id, needsPassword: true });
    }
  }

  async function goHome() {
    stopJobPolling();
    state.jobId = null;
    state.currentJob = null;
    state.pausedMeta = null;
    state.sessionId = null;
    state.session = null;
    state.items = [];
    state.selected.clear();
    showView("home");
    await loadBootstrap();
  }

  function statusBadge(status) {
    const cls = status === "healthy" ? "ok" : status === "partial" ? "warn" : status === "failed" ? "bad" : "";
    return `<span class="badge ${cls}">${esc(STATUS_KO[status] || status)}</span>`;
  }

  function itemCard(item, compact, sessionId) {
    const checked = state.selected.has(item.id) ? "checked" : "";
    const tags = (item.tags || []).filter((tag) => tag !== "정상" && tag !== "일부 손상" && tag !== "손상");
    const showTags = compact ? tags.slice(0, 2) : tags.slice(0, 4);
    const details = [];
    details.push(formatDate(item.mtime));
    details.push(formatBytes(item.size));
    if (item.duration !== null && item.duration !== undefined) details.push(formatDuration(item.duration));
    if (item.width && item.height) details.push(`${item.width}×${item.height}`);
    const fallback = item.kind === "video" ? "VIDEO" : item.kind === "image" ? "PHOTO" : item.kind === "audio" ? "AUDIO" : item.kind === "document" ? "DOC" : "FILE";
    const thumbUrl = mediaUrl("/api/thumb", { session_id: sessionId, item_id: item.id });
    const hasThumb = Boolean(item.evidence && item.evidence.thumbnail);
    const thumbInner = `
      <div class="thumb-fallback">${fallback}</div>
      ${hasThumb ? `<img class="item-thumb" src="${thumbUrl}" alt="" loading="lazy" onerror="this.style.display='none'">` : ""}
      ${item.kind === "video" ? '<div class="play-overlay"><span class="play-glyph"></span></div>' : ""}`;
    const badges = [
      statusBadge(item.status),
      `<span class="badge">${esc(ORIGIN_KO[item.origin] || item.origin)}</span>`,
    ];
    if (item.proxy) badges.push('<span class="badge blue">프록시</span>');
    if (item.duplicate_of) badges.push('<span class="badge">중복</span>');
    if (item.broken_score !== null && item.broken_score !== undefined && item.broken_score >= 0.55) {
      badges.push('<span class="badge warn">화면 깨짐 의심</span>');
    }
    return `<article class="item-card ${!compact && state.selected.has(item.id) ? "selected" : ""}" data-id="${esc(item.id)}">
      <div class="item-thumb-wrap">
        ${compact ? "" : `<input class="item-check" type="checkbox" ${checked} aria-label="선택">`}
        ${item.proxy ? '<span class="badge blue item-proxy-flag">프록시</span>' : ""}
        <button class="thumb-btn" type="button" data-preview="${esc(item.id)}" aria-label="미리보기">${thumbInner}</button>
      </div>
      <div class="item-body" ${compact ? "" : `data-select="${esc(item.id)}"`}>
        <div class="item-name">${esc(item.name)}</div>
        <div class="item-path">${esc(item.path)}</div>
        <div class="item-details">${details.map((line) => `<span>${esc(line)}</span>`).join("")}</div>
        <div class="item-badges">${badges.join("")}</div>
        ${showTags.length ? `<div class="tag-row">${showTags.map((tag) => `<span class="tag ${String(tag).includes("깨짐") ? "warn" : ""}">${esc(tag)}</span>`).join("")}</div>` : ""}
      </div>
    </article>`;
  }

  function renderGallery() {
    const gallery = $("#gallery");
    gallery.dataset.sessionId = state.sessionId;
    gallery.innerHTML = state.items.map((item) => itemCard(item, false, state.sessionId)).join("");
    $("#galleryEmpty").hidden = state.items.length !== 0;
    $("#resultCount").textContent = `${state.items.length.toLocaleString()}개 표시`;
    $("#selectAll").checked = state.items.length > 0 && state.items.every((item) => state.selected.has(item.id));
    updateSelectionUI();
  }

  function selectedItems() {
    return state.items.filter((item) => state.selected.has(item.id));
  }

  function updateSelectionUI() {
    const chosen = selectedItems();
    const size = chosen.reduce((sum, item) => sum + Number(item.size || 0), 0);
    $("#selectedSummary").textContent = `${chosen.length}개 선택`;
    $("#selectedSize").textContent = chosen.length ? `예상 저장 용량 ${formatBytes(size)}` : "복구할 항목을 체크하세요.";
    $("#recoverBtn").disabled = chosen.length === 0;
    $$("#gallery .item-card").forEach((card) => {
      const id = card.dataset.id;
      card.classList.toggle("selected", state.selected.has(id));
      const check = card.querySelector(".item-check");
      if (check) check.checked = state.selected.has(id);
    });
    const allChecked = state.items.length > 0 && state.items.every((item) => state.selected.has(item.id));
    $("#selectAll").checked = allChecked;
    $("#recoveryRootLabel").textContent = state.recoveryRoot || "폴더를 선택하세요";
  }

  function renderStats(stats) {
    const byStatus = stats?.by_status || {};
    const pills = [
      ["전체", stats?.total || 0],
      ["정상", byStatus.healthy || 0],
      ["일부 손상", byStatus.partial || 0],
      ["손상", byStatus.failed || 0],
      ["중복", stats?.duplicates || 0],
    ];
    $("#statsRow").innerHTML = pills.map(([label, value]) => `<span class="stat-pill">${label}<b>${value}</b></span>`).join("");
  }

  function renderResultsMeta() {
    const session = state.session || {};
    $("#resultsTitle").textContent = sessionTitle(session);
    const imageSha = session.image_sha256 || "";
    const warning = session.image_warning ? ` · ${session.image_warning}` : "";
    $("#resultsSub").textContent = `세션 ${session.id || ""} · 이미지 SHA-256 ${imageSha ? imageSha.slice(0, 16) + "…" : "미확인"}${warning}`;
    renderStats(state.stats);
    if (state.sessionId) {
      $("#reportHtmlLink").href = mediaUrl("/api/report", { session_id: state.sessionId, format: "html" });
      $("#reportCsvLink").href = mediaUrl("/api/report", { session_id: state.sessionId, format: "csv" });
    }
  }

  function currentFilters() {
    return {
      kind: $("#kindFilter").value,
      status: $("#statusFilter").value,
      origin: $("#originFilter").value,
      date_from: $("#dateFrom").value,
      date_to: $("#dateTo").value,
      q: $("#searchInput").value.trim(),
      duplicates: $("#includeDuplicates").checked ? "1" : "0",
    };
  }

  async function loadItems() {
    if (!state.sessionId) return;
    const seq = ++state.loadSeq;
    const params = new URLSearchParams({ session_id: state.sessionId, ...currentFilters() });
    try {
      const data = await api(`/api/items?${params.toString()}`);
      if (seq !== state.loadSeq) return;
      state.items = data.items || [];
      state.session = data.session || state.session;
      state.stats = data.stats || null;
      const visible = new Set(state.items.map((item) => item.id));
      state.selected = new Set([...state.selected].filter((id) => visible.has(id)));
      renderResultsMeta();
      renderGallery();
    } catch (error) {
      if (seq === state.loadSeq) toast(error.message, true);
    }
  }

  async function openSession(sessionId) {
    stopJobPolling();
    state.jobId = null;
    state.currentJob = null;
    state.sessionId = sessionId;
    state.selected.clear();
    state.items = [];
    state.liveItems = [];
    state.session = null;
    state.stats = null;
    $("#searchInput").value = "";
    $("#kindFilter").value = "";
    $("#statusFilter").value = "";
    $("#originFilter").value = "";
    $("#dateFrom").value = "";
    $("#dateTo").value = "";
    $("#includeDuplicates").checked = false;
    showView("results");
    await loadItems();
  }

  function findItem(itemId) {
    return state.items.find((item) => item.id === itemId)
      || state.liveItems.find((item) => item.id === itemId);
  }

  function openPreview(item, sessionId) {
    if (!item) return;
    $("#previewTitle").textContent = item.name;
    const meta = [
      KIND_KO[item.kind] || item.kind,
      ORIGIN_KO[item.origin] || item.origin,
      STATUS_KO[item.status] || item.status,
      formatBytes(item.size),
      item.duration !== null && item.duration !== undefined ? formatDuration(item.duration) : "",
      item.width && item.height ? `${item.width}×${item.height}` : "",
    ].filter(Boolean).join(" · ");
    $("#previewMeta").textContent = meta;
    const body = $("#previewBody");
    if (item.kind === "video") {
      const poster = item.evidence?.thumbnail ? mediaUrl("/api/thumb", { session_id: sessionId, item_id: item.id }) : "";
      body.innerHTML = `<video controls autoplay playsinline preload="metadata" ${poster ? `poster="${poster}"` : ""} src="${mediaUrl("/api/preview", { session_id: sessionId, item_id: item.id })}"></video>`;
    } else if (item.kind === "image") {
      body.innerHTML = `<img src="${mediaUrl("/api/preview", { session_id: sessionId, item_id: item.id })}" alt="">`;
    } else if (item.kind === "audio") {
      body.innerHTML = `<audio controls src="${mediaUrl("/api/preview", { session_id: sessionId, item_id: item.id })}"></audio>`;
    } else {
      body.innerHTML = `<div class="preview-placeholder">이 형식은 앱에서 직접 미리보기를 지원하지 않습니다.<br>복구 후 기본 앱으로 열 수 있습니다.</div>`;
    }
    const tags = item.tags || [];
    $("#previewTags").innerHTML = tags.map((tag) => `<span class="tag ${String(tag).includes("깨짐") ? "warn" : ""}">${esc(tag)}</span>`).join("");
    $("#previewDialog").showModal();
  }

  function closePreview() {
    $("#previewBody").innerHTML = "";
  }

  async function recoverSelected() {
    const chosen = selectedItems();
    if (!chosen.length) return;
    if (!state.recoveryRoot) {
      const picked = await pickRecoveryRoot();
      if (!picked) return;
    }
    setBusy(true, `${chosen.length}개 파일을 복구 폴더에 저장하는 중…`);
    try {
      const result = await api("/api/recover", {
        method: "POST",
        body: {
          session_id: state.sessionId,
          item_ids: chosen.map((item) => item.id),
          destination: state.recoveryRoot,
        },
      });
      state.recoveryDone = { destination: result.destination, files: result.files || [] };
      $("#recoverDoneText").textContent = `${state.recoveryDone.files.length}개 파일을 저장했습니다.\n${result.destination}`;
      notifyNative(
        "선택 복구 완료",
        `${state.recoveryDone.files.length}개 파일을 저장했습니다.`,
      );
      $("#recoverDoneDialog").showModal();
    } catch (error) {
      toast(error.message, true);
    } finally {
      setBusy(false);
    }
  }

  let filterTimer = null;
  function scheduleFilterLoad() {
    clearTimeout(filterTimer);
    filterTimer = setTimeout(() => loadItems(), 280);
  }

  function bindEvents() {
    $("#refreshDevices").addEventListener("click", () => refreshDevices());
    $("#pickImageRoot").addEventListener("click", pickImageRoot);
    $("#pickRecoveryRoot").addEventListener("click", pickRecoveryRoot);
    $("#startBtn").addEventListener("click", async () => {
      const ok = await checkDestination(true);
      if (!ok) return;
      openPasswordDialog({ type: "start" });
    });
    $("#deviceArea").addEventListener("click", async (event) => {
      const card = event.target.closest("[data-device]");
      if (!card) return;
      state.deviceId = card.dataset.device;
      renderDevices();
      await checkDestination();
    });
    $("#deviceArea").addEventListener("keydown", async (event) => {
      if (event.key !== "Enter" && event.key !== " ") return;
      const card = event.target.closest("[data-device]");
      if (!card) return;
      event.preventDefault();
      state.deviceId = card.dataset.device;
      renderDevices();
      await checkDestination();
    });
    $("#passwordForm").addEventListener("submit", submitPassword);
    $("#passwordCancel").addEventListener("click", () => {
      state.passwordAction = null;
      $("#passwordInput").value = "";
      $("#passwordDialog").close();
    });
    $("#passwordInput").addEventListener("input", () => {
      $("#passwordError").hidden = true;
    });
    $("#cancelJobBtn").addEventListener("click", cancelJob);
    $("#resumeJobBtn").addEventListener("click", resumePausedJob);
    $("#backHomeBtn").addEventListener("click", goHome);
    $("#newSessionBtn").addEventListener("click", goHome);
    $("#previewClose").addEventListener("click", () => $("#previewDialog").close());
    $("#previewDialog").addEventListener("close", closePreview);
    $("#recoverDoneClose").addEventListener("click", () => $("#recoverDoneDialog").close());
    $("#openRecoveredFolder").addEventListener("click", async () => {
      if (!state.recoveryDone) return;
      const bridge = nativeBridge();
      if (bridge && typeof bridge.openFolder === "function") {
        bridge.openFolder(state.recoveryDone.destination);
        return;
      }
      try {
        await api("/api/open-folder", {
          method: "POST",
          body: { path: state.recoveryDone.destination },
        });
      } catch (error) {
        toast(error.message, true);
      }
    });
    $("#recoverBtn").addEventListener("click", recoverSelected);
    $("#selectAll").addEventListener("change", (event) => {
      if (event.target.checked) {
        state.items.forEach((item) => state.selected.add(item.id));
      } else {
        state.items.forEach((item) => state.selected.delete(item.id));
      }
      updateSelectionUI();
    });
    for (const selector of ["#kindFilter", "#statusFilter", "#originFilter", "#dateFrom", "#dateTo", "#includeDuplicates"]) {
      $(selector).addEventListener("change", scheduleFilterLoad);
    }
    $("#searchInput").addEventListener("input", scheduleFilterLoad);

    const handleGridClick = (grid) => async (event) => {
      const previewButton = event.target.closest("[data-preview]");
      if (previewButton) {
        const item = findItem(previewButton.dataset.preview);
        openPreview(item, grid.dataset.sessionId);
        return;
      }
      const selectTarget = event.target.closest("[data-select]");
      if (selectTarget && grid.id === "gallery") {
        const id = selectTarget.dataset.select;
        if (state.selected.has(id)) state.selected.delete(id);
        else state.selected.add(id);
        updateSelectionUI();
      }
    };
    $("#gallery").addEventListener("click", handleGridClick($("#gallery")));
    $("#liveGrid").addEventListener("click", handleGridClick($("#liveGrid")));
    $("#gallery").addEventListener("change", (event) => {
      const check = event.target.closest(".item-check");
      if (!check) return;
      const card = check.closest(".item-card");
      if (!card) return;
      if (check.checked) state.selected.add(card.dataset.id);
      else state.selected.delete(card.dataset.id);
      updateSelectionUI();
    });

    document.addEventListener("click", async (event) => {
      const openButton = event.target.closest("[data-open-session]");
      if (openButton) {
        openSession(openButton.dataset.openSession);
        return;
      }
      const resumeButton = event.target.closest("[data-resume-session]");
      if (resumeButton) {
        resumeSession(resumeButton.dataset.resumeSession);
      }
    });
  }

  async function init() {
    bindEvents();
    await loadBootstrap();
    state.deviceTimer = setInterval(() => {
      if (state.currentView === "home" && !document.querySelector("dialog[open]")) {
        refreshDevices(true);
      }
    }, 4500);
  }

  init();
})();
