"""Browser-script regression for the Feishu live-audio buttons."""
from pathlib import Path
import shutil
import subprocess
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]


class LanVoiceUiTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node unavailable")
    def test_recording_poll_lock_does_not_reset_active_speech_and_stop_is_reusable(self):
        script = textwrap.dedent(
            r"""
            const assert = require("node:assert/strict");
            const fs = require("node:fs");
            const vm = require("node:vm");

            const voice = fs.readFileSync("board/edge/lan_voice.js", "utf8");
            const elements = new Map();
            const calls = [];
            function element(id) {
              if (!elements.has(id)) {
                elements.set(id, {id, hidden: false, disabled: false,
                  textContent: "", dataset: {}});
              }
              return elements.get(id);
            }
            element("voiceSlot").hidden = true;
            element("voiceInfo").hidden = true;
            element("listenButton").hidden = true;
            element("speakButton").hidden = true;
            const mode = {hidden: true, textContent: ""};

            let onStart, onFrame, onStop, onError, started = 0, options = null;
            const recorder = {
              onStart(fn) { onStart = fn; },
              onFrameRecorded(fn) { onFrame = fn; },
              onStop(fn) { onStop = fn; },
              onError(fn) { onError = fn; },
              start(value) {
                started++; options = value;
                queueMicrotask(() => { if (onStart) onStart(); });
              },
              stop() {
                queueMicrotask(() => { if (onStop) onStop(); });
              },
            };
            const headers = {
              "X-Speak": "1", "X-Listen": "1", "X-Full-Duplex": "0",
              "X-Audio-Transport": "h5-audio-v2",
            };
            function response(status) {
              return {
                ok: status >= 200 && status < 300, status,
                headers: {get(name) { return headers[name] || null; }},
                async json() { return {appId: "app_fixture"}; },
                async arrayBuffer() { return new ArrayBuffer(0); },
              };
            }
            function fetchStub(op, init) {
              const body = init && init.body && init.body.byteLength
                ? Uint8Array.from(init.body) : null;
              const after = init && init.headers ? init.headers["X-After"] : null;
              calls.push({op, body, after});
              if (op === "config") return Promise.resolve(response(200));
              return Promise.resolve(response(204));
            }
            const listeners = new Map();
            const context = {
              console, element,
              el: element,
              token: "viewer-token",
              active: true,
              calls,
              fetch: fetchStub,
              location: {search: "", pathname: "/show/test/", host: "10.0.0.5:18761"},
              history: {replaceState() {}},
              document: {
                hidden: false,
                hasFocus: () => true,
                querySelector(selector) {
                  return selector === "[data-voice-mode]" ? mode : null;
                },
                addEventListener() {},
              },
              window: null,
              AbortController,
              setTimeout(fn, delay) {
                const timer = setTimeout(fn, delay);
                if (delay >= 7000 && timer.unref) timer.unref();
                return timer;
              },
              clearTimeout,
            };
            context.window = context;
            context.addEventListener = (name, fn) => listeners.set(name, fn);
            context.h5sdk = {
              error() {},
              config(settings) { settings.onSuccess(); },
            };
            context.tt = {getRecorderManager: () => recorder};
            vm.createContext(context);
            vm.runInContext(voice, context);

            function wavFrame(fill, samples = 2048) {
              const bytes = new Uint8Array(56 + samples);
              const view = new DataView(bytes.buffer);
              bytes.set([82,73,70,70], 0);
              bytes.set([87,65,86,69], 8);
              bytes.set([74,85,78,75], 12); // JUNK before fmt
              view.setUint32(16, 4, true);
              bytes.set([102,109,116,32], 24);
              view.setUint32(28, 16, true);
              view.setUint16(32, 1, true);
              view.setUint16(34, 1, true);
              view.setUint32(36, 16000, true);
              view.setUint32(40, 32000, true);
              view.setUint16(44, 2, true);
              view.setUint16(46, 16, true);
              bytes.set([100,97,116,97], 48);
              view.setUint32(52, samples, true);
              bytes.fill(fill, 56);
              return bytes;
            }
            const tick = () => new Promise((ok) => setTimeout(ok, 0));
            const settle = () => new Promise((ok) => setTimeout(ok, 220));

            (async () => {
              await context.prepareVoice();
              const speak = element("speakButton");
              assert.equal(speak.hidden, false);
              assert.equal(speak.disabled, false);

              speak.onclick();
              assert.equal(started, 1);
              assert.equal(options.sampleRate, 16000);
              assert.equal(options.numberOfChannels, 1);
              assert.equal(options.format, "wav");
              assert.equal(options.frameSize, 2);
              // Feishu must report that recording started before the board
              // reserves the speaker for this turn.
              assert.equal(calls.filter((call) => call.op === "talk").length, 0);
              await tick();
              assert.equal(calls.filter((call) => call.op === "talk").length, 1);
              assert.equal(speak.textContent, "暂停说话");
              assert.equal(speak.dataset.state, "speaking");

              // The recording panel polls every 1.2 s and calls this unlock
              // even when no recording is active. It must not reset speech.
              context.setVoiceLock(false);
              assert.equal(speak.textContent, "暂停说话");
              assert.equal(speak.dataset.state, "speaking");
              // The recorder emits RIFF/WAV chunks with an extra JUNK chunk.
              // Four 2048-byte PCM frames cross the 8192-byte batch limit.
              for (let fill = 1; fill <= 5; fill++) {
                const frame = wavFrame(fill);
                onFrame({frameBuffer: frame});
                frame.fill(0); // a reused native buffer must not corrupt queued PCM
              }
              await settle();
              const pcmCalls = calls.filter((call) => call.op === "pcm");
              assert.ok(pcmCalls.length >= 2);
              assert.ok(pcmCalls.every((call) => call.body.byteLength <= 8192));
              assert.deepEqual(pcmCalls.map((call) => call.after), ["1", "2"]);
              const uplink = new Uint8Array(
                pcmCalls.reduce((sum, call) => sum + call.body.byteLength, 0));
              let offset = 0;
              for (const call of pcmCalls) {
                uplink.set(call.body, offset);
                offset += call.body.byteLength;
              }
              assert.equal(uplink.byteLength, 5 * 2048);
              for (let fill = 1; fill <= 5; fill++) {
                assert.equal(uplink[(fill - 1) * 2048], fill);
                assert.equal(uplink[fill * 2048 - 1], fill);
              }
              assert.equal(calls.filter((call) => call.op === "pcm")
                .every((call) => call.body.byteLength % 2 === 0), true);

              // A blur caused by the microphone permission sheet must not
              // stop the active turn while the page is still visible.
              context.document.hidden = false;
              listeners.get("blur")();
              assert.equal(speak.textContent, "暂停说话");

              // A natural recorder stop must release the turn so the button
              // starts a new utterance on the next click.
              onStop();
              await tick();
              assert.equal(speak.textContent, "开始说话");
              assert.equal(speak.dataset.state, undefined);
              speak.onclick();
              await tick();
              assert.equal(started, 2);
              assert.equal(speak.textContent, "暂停说话");
              assert.equal(calls.filter((call) => call.op === "talk").length, 2);

              // Stopping is asynchronous in Feishu. The button stays locked
              // until onStop arrives so an old callback cannot kill a new turn.
              speak.onclick();
              assert.equal(speak.disabled, true);
              assert.equal(speak.textContent, "正在停止…");
              speak.onclick();
              assert.equal(started, 2);
              await tick();
              assert.equal(speak.disabled, false);
              assert.equal(speak.textContent, "开始说话");
              speak.onclick();
              await tick();
              assert.equal(started, 3);
              context.stopVoiceAudio(true);
              await tick();
            })().catch((error) => {
              console.error(error);
              process.exit(1);
            });
            """
        )
        subprocess.run(
            [shutil.which("node"), "-e", script],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        )


if __name__ == "__main__":
    unittest.main()
