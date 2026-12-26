"""Self-contained trusted-LAN dashboard assets."""

HTML = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>LAN Security · 局域网设备安全</title>
  <link rel="stylesheet" href="/dashboard.css">
</head>
<body>
  <main class="shell">
    <header class="masthead">
      <div>
        <p class="eyebrow">SPIDERMAN-EDGE · LAN DEMO</p>
        <h1>局域网设备安全</h1>
        <p class="lede">查看已配对电脑的心跳、最近检查与异常摘要。</p>
      </div>
      <span class="scope">仅可信私网 · HTTP 演示</span>
    </header>

    <section class="panel auth-panel" id="auth-panel">
      <div>
        <h2>连接主控服务</h2>
        <p>输入主控电脑终端显示的管理口令。口令只保留在当前页面内存中。</p>
      </div>
      <form id="auth-form">
        <label for="admin-token">管理口令</label>
        <div class="auth-row">
          <input id="admin-token" type="password" autocomplete="off" required>
          <button type="submit" class="primary">连接</button>
        </div>
      </form>
    </section>

    <section id="workspace" hidden>
      <div class="toolbar panel">
        <div>
          <h2>设备列表</h2>
          <p id="summary">正在读取状态…</p>
        </div>
        <div class="actions">
          <button id="refresh" type="button">刷新</button>
          <button id="pair" type="button" class="primary">生成配对码</button>
        </div>
      </div>

      <div id="pair-box" class="pair-box" hidden>
        <span>一次性配对码</span>
        <strong id="pair-code"></strong>
        <small id="pair-expiry"></small>
      </div>

      <div id="notice" class="notice" role="status"></div>
      <section id="devices" class="devices" aria-live="polite"></section>
    </section>
  </main>
  <script src="/dashboard.js"></script>
