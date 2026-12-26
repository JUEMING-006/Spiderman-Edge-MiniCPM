"""Browser-script regression for pausing the live watchdog during recording."""
from pathlib import Path
import shutil
import subprocess
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]
HTML_PATH = ROOT / "board" / "edge" / "lan_demo.html"
RECORDING_PATH = ROOT / "board" / "edge" / "lan_recording.js"


class LanRecordingUiTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node unavailable")
    def test_recording_start_suspends_the_live_frame_watchdog(self):
        script = textwrap.dedent(
            r"""
            const assert = require("node:assert/strict");
            const fs = require("node:fs");
            const vm = require("node:vm");

            const html = fs.readFileSync("board/edge/lan_demo.html", "utf8");
            const recording = fs.readFileSync("board/edge/lan_recording.js", "utf8");
            const main = html.split("<script>", 2)[1].split("</script>", 1)[0];

            // The recording controller must pause before it waits for the server
            // response, keep the preview paused while the server reports work,
            // and explicitly release the hold when the request is rejected.
            assert.match(recording, /startHold=true/);
            assert.match(recording, /window\.setPreviewPaused\(startHold \|\| holdingPreview\)/);
            assert.match(recording, /if\(op==="record\/start"\) startHold=false/);
            assert.match(recording, /await Promise\.resolve\(window\.stopVoiceAudio\(false\)\)/);
            assert.doesNotMatch(recording, /setTimeout\(ok,120\)/);

            const timers = [];
            let timerId = 0;
            const elements = new Map();
            const context = {
              console,
              timers,
              setTimeout(callback, delay) {
                const id = ++timerId;
                timers.push({id, callback, delay, cleared: false});
                return id;
              },
              clearTimeout(id) {
                const timer = timers.find((item) => item.id === id);
                if (timer) timer.cleared = true;
              },
              document: {
                hidden: false,
                getElementById(id) {
                  if (!elements.has(id)) {
                    elements.set(id, {
                      id, hidden: false, disabled: false, textContent: "", value: "",
                      dataset: {}, style: {}, width: 640, height: 480,
                      getContext() {
                        return {clearRect() {}, drawImage() {}};
                      },
                    });
                  }
                  return elements.get(id);
                },
                addEventListener() {},
              },
              window: {addEventListener() {}},
              location: {hash: "", pathname: "/"},
              history: {replaceState() {}},
              performance: {now: () => 0},
              fetch: () => Promise.reject(new Error("unexpected fetch")),
              URL: {createObjectURL: () => "blob:test", revokeObjectURL() {}},
              Image: class {},
              AbortController: class { abort() {} },
            };
            vm.createContext(context);
            vm.runInContext(
              main + `
                active=true;
                watch(50);
                setPreviewPaused(true);
                if(timers.some((item)=>!item.cleared)) {
                  throw new Error("live watchdog stayed armed while recording");
                }
                setPreviewPaused(false);
                const resumed=timers.filter((item)=>!item.cleared);
                if(resumed.length!==1 || resumed[0].delay!==10000) {
                  throw new Error("live watchdog did not resume with recording grace");
                }
              `,
              context,
            );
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
