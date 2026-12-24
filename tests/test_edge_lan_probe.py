"""Exercise the real read-only HTTP endpoint on loopback with synthetic events."""
from http.client import HTTPConnection
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch

import zlib

from board.edge.lan_probe import LanProbe, _chart
from board.edge.permissions import Access
from board.edge.service import Commands, Link, Monitor
from spiderman.notifications.feishu_output import Receipt
from tests.test_edge_remote import CONFIG, message


class LanProbeTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        wifi = patch("board.edge.live.wifi_address", return_value="127.0.0.1")
        self.wifi = wifi.start()
        self.addCleanup(wifi.stop)
        self.link = Link(CONFIG["chat_id"])
        self.link.output = Mock(disconnects=0, reconnected_at=0)
        self.link.output.is_connected.return_value = True
        self.link.output.send_card.return_value = Receipt("accepted", "om_test")
        self.commands = Commands(CONFIG, ":memory:", 900)
        self.addCleanup(self.commands.db.close)
        self.m = Monitor("cam1", Mock(), Mock(), self.link.send, photo=Mock(),
                         live_factory=Mock(), menu=self.link.send, access=Access(Path(tmp.name), CONFIG))
        self.addCleanup(self.m.close)

    def receive(self, cmd="网页测试", at=1000, **kwargs):
        self.link.receive(message(cmd, at, **kwargs))
        self.link.poll(self.commands, self.m, at+100)

    def deliver(self):
        self.link.deliver_one(*self.link.outbox.get_nowait())

    def get(self, path, host=None):
        c = HTTPConnection(self.m.probe.host, timeout=2)
        try:
            c.request("GET", path, headers={"Host": host} if host else {})
            response = c.getresponse()
            return response.status, response.headers, response.read()
        finally:
            c.close()

    def test_private_card_and_two_http_requests_preserve_watch_menu(self):
        self.receive("状态", 950)
        self.deliver()
        menu = self.link.sent_menu
        self.receive()
        self.deliver()
        self.assertIs(menu, self.link.sent_menu)
        chat, card = self.link.output.send_card.call_args.args
        self.assertEqual(chat, CONFIG["chat_id"])
        probe = self.m.probe
        self.assertIsInstance(probe, LanProbe)
        link = card["elements"][1]["actions"][0]
        self.assertEqual(link["url"], "http://" + probe.host + probe.path)
        self.assertNotIn("value", link)
        self.assertIn(probe.number, card["elements"][0]["text"]["content"])
        status, headers, html = self.get(probe.path)
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIn("microphone=()", headers["Permissions-Policy"])
        self.assertIn(b'XMLHttpRequest', html)
        self.assertEqual(self.get(probe.path + "?from=chat")[2], html)
        self.assertEqual(self.get(probe.path + "echo")[2], probe.number.encode())
        self.assertEqual(self.get(probe.path, "wrong.example")[0], 404)
        self.assertEqual(self.get("/")[0], 404)
        self.assertEqual(self.get("/check/other/echo")[0], 404)
        self.m.session.assert_not_called()
        self.m.live_factory.assert_not_called()
        self.m.photo.assert_not_called()
        self.m.read.assert_not_called()

    def test_chart_scanlines_and_motion_through_both_turns(self):
        previous = None
        for i in range(61):
            data = _chart(i)
            self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))
            raw = zlib.decompress(data.split(b"IDAT", 1)[1])
            self.assertEqual(len(raw), 321 * 180)
            self.assertEqual(raw[::321], bytes(180))
            self.assertNotEqual(previous, raw)
            previous = raw
        self.assertEqual(_chart(0), _chart(60))

    def test_frame_is_synthetic_scoped_uncached_and_does_not_extend_lease(self):
        self.receive()
        p = self.m.probe
        deadline = p.deadline
        self.assertEqual(self.get("/frame")[0], 404)
        self.assertEqual(self.get(p.path+"frame", "wrong.example")[0], 404)
        self.assertEqual(self.get(p.path+"camera")[0], 404)
        status, headers, data = self.get(p.path+"frame")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "image/png")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIn("camera=()", headers["Permissions-Policy"])
        self.assertTrue(0 < int(headers["X-Remaining-Ms"]) <= 120000)
        seq = int(headers["X-Frame"])
        self.assertEqual(data, _chart(seq))
        p.started -= .3
        _, headers, data = self.get(p.path+"frame")
        self.assertGreater(int(headers["X-Frame"]), seq)
        self.assertEqual(data, _chart(int(headers["X-Frame"])))
        self.assertEqual(p.deadline, deadline)
        self.receive("结束测试", 1500)
        self.assertFalse(p.active())
        self.m.session.assert_not_called()
        self.m.live_factory.assert_not_called()
        self.m.photo.assert_not_called()
        self.m.read.assert_not_called()

    @unittest.skipUnless(shutil.which("node"), "node unavailable")
    def test_page_discards_late_frames_and_stops_on_hide_failure_or_expiry(self):
        self.receive()
        html = self.get(self.m.probe.path)[2].decode()
        script = html.split("<script>")[1].split("</script>")[0]
        before = """
const assert=require("node:assert/strict");
const elements={}, handlers={}, timers=new Map(), urls=new Set();
let now=0, request, pending, painted=false, serial=0;
const performance={now:()=>now};
const setTimeout=(fn,ms)=>{timers.set(++serial,{fn,ms});return serial;};
const clearTimeout=id=>timers.delete(id);
const fire=ms=>{const [id,t]=[...timers].find(([,t])=>t.ms===ms);timers.delete(id);now+=ms;t.fn();};
const window={addEventListener:(name,fn)=>handlers[name]=fn};
const document={...window,getElementById:id=>elements[id]??={getContext:()=>({
  clearRect:()=>painted=false,drawImage:()=>painted=true
})}};
const URL={createObjectURL:()=>{urls.add(++serial);return serial;},revokeObjectURL:id=>urls.delete(id)};
class Image{ constructor(){this.width=320;this.height=180;pending=this;} }
class XMLHttpRequest{
  open(method,path){this.path=path;}
  send(){request=this;}
  abort(){this.status=0;this.onloadend();}
  getResponseHeader(key){return key==="X-Frame"?this.seq:"5000";}
}
function reply(seq="1",status=200){
  Object.assign(request,{status,seq,responseText:"1234",response:{type:"image/png"}});
  request.onloadend();
}
"""
        after = """
function play(){
  assert.equal(request.path,"echo");reply();
  assert.equal(request.path,"frame");reply();pending.onload();
  assert.equal(painted,true);assert.equal(count.textContent,"1");
}
function cleared(){
  assert.equal(painted,false);assert.equal(urls.size,0);assert.equal(timers.size,0);
}
play();fire(200);reply("2");pending.onload();assert.equal(rate.textContent,"5.0");
fire(200);reply("2");assert.equal(count.textContent,"2");
fire(200);reply("3");document.hidden=true;handlers.visibilitychange();pending.onload();cleared();
document.hidden=false;handlers.visibilitychange();cleared();
retry.onclick();play();fire(200);const stale=request;retry.onclick();play();
stale.onloadend();assert.equal(painted,true);handlers.offline();cleared();
retry.onclick();play();fire(3000);cleared();
retry.onclick();play();fire(5000);cleared();
retry.onclick();play();fire(200);reply("2",404);cleared();
retry.onclick();play();handlers.pagehide();cleared();
"""
        subprocess.run(["node", "-"], input=before+script+after, check=True,
                       encoding="utf-8", timeout=10)

    def test_only_bound_fresh_commands_start_and_stop(self):
        self.receive(actor="ou_other")
        self.receive(chat="oc_other")
        self.receive(at=800)
        self.wifi.assert_not_called()
        self.receive()
        self.receive()
        self.assertEqual(self.link.outbox.qsize(), 1)
        probe = self.m.probe
        self.receive(at=1100)
        self.assertIs(probe, self.m.probe)
        self.receive("结束测试", 1500)
        self.receive(at=1300)
        self.assertFalse(probe.active())
        self.assertIsNone(self.m.probe)
        self.deliver()
        self.link.output.send_card.assert_not_called()

    def test_privacy_disconnect_stop_and_busy(self):
        self.receive()
        probe = self.m.probe
        self.m.local_privacy()
        self.assertFalse(probe.active())
        self.receive(at=1200)
        self.assertIsNone(self.m.probe)
        self.m.local_privacy()
        self.receive(at=1400)
        probe = self.m.probe
        self.link.output.is_connected.return_value = False
        self.link.poll(self.commands, self.m, 1600)
        self.assertFalse(probe.active())
        self.link.output.is_connected.return_value = True
        self.receive(at=1800)
        probe = self.m.probe
        self.receive("全部停止", 2000)
        self.assertFalse(probe.active())
        self.m.request = 2200
        self.receive(at=2400)
        self.assertIsNone(self.m.probe)

    def test_expiry_closes_listener_and_replaces_path(self):
        self.receive()
        probe = self.m.probe
        self.assertTrue(118 < probe.deadline - time.monotonic() <= 120)
        probe.deadline = time.monotonic() - 1
        self.assertTrue(probe.stopped.wait(2))
        self.assertEqual(probe.server.fileno(), -1)
        self.deliver()
        self.link.output.send_card.assert_not_called()
        self.receive(at=1400)
        self.assertNotEqual(self.m.probe.path, probe.path)

    def test_no_wifi_and_card_failure(self):
        self.wifi.side_effect = OSError()
        self.receive()
        self.deliver()
        self.assertIn("Wi-Fi", self.link.output.send_text.call_args.args[1])
        self.assertIsNone(self.m.probe)
        self.wifi.side_effect = None
        self.receive(at=1300)
        self.link.output.send_card.return_value = Receipt("failed")
        self.deliver()
        self.assertIn(self.m.probe.url, self.link.output.send_text.call_args.args[1])