</body>
</html>
"""

CSS = """:root {
  color-scheme: light;
  --ink: #17212b;
  --muted: #5d6b78;
  --line: #d8e0e7;
  --panel: #ffffff;
  --canvas: #f2f5f7;
  --accent: #0f766e;
  --accent-strong: #0b5e58;
  --ok: #147a4b;
  --warn: #b35c12;
  --danger: #b42318;
  --shadow: 0 12px 34px rgba(20, 35, 48, .08);
}
* { box-sizing: border-box; }
body {
  margin: 0;
  background: var(--canvas);
  color: var(--ink);
  font-family: "Segoe UI", "Microsoft YaHei UI", system-ui, sans-serif;
}
button, input { font: inherit; }
button {
  border: 1px solid var(--line);
  border-radius: 10px;
  background: var(--panel);
  color: var(--ink);
  padding: 10px 16px;
  cursor: pointer;
}
button:hover { border-color: #aebbc6; background: #f8fafb; }
button:disabled { cursor: not-allowed; opacity: .48; }
button.primary { color: white; background: var(--accent); border-color: var(--accent); }
button.primary:hover { background: var(--accent-strong); }
button.danger { color: var(--danger); }
.shell { width: min(1100px, calc(100% - 32px)); margin: 0 auto; padding: 40px 0 64px; }
.masthead { display: flex; justify-content: space-between; gap: 24px; align-items: flex-start; margin-bottom: 28px; }
.eyebrow { margin: 0 0 8px; color: var(--accent); font-size: 12px; font-weight: 800; letter-spacing: .12em; }
h1 { margin: 0; font-size: clamp(30px, 4vw, 46px); letter-spacing: -.035em; }
h2 { margin: 0 0 6px; font-size: 18px; }
p { margin: 0; color: var(--muted); line-height: 1.65; }
.lede { margin-top: 8px; max-width: 600px; }
.scope { white-space: nowrap; border: 1px solid #b8d6d2; background: #e9f5f3; color: var(--accent-strong); padding: 8px 12px; border-radius: 999px; font-size: 13px; font-weight: 700; }
.panel { background: var(--panel); border: 1px solid var(--line); border-radius: 16px; box-shadow: var(--shadow); }
.auth-panel { padding: 24px; display: grid; grid-template-columns: 1fr 1fr; gap: 32px; align-items: end; }
.auth-panel p { margin-top: 4px; }
.auth-panel label { display: block; margin-bottom: 7px; font-size: 13px; font-weight: 700; }
.auth-row { display: flex; gap: 10px; }
.auth-row input { min-width: 0; flex: 1; border: 1px solid #b9c5cf; border-radius: 10px; padding: 10px 12px; outline: none; }
.auth-row input:focus { border-color: var(--accent); box-shadow: 0 0 0 3px rgba(15, 118, 110, .13); }
.toolbar { padding: 20px 22px; display: flex; justify-content: space-between; gap: 20px; align-items: center; }
.toolbar p { margin-top: 4px; font-size: 14px; }
.actions { display: flex; gap: 10px; }
.pair-box { margin-top: 14px; padding: 18px 22px; border: 1px solid #a9d4ce; border-radius: 14px; background: #eef8f6; display: flex; gap: 16px; align-items: baseline; flex-wrap: wrap; }
.pair-box span, .pair-box small { color: var(--muted); }
.pair-box strong { font: 800 28px/1 ui-monospace, SFMono-Regular, Consolas, monospace; letter-spacing: .08em; color: var(--accent-strong); }
.notice { min-height: 28px; padding: 10px 4px; color: var(--muted); font-size: 14px; }
.notice.error { color: var(--danger); }
.devices { display: grid; gap: 16px; }
.empty { padding: 42px 24px; text-align: center; border: 1px dashed #b7c3cd; border-radius: 16px; color: var(--muted); }
.device { padding: 22px; }
.device-head { display: flex; justify-content: space-between; gap: 20px; align-items: flex-start; }
.device-title { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.device-title h3 { margin: 0; font-size: 20px; }
.device-id { color: var(--muted); font: 13px ui-monospace, SFMono-Regular, Consolas, monospace; }
.badge { display: inline-flex; align-items: center; gap: 6px; border-radius: 999px; padding: 4px 9px; font-size: 12px; font-weight: 800; background: #edf1f4; color: #52606d; }
.badge::before { content: ""; width: 7px; height: 7px; border-radius: 50%; background: currentColor; }
.badge.online { color: var(--ok); background: #e8f6ee; }
.badge.offline { color: #7a3f05; background: #fff1df; }
.device-meta { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; margin: 18px 0; }
.meta { padding: 12px; border-radius: 11px; background: #f6f8fa; min-width: 0; }
.meta span { display: block; color: var(--muted); font-size: 12px; margin-bottom: 5px; }
.meta strong { display: block; overflow-wrap: anywhere; font-size: 14px; }
.report { border-top: 1px solid var(--line); padding-top: 16px; }
.report-line { display: flex; justify-content: space-between; gap: 16px; align-items: center; }
.report-line strong { font-size: 15px; }
.events { margin: 12px 0 0; padding: 0; list-style: none; display: grid; gap: 8px; }
.events li { padding: 10px 12px; border-left: 3px solid var(--warn); border-radius: 6px; background: #fff8ef; }
.device-actions { display: flex; justify-content: flex-end; gap: 10px; margin-top: 16px; }
@media (max-width: 760px) {
  .shell { padding-top: 24px; }
  .masthead, .toolbar { align-items: stretch; flex-direction: column; }
  .scope { align-self: flex-start; }
  .auth-panel { grid-template-columns: 1fr; }
  .device-meta { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .device-head { flex-direction: column; }
}
@media (max-width: 480px) {
  .auth-row, .actions, .device-actions { flex-direction: column; }
  button { width: 100%; }
  .device-meta { grid-template-columns: 1fr; }
}
"""

JS = """"use strict";
const tokenInput = document.querySelector("#admin-token");
const authForm = document.querySelector("#auth-form");
const authPanel = document.querySelector("#auth-panel");
const workspace = document.querySelector("#workspace");
const notice = document.querySelector("#notice");
const devicesRoot = document.querySelector("#devices");
const summary = document.querySelector("#summary");
const pairBox = document.querySelector("#pair-box");
const pairCode = document.querySelector("#pair-code");
const pairExpiry = document.querySelector("#pair-expiry");
let adminToken = "";
let devices = [];

function setNotice(text, error = false) {
  notice.textContent = text || "";
  notice.classList.toggle("error", error);
}

async function api(path, options = {}) {
  const headers = Object.assign({"Accept": "application/json"}, options.headers || {});
  if (adminToken) headers.Authorization = `Bearer ${adminToken}`;
  if (options.body) headers["Content-Type"] = "application/json";
  const response = await fetch(path, Object.assign({}, options, {headers, cache: "no-store"}));
  if (response.status === 204) return null;
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(data.error?.message || "请求失败");
    error.code = data.error?.code || "request_failed";
    error.status = response.status;
    throw error;
  }
  return data;
}

function formatTime(value) {
  if (!value) return "尚未检查";
  return new Date(value).toLocaleString("zh-CN", {hour12: false});
}

function text(tag, className, value) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (value !== undefined) node.textContent = value;
  return node;
}

function renderDevice(device) {
  const card = text("article", "panel device");
  const head = text("div", "device-head");
  const titleWrap = text("div");
  const title = text("div", "device-title");
  title.append(text("h3", "", device.label), text("span", "device-id", device.device_id));
  const badge = text("span", `badge ${device.online ? "online" : "offline"}`,
    device.online ? "在线" : "离线");
  title.append(badge);
  titleWrap.append(title, text("p", "", `最近心跳 ${formatTime(device.last_seen_at_ms)}`));
  head.append(titleWrap, text("span", "device-id", device.agent_version));

  const meta = text("div", "device-meta");
  [
    ["网络地址", device.last_ip],
    ["最近检查", formatTime(device.last_checked_at_ms)],
    ["代理状态", device.last_status],
    ["允许能力", device.capabilities.join("、")],
  ].forEach(([label, value]) => {
    const box = text("div", "meta");
    box.append(text("span", "", label), text("strong", "", value || "暂无"));
    meta.append(box);
  });

  const report = text("div", "report");
  const last = device.last_report;
  const line = text("div", "report-line");
  const headline = last
    ? (last.summary.events ? `发现 ${last.summary.events} 条待核实事件` : "最近一次规则检查正常")
    : "等待电脑完成第一次检查";
  line.append(text("strong", "", headline));
  if (last) line.append(text("span", "badge", `未知 ${last.summary.unknown}`));
  report.append(line);
  if (last?.events?.length) {
    const list = text("ul", "events");
    last.events.slice(0, 6).forEach((event) => {
      list.append(text("li", "", `${event.summary} · ${event.status}`));
    });
    report.append(list);
  }

  const actions = text("div", "device-actions");
  const check = text("button", "primary", "立即检查");
  check.disabled = !device.online;
  check.addEventListener("click", async () => {
    check.disabled = true;
    try {
      await api(`/api/v1/devices/${encodeURIComponent(device.device_id)}/commands`, {
        method: "POST", body: JSON.stringify({version: "lan-security-v1", action: "security.check"})
      });
      setNotice(`已向 ${device.label} 发送检查指令，下一次心跳会领取。`);
    } catch (error) {
      setNotice(error.message, true);
    } finally {
      check.disabled = !device.online;
    }
  });
  const remove = text("button", "danger", "移除设备");
  remove.addEventListener("click", async () => {
    if (!confirm(`移除 ${device.label}？该电脑之后需要重新配对。`)) return;
    try {
      await api(`/api/v1/devices/${encodeURIComponent(device.device_id)}`, {method: "DELETE"});
      setNotice("设备已移除，旧设备令牌立即失效。");
      await refresh();
    } catch (error) {
      setNotice(error.message, true);
    }
  });
  actions.append(check, remove);
  card.append(head, meta, report, actions);
  return card;
}

function render() {
  devicesRoot.replaceChildren();
  if (!devices.length) {
    devicesRoot.append(text("div", "empty", "尚未配对电脑。生成配对码后，在目标电脑运行代理。"));
    return;
  }
  devices.forEach((device) => devicesRoot.append(renderDevice(device)));
}

async function refresh() {
  try {
    const data = await api("/api/v1/overview");
    devices = data.devices;
    const online = devices.filter((device) => device.online).length;
    summary.textContent = `${devices.length} 台设备 · ${online} 台在线`;
    render();
    return true;
  } catch (error) {
    if (error.status === 401) {
      workspace.hidden = true;
      authPanel.hidden = false;
      authForm.hidden = false;
      setNotice("管理口令无效或服务已重启。", true);
      return false;
    }
    setNotice(error.message, true);
    return false;
  }
}

authForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  adminToken = tokenInput.value;
  tokenInput.value = "";
  setNotice("正在连接主控服务…");
  if (await refresh()) {
    authPanel.hidden = true;
    workspace.hidden = false;
    setNotice("主控服务已连接。");
  }
});

document.querySelector("#refresh").addEventListener("click", refresh);
document.querySelector("#pair").addEventListener("click", async () => {
  try {
    const data = await api("/api/v1/pairing-codes", {
      method: "POST", body: JSON.stringify({version: "lan-security-v1"})
    });
    pairCode.textContent = data.code;
    pairExpiry.textContent = `有效期至 ${new Date(data.expires_at_ms).toLocaleTimeString("zh-CN", {hour12: false})}`;
    pairBox.hidden = false;
    setNotice("配对码只能使用一次，请在有效期内输入目标电脑代理。");
  } catch (error) {
    setNotice(error.message, true);
  }
});

setInterval(() => {
  if (!workspace.hidden && adminToken) refresh();
}, 5000);
"""
