import os
from pathlib import Path
import re
import shutil
import subprocess
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]
EDGE = ROOT / "board" / "edge"
HTML_PATH = EDGE / "web_center.html"
CSS_PATH = EDGE / "web_center.css"
JS_PATH = EDGE / "web_center.js"


def read_public_files():
    return {
        HTML_PATH.name: HTML_PATH.read_text(encoding="utf-8"),
        CSS_PATH.name: CSS_PATH.read_text(encoding="utf-8"),
        JS_PATH.name: JS_PATH.read_text(encoding="utf-8"),
    }


class EdgeWebStaticTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files = read_public_files()
        cls.html = cls.files["web_center.html"]
        cls.css = cls.files["web_center.css"]
        cls.js = cls.files["web_center.js"]

    def test_html_structure_and_relative_assets(self):
        html = self.html
        self.assertIn('<html lang="zh-CN">', html)
        self.assertIn('charset="utf-8"', html)
        self.assertRegex(
            html,
            r'<meta\s+name="viewport"\s+content="width=device-width,initial-scale=1,viewport-fit=cover">',
        )
        self.assertRegex(html, r'<link\s+rel="stylesheet"\s+href="web_center\.css">')
        scripts = re.findall(r"<script\b[^>]*>.*?</script>", html, re.S)
        self.assertEqual(len(scripts), 1)
        script = scripts[0]
        self.assertRegex(script, r'^<script\s+defer\s+src="web_center\.js"></script>$')
        self.assertNotIn("http://", html)
        self.assertNotIn("https://", html)
        self.assertNotIn("//", re.sub(r"<!--.*?-->", "", html, flags=re.S))
        self.assertNotIn("href=\"/oauth", html.replace('href="/oauth/start"', ""))
        ids = re.findall(r'\bid="([^"]+)"', html)
        self.assertEqual(len(ids), len(set(ids)), "duplicate element ids")
        block = self.js.split("const ELEMENT_IDS = {", 1)[1].split("};", 1)[0]
        mapped = re.findall(r"^\s*(\w+):", block, re.M)
        self.assertEqual([key for key in mapped if key not in ids], [])

    def test_required_chinese_copy_and_next_steps(self):
        html = self.html
        js = self.js
        for text in (
            "正在读取设备状态",
            "需要飞书授权",
            "原绑定飞书账号",
            "需在设备上首次允许网页入口",
            "联系现场人员",
            "不提供绕过入口",
            "重新读取状态",
            "开始查看",
            "结束查看",
            "全屏",
            "立即拍照",
            "开启值守",
            "最近异常",
            "暂无异常记录",
            "本次运行最近一条",
            "暂无数据",
            "设置与权限",
            "权限说明",
            "仅现场可扩大授权；手机只能暂停既有许可",
            "不能解除设备隐私模式",
            "语音请用飞书私聊语音消息；或在「看现场」中点击开始/暂停说话。",
            "停止本轮采集/视频/语音并释放相机",
            "取消所有采集、媒体和待发请求",
            "全部停止",
            "退出登录",
            "只展示本次运行最近一条",
            "不申请麦克风权限、不采集声音、不播放声音",
        ):
            self.assertIn(text, html, text)

        self.assertIn('href="/oauth/start"', html)
        self.assertRegex(html, r'<a\b[^>]*href="/oauth/start"[^>]*>使用原绑定飞书账号授权</a>')
        self.assertNotRegex(html, r"绕过[^<]*(?:button|href)")

        for text in ("未设防", "环境待校准", "已设防", "隐私模式", "设备离线"):
            self.assertIn(text, js, text)
        for text in (
            "关闭值守",
            "无操作",
            "正在采集/发送",
            "飞书已受理",
            "不等同手机实收",
            "暂无异常记录",
            "全部停止会取消所有采集、媒体和待发请求",
            "停止本轮采集/视频/语音并释放相机",
        ):
            self.assertIn(text, js, text)

        self.assertIn('case "failed"', js)
        self.assertIn("p.message", js)
        self.assertNotIn("手机已收到", js)
        self.assertNotIn("已送达手机", js)
        self.assertNotIn("手机实收成功", js)
        self.assertNotIn("无需现场", js)

    def test_no_demo_data_or_inline_or_external_content(self):
        for name, text in self.files.items():
            for forbidden in ("演练", "模拟", "示例", "演示", "假设备", "假事件", "假回执"):
                self.assertNotIn(forbidden, text, f"{name} contains {forbidden}")
            self.assertNotIn("localStorage", text, name)
            self.assertNotIn("sessionStorage", text, name)
            self.assertNotIn("indexedDB", text, name)
            self.assertNotIn("innerHTML", text, name)
            self.assertNotIn("insertAdjacentHTML", text, name)
            self.assertNotIn("document.write", text, name)
            self.assertNotIn("eval(", text, name)
            self.assertNotIn("new Function", text, name)
            self.assertNotRegex(text, r"https?://", name)
            self.assertNotIn("example.com", text, name)
            self.assertNotIn("localhost", text, name)
            self.assertNotIn("fonts.googleapis", text, name)
            self.assertNotIn("@font-face", text, name)
            self.assertNotIn("@import", text, name)
            self.assertNotIn("cdn.", text, name)
            self.assertNotRegex(text, r"\b\d{1,3}(?:\.\d{1,3}){3}\b", name)
            self.assertNotRegex(text, r"[\w.+-]+@[\w-]+\.[\w.-]+", name)
            self.assertNotRegex(text, re.compile(r"\b(?:token|code|invite|access_key|secret)\s*=", re.I), name)
            self.assertNotIn("location.search", text, name)
            self.assertNotIn("location.hash", text, name)
            self.assertNotIn("URLSearchParams", text, name)
            self.assertNotIn("document.cookie", text, name)

        self.assertNotIn("<style", self.html)
        self.assertNotRegex(self.html, r"\sstyle\s*=")
        self.assertNotRegex(self.html, r"<[^>]+\son[a-z]+\s*=")
        self.assertNotIn("url(", self.css)
        self.assertNotRegex(self.js, r"\bfetch\s*\(\s*[\"']https?://")
        self.assertNotIn("new WebSocket(\"ws", self.js)
        self.assertIn('"wss://"', self.js)

    def test_no_fake_unavailable_controls(self):
        self.assertRegex(self.html, r'id="speakBtn"[^>]*disabled')
        self.assertRegex(self.html, r'id="talkBtn"[^>]*disabled')
        self.assertNotIn("speakBtn", self.js.split("function bindEvents()", 1)[1].split("function start()", 1)[0])
        self.assertNotIn("talkBtn", self.js.split("function bindEvents()", 1)[1].split("function start()", 1)[0])
        self.assertIn("probeMediaCapabilities", self.js)
        self.assertIn("navigator", self.js)

    def test_css_accessibility_and_responsive_rules(self):
        css = self.css
        self.assertRegex(css, r"min-height:\s*44px")
        self.assertIn("button,", css)
        self.assertIn("min-height: max(44px, 2.75rem)", css)
        self.assertIn(":focus-visible", css)
        self.assertIn("aspect-ratio: 4 / 3", css)
        self.assertRegex(css, r"@media\s*\(max-width:")
        self.assertRegex(css, r"@media\s*\(orientation:\s*landscape\)")
        self.assertIn("@media (prefers-reduced-motion: reduce)", css)
        self.assertIn("overflow-wrap: anywhere", css)
        self.assertIn(".sr-only", css)
        self.assertIn("env(safe-area-inset-top)", css)
        self.assertNotRegex(css, r"\bwidth:\s*\d{3}px")
        self.assertNotRegex(css, r"\bmin-width:\s*\d{3}px")
        self.assertNotIn("overflow-x: scroll", css)
        self.assertIn("color-scheme: dark", css)

    def test_media_probe_is_property_only(self):
        js = self.js
        match = re.search(r"function probeMediaCapabilities\([^)]*\)\s*\{(.*?)\n  \}", js, re.S)
        self.assertIsNotNone(match)
        body = match.group(1)
        self.assertIn("isSecureContext", body)
        self.assertIn("mediaDevices", body)
        self.assertIn("getUserMedia", body)
        self.assertNotRegex(body, r"getUserMedia\s*\(")
        self.assertIn("AudioContext", body)
        self.assertIn("webkitAudioContext", body)
        self.assertIn("MediaRecorder", body)
        self.assertNotRegex(body, r"new\s+(?:window\.)?(?:webkit)?AudioContext")
        self.assertNotRegex(body, r"new\s+(?:window\.)?MediaRecorder")
        self.assertNotRegex(body, r"\.play\s*\(")
        self.assertIn("return { secure, micApi, playbackApi, recordingApi, supported }", body)
        self.assertIn("supported = secure && micApi && playbackApi && recordingApi", body)

    def test_protocol_endpoints_and_state_renderers(self):
        js = self.js
        self.assertIn('const VERSION = "lan-web-v1";', js)
        self.assertIn('fetchImpl("/api/state"', js)
        self.assertIn('fetchImpl("/api/logout"', js)
        self.assertIn('return "wss://" + win.location.host + "/ws";', js)
        self.assertIn("resp.status === 401", js)
        self.assertIn("resp.status === 403", js)
        self.assertIn('type: "hello"', js)
        self.assertIn('type: "frame_request"', js)
        self.assertIn('action: "start"', js)
        self.assertIn('action: "stop"', js)
        self.assertIn("frame_request", js)
        self.assertIn("expiresInMs", js)
        self.assertIn("jpeg", js)
        self.assertIn("onload", js)
        self.assertIn("finishFrameDecoded", js)
        self.assertIn("removeAttribute(\"src\")", js)
        self.assertIn("revokeObjectURL", js)
        self.assertIn("clearFrame", js)

    def test_user_gated_view_and_cleanup_lifecycle(self):
        js = self.js
        self.assertEqual(js.count("startViewer"), 2)
        self.assertEqual(js.count("buildViewStart("), 2)
        self.assertIn('listen(el.startViewBtn, "click", startViewer)', js)
        self.assertNotRegex(js, r"(?<!function )startViewer\s*\(")
        self.assertNotRegex(js, r"\bautoStart\b|\bstartAutomatically\b")
        for event in ('"visibilitychange"', '"pagehide"', '"beforeunload"', '"offline"', '"online"'):
            self.assertIn(event, js, event)
        self.assertIn("doc.visibilityState === \"hidden\"", js)
        self.assertIn("teardownRealtime", js)
        self.assertIn("abandonViewerLocal", js)
        self.assertIn("clearViewTimer", js)
        self.assertIn("clearWaitingTimer", js)
        self.assertIn("confirmDialog", js)
        self.assertIn("requestConfirm", js)
        self.assertIn("关闭值守将撤防，并停止本轮采集/视频/语音并释放相机", js)
        self.assertIn("全部停止会取消所有采集、媒体和待发请求，停止本轮采集/视频/语音并释放相机", js)
        self.assertIn("id: id", js)

    def test_node_syntax(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is unavailable")
        result = subprocess.run(
            [node, "--check", str(JS_PATH)],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)


class EdgeWebNodeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.node = shutil.which("node")
        if not cls.node:
            cls.node = None
        cls.env = os.environ.copy()
        cls.env["WEB_CENTER_JS"] = str(JS_PATH)
        cls.env["WEB_CENTER_HTML"] = str(HTML_PATH)

    def run_node(self, script):
        if not self.node:
            self.skipTest("node is unavailable")
        return subprocess.run(
            [self.node, "-e", script],
            cwd=str(ROOT),
            env=self.env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def test_pure_helpers(self):
        script = r"""
const assert = require("node:assert/strict");
const m = require(process.env.WEB_CENTER_JS);

assert.equal(m.VERSION, "lan-web-v1");
assert.deepEqual(m.MODE_LABELS, {
  unarmed: "未设防",
  pending: "环境待校准",
  armed: "已设防",
  privacy: "隐私模式",
  offline: "设备离线"
});
assert.equal(m.formatCount(null), "暂无数据");
assert.equal(m.formatCount(undefined), "暂无数据");
assert.equal(m.formatCount(0), "0 人");
assert.equal(m.formatCount(3), "3 人");
assert.equal(m.formatCount(-1), "暂无数据");

assert.equal(m.photoStateText({last: "idle", pending: false}), "无操作");
assert.equal(m.photoStateText({last: "pending", pending: true}), "正在采集/发送");
assert.match(m.photoStateText({last: "sent", pending: false}), /^飞书已受理/);
assert.doesNotMatch(m.photoStateText({last: "sent", pending: false}), /手机已收到/);
assert.equal(m.photoStateText({last: "failed", pending: false, message: "现场原因"}), "现场原因");
assert.match(m.photoStateText({last: "failed", pending: false, message: ""}), /拍照失败/);
assert.equal(m.photoStateText({}), "状态未知");

assert.equal(m.normalizeSnapshot(null), null);
const empty = m.normalizeSnapshot({});
assert.equal(empty.device.name, "未命名设备");
assert.equal(empty.device.online, false);
assert.equal(empty.device.onlineKnown, false);
assert.equal(empty.mode, "unknown");
assert.equal(empty.count, null);
assert.equal(empty.photo.last, "unknown");
assert.equal(empty.generation, null);
assert.deepEqual(empty.capabilities, {photo:false, video:false, speak:false, talk:false, control:false});

const full = m.normalizeSnapshot({
  device: {name: "松果 CAM", online: true},
  mode: "armed",
  count: 0,
  updatedAt: 1700000000000,
  capabilities: {photo: true, video: true, speak: false, talk: false, control: true},
  recent: {at: "12-23 17:00:00", text: "遮挡待核实"},
  media: {active: true, remainingMs: 1999, purpose: "video"},
  photo: {pending: false, last: "sent", message: ""},
  notice: "提示",
  generation: 7
});
assert.equal(full.count, 0);
assert.equal(full.device.online, true);
assert.equal(full.photo.last, "sent");
assert.equal(full.generation, 7);
assert.equal(full.media.remainingMs, 1999);

const online = m.normalizeSnapshot({device:{name:"松果 CAM", online:true}, mode:"unarmed", updatedAt:1700000000000});
const live = m.deriveConnection(online, {wsOpen:true, wsReady:true, offline:false});
assert.equal(live.live, true);
assert.equal(live.label, "在线");
assert.equal(live.tone, "online");
assert.match(live.updatedText, /^最近更新 \d\d:\d\d:\d\d$/);
const syncing = m.deriveConnection(online, {wsOpen:true, wsReady:false, offline:false});
assert.equal(syncing.live, false);
assert.equal(syncing.label, "正在同步状态…");
assert.match(syncing.updatedText, /^最后更新 /);
const closed = m.deriveConnection(online, {wsOpen:false, wsReady:false, offline:false});
assert.equal(closed.live, false);
assert.equal(closed.label, "连接已断开");
assert.equal(closed.tone, "stale");
const connecting = m.deriveConnection(online, {wsOpen:false, wsReady:false, wsConnecting:true, offline:false});
assert.equal(connecting.live, false);
assert.equal(connecting.label, "正在连接…");
const noNet = m.deriveConnection(online, {wsOpen:false, wsReady:false, offline:true});
assert.equal(noNet.live, false);
assert.equal(noNet.label, "网络已断开");
const deviceOffline = m.normalizeSnapshot({device:{name:"松果 CAM", online:false}, mode:"offline"});
assert.equal(m.deriveConnection(deviceOffline, {wsOpen:true, wsReady:true, offline:false}).label, "设备离线");
const unknownOnline = m.normalizeSnapshot({device:{name:"松果 CAM"}, mode:"unarmed"});
assert.equal(m.deriveConnection(unknownOnline, {wsOpen:true, wsReady:true, offline:false}).live, false);
assert.equal(m.deriveConnection(unknownOnline, {wsOpen:true, wsReady:true, offline:false}).label, "设备状态未知");

const state = {
  device: {name: "松果 CAM", online: true, onlineKnown: true},
  mode: "unarmed",
  capabilities: {photo:true, video:true, speak:false, talk:false, control:true}
};
assert.equal(m.viewAvailability(state, true).allowed, true);
const noVideo = {...state, capabilities:{...state.capabilities, video:false}};
assert.equal(m.viewAvailability(noVideo, true).allowed, false);
assert.match(m.viewAvailability(noVideo, true).reason, /仅现场可扩大授权/);
const privacy = {...state, mode:"privacy"};
assert.equal(m.viewAvailability(privacy, true).allowed, false);
assert.equal(m.photoAvailability(privacy, true).allowed, false);
assert.equal(m.watchModel(privacy, true).allowed, false);
const offlineMode = {...state, mode:"offline"};
assert.equal(m.watchModel(offlineMode, true).allowed, false);
assert.equal(m.watchModel(state, true).action, "watch_start");
assert.equal(m.watchModel(state, true).label, "开启值守");
const armed = {...state, mode:"armed"};
assert.equal(m.watchModel(armed, true).action, "watch_stop");
assert.equal(m.watchModel(armed, true).label, "关闭值守");
const noControl = {...state, capabilities:{...state.capabilities, control:false}};
assert.equal(m.watchModel(noControl, true).allowed, false);
assert.equal(m.controlAvailability(noControl, true).allowed, false);
assert.equal(m.controlAvailability(privacy, true).allowed, true);
assert.equal(m.controlAvailability(offlineMode, true).allowed, false);

assert.deepEqual(m.buildHello(), {v:"lan-web-v1", type:"hello"});
assert.deepEqual(m.buildStateRequest(), {v:"lan-web-v1", type:"state"});
assert.deepEqual(m.buildViewStart("a1"), {v:"lan-web-v1", type:"view", id:"a1", action:"start"});
assert.deepEqual(m.buildViewStop("a1"), {v:"lan-web-v1", type:"view", id:"a1", action:"stop"});
assert.deepEqual(m.buildFrameRequest(1), {v:"lan-web-v1", type:"frame_request", n:1});
assert.deepEqual(m.buildAction("b2", "photo"), {v:"lan-web-v1", type:"action", id:"b2", action:"photo"});

assert.match(m.reasonText("revoked"), /撤销许可/);
assert.match(m.reasonText("privacy"), /隐私模式/);
assert.match(m.reasonText("ended"), /结束/);
assert.match(m.reasonText("rate_limited"), /频繁/);
assert.match(m.reasonText("unknown"), /失效|未找到/);

let micCalled = false;
class ForbiddenAudioContext { constructor() { throw new Error("AudioContext was constructed"); } }
class ForbiddenMediaRecorder { constructor() { throw new Error("MediaRecorder was constructed"); } }
const probed = m.probeMediaCapabilities({
  isSecureContext: true,
  navigator: {mediaDevices: {getUserMedia: function () { micCalled = true; throw new Error("mic called"); }}},
  AudioContext: ForbiddenAudioContext,
  MediaRecorder: ForbiddenMediaRecorder
});
assert.equal(micCalled, false);
assert.deepEqual(probed, {secure:true, micApi:true, playbackApi:true, recordingApi:true, supported:true});
const insecure = m.probeMediaCapabilities({isSecureContext:false, navigator:{}, AudioContext: ForbiddenAudioContext, MediaRecorder: ForbiddenMediaRecorder});
assert.deepEqual(insecure, {secure:false, micApi:false, playbackApi:true, recordingApi:true, supported:false});
const none = m.probeMediaCapabilities({isSecureContext:false, navigator:{}});
assert.deepEqual(none, {secure:false, micApi:false, playbackApi:false, recordingApi:false, supported:false});
assert.match(m.probeSummaryText(probed), /可进入后续授权实测/);
assert.match(m.probeSummaryText(insecure), /暂不支持完整语音入口/);
assert.match(m.describeBrowser("Mozilla/5.0 (Linux; Android 14) Lark/7.0 Chrome/120.0 Mobile Safari/537.36"), /飞书内置浏览器 · Android/);
assert.match(m.mediaSummary({active:true, remainingMs:2100, purpose:"video"}), /视频.*3 秒/);
assert.equal(m.mediaSummary({active:false}), "无活动媒体");
console.log("PURE_OK");
"""
        result = self.run_node(script)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn("PURE_OK", result.stdout)

    def test_controller_behavior(self):
        script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const api = require(process.env.WEB_CENTER_JS);
const html = fs.readFileSync(process.env.WEB_CENTER_HTML, "utf8");
const VERSION = "lan-web-v1";
const JPEG = Buffer.from([0xff, 0xd8, 0xff, 0xd9]).toString("base64");

function flush() {
  return new Promise((resolve) => setImmediate(resolve));
}

function response(status, body) {
  return {
    status,
    ok: status >= 200 && status < 300,
    json: async () => body
  };
}

function makeState(overrides) {
  const base = {
    device: {name: "松果 CAM", online: true},
    mode: "unarmed",
    modeLabel: "未设防",
    count: null,
    updatedAt: 1700000000000,
    capabilities: {photo: true, video: true, speak: false, talk: false, control: true},
    recent: null,
    media: {active: false, remainingMs: 0, purpose: ""},
    photo: {pending: false, last: "idle", message: ""},
    notice: "",
    generation: 1
  };
  return Object.assign({}, base, overrides || {});
}

function makeHarness(options) {
  options = options || {};
  let clock = 1700000000000;
  const timers = new Map();
  const intervals = new Map();
  const revoked = [];
  const created = [];
  let objectIndex = 0;
  let timerId = 0;
  let idIndex = 0;
  const elements = {};
  const elementIds = new Set();
  for (const match of html.matchAll(/<[^>]*\bid="([^"]+)"[^>]*>/g)) {
    const id = match[1];
    const tag = match[0];
    elementIds.add(id);
    const listeners = new Map();
    const attrs = new Map();
    const el = {
      id,
      hidden: /\bhidden\b/.test(tag),
      disabled: /\bdisabled\b/.test(tag),
      textContent: "",
      open: false,
      returnValue: "",
      decode: id === "frame" ? () => Promise.resolve() : undefined,
      get src() { return attrs.get("src") || ""; },
      set src(value) { attrs.set("src", String(value)); },
      getAttribute(name) { return attrs.has(name) ? attrs.get(name) : null; },
      setAttribute(name, value) { attrs.set(name, String(value)); },
      removeAttribute(name) { attrs.delete(name); },
      addEventListener(type, handler) {
        if (!listeners.has(type)) listeners.set(type, []);
        listeners.get(type).push(handler);
      },
      removeEventListener(type, handler) {
        if (!listeners.has(type)) return;
        listeners.set(type, listeners.get(type).filter((item) => item !== handler));
      },
      dispatchEvent(event) {
        const list = [...(listeners.get(event.type) || [])];
        for (const handler of list) handler.call(el, event);
      },
      click() { this.dispatchEvent({type: "click", target: this}); },
      focus() { doc.activeElement = this; },
      showModal() { this.open = true; },
      close(value) {
        if (!this.open) return;
        this.open = false;
        if (value !== undefined) this.returnValue = String(value);
        this.dispatchEvent({type: "close", target: this});
      }
    };
    const expanded = tag.match(/aria-expanded="([^"]+)"/);
    if (expanded) attrs.set("aria-expanded", expanded[1]);
    elements[id] = el;
  }
  assert.ok(elementIds.has("startViewBtn"));
  assert.ok(elementIds.has("viewer"));

  const docListeners = new Map();
  const doc = {
    visibilityState: "visible",
    hidden: false,
    activeElement: null,
    fullscreenEnabled: false,
    fullscreenElement: null,
    addEventListener(type, handler) {
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push(handler);
    },
    dispatchEvent(event) {
      for (const handler of [...(docListeners.get(event.type) || [])]) handler.call(doc, event);
    },
    exitFullscreen: async () => {}
  };
  const winListeners = new Map();
  const win = {
    location: {host: "device.test"},
    navigator: {
      onLine: true,
      userAgent: "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/130.0 Mobile Safari/537.36"
    },
    isSecureContext: true,
    AudioContext: function () { throw new Error("AudioContext must not be created"); },
    MediaRecorder: function () { throw new Error("MediaRecorder must not be created"); },
    crypto: require("node:crypto").webcrypto,
    Blob: global.Blob,
    atob: (value) => Buffer.from(value, "base64").toString("binary"),
    URL: {
      createObjectURL: (blob) => {
        const url = "blob:device.test/" + (++objectIndex);
        created.push({url, blob});
        return url;
      },
      revokeObjectURL: (url) => { revoked.push(url); }
    },
    setTimeout: (fn, ms) => { const id = ++timerId; timers.set(id, {fn, ms}); return id; },
    clearTimeout: (id) => { timers.delete(id); },
    setInterval: (fn, ms) => { const id = ++timerId; intervals.set(id, {fn, ms}); return id; },
    clearInterval: (id) => { intervals.delete(id); },
    confirm: () => { throw new Error("blocking confirm must not be used"); },
    addEventListener(type, handler) {
      if (!winListeners.has(type)) winListeners.set(type, []);
      winListeners.get(type).push(handler);
    },
    dispatchEvent(event) {
      for (const handler of [...(winListeners.get(event.type) || [])]) handler.call(win, event);
    }
  };

  const sockets = [];
  class FakeSocket {
    constructor(url) {
      this.url = url;
      this.readyState = 0;
      this.sent = [];
      this.onopen = null;
      this.onmessage = null;
      this.onerror = null;
      this.onclose = null;
      sockets.push(this);
    }
    send(text) {
      if (this.readyState !== 1) throw new Error("socket is not open");
      this.sent.push(JSON.parse(text));
    }
    close() { this.readyState = 3; }
    open() {
      this.readyState = 1;
      if (this.onopen) this.onopen({});
    }
    say(object) {
      if (this.onmessage) this.onmessage({data: typeof object === "string" ? object : JSON.stringify(object)});
    }
    serverClose() {
      this.readyState = 3;
      if (this.onclose) this.onclose({code: 1006});
    }
  }

  const fetchCalls = [];
  const fetchImpl = async (url, init) => {
    fetchCalls.push({url, init: init || {}});
    if (options.fetchHandler) return options.fetchHandler(url, init || {}, fetchCalls);
    if (url === "/api/state") return response(200, {v: VERSION, seq: 5, state: options.state || makeState()});
    if (url === "/api/logout") return response(200, {ok: true});
    return response(404, {error: "not_found"});
  };
  const controller = api.createWebCenter({
    window: win,
    document: doc,
    elements,
    fetch: fetchImpl,
    WebSocket: FakeSocket,
    now: () => clock,
    setTimeout: win.setTimeout,
    clearTimeout: win.clearTimeout,
    setInterval: win.setInterval,
    clearInterval: win.clearInterval,
    createObjectURL: win.URL.createObjectURL,
    revokeObjectURL: win.URL.revokeObjectURL,
    Blob: global.Blob,
    atob: win.atob,
    randomId: () => "req-" + (++idIndex)
  });

  const h = {
    elements, doc, win, sockets, revoked, created, timers, intervals, fetchCalls, controller,
    el: elements,
    advanceClock(ms) { clock += ms; },
    runWaitingTimer() {
      for (const [id, item] of [...timers.entries()]) {
        if (item.ms === 80) { timers.delete(id); item.fn(); return true; }
      }
      return false;
    },
    timerDelays() { return [...timers.values()].map((item) => item.ms); },
    async boot() { await controller.start(); await flush(); return h; },
    openSocket() {
      const ws = sockets[sockets.length - 1];
      ws.open();
      return ws;
    },
    sayHello(ws, state, seq) {
      ws.say({v: VERSION, type: "hello", session: "s", seq: seq || 5, state: state || makeState()});
    }
  };
  return h;
}

