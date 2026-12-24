(() => {
  "use strict";

  const VERSION = "lan-web-v1";
  const DEFAULT_VIEW_MS = 120000;
  const WAITING_RETRY_MS = 80;
  const MODE_LABELS = Object.freeze({
    unarmed: "未设防",
    pending: "环境待校准",
    armed: "已设防",
    privacy: "隐私模式",
    offline: "设备离线"
  });
  const PHOTO_LAST = Object.freeze(["idle", "pending", "sent", "failed"]);
  const REASON_TEXT = Object.freeze({
    expired: "查看许可已到期。",
    expiry: "查看许可已到期。",
    timeout: "等待超时，已停止查看并清屏。",
    waiting: "正在等待新画面。",
    privacy: "设备已进入隐私模式，已停止查看并清屏。",
    privacy_mode: "设备已进入隐私模式，已停止查看并清屏。",
    revoked: "现场已暂停或撤销许可，已停止查看并清屏。",
    revoke: "现场已暂停或撤销许可，已停止查看并清屏。",
    permission_revoked: "现场已暂停或撤销许可，已停止查看并清屏。",
    unauthorized: "当前网页许可已失效，请重新授权。",
    forbidden: "设备尚未允许网页访问。",
    offline: "设备已离线，已停止查看并清屏。",
    device_offline: "设备已离线，已停止查看并清屏。",
    disconnected: "连接已断开，已停止查看并清屏。",
    stopped: "本次查看已结束。",
    ended: "本次查看已结束。",
    busy: "已有其他查看会话，请稍后重试。",
    busy_session: "已有其他查看会话，请稍后重试。",
    denied: "设备未允许本次查看，请稍后重试。",
    duplicate: "请求编号重复，已忽略。",
    unknown: "请求已失效或未找到。",
    rate_limited: "操作过于频繁，请稍后重试。",
    bad_request: "请求格式无效。",
    bad_version: "网页协议版本不兼容，请刷新页面。",
    unknown_version: "网页协议版本不兼容，请刷新页面。",
    client_stop: "已结束查看。",
    disconnected: "连接已断开，已停止查看并清屏。",
    too_large: "请求内容超出限制。",
    hello_required: "握手尚未完成，请刷新页面。",
    rejected: "请求未获允许。",
    error: "操作未完成，请稍后重试。",
    hidden: "页面已隐藏，已停止查看并清屏。",
    network: "网络已断开，已停止查看并清屏。"
  });

  function isRecord(value) {
    return value !== null && typeof value === "object" && !Array.isArray(value);
  }

  function normalizeSpace(value) {
    return value.replace(/\s+/g, " ").trim();
  }

  function clipText(value, maxLength) {
    if (typeof value !== "string") return "";
    const text = normalizeSpace(value);
    if (text.length <= maxLength) return text;
    return text.slice(0, Math.max(1, maxLength - 1)) + "…";
  }

  function modeLabel(mode) {
    return MODE_LABELS[mode] || "状态未知";
  }

  function formatCount(count) {
    if (!Number.isInteger(count) || count < 0) return "暂无数据";
    return count + " 人";
  }

  function pad2(value) {
    return value < 10 ? "0" + value : String(value);
  }

  function formatClock(epochMs) {
    if (!Number.isFinite(epochMs) || epochMs <= 0) return "";
    const date = new Date(epochMs);
    if (Number.isNaN(date.getTime())) return "";
    return pad2(date.getHours()) + ":" + pad2(date.getMinutes()) + ":" + pad2(date.getSeconds());
  }

  function reasonText(reason, fallback) {
    const raw = typeof reason === "string" ? normalizeSpace(reason) : "";
    const defaultText = fallback || "操作未完成，请稍后重试。";
    if (!raw) return defaultText;
    const mapped = REASON_TEXT[raw.toLowerCase()];
    if (mapped) return mapped;
    if (raw.length > 120) return raw.slice(0, 119) + "…";
    return raw;
  }

  function normalizeSnapshot(raw) {
    if (!isRecord(raw)) return null;
    const device = isRecord(raw.device) ? raw.device : {};
    const caps = isRecord(raw.capabilities) ? raw.capabilities : {};
    const recentRaw = isRecord(raw.recent) ? raw.recent : null;
    const media = isRecord(raw.media) ? raw.media : {};
    const photo = isRecord(raw.photo) ? raw.photo : {};
    const recentText = recentRaw ? clipText(recentRaw.text, 300) : "";
    const normalized = {
      device: {
        name: clipText(device.name, 80) || "未命名设备",
        online: device.online === true,
        onlineKnown: typeof device.online === "boolean"
      },
      mode: typeof raw.mode === "string" && Object.prototype.hasOwnProperty.call(MODE_LABELS, raw.mode) ? raw.mode : "unknown",
      count: Number.isInteger(raw.count) && raw.count >= 0 ? raw.count : null,
      updatedAt: Number.isFinite(raw.updatedAt) ? raw.updatedAt : null,
      capabilities: {
        photo: caps.photo === true,
        video: caps.video === true,
        speak: caps.speak === true,
        talk: caps.talk === true,
        control: caps.control === true
      },
      recent: recentRaw && recentText ? {
        at: clipText(recentRaw.at, 40),
        text: recentText
      } : null,
      media: {
        active: media.active === true,
        remainingMs: Number.isFinite(media.remainingMs) ? Math.max(0, Math.floor(media.remainingMs)) : 0,
        purpose: clipText(media.purpose, 32)
      },
      photo: {
        pending: photo.pending === true,
        last: PHOTO_LAST.indexOf(photo.last) >= 0 ? photo.last : "unknown",
        message: clipText(photo.message, 240)
      },
      notice: clipText(raw.notice, 300),
      generation: Number.isInteger(raw.generation) ? raw.generation : null
    };
    return normalized;
  }

  function photoStateText(photo) {
    const p = isRecord(photo) ? photo : {};
    if (p.pending === true || p.last === "pending") return "正在采集/发送";
    switch (p.last) {
      case "idle":
        return "无操作";
      case "sent":
        return "飞书已受理（平台受理，不等同手机实收）";
      case "failed": {
        const message = clipText(p.message, 240);
        return message || "拍照失败，请检查设备状态后重试。";
      }
      default:
        return "状态未知";
    }
  }

  function deriveConnection(snapshot, link) {
    const l = isRecord(link) ? link : {};
    const offline = l.offline === true;
    const wsOpen = l.wsOpen === true;
    const wsReady = l.wsReady === true;
    const deviceOnline = !!(snapshot && snapshot.device && snapshot.device.online === true);
    const onlineKnown = !!(snapshot && snapshot.device && snapshot.device.onlineKnown === false);
    const live = !offline && wsReady && deviceOnline;
    let label = "正在连接";
    let tone = "pending";
    if (offline) {
      label = "网络已断开";
      tone = "offline";
    } else if (!wsOpen && !wsReady && l.wsConnecting === true) {
      label = "正在连接…";
      tone = "pending";
    } else if (!wsOpen && !wsReady) {
      label = "连接已断开";
      tone = "stale";
    } else if (!wsReady) {
      label = "正在同步状态…";
      tone = "pending";
    } else if (!snapshot) {
      label = "等待设备状态…";
      tone = "pending";
    } else if (deviceOnline) {
      label = "在线";
      tone = "online";
    } else if (onlineKnown) {
      label = "设备状态未知";
      tone = "stale";
    } else {
      label = "设备离线";
      tone = "offline";
    }
    let updatedText = "等待状态更新";
    if (snapshot && snapshot.updatedAt !== null) {
      const clock = formatClock(snapshot.updatedAt);
      if (clock) updatedText = (live ? "最近更新 " : "最后更新 ") + clock;
    }
    return {
      live,
      deviceOnline,
      label,
      tone,
      updatedText
    };
  }

  function unavailableReason(snapshot, live, kind) {
    if (!snapshot) return "尚未收到设备状态，请稍后刷新。";
    if (!live) return "连接已断开或设备离线，请恢复在线状态后再操作。";
    if (snapshot.mode === "offline") return "设备离线，暂时无法操作。";
    if (snapshot.mode === "privacy" && kind !== "control") return "设备处于隐私模式，请在现场解除后再操作。";
    if (snapshot.mode === "unknown" && kind !== "control") return "设备模式尚未识别，请稍后刷新状态。";
    const caps = snapshot.capabilities;
    if (kind === "view" && !caps.video) return "现场尚未允许网页查看，或当前设备不支持视频。仅现场可扩大授权。";
    if (kind === "photo" && !caps.photo) return "现场尚未允许网页拍照，或当前设备不支持拍照。仅现场可扩大授权。";
    if (kind === "control" && !caps.control) return "现场尚未允许网页控制。仅现场可扩大授权。";
    return "";
  }

  function viewAvailability(snapshot, live) {
    const reason = unavailableReason(snapshot, live, "view");
    return { allowed: !reason, reason };
  }

  function photoAvailability(snapshot, live) {
    const reason = unavailableReason(snapshot, live, "photo");
    return { allowed: !reason, reason };
  }

  function controlAvailability(snapshot, live) {
    const reason = unavailableReason(snapshot, live, "control");
    return { allowed: !reason, reason };
  }

  function watchModel(snapshot, live) {
    if (!snapshot) {
      return { allowed: false, label: "开启值守", action: null, hint: "等待设备状态…" };
    }
    const closing = snapshot.mode === "pending" || snapshot.mode === "armed";
    const label = closing ? "关闭值守" : "开启值守";
    if (snapshot.mode === "privacy") {
      return { allowed: false, label, action: null, hint: "设备处于隐私模式，值守操作不可用。" };
    }
    if (snapshot.mode === "offline") {
      return { allowed: false, label, action: null, hint: "设备离线，值守操作不可用。" };
    }
    if (snapshot.mode !== "unarmed" && snapshot.mode !== "pending" && snapshot.mode !== "armed") {
      return { allowed: false, label: "开启值守", action: null, hint: "尚未识别设备模式，请稍后刷新状态。" };
    }
    const reason = unavailableReason(snapshot, live, "control");
    if (reason) return { allowed: false, label, action: null, hint: reason };
    const action = closing ? "watch_stop" : "watch_start";
    return {
      allowed: true,
      label,
      action,
      hint: closing ? "关闭值守会撤防并停止本轮采集。" : "开启值守后，设备将按现场既有许可运行。"
    };
  }

  function mediaSummary(media) {
    if (!isRecord(media)) return "暂无数据";
    if (media.active !== true) return "无活动媒体";
    const seconds = Number.isFinite(media.remainingMs) ? Math.max(0, Math.ceil(media.remainingMs / 1000)) : null;
    const purpose = clipText(media.purpose, 32);
    const names = { video: "视频", speak: "喊话", talk: "对讲", photo: "拍照" };
    const purposeText = names[purpose] || purpose || "媒体";
    return seconds === null ? purposeText + "进行中" : purposeText + "进行中 · 剩余 " + seconds + " 秒";
  }

  function probeMediaCapabilities(env) {
    const scope = env && typeof env === "object" ? env : (typeof window !== "undefined" ? window : {});
    const nav = scope.navigator || (typeof navigator !== "undefined" ? navigator : {});
    const mediaDevices = nav.mediaDevices;
    const micApi = !!(mediaDevices && typeof mediaDevices.getUserMedia === "function");
    const secure = scope.isSecureContext === true;
    const playbackApi = typeof scope.AudioContext === "function" || typeof scope.webkitAudioContext === "function";
    const recordingApi = typeof scope.MediaRecorder === "function";
    const supported = secure && micApi && playbackApi && recordingApi;
    return { secure, micApi, playbackApi, recordingApi, supported };
  }

  function describeBrowser(userAgent) {
    const text = typeof userAgent === "string" ? userAgent : "";
    if (!text) return "无法读取浏览器 UA 简况";
    let browser = "其他浏览器";
    if (/Lark|Feishu/i.test(text)) browser = "飞书内置浏览器";
    else if (/Edg\//.test(text)) browser = "Edge";
    else if (/CriOS|Chrome\//.test(text)) browser = "Chrome 内核浏览器";
    else if (/FxiOS|Firefox\//.test(text)) browser = "Firefox";
    else if (/Safari\//.test(text)) browser = "Safari";
    let system = "未知系统";
    if (/Android/i.test(text)) system = "Android";
    else if (/iPhone|iPad|iPod/i.test(text)) system = "iOS/iPadOS";
    else if (/Windows/i.test(text)) system = "Windows";
    else if (/Macintosh|Mac OS X/i.test(text)) system = "macOS";
    else if (/Linux/i.test(text)) system = "Linux";
    return browser + " · " + system;
  }

  function probeSummaryText(result) {
    if (!isRecord(result)) return "尚未完成浏览器能力探测。";
    if (result.supported) {
      return "接口检查通过：可进入后续授权实测，但当前不申请权限，也不代表网页语音已可用。";
    }
    const missing = [];
    if (!result.secure) missing.push("需要可信 HTTPS 安全上下文");
    if (!result.micApi) missing.push("浏览器未暴露麦克风接口");
    if (!result.playbackApi) missing.push("未发现音频播放接口");
    if (!result.recordingApi) missing.push("未发现录音处理接口");
    return "当前环境暂不支持完整语音入口：" + missing.join("；") + "。视频与控制不受此探测影响，可继续使用。";
  }

  function buildHello() {
    return { v: VERSION, type: "hello" };
  }

  function buildStateRequest() {
    return { v: VERSION, type: "state" };
  }

  function buildViewStart(id) {
    return { v: VERSION, type: "view", id: id, action: "start" };
  }

  function buildViewStop(id) {
    return { v: VERSION, type: "view", id: id, action: "stop" };
  }

  function buildFrameRequest(n) {
    return { v: VERSION, type: "frame_request", n: n };
  }

  function buildAction(id, action) {
    return { v: VERSION, type: "action", id: id, action: action };
  }

  function generateId(win) {
    const cryptoObj = win && win.crypto ? win.crypto : null;
    if (cryptoObj && typeof cryptoObj.randomUUID === "function") return cryptoObj.randomUUID();
    if (cryptoObj && typeof cryptoObj.getRandomValues === "function") {
      const bytes = new Uint8Array(16);
      cryptoObj.getRandomValues(bytes);
      let output = "";
      for (let i = 0; i < bytes.length; i += 1) output += pad2(bytes[i].toString(16));
      return output;
    }
    return "id-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 12);
  }

  function createWebCenter(deps) {
    const win = deps.window;
    const doc = deps.document;
    const el = deps.elements || {};
    const fetchImpl = deps.fetch || (win && typeof win.fetch === "function" ? win.fetch.bind(win) : null);
    const WS = deps.WebSocket || (win ? win.WebSocket : null);
    const now = deps.now || (() => Date.now());
    const setTimer = deps.setTimeout || ((fn, ms) => win.setTimeout(fn, ms));
    const clearTimer = deps.clearTimeout || ((id) => win.clearTimeout(id));
    const setIntervalFn = deps.setInterval || ((fn, ms) => win.setInterval(fn, ms));
    const clearIntervalFn = deps.clearInterval || ((id) => win.clearInterval(id));
    const createObjectURL = deps.createObjectURL || ((blob) => win.URL.createObjectURL(blob));
    const revokeObjectURL = deps.revokeObjectURL || ((url) => win.URL.revokeObjectURL(url));
    const BlobCtor = deps.Blob || (win ? win.Blob : null);
    const atobFn = deps.atob || (win && typeof win.atob === "function" ? win.atob.bind(win) : null);
    const nextId = deps.randomId || (() => generateId(win));

    let authState = "checking";
    let loggedIn = false;
    let snapshot = null;
    let lastSeq = null;
    let socket = null;
    let socketOpen = false;
    let socketReady = false;
    let socketEpoch = 0;
    let reconnectTimer = null;
    let reconnectAttempt = 0;
    let leaving = false;
    let offline = !!(win && win.navigator && win.navigator.onLine === false);
    let viewer = null;
    let activeFrame = false;
    let activeObjectUrl = null;
    let decodeObjectUrl = null;
    let viewerNotice = null;
    let viewTimer = null;
    let waitingTimer = null;
    let actionPending = null;
    let actionStatusText = "";
    let actionStatusTone = "pending";
    let refreshInFlight = false;
    let logoutInFlight = false;
    let authCheckEpoch = 0;
    let confirmResolver = null;
    let confirmTrigger = null;
    let started = false;

    function setText(node, text) {
      if (node) node.textContent = text;
    }

    function setHidden(node, hidden) {
      if (node) node.hidden = !!hidden;
    }

    function setDisabled(node, disabled) {
      if (node) node.disabled = !!disabled;
    }

    function setTone(node, tone) {
      if (node && typeof node.setAttribute === "function") node.setAttribute("data-tone", tone || "neutral");
    }

    function listen(node, type, handler) {
      if (node && typeof node.addEventListener === "function") node.addEventListener(type, handler);
    }

    function announce(text) {
      if (!el.liveStatus || !text) return;
      el.liveStatus.textContent = "";
      el.liveStatus.textContent = text;
    }

    function setActionStatus(text, tone, shouldAnnounce) {
      actionStatusText = text || "";
      actionStatusTone = tone || "pending";
      setText(el.actionStatus, actionStatusText);
      setHidden(el.actionStatus, !actionStatusText);
      setTone(el.actionStatus, actionStatusTone);
      if (shouldAnnounce && actionStatusText) announce(actionStatusText);
    }

    function actionDisplayName(action) {
      const names = {
        photo: "拍照",
        watch_start: "开启值守",
        watch_stop: "关闭值守",
        all_stop: "全部停止"
      };
      return names[action] || "操作";
    }

    function pendingRequestText(action) {
      if (action === "photo") return "已提交拍照请求，等待设备受理与状态更新…";
      if (action === "watch_start") return "已提交开启值守请求，等待设备受理与状态更新…";
      if (action === "watch_stop") return "已提交关闭值守请求，等待设备受理与状态更新…";
      return "已提交全部停止请求，等待设备受理与状态更新…";
    }

    function navigatorOnline() {
      return !offline && !(win && win.navigator && win.navigator.onLine === false);
    }

    function pageHidden() {
      return !!(doc && (doc.visibilityState === "hidden" || doc.hidden === true));
    }

    function linkState() {
      return {
        wsOpen: socketOpen,
        wsReady: socketReady,
        wsConnecting: !!socket && !socketOpen,
        offline: offline || !!(win && win.navigator && win.navigator.onLine === false)
      };
    }

    function isLive() {
      return deriveConnection(snapshot, linkState()).live;
    }

    function wsUrl() {
      return "wss://" + win.location.host + "/ws";
    }

    function sendMessage(message) {
      if (!socket || socket.readyState !== 1) return false;
      try {
        socket.send(JSON.stringify(message));
        return true;
      } catch (_) {
        return false;
      }
    }

    function sendViewStopFor(id) {
      if (!id) return false;
      return sendMessage(buildViewStop(id));
    }

    function renderAuth() {
      setHidden(el.loadingPanel, authState !== "checking");
      setHidden(el.loginPanel, authState !== "login");
      setHidden(el.forbiddenPanel, authState !== "forbidden");
      setHidden(el.errorPanel, authState !== "error");
      setHidden(el.app, authState !== "ready");
    }

    function renderProbe() {
      const result = probeMediaCapabilities(win);
      setText(el.probeSecure, result.secure ? "是" : "否（需要可信 HTTPS）");
      setText(el.probeMic, result.micApi ? "存在（未调用）" : "不存在");
      setText(el.probePlayback, result.playbackApi ? "存在（未创建）" : "不存在");
      setText(el.probeRecording, result.recordingApi ? "存在（未启动）" : "不存在");
      setText(el.probeSupported, result.supported ? "可进入后续授权实测" : "当前环境暂不支持完整语音");
      setText(el.probeSummary, probeSummaryText(result));
      const ua = win && win.navigator && typeof win.navigator.userAgent === "string" ? win.navigator.userAgent : "";
      setText(el.browserSummary, "浏览器 UA 简况：" + describeBrowser(ua));
    }

    function renderConnection() {
      const info = deriveConnection(snapshot, linkState());
      setText(el.deviceName, snapshot ? snapshot.device.name : "松果 CAM");
      setText(el.connStatus, info.label);
      setTone(el.connStatus, info.tone);
      setText(el.modeLabel, snapshot ? modeLabel(snapshot.mode) : "等待状态");
      setTone(el.modeLabel, "neutral");
      setText(el.updatedAt, info.updatedText);
    }

    function renderNotice() {
      const text = snapshot && snapshot.notice ? (isLive() ? snapshot.notice : "最后状态提示：" + snapshot.notice) : "";
      setText(el.snapshotNotice, text);
      setHidden(el.snapshotNotice, !text);
    }

    function renderReadouts() {
      const live = isLive();
      if (!snapshot) {
        setText(el.peopleCount, "暂无数据");
        setText(el.mediaStatus, "暂无数据");
        return;
      }
      let countText = "暂无数据";
      if (snapshot.count !== null) {
        countText = live ? formatCount(snapshot.count) : "上次：" + formatCount(snapshot.count);
      }
      setText(el.peopleCount, countText);
      setText(el.mediaStatus, live ? mediaSummary(snapshot.media) : "暂无数据");
    }

    function renderRecent() {
      const recent = snapshot && snapshot.recent ? snapshot.recent : null;
      let brief = "等待状态";
      if (snapshot) brief = recent ? (recent.at ? recent.at + " · " + recent.text : recent.text) : "暂无异常记录";
      setText(el.recentBrief, clipText(brief, 52));
      if (recent) {
        setText(el.recentText, recent.text || "暂无异常记录");
        if (recent.at) {
          setText(el.recentAt, "记录时间：" + recent.at);
          setHidden(el.recentAt, false);
        } else {
          setHidden(el.recentAt, true);
        }
      } else {
        setText(el.recentText, snapshot ? "暂无异常记录" : "等待状态");
        setHidden(el.recentAt, true);
      }
    }

    function renderCapabilities() {
      const caps = snapshot ? snapshot.capabilities : null;
      setText(el.capPhoto, caps ? (caps.photo ? "现场已允许" : "未允许/不支持") : "等待状态");
      setText(el.capVideo, caps ? (caps.video ? "现场已允许" : "未允许/不支持") : "等待状态");
      setText(el.capControl, caps ? (caps.control ? "现场已允许" : "未允许/不支持") : "等待状态");
      setText(el.capSpeak, caps ? (caps.speak ? "设备已开放" : "未允许/不支持") : "等待状态");
      setText(el.capTalk, caps ? (caps.talk ? "设备已开放" : "未允许/不支持") : "等待状态");
      const anyVoice = !!(caps && (caps.speak || caps.talk));
      setText(el.voiceState, anyVoice
        ? "设备已开放语音。此页暂不支持说话：请用飞书私聊语音消息，或在「看现场」中点击开始/暂停。"
        : "语音未授权。请先在设备上授权「喊话」；或在「看现场」中点击开始/暂停。");
      setDisabled(el.speakBtn, true);
      setDisabled(el.talkBtn, true);
    }

    function fullscreenSupported() {
      return !!(el.viewer && typeof el.viewer.requestFullscreen === "function" && doc && doc.fullscreenEnabled !== false && typeof doc.exitFullscreen === "function");
    }

    function exitOwnedFullscreen() {
      if (!doc || !el.viewer) return;
      if (doc.fullscreenElement === el.viewer && typeof doc.exitFullscreen === "function") {
        try {
          const result = doc.exitFullscreen();
          if (result && typeof result.catch === "function") result.catch(() => {});
        } catch (_) {
          // Ignore fullscreen exit failures while stopping media.
        }
      }
    }

    function clearFrame() {
      const img = el.frame;
      if (img) {
        img.onload = null;
        img.onerror = null;
      }
      if (activeObjectUrl) {
        try { revokeObjectURL(activeObjectUrl); } catch (_) {}
        activeObjectUrl = null;
      }
      if (decodeObjectUrl) {
        try { revokeObjectURL(decodeObjectUrl); } catch (_) {}
        decodeObjectUrl = null;
      }
      if (viewer) {
        viewer.decodeUrl = null;
        viewer.decoding = false;
        viewer.pendingN = null;
      }
      if (img) {
        img.removeAttribute("src");
        img.hidden = true;
      }
      activeFrame = false;
    }

    function clearViewTimer() {
      clearWaitingTimer();
      if (viewTimer !== null) {
        try { clearIntervalFn(viewTimer); } catch (_) {}
        viewTimer = null;
      }
    }

    function clearWaitingTimer() {
      if (waitingTimer !== null) {
        try { clearTimer(waitingTimer); } catch (_) {}
        waitingTimer = null;
      }
    }

    function abandonViewerLocal(notice, skipRender) {
      clearViewTimer();
      clearFrame();
      viewer = null;
      exitOwnedFullscreen();
      if (notice && notice.title) {
        viewerNotice = {
          title: notice.title,
          hint: notice.hint || "",
          tone: notice.tone || "warn"
        };
      } else {
        viewerNotice = null;
      }
      if (!skipRender) renderViewer();
    }

    function renderViewer() {
      const info = deriveConnection(snapshot, linkState());
      const phase = viewer ? viewer.phase : null;
      const active = phase === "active";
      const requested = phase === "requested";
      const stopping = phase === "stopping";
      const showBar = requested || active;

      setHidden(el.viewerBar, !showBar);
      setHidden(el.remaining, !active);
      const canFull = fullscreenSupported();
      setHidden(el.fullViewBtn, !(active && activeFrame && canFull));
      setText(el.fullViewBtn, doc && doc.fullscreenElement === el.viewer ? "退出全屏" : "全屏");
      setHidden(el.endViewBtn, !showBar);
      setDisabled(el.endViewBtn, stopping);
      if (active) {
        const waitingSuffix = viewer.waitingReason ? " · " + viewer.waitingReason : "";
        setText(el.remaining, "剩余 " + Math.ceil(Math.max(0, viewer.expiresAt - now()) / 1000) + " 秒" + waitingSuffix);
      }

      let overlayHidden = false;
      let title = "现场画面未开启";
      let hint = "点击「开始查看」后才会向设备申请画面。";
      let tone = "neutral";
      let startVisible = false;
      let startAllowed = false;

      if (active) {
        if (activeFrame) {
          overlayHidden = true;
        } else if (viewer.waitingReason) {
          title = "正在等待新画面…";
          hint = viewer.waitingReason;
        } else {
          title = "正在获取画面…";
          hint = "设备已允许查看，正在等待首帧。";
        }
      } else if (requested) {
        title = "已请求查看，等待设备允许…";
        hint = "设备确认并允许查看后，才会开始请求画面。";
        tone = "pending";
      } else if (stopping) {
        title = "正在结束查看…";
        hint = "已停止请求画面并清屏，正在等待设备确认。";
      } else {
        startVisible = true;
        const check = viewAvailability(snapshot, info.live);
        startAllowed = check.allowed;
        if (viewerNotice) {
          title = viewerNotice.title;
          hint = viewerNotice.hint;
          tone = viewerNotice.tone;
        } else if (!check.allowed) {
          title = "现场画面未开启";
          hint = check.reason;
          tone = snapshot ? "warn" : "neutral";
        }
      }

      if (el.startViewBtn) {
        setHidden(el.startViewBtn, !startVisible);
        setDisabled(el.startViewBtn, !startAllowed);
        setText(el.startViewBtn, "开始查看");
      }
      setHidden(el.stageOverlay, overlayHidden);
      if (!overlayHidden) {
        setText(el.stageTitle, title);
        setText(el.stageHint, hint);
        setTone(el.stageOverlay, tone);
      }
    }

    function renderActions() {
      const live = isLive();
      const pending = actionPending;
      const pendingKind = pending ? pending.action : null;

      const photoCheck = photoAvailability(snapshot, live);
      const photoBusy = pendingKind === "photo";
      setDisabled(el.photoBtn, !photoCheck.allowed || !!pending);
      setText(el.photoBtn, photoBusy ? (pending.accepted ? "等待拍照结果…" : "正在请求拍照…") : "立即拍照");
      let photoHint = "等待设备状态…";
      if (snapshot) {
        if (!photoCheck.allowed) photoHint = "暂不可用：" + photoCheck.reason;
        else if (photoBusy) photoHint = "请求处理中，最终结果以设备状态与飞书受理回执为准。";
        else if (pending) photoHint = "请等待当前操作确认；拍照状态：" + photoStateText(snapshot.photo);
        else photoHint = "拍照状态：" + photoStateText(snapshot.photo);
      }
      setText(el.photoHint, photoHint);

      const watch = watchModel(snapshot, live);
      const watchBusy = pendingKind === "watch_start" || pendingKind === "watch_stop";
      setDisabled(el.watchBtn, !watch.allowed || !!pending || !watch.action);
      setText(el.watchBtn, watchBusy ? (pending.accepted ? "等待状态更新…" : "正在请求…") : watch.label);
      let watchHint = watch.hint || "等待设备状态…";
      if (watch.allowed && pending && !watchBusy) watchHint = "请等待当前操作确认后再操作值守。";
      setText(el.watchHint, watchHint);

      const stopCheck = controlAvailability(snapshot, live);
      const stopBusy = pendingKind === "all_stop";
      setDisabled(el.allStopBtn, !stopCheck.allowed || !!pending);
      setText(el.allStopBtn, stopBusy ? (pending.accepted ? "等待停止确认…" : "正在请求全部停止…") : "全部停止");
      let stopHint = "全部停止会取消所有采集、媒体和待发请求，停止本轮采集/视频/语音并释放相机。";
      if (!stopCheck.allowed) stopHint += " 当前不可用：" + stopCheck.reason;
      else if (pending && !stopBusy) stopHint += " 请等待当前操作确认后再操作。";
      setText(el.allStopHint, stopHint);

      setDisabled(el.logoutBtn, logoutInFlight);
      setText(el.logoutBtn, logoutInFlight ? "正在退出…" : "退出登录");
      setDisabled(el.refreshBtn, refreshInFlight);
    }

    function renderAll() {
      renderAuth();
      if (authState !== "ready") return;
      renderConnection();
      renderNotice();
      renderReadouts();
      renderRecent();
      renderCapabilities();
      renderActions();
      renderViewer();
    }

    function clearReconnectTimer() {
      if (reconnectTimer !== null) {
        try { clearTimer(reconnectTimer); } catch (_) {}
        reconnectTimer = null;
      }
    }

    function closeSocketSilently(reason) {
      socketEpoch += 1;
      const ws = socket;
      socket = null;
      socketOpen = false;
      socketReady = false;
      if (ws) {
        ws.onopen = null;
        ws.onmessage = null;
        ws.onerror = null;
        ws.onclose = null;
        try { ws.close(1000, reason || "stop"); } catch (_) {}
      }
    }

    function cancelConfirm() {
      const resolver = confirmResolver;
      confirmResolver = null;
      confirmTrigger = null;
      if (el.confirmDialog && el.confirmDialog.open && typeof el.confirmDialog.close === "function") {
        try { el.confirmDialog.close("cancel"); } catch (_) {}
      }
      if (resolver) resolver(false);
    }

    function hardResetClient() {
      clearReconnectTimer();
      clearViewTimer();
      clearFrame();
      viewer = null;
      viewerNotice = null;
      exitOwnedFullscreen();
      closeSocketSilently("reset");
      socketOpen = false;
      socketReady = false;
      actionPending = null;
      cancelConfirm();
      setActionStatus("", "pending", false);
    }

    function scheduleReconnect() {
      clearReconnectTimer();
      if (!loggedIn || authState !== "ready" || leaving || offline || pageHidden() || !navigatorOnline()) return;
      const delay = Math.min(15000, 1000 * Math.pow(2, reconnectAttempt));
      reconnectAttempt += 1;
      reconnectTimer = setTimer(() => {
        reconnectTimer = null;
        connectSocket();
      }, delay);
    }

    function applySnapshot(rawState, seq) {
      let normalized = rawState === null ? null : normalizeSnapshot(rawState);
      if (rawState !== null && rawState !== undefined && normalized === null) normalized = null;
      if (normalized === null && viewer) {
        sendViewStopFor(viewer.id);
        abandonViewerLocal({
          title: "状态不可用",
          hint: "设备状态暂不可用，已停止查看并清屏。请重新点击「开始查看」。",
          tone: "warn"
        });
      }
      snapshot = normalized;
      if (Number.isFinite(seq)) lastSeq = seq;
      if (snapshot && viewer) {
        if (snapshot.mode === "privacy") {
          sendViewStopFor(viewer.id);
          abandonViewerLocal({
            title: "查看已停止",
            hint: "设备处于隐私模式，已停止查看并清屏。手机不能解除现场隐私。",
            tone: "warn"
          });
          announce("设备处于隐私模式，已停止查看并清屏。");
        } else if (snapshot.mode === "offline" || snapshot.device.online !== true) {
          sendViewStopFor(viewer.id);
          abandonViewerLocal({
            title: "查看已停止",
            hint: "设备已离线，已停止查看并清屏。请恢复在线后重新点击「开始查看」。",
            tone: "warn"
          });
          announce("设备已离线，已停止查看并清屏。");
        } else if (snapshot.capabilities.video !== true) {
          sendViewStopFor(viewer.id);
          abandonViewerLocal({
            title: "查看已停止",
            hint: "现场未允许网页查看或设备不支持视频，已停止查看并清屏。",
            tone: "warn"
          });
          announce("现场未允许网页查看，已停止查看并清屏。");
        }
      }
      resolvePendingAction(snapshot);
      renderAll();
    }

    function finishAction(owner, ok, text, tone) {
      if (actionPending !== owner) return;
      const action = owner.action;
      actionPending = null;
      setActionStatus(text, tone, false);
      if (action === "all_stop" || action === "watch_stop") {
        viewerNotice = {
          title: ok ? (action === "all_stop" ? "已全部停止" : "值守已关闭") : "操作未完成",
          hint: text + (ok ? " 请重新点击「开始查看」查看现场。" : " 请核对当前状态后重试。"),
          tone: ok ? "ok" : (tone === "warn" ? "warn" : "error")
        };
      }
      renderActions();
      renderViewer();
      announce(text);
    }

    function resolvePendingAction(s) {
      if (!actionPending || !s) return;
      const p = actionPending;
      const seqAdvanced = typeof lastSeq === "number" && typeof p.baseSeq === "number" && lastSeq > p.baseSeq;
      const genAdvanced = s.generation !== null && p.baseGeneration !== null && s.generation > p.baseGeneration;
      const modeChanged = s.mode !== p.baseMode;

      if (p.action === "photo") {
        const photoChanged = s.photo.last !== p.basePhotoLast || s.photo.pending !== p.basePhotoPending;
        const progressed = genAdvanced || p.seenPending || photoChanged;
        if (s.photo.pending === true || s.photo.last === "pending") {
          p.seenPending = true;
          if (p.accepted || photoChanged || genAdvanced) {
            setActionStatus("正在采集/发送，等待飞书受理回执…", "pending", false);
            renderActions();
          }
          return;
        }
        if (!progressed) return;
        if (s.photo.last === "sent") {
          if (photoChanged || genAdvanced || p.seenPending) {
            finishAction(p, true, "飞书已受理（平台受理，不等同手机实收）。", "ok");
          }
        } else if (s.photo.last === "failed") {
          if (photoChanged || genAdvanced || p.seenPending) {
            finishAction(p, false, s.photo.message || "拍照失败，请检查设备状态后重试。", "error");
          }
        } else if (s.photo.last === "idle" && (p.seenPending || genAdvanced)) {
          finishAction(p, false, "拍照请求已结束，但未收到飞书受理回执；结果未确认，请刷新状态并核对。", "warn");
        }
        return;
      }

      if (p.action === "watch_start") {
        if (s.mode === "pending" || s.mode === "armed") {
          if (modeChanged || p.accepted || genAdvanced) {
            finishAction(p, true, s.mode === "pending" ? "已开启值守，环境待校准。" : "值守已开启，已设防。", "ok");
          }
        } else if (modeChanged && (s.mode === "privacy" || s.mode === "offline" || s.mode === "unarmed")) {
          let why = "设备状态已更新，但值守未开启；请核对当前状态。";
          if (s.mode === "privacy") why = "设备处于隐私模式，未能开启值守。";
          else if (s.mode === "offline") why = "设备离线，未能开启值守。";
          finishAction(p, false, why, "warn");
        } else if (genAdvanced && s.mode === p.baseMode) {
          finishAction(p, false, "设备状态已更新，但值守未开启；请核对当前状态后再试。", "warn");
        }
        return;
      }

      if (p.action === "watch_stop") {
        if (s.mode === "unarmed" && (modeChanged || p.accepted || genAdvanced)) {
          finishAction(p, true, "值守已关闭，本轮采集已停止。", "ok");
        } else if (s.mode === "privacy" && modeChanged) {
          finishAction(p, true, "设备处于隐私模式，值守与采集已停止。", "ok");
        } else if (s.mode === "offline" && modeChanged) {
          finishAction(p, false, "设备已离线，无法确认关闭结果。", "warn");
        }
        return;
      }

      if (p.action === "all_stop") {
        const mediaStopped = s.media.active !== true;
        const photoStopped = !(s.photo.pending === true || s.photo.last === "pending");
        if (mediaStopped && photoStopped) {
          const stateChanged = s.media.active !== p.baseMediaActive || s.photo.pending !== p.basePhotoPending || modeChanged;
          if (stateChanged || genAdvanced || (p.accepted && seqAdvanced)) {
            finishAction(p, true, "全部停止已确认：本轮采集、媒体和待发请求已停止。", "ok");
          }
        } else if (p.accepted || genAdvanced || seqAdvanced) {
          setActionStatus("设备正在停止采集与媒体，等待最终状态…", "pending", false);
          renderActions();
        }
      }
    }

    function handleActionReply(msg) {
      if (!actionPending || !msg.id || msg.id !== actionPending.id) return;
      if (msg.status === "accepted") {
        actionPending.accepted = true;
        const text = actionPending.action === "photo"
          ? "设备已受理拍照请求，等待采集与发送状态更新…"
          : "设备已受理请求，等待状态快照确认结果…";
        setActionStatus(text, "pending", true);
        renderActions();
        return;
      }
      if (msg.status === "rejected" || msg.status === "error" || msg.status === "failed") {
        const action = actionPending.action;
        const reason = reasonText(msg.reason || msg.message, "设备拒绝了该操作。");
        actionPending = null;
        const text = actionDisplayName(action) + "未执行：" + reason;
        if (action === "all_stop" || action === "watch_stop") {
          viewerNotice = { title: "操作未完成", hint: text, tone: "error" };
        }
        setActionStatus(text, "error", false);
        renderActions();
        renderViewer();
        announce(text);
      }
    }

    function performAction(action) {
      if (authState !== "ready" || !loggedIn) return;
      if (actionPending) {
        announce("上一个操作仍在等待确认，请稍候。");
        return;
      }
      const live = isLive();
      if (action === "photo") {
        const check = photoAvailability(snapshot, live);
        if (!check.allowed) {
          setActionStatus("拍照不可用：" + check.reason, "warn", true);
          return;
        }
      } else if (action === "all_stop") {
        const check = controlAvailability(snapshot, live);
        if (!check.allowed) {
          setActionStatus("全部停止不可用：" + check.reason, "warn", true);
          return;
        }
        if (viewer) {
          abandonViewerLocal({
            title: "正在全部停止…",
            hint: "已清空画面并停止请求，等待设备确认停止全部采集与媒体。",
            tone: "warn"
          });
        }
      } else if (action === "watch_start" || action === "watch_stop") {
        const model = watchModel(snapshot, live);
        if (!model.allowed || model.action !== action) {
          setActionStatus("值守操作不可用：" + model.hint, "warn", true);
          return;
        }
        if (action === "watch_stop" && viewer) {
          abandonViewerLocal({
            title: "正在关闭值守…",
            hint: "已停止请求画面并清屏，等待设备确认撤防并停止本轮采集。",
            tone: "warn"
          });
        }
      }
      const id = nextId();
      const p = {
        id: id,
        action: action,
        accepted: false,
        baseGeneration: snapshot ? snapshot.generation : null,
        baseMode: snapshot ? snapshot.mode : "unknown",
        baseSeq: lastSeq,
        basePhotoLast: snapshot ? snapshot.photo.last : "unknown",
        basePhotoPending: snapshot ? snapshot.photo.pending : false,
        baseMediaActive: snapshot ? snapshot.media.active : false,
        seenPending: false
      };
      actionPending = p;
      if (!sendMessage(buildAction(id, action))) {
        actionPending = null;
        const text = "连接不可用，未发出" + actionDisplayName(action) + "请求。";
        if (action === "all_stop" || action === "watch_stop") {
          viewerNotice = { title: "操作未发送", hint: text, tone: "error" };
        }
        setActionStatus(text, "error", false);
        renderAll();
        announce(text);
        return;
      }
      setActionStatus(pendingRequestText(action), "pending", false);
      renderActions();
      renderViewer();
    }

    function requestNextFrame() {
      if (!viewer || viewer.phase !== "active") return;
      if (!socketReady || !isLive()) {
        interruptViewer(viewer, "连接已断开", "设备连接不可用，已停止请求并清屏。请重新点击「开始查看」。", true);
        return;
      }
      if (viewer.pendingN !== null || viewer.decoding) return;
      const n = viewer.nextN;
      viewer.pendingN = n;
      viewer.nextN = n + 1;
      if (!sendMessage(buildFrameRequest(n))) {
        viewer.pendingN = null;
        interruptViewer(viewer, "连接已断开", "未能发出画面请求，已停止查看并清屏。请重新点击「开始查看」。", false);
      }
    }

    function interruptViewer(owner, title, hint, notifyServer) {
      if (!viewer || viewer !== owner) return;
      if (notifyServer) sendViewStopFor(owner.id);
      abandonViewerLocal({ title: title, hint: hint, tone: "error" });
      announce(title + "：" + hint);
    }

    function finishFrameDecoded(owner, url) {
      if (!viewer || viewer !== owner || owner.phase !== "active" || decodeObjectUrl !== url) return;
      const img = el.frame;
      if (img) {
        img.onload = null;
        img.onerror = null;
      }
      if (activeObjectUrl && activeObjectUrl !== url) {
        try { revokeObjectURL(activeObjectUrl); } catch (_) {}
      }
      activeObjectUrl = url;
      decodeObjectUrl = null;
      owner.decodeUrl = null;
      owner.decoding = false;
      activeFrame = true;
      if (img) img.hidden = false;
      renderViewer();
      if (!isLive()) {
        interruptViewer(owner, "连接已断开", "设备连接不可用，已停止查看并清屏。请重新点击「开始查看」。", true);
        return;
      }
      requestNextFrame();
    }

    function handleFrame(msg) {
      if (!viewer || viewer.phase !== "active") return;
      if (viewer.pendingN === null || msg.n !== viewer.pendingN) return;
      viewer.pendingN = null;
      viewer.decoding = true;
      const owner = viewer;
      if (msg.jpeg === null || msg.jpeg === undefined) {
        const reasonKey = typeof msg.reason === "string" ? msg.reason.toLowerCase() : "";
        if (reasonKey === "waiting") {
          owner.decoding = false;
          owner.pendingN = null;
          owner.nextN = msg.n;
          owner.waitingReason = reasonText("waiting", "正在等待新画面。");
          renderViewer();
          clearWaitingTimer();
          waitingTimer = setTimer(() => {
            waitingTimer = null;
            if (viewer === owner && owner.phase === "active" && socketReady && isLive()) {
              owner.waitingReason = "";
              requestNextFrame();
            }
          }, WAITING_RETRY_MS);
          return;
        }
        const reason = reasonText(msg.reason || msg.message, "设备暂未提供画面。");
        sendViewStopFor(owner.id);
        abandonViewerLocal({
          title: "画面暂不可用",
          hint: reason + " 已停止请求并清屏，请重新点击「开始查看」。",
          tone: "warn"
        });
        announce("画面暂不可用：" + reason);
        return;
      }
      owner.waitingReason = "";
      if (typeof msg.jpeg !== "string" || msg.jpeg.length === 0) {
        interruptViewer(owner, "画面数据无效", "收到的画面数据无法绘制，已停止请求并清屏。请重新点击「开始查看」。", true);
        return;
      }
      let url = null;
      try {
        if (!atobFn || !BlobCtor) throw new Error("decode unavailable");
        const binary = atobFn(msg.jpeg);
        if (!binary || binary.length === 0) throw new Error("empty");
        const bytes = new Uint8Array(binary.length);
        for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
        const blob = new BlobCtor([bytes], { type: "image/jpeg" });
        url = createObjectURL(blob);
      } catch (_) {
        interruptViewer(owner, "画面解码失败", "收到的画面数据无法绘制，已停止请求并清屏。请重新点击「开始查看」。", true);
        return;
      }
      if (!viewer || viewer !== owner || owner.phase !== "active") {
        try { revokeObjectURL(url); } catch (_) {}
        return;
      }
      if (decodeObjectUrl) {
        try { revokeObjectURL(decodeObjectUrl); } catch (_) {}
        decodeObjectUrl = null;
      }
      decodeObjectUrl = url;
      owner.decodeUrl = url;
      const img = el.frame;
      img.onload = () => {
        if (!viewer || viewer !== owner || owner.phase !== "active" || decodeObjectUrl !== url) return;
        img.onload = null;
        img.onerror = null;
        const finish = () => finishFrameDecoded(owner, url);
        if (typeof img.decode === "function") {
          let result = null;
          try { result = img.decode(); } catch (_) { finish(); return; }
          if (result && typeof result.then === "function") result.then(finish, finish);
          else finish();
        } else {
          finish();
        }
      };
      img.onerror = () => {
        if (viewer !== owner) {
          if (decodeObjectUrl === url) {
            try { revokeObjectURL(url); } catch (_) {}
            decodeObjectUrl = null;
          }
          return;
        }
        if (decodeObjectUrl === url) {
          try { revokeObjectURL(url); } catch (_) {}
          decodeObjectUrl = null;
        }
        img.onload = null;
        img.onerror = null;
        interruptViewer(owner, "画面解码失败", "收到的画面未能完成绘制，已停止请求并清屏。请重新点击「开始查看」。", true);
      };
      img.src = url;
    }

    function handleViewMessage(msg) {
      if (!viewer || !msg || msg.id !== viewer.id) return;
      const status = msg.status;
      if (status === "requested") {
        if (viewer.phase === "requested") renderViewer();
        return;
      }
      if (status === "active") {
        if (viewer.phase !== "requested") return;
        viewer.phase = "active";
        const expires = Number.isFinite(msg.expiresInMs) && msg.expiresInMs >= 0 ? msg.expiresInMs : DEFAULT_VIEW_MS;
        viewer.expiresAt = now() + expires;
        viewer.nextN = 1;
        viewer.pendingN = null;
        viewer.decoding = false;
        viewer.decodeUrl = null;
        viewer.waitingReason = "";
        viewerNotice = null;
        activeFrame = false;
        startViewTimer();
        renderViewer();
        requestNextFrame();
        announce("查看已开始，等待首帧。");
        return;
      }
      if (status === "stopped" || status === "ended") {
        abandonViewerLocal({
          title: "查看已结束",
          hint: "画面已清空，本次查看已结束。请重新点击「开始查看」。",
          tone: "neutral"
        });
        announce("查看已结束，画面已清空。");
        return;
      }
      if (status === "rejected" || status === "error" || status === "failed") {
        const reason = reasonText(msg.reason || msg.message, "查看请求未获允许，请稍后重试。");
        abandonViewerLocal({
          title: "无法查看现场",
          hint: reason + " 请重新点击「开始查看」重试。",
          tone: "error"
        });
        announce("无法查看现场：" + reason);
      }
    }

    function handleEnd(msg) {
      if (!viewer) return;
      if (msg.id && msg.id !== viewer.id) return;
      const reason = reasonText(msg.reason || msg.message, "本次查看已结束。");
      abandonViewerLocal({
        title: "查看已结束",
        hint: reason + " 画面已清空，请重新点击「开始查看」。",
        tone: "neutral"
      });
      announce("查看已结束：" + reason);
    }

    function handleError(msg) {
      const reason = reasonText(msg.reason || msg.message || msg.code, "设备返回错误，操作未完成。");
      let handledViewer = false;
      if (viewer) {
        sendViewStopFor(viewer.id);
        abandonViewerLocal({
          title: "查看已中断",
          hint: reason + " 画面已清空，请重新点击「开始查看」。",
          tone: "error"
        });
        announce("查看已中断：" + reason);
        handledViewer = true;
      }
      if (actionPending && (!msg.id || msg.id === actionPending.id)) {
        const p = actionPending;
        actionPending = null;
        const text = actionDisplayName(p.action) + "失败：" + reason;
        if (p.action === "all_stop" || p.action === "watch_stop") {
          viewerNotice = { title: "操作未完成", hint: text, tone: "error" };
        }
        setActionStatus(text, "error", false);
        renderActions();
        renderViewer();
        announce(text);
      } else if (!handledViewer) {
        setActionStatus("实时连接出错：" + reason, "error", true);
      }
    }

    function handleSocketMessage(raw) {
      let msg = null;
      try {
        if (typeof raw !== "string") throw new Error("not text");
        msg = JSON.parse(raw);
      } catch (_) {
        if (viewer) interruptViewer(viewer, "消息异常", "收到无法识别的实时消息，已停止查看并清屏。请重新点击「开始查看」。", true);
        else setActionStatus("收到无法识别的实时消息，已忽略。", "warn", true);
        return;
      }
      if (!isRecord(msg) || msg.v !== VERSION || typeof msg.type !== "string") {
        if (viewer) interruptViewer(viewer, "消息异常", "收到不兼容的实时消息，已停止查看并清屏。请刷新页面或核对设备版本。", true);
        else setActionStatus("收到不兼容的实时消息，已忽略。", "warn", true);
        return;
      }
      switch (msg.type) {
        case "hello":
          if (!socketReady) {
            socketReady = true;
            socketOpen = true;
            reconnectAttempt = 0;
          }
          if (Number.isFinite(msg.seq)) lastSeq = msg.seq;
          if (Object.prototype.hasOwnProperty.call(msg, "state")) {
            applySnapshot(msg.state, msg.seq);
          } else {
            renderAll();
            if (socketReady) sendMessage(buildStateRequest());
          }
          break;
        case "state": {
          if (!socketReady) return;
          if (Number.isFinite(msg.seq) && typeof lastSeq === "number" && msg.seq < lastSeq) return;
          if (Object.prototype.hasOwnProperty.call(msg, "state")) applySnapshot(msg.state, msg.seq);
          break;
        }
        case "view":
          handleViewMessage(msg);
          break;
        case "frame":
          handleFrame(msg);
          break;
        case "action":
          handleActionReply(msg);
          break;
        case "end":
          handleEnd(msg);
          break;
        case "error":
          handleError(msg);
          break;
        default:
          break;
      }
    }

    function handleSocketClosed() {
      const hadViewer = !!viewer;
      socket = null;
      socketOpen = false;
      socketReady = false;
      if (viewer) {
        abandonViewerLocal({
          title: "连接已断开",
          hint: "已停止请求并清屏，正在等待重新连接状态。恢复后不会自动开始查看，请重新点击「开始查看」。",
          tone: "warn"
        });
      }
      if (actionPending) {
        const action = actionPending.action;
        actionPending = null;
        setActionStatus(actionDisplayName(action) + "结果未确认：实时连接已断开。", "warn", false);
      }
      renderAll();
      announce(hadViewer ? "连接已断开，已停止查看并清屏。恢复后需重新点击开始查看。" : "实时连接已断开，正在重新连接状态。");
      scheduleReconnect();
    }

    function connectSocket() {
      if (!loggedIn || authState !== "ready" || leaving || pageHidden() || !navigatorOnline()) return;
      if (socket) return;
      if (typeof WS !== "function") {
        setActionStatus("当前环境无法建立实时连接，请检查浏览器或刷新页面。", "error", true);
        renderAll();
        scheduleReconnect();
        return;
      }
      clearReconnectTimer();
      let ws = null;
      try {
        ws = new WS(wsUrl());
      } catch (_) {
        scheduleReconnect();
        renderAll();
        return;
      }
      socketEpoch += 1;
      const epoch = socketEpoch;
      socket = ws;
      socketOpen = false;
      socketReady = false;
      ws.onopen = () => {
        if (epoch !== socketEpoch || socket !== ws) return;
        socketOpen = true;
        reconnectAttempt = 0;
        renderAll();
        if (!sendMessage(buildHello())) {
          try { ws.close(); } catch (_) {}
        }
      };
      ws.onmessage = (event) => {
        if (epoch !== socketEpoch || socket !== ws) return;
        const data = event && event.data !== undefined ? event.data : event;
        handleSocketMessage(data);
      };
      ws.onerror = () => {
        if (epoch !== socketEpoch || socket !== ws) return;
        try { ws.close(); } catch (_) {}
      };
      ws.onclose = () => {
        if (epoch !== socketEpoch || socket !== ws) return;
        handleSocketClosed();
      };
      renderAll();
    }

    function teardownRealtime(notice, options) {
      const opts = options || {};
      clearReconnectTimer();
      if (viewer) {
        if (opts.notifyServer !== false) sendViewStopFor(viewer.id);
        abandonViewerLocal({
          title: opts.title || "查看已停止",
          hint: notice || "已停止查看并清屏。",
          tone: opts.tone || "warn"
        }, true);
      } else if (notice && opts.showWhenIdle) {
        viewerNotice = {
          title: opts.title || "连接不可用",
          hint: notice,
          tone: opts.tone || "warn"
        };
      }
      if (actionPending) {
        const action = actionPending.action;
        actionPending = null;
        setActionStatus(actionDisplayName(action) + "结果未确认：连接已断开。", "warn", false);
      }
      if (opts.closeSocket !== false) closeSocketSilently(opts.closeReason || "stop");
      socketOpen = false;
      socketReady = false;
      renderAll();
    }

    function showLoginState() {
      hardResetClient();
      snapshot = null;
      lastSeq = null;
      loggedIn = false;
      authState = "login";
      renderAll();
    }

    function showForbiddenState() {
      hardResetClient();
      snapshot = null;
      lastSeq = null;
      loggedIn = false;
      authState = "forbidden";
      renderAll();
    }

    function showErrorState(title, text) {
      hardResetClient();
      snapshot = null;
      lastSeq = null;
      loggedIn = false;
      authState = "error";
      setText(el.errorTitle, title || "暂时无法读取设备状态");
      setText(el.errorText, text || "请确认手机与设备在同一局域网，并保持设备在线。");
      renderAll();
      announce(title || "暂时无法读取设备状态");
    }

    async function checkAuthAndLoad() {
      if (refreshInFlight) return;
      refreshInFlight = true;
      authCheckEpoch += 1;
      const epoch = authCheckEpoch;
      hardResetClient();
      snapshot = null;
      lastSeq = null;
      loggedIn = false;
      authState = "checking";
      offline = !!(win && win.navigator && win.navigator.onLine === false);
      renderAll();
      try {
        if (!fetchImpl) throw new Error("fetch unavailable");
        const resp = await fetchImpl("/api/state", {
          method: "GET",
          credentials: "same-origin",
          cache: "no-store",
          headers: { "Accept": "application/json" }
        });
        if (epoch !== authCheckEpoch) return;
        if (resp.status === 401) {
          refreshInFlight = false;
          showLoginState();
          return;
        }
        if (resp.status === 403) {
          refreshInFlight = false;
          showForbiddenState();
          return;
        }
        if (!resp.ok) {
          refreshInFlight = false;
          showErrorState("暂时无法读取设备状态", "请确认手机与设备在同一局域网，并保持设备在线。");
          return;
        }
        let data = null;
        try { data = await resp.json(); } catch (_) {
          refreshInFlight = false;
          if (epoch === authCheckEpoch) showErrorState("设备返回的状态无法识别", "请刷新页面后重试；若仍失败，请联系现场人员核对设备版本。");
          return;
        }
        if (epoch !== authCheckEpoch) return;
        if (!isRecord(data) || data.v !== VERSION || !Object.prototype.hasOwnProperty.call(data, "state") || (data.state !== null && !isRecord(data.state))) {
          refreshInFlight = false;
          showErrorState("设备返回的状态不兼容", "请刷新页面或核对设备版本后重试。");
          return;
        }
        snapshot = data.state === null ? null : normalizeSnapshot(data.state);
        if (Number.isFinite(data.seq)) lastSeq = data.seq;
        loggedIn = true;
        authState = "ready";
        refreshInFlight = false;
        renderAll();
        connectSocket();
      } catch (_) {
        if (epoch !== authCheckEpoch) return;
        refreshInFlight = false;
        showErrorState("无法连接设备服务", "请确认手机与设备在同一局域网，并保持设备在线。");
      }
    }

    async function refreshState() {
      if (authState !== "ready" || !loggedIn || leaving || pageHidden()) return;
      if (!navigatorOnline()) {
        announce("网络已断开，请恢复网络后再刷新状态。");
        return;
      }
      if (socket && socketOpen && socketReady) {
        if (sendMessage(buildStateRequest())) announce("已请求刷新状态。");
        else announce("无法发出刷新请求，请稍后重试。");
        return;
      }
      if (refreshInFlight) return;
      refreshInFlight = true;
      renderActions();
      try {
        if (!fetchImpl) throw new Error("fetch unavailable");
        const resp = await fetchImpl("/api/state", {
          method: "GET",
          credentials: "same-origin",
          cache: "no-store",
          headers: { "Accept": "application/json" }
        });
        if (resp.status === 401) {
          showLoginState();
          return;
        }
        if (resp.status === 403) {
          showForbiddenState();
          return;
        }
        if (!resp.ok) throw new Error("status");
        const data = await resp.json();
        if (!isRecord(data) || data.v !== VERSION || !Object.prototype.hasOwnProperty.call(data, "state") || (data.state !== null && !isRecord(data.state))) {
          throw new Error("shape");
        }
        if (leaving || pageHidden()) return;
        snapshot = data.state === null ? null : normalizeSnapshot(data.state);
        if (Number.isFinite(data.seq)) lastSeq = data.seq;
        authState = "ready";
        loggedIn = true;
        renderAll();
        if (!socket) connectSocket();
      } catch (_) {
        setActionStatus("刷新状态失败，请检查网络或稍后重试。", "error", true);
      } finally {
        refreshInFlight = false;
        renderActions();
      }
    }

    async function logout() {
      if (logoutInFlight) return;
      logoutInFlight = true;
      if (viewer) {
        sendViewStopFor(viewer.id);
        abandonViewerLocal({
          title: "正在退出登录…",
          hint: "已停止查看并清屏。",
          tone: "warn"
        });
      }
      clearReconnectTimer();
      closeSocketSilently("logout");
      socketOpen = false;
      socketReady = false;
      renderAll();
      let resp = null;
      try {
        if (fetchImpl) {
          resp = await fetchImpl("/api/logout", {
            method: "POST",
            credentials: "same-origin",
            cache: "no-store"
          });
        }
      } catch (_) {
        resp = null;
      }
      logoutInFlight = false;
      if (resp && (resp.ok || resp.status === 401)) {
        loggedIn = false;
        authState = "login";
        snapshot = null;
        lastSeq = null;
        actionPending = null;
        viewerNotice = null;
        setActionStatus("", "pending", false);
        renderAll();
        announce("已退出登录。");
        return;
      }
      setActionStatus("退出登录失败，请稍后重试或关闭页面。", "error", true);
      renderActions();
      if (authState === "ready" && loggedIn && !leaving && !pageHidden() && navigatorOnline()) connectSocket();
    }

    function startViewer() {
      if (authState !== "ready" || viewer) return;
      const info = deriveConnection(snapshot, linkState());
      const check = viewAvailability(snapshot, info.live);
      if (!check.allowed) {
        viewerNotice = { title: "暂不能开始查看", hint: check.reason, tone: "warn" };
        renderViewer();
        announce(check.reason);
        return;
      }
      clearFrame();
      exitOwnedFullscreen();
      const id = nextId();
      viewer = {
        id: id,
        phase: "requested",
        expiresAt: 0,
        nextN: 1,
        pendingN: null,
        decoding: false,
        decodeUrl: null
      };
      viewerNotice = null;
      if (!sendMessage(buildViewStart(id))) {
        viewer = null;
        viewerNotice = { title: "连接不可用", hint: "未能发出查看请求，请先刷新状态。", tone: "warn" };
        renderViewer();
        announce("未能发出查看请求，请先刷新状态。");
        return;
      }
      renderViewer();
      announce("已请求查看，等待设备允许。");
    }

    function endViewerByUser() {
      if (!viewer || viewer.phase === "stopping") return;
      const id = viewer.id;
      clearViewTimer();
      clearFrame();
      exitOwnedFullscreen();
      viewer = { id: id, phase: "stopping" };
      viewerNotice = null;
      if (!sendViewStopFor(id)) {
        viewer = null;
        viewerNotice = {
          title: "查看已停止",
          hint: "画面已清空；连接不可用，未能通知设备确认。",
          tone: "warn"
        };
        renderViewer();
        announce("查看已停止并清屏。");
        return;
      }
      renderViewer();
      announce("正在结束查看，已停止请求画面。");
    }

    function startViewTimer() {
      clearViewTimer();
      const tick = () => {
        if (!viewer || viewer.phase !== "active") return;
        const left = Math.max(0, viewer.expiresAt - now());
        const waitingSuffix = viewer.waitingReason ? " · " + viewer.waitingReason : "";
        setText(el.remaining, "剩余 " + Math.ceil(left / 1000) + " 秒" + waitingSuffix);
        if (left <= 0) {
          const id = viewer.id;
          sendViewStopFor(id);
          abandonViewerLocal({
            title: "查看已结束",
            hint: "查看时限已到，已停止请求并清屏。请重新点击「开始查看」。",
            tone: "warn"
          });
          announce("查看时限已到，已停止查看并清屏。");
        }
      };
      tick();
      viewTimer = setIntervalFn(tick, 250);
    }

    async function toggleFullscreen() {
      if (!viewer || viewer.phase !== "active") return;
      try {
        if (doc.fullscreenElement === el.viewer) {
          if (typeof doc.exitFullscreen === "function") await doc.exitFullscreen();
        } else if (el.viewer && typeof el.viewer.requestFullscreen === "function") {
          await el.viewer.requestFullscreen();
        }
      } catch (_) {
        setActionStatus("无法进入全屏，可继续使用页面内画面。", "warn", true);
      }
      renderViewer();
    }

    function requestConfirm(options) {
      if (!el.confirmDialog) return Promise.resolve(false);
      if (confirmResolver) cancelConfirm();
      const opts = options || {};
      setText(el.confirmTitle, opts.title || "确认操作");
      setText(el.confirmMessage, opts.message || "");
      setText(el.confirmOk, opts.confirmLabel || "确认");
      if (typeof el.confirmDialog.showModal === "function") {
        confirmTrigger = doc && doc.activeElement ? doc.activeElement : null;
        el.confirmDialog.returnValue = "cancel";
        el.confirmDialog.showModal();
        if (el.confirmCancel && typeof el.confirmCancel.focus === "function") el.confirmCancel.focus();
        return new Promise((resolve) => { confirmResolver = resolve; });
      }
      if (typeof win.confirm === "function") {
        return Promise.resolve(win.confirm((opts.title || "确认操作") + "\n\n" + (opts.message || "")));
      }
      return Promise.resolve(false);
    }

    function onConfirmClose() {
      const resolver = confirmResolver;
      confirmResolver = null;
      const confirmed = !!(resolver && el.confirmDialog && el.confirmDialog.returnValue === "confirm");
      if (resolver) resolver(confirmed);
      if (confirmTrigger && typeof confirmTrigger.focus === "function") confirmTrigger.focus();
      confirmTrigger = null;
    }

    async function onWatchButtonClick() {
      if (authState !== "ready" || actionPending) return;
      const model = watchModel(snapshot, isLive());
      if (!model.allowed || !model.action) {
        setActionStatus("值守操作不可用：" + model.hint, "warn", true);
        return;
      }
      if (model.action === "watch_stop") {
        const confirmed = await requestConfirm({
          title: "确认关闭值守",
          message: "关闭值守将撤防，并停止本轮采集/视频/语音并释放相机。确认继续？",
          confirmLabel: "确认关闭值守"
        });
        if (!confirmed || actionPending || authState !== "ready") return;
        const again = watchModel(snapshot, isLive());
        if (!again.allowed || again.action !== "watch_stop") {
          setActionStatus("设备状态已变化，未发送关闭值守请求。", "warn", true);
          renderAll();
          return;
        }
        performAction("watch_stop");
        return;
      }
      performAction("watch_start");
    }

    async function onAllStopClick() {
      if (authState !== "ready" || actionPending) return;
      const check = controlAvailability(snapshot, isLive());
      if (!check.allowed) {
        setActionStatus("全部停止不可用：" + check.reason, "warn", true);
        return;
      }
      const confirmed = await requestConfirm({
        title: "确认全部停止",
        message: "全部停止会取消所有采集、媒体和待发请求，停止本轮采集/视频/语音并释放相机。确认继续？",
        confirmLabel: "确认全部停止"
      });
      if (!confirmed || actionPending || authState !== "ready") return;
      const again = controlAvailability(snapshot, isLive());
      if (!again.allowed) {
        setActionStatus("设备状态已变化，未发送全部停止请求。", "warn", true);
        renderAll();
        return;
      }
      performAction("all_stop");
    }

    function toggleRecent() {
      if (!el.recentBtn || !el.recentPanel) return;
      const expanded = el.recentBtn.getAttribute("aria-expanded") === "true";
      const next = !expanded;
      el.recentBtn.setAttribute("aria-expanded", next ? "true" : "false");
      el.recentPanel.hidden = !next;
    }

    function onOffline() {
      offline = true;
      teardownRealtime(
        "网络已断开，已停止查看并清屏；恢复网络后请重新点击「开始查看」。",
        { title: "网络已断开", closeSocket: true, showWhenIdle: true, tone: "warn", closeReason: "offline" }
      );
      announce("网络已断开，已停止查看并清屏。");
    }

    function onOnline() {
      offline = false;
      if (authState === "ready" && loggedIn && !leaving && !pageHidden()) {
        announce("网络已恢复，正在重新连接状态；不会自动开始查看。");
        refreshState();
      }
    }

    function onVisibilityChange() {
      if (pageHidden()) {
        cancelConfirm();
        const hadViewer = !!viewer;
        teardownRealtime(
          hadViewer ? "页面已隐藏，已停止查看并清屏；回到页面后请重新点击「开始查看」。" : "",
          { title: "页面已隐藏", closeSocket: true, showWhenIdle: false, tone: "warn", closeReason: "hidden" }
        );
        if (hadViewer) announce("页面已隐藏，已停止查看并清屏。");
        return;
      }
      if (authState === "ready" && loggedIn && !leaving) {
        if (!navigatorOnline()) {
          offline = true;
          renderAll();
          return;
        }
        if (!socket) {
          refreshState();
          announce("页面已回到前台，查看不会自动恢复；需要重新点击「开始查看」。");
        }
      }
    }

    function onPageHide() {
      leaving = true;
      cancelConfirm();
      teardownRealtime(
        viewer ? "页面已离开，已停止查看并清屏。回到页面后请重新点击「开始查看」。" : "",
        { title: "页面已离开", closeSocket: true, showWhenIdle: false, tone: "warn", closeReason: "pagehide" }
      );
    }

    function onBeforeUnload() {
      leaving = true;
      cancelConfirm();
      if (viewer) sendViewStopFor(viewer.id);
      clearReconnectTimer();
      clearViewTimer();
      clearFrame();
      viewer = null;
      closeSocketSilently("beforeunload");
      socketOpen = false;
      socketReady = false;
    }

    function onPageShow(event) {
      if (!event || !event.persisted) return;
      leaving = false;
      if (authState === "ready" && loggedIn && !pageHidden() && navigatorOnline() && !socket) {
        refreshState();
      }
    }

    function bindEvents() {
      listen(el.retryBtn, "click", () => { checkAuthAndLoad(); });
      listen(el.refreshBtn, "click", () => { refreshState(); });
      listen(el.startViewBtn, "click", startViewer);
      listen(el.endViewBtn, "click", endViewerByUser);
      listen(el.fullViewBtn, "click", toggleFullscreen);
      listen(el.photoBtn, "click", () => performAction("photo"));
      listen(el.watchBtn, "click", onWatchButtonClick);
      listen(el.recentBtn, "click", toggleRecent);
      listen(el.allStopBtn, "click", onAllStopClick);
      listen(el.logoutBtn, "click", logout);
      listen(el.confirmOk, "click", () => {
        if (el.confirmDialog && el.confirmDialog.open) el.confirmDialog.close("confirm");
      });
      listen(el.confirmCancel, "click", () => {
        if (el.confirmDialog && el.confirmDialog.open) el.confirmDialog.close("cancel");
      });
      listen(el.confirmDialog, "close", onConfirmClose);
      listen(win, "offline", onOffline);
      listen(win, "online", onOnline);
      listen(win, "pagehide", onPageHide);
      listen(win, "beforeunload", onBeforeUnload);
      listen(win, "pageshow", onPageShow);
      listen(doc, "visibilitychange", onVisibilityChange);
      listen(doc, "fullscreenchange", () => { if (authState === "ready") renderViewer(); });
    }

    function start() {
      if (started) return Promise.resolve();
      started = true;
      renderProbe();
      bindEvents();
      renderAll();
      return checkAuthAndLoad();
    }

    return {
      start: start,
      refreshState: refreshState,
      getSnapshot: () => snapshot,
      getViewer: () => viewer,
      getAuthState: () => authState,
      getActionStatus: () => actionStatusText
    };
  }

  const ELEMENT_IDS = {
    loadingPanel: "loadingPanel",
    loginPanel: "loginPanel",
    forbiddenPanel: "forbiddenPanel",
    errorPanel: "errorPanel",
    errorTitle: "errorTitle",
    errorText: "errorText",
    retryBtn: "retryBtn",
    app: "app",
    deviceName: "deviceName",
    refreshBtn: "refreshBtn",
    connStatus: "connStatus",
    modeLabel: "modeLabel",
    updatedAt: "updatedAt",
    snapshotNotice: "snapshotNotice",
    viewer: "viewer",
    stage: "stage",
    frame: "frame",
    stageOverlay: "stageOverlay",
    stageTitle: "stageTitle",
    stageHint: "stageHint",
    startViewBtn: "startViewBtn",
    viewerBar: "viewerBar",
    remaining: "remaining",
    fullViewBtn: "fullViewBtn",
    endViewBtn: "endViewBtn",
    peopleCount: "peopleCount",
    mediaStatus: "mediaStatus",
    photoBtn: "photoBtn",
    watchBtn: "watchBtn",
    recentBtn: "recentBtn",
    recentBrief: "recentBrief",
    photoHint: "photoHint",
    watchHint: "watchHint",
    actionStatus: "actionStatus",
    recentPanel: "recentPanel",
    recentText: "recentText",
    recentAt: "recentAt",
    settingsPanel: "settingsPanel",
    capPhoto: "capPhoto",
    capVideo: "capVideo",
    capSpeak: "capSpeak",
    capTalk: "capTalk",
    capControl: "capControl",
    voiceState: "voiceState",
    speakBtn: "speakBtn",
    talkBtn: "talkBtn",
    probeSecure: "probeSecure",
    probeMic: "probeMic",
    probePlayback: "probePlayback",
    probeRecording: "probeRecording",
    probeSupported: "probeSupported",
    probeSummary: "probeSummary",
    browserSummary: "browserSummary",
    allStopHint: "allStopHint",
    allStopBtn: "allStopBtn",
    logoutBtn: "logoutBtn",
    confirmDialog: "confirmDialog",
    confirmTitle: "confirmTitle",
    confirmMessage: "confirmMessage",
    confirmCancel: "confirmCancel",
    confirmOk: "confirmOk",
    liveStatus: "liveStatus"
  };

  const api = Object.freeze({
    VERSION: VERSION,
    DEFAULT_VIEW_MS: DEFAULT_VIEW_MS,
    MODE_LABELS: MODE_LABELS,
    normalizeSnapshot: normalizeSnapshot,
    formatCount: formatCount,
    formatClock: formatClock,
    photoStateText: photoStateText,
    reasonText: reasonText,
    probeMediaCapabilities: probeMediaCapabilities,
    describeBrowser: describeBrowser,
    probeSummaryText: probeSummaryText,
    deriveConnection: deriveConnection,
    viewAvailability: viewAvailability,
    photoAvailability: photoAvailability,
    controlAvailability: controlAvailability,
    watchModel: watchModel,
    mediaSummary: mediaSummary,
    buildHello: buildHello,
    buildStateRequest: buildStateRequest,
    buildViewStart: buildViewStart,
    buildViewStop: buildViewStop,
    buildFrameRequest: buildFrameRequest,
    buildAction: buildAction,
    generateId: generateId,
    createWebCenter: createWebCenter
  });

  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }

  if (typeof document !== "undefined" && !(typeof module !== "undefined" && module.exports)) {
    const elements = {};
    Object.keys(ELEMENT_IDS).forEach((key) => {
      elements[key] = document.getElementById(ELEMENT_IDS[key]);
    });
    const controller = createWebCenter({ window: window, document: document, elements: elements });
    controller.start();
  }
})();