async function startAndDraw(h, state) {
  const ws = h.sockets[h.sockets.length - 1];
  if (!ws) throw new Error("missing socket");
  if (ws.readyState === 0) ws.open();
  h.sayHello(ws, state || makeState(), 5);
  const before = ws.sent.length;
  h.el.startViewBtn.click();
  await flush();
  const start = ws.sent[before];
  assert.equal(start.type, "view");
  assert.equal(start.action, "start");
  ws.say({v: VERSION, type: "view", id: start.id, status: "requested"});
  ws.say({v: VERSION, type: "view", id: start.id, status: "active", expiresInMs: 120000});
  const firstFrame = ws.sent[ws.sent.length - 1];
  assert.equal(firstFrame.type, "frame_request");
  ws.say({v: VERSION, type: "frame", n: firstFrame.n, seq: 1, observedMs: 1, jpeg: JPEG});
  await flush();
  assert.equal(typeof h.el.frame.onload, "function");
  h.el.frame.onload();
  await flush();
  assert.ok(h.el.frame.src);
  return {ws, start};
}

(async () => {
  // 401 and 403 stay fail-closed and never open a socket.
  const h401 = makeHarness({fetchHandler: async () => response(401, {error: "unauthorized"})});
  await h401.boot();
  assert.equal(h401.el.loginPanel.hidden, false);
  assert.equal(h401.el.app.hidden, true);
  assert.equal(h401.sockets.length, 0);
  assert.equal(h401.fetchCalls[0].url, "/api/state");
  assert.equal(h401.fetchCalls[0].init.credentials, "same-origin");
  const h403 = makeHarness({fetchHandler: async () => response(403, {error: "forbidden"})});
  await h403.boot();
  assert.equal(h403.el.forbiddenPanel.hidden, false);
  assert.equal(h403.el.loginPanel.hidden, true);
  assert.equal(h403.el.app.hidden, true);
  assert.equal(h403.sockets.length, 0);

  // Handshake sends hello only; no automatic view, frame or action message.
  const h = makeHarness({state: makeState({count: null})});
  await h.boot();
  assert.equal(h.fetchCalls.length, 1);
  assert.equal(h.el.app.hidden, false);
  assert.equal(h.el.loginPanel.hidden, true);
  assert.equal(h.el.connStatus.textContent, "正在连接…");
  const ws = h.openSocket();
  assert.equal(ws.url, "wss://device.test/ws");
  assert.deepEqual(ws.sent[0], {v: VERSION, type: "hello"});
  assert.equal(h.el.connStatus.textContent.startsWith("正在"), true);
  h.sayHello(ws);
  assert.equal(h.el.connStatus.textContent, "在线");
  assert.equal(h.el.modeLabel.textContent, "未设防");
  assert.match(h.el.updatedAt.textContent, /^最近更新 \d\d:\d\d:\d\d$/);
  assert.equal(h.el.peopleCount.textContent, "暂无数据");
  assert.equal(h.el.startViewBtn.hidden, false);
  assert.equal(h.el.startViewBtn.disabled, false);
  assert.equal(ws.sent.length, 1);

  // Server close marks the old snapshot stale, clears any media and never auto-restarts.
  ws.serverClose();
  await flush();
  assert.equal(h.el.connStatus.textContent, "连接已断开");
  assert.match(h.el.updatedAt.textContent, /^最后更新 /);
  assert.equal(h.el.startViewBtn.disabled, true);
  assert.equal(ws.sent.filter((item) => item.type === "view" && item.action === "start").length, 0);

  // View requires click -> requested -> active -> frame_request; next request only after onload/decode.
  const hv = makeHarness({state: makeState({count: null})});
  await hv.boot();
  const wv = hv.openSocket();
  hv.sayHello(wv);
  const sentBefore = wv.sent.length;
  hv.el.startViewBtn.click();
  await flush();
  assert.equal(wv.sent.length, sentBefore + 1);
  const viewStart = wv.sent[sentBefore];
  assert.equal(viewStart.v, VERSION);
  assert.equal(viewStart.type, "view");
  assert.equal(viewStart.action, "start");
  assert.ok(viewStart.id);
  assert.equal(wv.sent.filter((item) => item.type === "frame_request").length, 0);
  wv.say({v: VERSION, type: "view", id: viewStart.id, status: "requested"});
  assert.equal(wv.sent.filter((item) => item.type === "frame_request").length, 0);
  wv.say({v: VERSION, type: "view", id: viewStart.id, status: "active", expiresInMs: 120000});
  const frames = () => wv.sent.filter((item) => item.type === "frame_request");
  assert.equal(frames().length, 1);
  assert.deepEqual(frames()[0], {v: VERSION, type: "frame_request", n: 1});
  assert.equal(hv.el.remaining.hidden, false);
  assert.match(hv.el.remaining.textContent, /^剩余 \d+ 秒$/);
  assert.equal(hv.el.endViewBtn.hidden, false);
  wv.say({v: VERSION, type: "frame", n: 1, seq: 1, observedMs: 1, jpeg: JPEG});
  assert.equal(hv.created.length, 1);
  assert.equal(hv.el.frame.src, hv.created[0].url);
  wv.say({v: VERSION, type: "frame", n: 1, seq: 2, observedMs: 2, jpeg: JPEG});
  await flush();
  assert.equal(frames().length, 1);
  assert.equal(hv.el.frame.src, hv.created[0].url);
  const firstOnload = hv.el.frame.onload;
  assert.equal(typeof firstOnload, "function");
  firstOnload();
  await flush();
  assert.equal(frames().length, 2);
  assert.deepEqual(frames()[1], {v: VERSION, type: "frame_request", n: 2});

  // waiting null keeps the current frame, shows waiting text, does not busy-loop, and retries after backoff.
  wv.say({v: VERSION, type: "frame", n: 2, seq: 3, observedMs: 3, jpeg: null, reason: "waiting"});
  await flush();
  assert.equal(frames().length, 2);
  assert.equal(hv.el.frame.src, hv.created[0].url);
  assert.match(hv.el.remaining.textContent, /等待新画面/);
  assert.equal(hv.runWaitingTimer(), true);
  await flush();
  assert.equal(frames().length, 3);
  assert.deepEqual(frames()[2], {v: VERSION, type: "frame_request", n: 2});

  // ended null clears src and revokes URLs and stops requests.
  wv.say({v: VERSION, type: "frame", n: 2, seq: 4, observedMs: 4, jpeg: null, reason: "ended"});
  await flush();
  assert.equal(hv.el.frame.src, "");
  assert.equal(hv.el.frame.getAttribute("src"), null);
  assert.equal(hv.el.frame.hidden, true);
  assert.ok(hv.revoked.includes(hv.created[0].url));
  assert.match(hv.el.stageHint.textContent, /停止请求并清屏/);
  assert.equal(hv.el.startViewBtn.hidden, false);
  assert.equal(hv.el.startViewBtn.disabled, false);
  assert.equal(frames().length, 3);

  // User end sends view stop, clears immediately, and stopped confirms without restarting.
  const he = makeHarness({state: makeState({count: null})});
  await he.boot();
  const we = he.openSocket();
  const active = await startAndDraw(he, makeState({count: null}));
  assert.ok(he.el.frame.src);
  he.el.endViewBtn.click();
  await flush();
  const stop = we.sent.filter((item) => item.type === "view" && item.action === "stop").pop();
  assert.ok(stop);
  assert.equal(stop.id, active.start.id);
  assert.equal(he.el.frame.src, "");
  assert.equal(he.el.stageTitle.textContent, "正在结束查看…");
  we.say({v: VERSION, type: "view", id: active.start.id, status: "stopped"});
  assert.equal(he.el.stageTitle.textContent, "查看已结束");
  assert.equal(he.el.startViewBtn.hidden, false);
  assert.equal(he.el.startViewBtn.disabled, false);
  assert.equal(we.sent.filter((item) => item.type === "frame_request").length, 2);

  // Visibility hidden stops and closes; visible only refreshes state/socket and never restarts view.
  const hh = makeHarness({state: makeState({count: 2})});
  await hh.boot();
  const wh = hh.openSocket();
  const hiddenView = await startAndDraw(hh, makeState({count: 2}));
  const beforeHiddenStop = wh.sent.length;
  hh.doc.visibilityState = "hidden";
  hh.doc.hidden = true;
  hh.doc.dispatchEvent({type: "visibilitychange"});
  await flush();
  assert.equal(hh.el.frame.src, "");
  assert.equal(hh.el.frame.hidden, true);
  assert.ok(hh.revoked.length > 0);
  assert.ok(wh.sent.slice(beforeHiddenStop).some((item) => item.type === "view" && item.action === "stop" && item.id === hiddenView.start.id));
  assert.equal(wh.readyState, 3);
  assert.match(hh.el.stageHint.textContent, /页面已隐藏/);
  const socketsBeforeVisible = hh.sockets.length;
  const fetchesBeforeVisible = hh.fetchCalls.length;
  hh.doc.visibilityState = "visible";
  hh.doc.hidden = false;
  hh.doc.dispatchEvent({type: "visibilitychange"});
  await flush();
  assert.ok(hh.fetchCalls.length > fetchesBeforeVisible);
  assert.equal(hh.sockets.length, socketsBeforeVisible + 1);
  const wh2 = hh.openSocket();
  hh.sayHello(wh2, makeState({count: 2}), 8);
  assert.equal(wh2.sent.filter((item) => item.type === "view" || item.type === "frame_request").length, 0);
  assert.equal(hh.el.startViewBtn.disabled, false);
  assert.match(hh.el.stageHint.textContent, /页面已隐藏/);

  // Offline clears and closes; online refreshes state but does not auto-start view.
  const ha = await startAndDraw(hh, makeState({count: 2}));
  const wh3 = hh.sockets[hh.sockets.length - 1];
  hh.win.navigator.onLine = false;
  hh.win.dispatchEvent({type: "offline"});
  await flush();
  assert.equal(hh.el.frame.src, "");
  assert.equal(wh3.readyState, 3);
  assert.equal(hh.el.connStatus.textContent, "网络已断开");
  const scBeforeOnline = hh.sockets.length;
  hh.win.navigator.onLine = true;
  hh.win.dispatchEvent({type: "online"});
  await flush();
  assert.ok(hh.sockets.length >= scBeforeOnline);
  const wh4 = hh.sockets[hh.sockets.length - 1];
  if (wh4.readyState === 0) wh4.open();
  hh.sayHello(wh4, makeState({count: 2}), 10);
  assert.equal(wh4.sent.filter((item) => item.type === "view" && item.action === "start").length, 0);

  // Pagehide and beforeunload clear immediately.
  const hp = makeHarness({state: makeState({count: null})});
  await hp.boot();
  hp.openSocket();
  await startAndDraw(hp, makeState({count: null}));
  hp.win.dispatchEvent({type: "pagehide"});
  assert.equal(hp.el.frame.src, "");
  hp.win.dispatchEvent({type: "pagehide"});
  hp.win.dispatchEvent({type: "beforeunload"});
  assert.equal(hp.el.frame.src, "");

  // Photo action waits for snapshot; sent is platform accepted, not phone receipt; failure shows message.
  const hph = makeHarness({state: makeState({mode: "armed", generation: 10})});
  await hph.boot();
  const wph = hph.openSocket();
  hph.sayHello(wph, makeState({mode: "armed", generation: 10}), 10);
  const photoBefore = wph.sent.length;
  hph.el.photoBtn.click();
  await flush();
  const photo = wph.sent[photoBefore];
  assert.equal(photo.type, "action");
  assert.equal(photo.action, "photo");
  assert.ok(photo.id);
  assert.match(hph.el.actionStatus.textContent, /等待设备受理/);
  wph.say({v: VERSION, type: "action", id: photo.id, status: "accepted"});
  assert.doesNotMatch(hph.el.actionStatus.textContent, /飞书已受理/);
  wph.say({v: VERSION, type: "state", seq: 11, state: makeState({mode: "armed", generation: 11, photo: {pending: true, last: "pending", message: ""}})});
  assert.match(hph.el.photoHint.textContent, /请求处理中/);
  wph.say({v: VERSION, type: "state", seq: 12, state: makeState({mode: "armed", generation: 12, photo: {pending: false, last: "sent", message: ""}})});
  assert.match(hph.el.photoHint.textContent, /飞书已受理/);
  assert.match(hph.el.photoHint.textContent, /不等同手机实收/);
  assert.doesNotMatch(hph.el.photoHint.textContent, /手机已收到/);
  assert.equal(hph.el.photoBtn.disabled, false);
  hph.el.photoBtn.click();
  await flush();
  const photo2 = wph.sent[wph.sent.length - 1];
  wph.say({v: VERSION, type: "action", id: photo2.id, status: "accepted"});
  wph.say({v: VERSION, type: "state", seq: 13, state: makeState({mode: "armed", generation: 13, photo: {pending: false, last: "failed", message: "现场原因"}})});
  assert.equal(hph.el.photoHint.textContent, "拍照状态：现场原因");
  assert.match(hph.el.actionStatus.textContent, /现场原因/);
  assert.doesNotMatch(hph.el.actionStatus.textContent, /飞书已受理/);

  // Rejected action shows reason, not success.
  hph.el.photoBtn.click();
  await flush();
  const photo3 = wph.sent[wph.sent.length - 1];
  wph.say({v: VERSION, type: "action", id: photo3.id, status: "rejected", reason: "rate_limited"});
  assert.match(hph.el.actionStatus.textContent, /频繁/);
  assert.equal(hph.el.photoBtn.disabled, false);

  // Close watch needs confirm; cancel sends nothing, confirm sends watch_stop and snapshot confirms result.
  const beforeWatch = wph.sent.length;
  hph.el.watchBtn.click();
  await flush();
  assert.equal(hph.el.confirmDialog.open, true);
  assert.match(hph.el.confirmMessage.textContent, /停止本轮采集\/视频\/语音并释放相机/);
  assert.equal(wph.sent.length, beforeWatch);
  hph.el.confirmCancel.click();
  await flush();
  assert.equal(hph.el.confirmDialog.open, false);
  assert.equal(wph.sent.length, beforeWatch);
  hph.el.watchBtn.click();
  await flush();
  assert.equal(hph.el.confirmDialog.open, true);
  hph.el.confirmOk.click();
  await flush();
  assert.equal(wph.sent.length, beforeWatch + 1);
  const watchStop = wph.sent[beforeWatch];
  assert.equal(watchStop.type, "action");
  assert.equal(watchStop.action, "watch_stop");
  wph.say({v: VERSION, type: "action", id: watchStop.id, status: "accepted"});
  wph.say({v: VERSION, type: "state", seq: 14, state: makeState({mode: "unarmed", generation: 14})});
  assert.match(hph.el.actionStatus.textContent, /值守已关闭/);
  assert.equal(hph.el.watchBtn.textContent, "开启值守");

  // Privacy disables photo/watch/view; voice remains a disabled placeholder.
  wph.say({v: VERSION, type: "state", seq: 15, state: makeState({mode: "privacy", generation: 15})});
  assert.equal(hph.el.watchBtn.disabled, true);
  assert.match(hph.el.watchHint.textContent, /隐私模式/);
  assert.equal(hph.el.photoBtn.disabled, true);
  assert.match(hph.el.photoHint.textContent, /隐私模式/);
  assert.equal(hph.el.startViewBtn.disabled, true);
  assert.equal(hph.el.speakBtn.disabled, true);
  assert.equal(hph.el.talkBtn.disabled, true);
  assert.equal(hph.el.voiceState.textContent, "语音未授权。请先在设备上授权「喊话」；或在「看现场」中点击开始/暂停。");

  // Recent panel and count honesty.
  wph.say({v: VERSION, type: "state", seq: 16, state: makeState({mode: "unarmed", generation: 16, count: 0, recent: {at: "12-23 17:00:00", text: "光线不足"}})});
  assert.equal(hph.el.peopleCount.textContent, "0 人");
  assert.equal(hph.el.recentText.textContent, "光线不足");
  assert.equal(hph.el.recentBrief.textContent, "12-23 17:00:00 · 光线不足");
  assert.match(hph.el.recentAt.textContent, /12-23 17:00:00/);
  const wasHidden = hph.el.recentPanel.hidden;
  hph.el.recentBtn.click();
  assert.equal(hph.el.recentPanel.hidden, !wasHidden);
  assert.equal(hph.el.recentBtn.getAttribute("aria-expanded"), String(wasHidden));
  wph.say({v: VERSION, type: "state", seq: 17, state: makeState({mode: "unarmed", generation: 17, count: null, recent: null})});
  assert.equal(hph.el.peopleCount.textContent, "暂无数据");
  assert.equal(hph.el.recentText.textContent, "暂无异常记录");

  // All stop requires confirm, clears frame immediately, and waits for snapshot confirmation.
  const hs = makeHarness({state: makeState({mode: "armed", generation: 20})});
  await hs.boot();
  const wsStop = hs.openSocket();
  await startAndDraw(hs, makeState({mode: "armed", generation: 20}));
  assert.ok(hs.el.frame.src);
  const sentBeforeAll = wsStop.sent.length;
  hs.el.allStopBtn.click();
  await flush();
  assert.equal(hs.el.confirmDialog.open, true);
  assert.match(hs.el.confirmMessage.textContent, /取消所有采集、媒体和待发请求/);
  assert.equal(wsStop.sent.length, sentBeforeAll);
  hs.el.confirmCancel.click();
  await flush();
  assert.ok(hs.el.frame.src);
  hs.el.allStopBtn.click();
  await flush();
  hs.el.confirmOk.click();
  await flush();
  assert.equal(wsStop.sent.length, sentBeforeAll + 1);
  const allStop = wsStop.sent[sentBeforeAll];
  assert.equal(allStop.type, "action");
  assert.equal(allStop.action, "all_stop");
  assert.equal(hs.el.frame.src, "");
  wsStop.say({v: VERSION, type: "action", id: allStop.id, status: "accepted"});
  wsStop.say({v: VERSION, type: "state", seq: 21, state: makeState({mode: "armed", generation: 21, media: {active: false, remainingMs: 0, purpose: ""}, photo: {pending: false, last: "idle", message: ""}})});
  assert.match(hs.el.actionStatus.textContent, /全部停止已确认/);
  assert.match(hs.el.stageTitle.textContent, /已全部停止/);

  // Server end/error clear immediately and show mapped reasons; missing capabilities are disabled with reasons.
  const hEnd = makeHarness({state: makeState({count: null})});
  await hEnd.boot();
  const wEnd = hEnd.openSocket();
  await startAndDraw(hEnd, makeState({count: null}));
  wEnd.say({v: VERSION, type: "end", reason: "privacy"});
  assert.equal(hEnd.el.frame.src, "");
  assert.match(hEnd.el.stageHint.textContent, /隐私模式/);
  assert.equal(hEnd.el.startViewBtn.disabled, false);
  assert.equal(wEnd.sent.filter((item) => item.type === "frame_request").length, 2);
  const hErr = makeHarness({state: makeState({count: null})});
  await hErr.boot();
  const wErr = hErr.openSocket();
  await startAndDraw(hErr, makeState({count: null}));
  wErr.say({v: VERSION, type: "error", code: "expired"});
  assert.equal(hErr.el.frame.src, "");
  assert.match(hErr.el.stageHint.textContent, /到期/);
  assert.ok(wErr.sent.some((item) => item.type === "view" && item.action === "stop"));
  const hCap = makeHarness({state: makeState({
    count: null,
    capabilities: {photo: false, video: false, speak: false, talk: false, control: true}
  })});
  await hCap.boot();
  const wCap = hCap.openSocket();
  hCap.sayHello(wCap, makeState({
    count: null,
    capabilities: {photo: false, video: false, speak: false, talk: false, control: true}
  }), 5);
  assert.equal(hCap.el.photoBtn.disabled, true);
  assert.match(hCap.el.photoHint.textContent, /仅现场可扩大授权/);
  assert.equal(hCap.el.startViewBtn.disabled, true);
  assert.match(hCap.el.stageHint.textContent, /仅现场可扩大授权/);
  assert.equal(hCap.el.speakBtn.disabled, true);
  assert.equal(hCap.el.voiceState.textContent, "语音未授权。请先在设备上授权「喊话」；或在「看现场」中点击开始/暂停。");

  // Logout POSTs and returns to login only after success.
  const hlo = makeHarness({state: makeState()});
  await hlo.boot();
  hlo.openSocket();
  hlo.el.logoutBtn.click();
  await flush();
  assert.equal(hlo.el.loginPanel.hidden, false);
  assert.equal(hlo.el.app.hidden, true);
  const logoutCall = hlo.fetchCalls.find((call) => call.url === "/api/logout");
  assert.ok(logoutCall);
  assert.equal(logoutCall.init.method, "POST");
  assert.equal(logoutCall.init.credentials, "same-origin");

  console.log("CONTROLLER_OK");
})().catch((error) => {
  console.error(error && error.stack ? error.stack : String(error));
  process.exit(1);
});
"""
        result = self.run_node(script)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn("CONTROLLER_OK", result.stdout)


if __name__ == "__main__":
    unittest.main()
