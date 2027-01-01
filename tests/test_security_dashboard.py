"""End-to-end desktop snapshot -> board -> bound device detail. Synthetic only."""
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
from queue import Queue
import tempfile
import threading
import time
from unittest import TestCase
from unittest.mock import Mock

from board.edge.security_console import SecurityConsole
from board.edge.security_lan import SecurityLanService, validate_report as board_validate
from spiderman.notifications.device_card import device_allowed_actions, device_card
from spiderman.security.cli import run_security_check
from spiderman.security.contracts import validate_report
from spiderman.security.collectors import NetworkCollector
from spiderman.security.explain import safe_facts
from types import SimpleNamespace


def snapshot(root, at, memory, ports=()):
    host = Mock()
    host.collect.return_value = dict(available=True, cpu_percent=13, memory_percent=memory, disk_percent=42)
    net = Mock()
    net.collect.return_value = dict(available=True, listening_ports=list(ports),
        interfaces_up=1, interfaces_total=1, connection_count=17, gateway_reachable=True,
        loopback_only=list(ports[:1]), non_loopback=list(ports[1:]))
    path = root / "base.json"
    return run_security_check(host=host, network=net, clock=lambda: at, baseline_path=path,
                              save_baseline=not path.exists(), include_metrics=True)


class DashboardTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.now = int(time.time()*1000)
        self.server = SecurityLanService(self.root/"board", host="127.0.0.1", port=0)
        self.out = Queue()
        self.console = SecurityConsole(self.out.put, data_dir=self.root, wall_clock=lambda: self.now,
                                       service_factory=lambda: self.server)
        self.addCleanup(self.console.close)
        self.model = Mock()
        self.model.complete_json.return_value = dict(summary="内存占用偏高", possible_causes=["应用负载"],
                                                      checks=["核对应用占用"], uncertainty=["持续时间未知"])
        self.console.model = self.model
        self.console.open("om_pc")
        self.take()
        self.assertFalse(self.server.running)
        self.console.handle("添加电脑")
        self.assertEqual(self.take().kind, "pairing")
        self.store = self.server.store
        self.pc = self.store.enroll(self.console._pairing[0], label="private-label", agent_version="lan-agent-v1",
                                     capabilities=["security.check"], remote_ip="127.0.0.1")["device_id"]
        self.initial = snapshot(self.root, self.now-30000, 75)
        self.report = snapshot(self.root, self.now, 95.4, (12345, 52341))
        self.store.store_report(self.pc, self.initial)
        self.store.store_report(self.pc, self.report)

    def take(self):
        card = self.out.get(timeout=3)
        self.assertEqual(card.message_id, "om_pc")
        self.console.mark_delivery(card, 1, "accepted", "om_pc")
        return card.view

    def select(self):
        self.console.handle("选择设备", self.pc)
        return self.take()

    def test_contract_and_rendering(self):
        for check in (validate_report, board_validate):
            check(self.report)
            check(json.loads(Path("examples/security/pc-metrics.json").read_text("utf8")))
            for key, val in [("ip", "private"), ("cpu_percent", 101), ("disk_percent", True),
                             ("gateway", 1), ("version", "other"), ("connections", -1)]:
                bad = deepcopy(self.report)
                bad["metrics"][key] = val
                with self.assertRaises(ValueError):
                    check(bad)
        self.store.store_report(self.pc, self.initial)
        view = self.select()
        rendered = json.dumps(device_card(view, code="example", revision=2), ensure_ascii=False)
        for text in ("95.4%", "+20.4", "阈值 90.0%", "非回环 1", "仅本机 1", "网关", "智能分析", "可能计费"):
            self.assertIn(text, rendered)
        self.assertNotIn("52341", rendered)
        self.model.complete_json.assert_not_called()
        self.console.handle("刷新状态")
        self.assertEqual(self.take().kind, "detail")

    def test_click_analyzes_displayed_snapshot_once(self):
        view = self.select()
        self.assertIn(("智能分析", self.pc), device_allowed_actions(view))
        self.store.store_report(self.pc, snapshot(self.root, self.now+1000, 40))
        self.console.handle("智能分析", self.pc)
        result = self.take()
        self.assertEqual(result.kind, "analysis")
        rendered = device_card(result, code="example", revision=3)
        self.assertIn("MiniCPM", rendered["header"]["title"]["content"])
        self.assertNotIn("fields", str(rendered))
        self.assertIn("可能原因", str(rendered))
        self.assertEqual(device_allowed_actions(result), {("返回详情", self.pc), ("返回列表", "")})
        self.assertIn("核对应用占用", result.selected.explanation)
        self.assertEqual(view.selected.level, result.selected.level)
        self.assertNotIn(("智能分析", self.pc), device_allowed_actions(result))
        self.model.complete_json.assert_called_once()
        text = self.model.complete_json.call_args.args[1]
        self.assertIn("95.4", text)
        for private in ("12345", "52341", self.pc, "private-label", "127.0.0.1", "checked_at_ms"):
            self.assertNotIn(private, text)
        self.report["events"][0]["summary"] = "private message"
        self.assertNotIn("private", repr(safe_facts(self.report)))
        self.console.handle("返回详情", self.pc)
        detail = self.take()
        self.assertEqual(detail.kind, "detail")
        self.assertEqual(detail.selected.last_check_ms, view.selected.last_check_ms)
        self.assertIn(("查看分析", self.pc), device_allowed_actions(detail))
        self.assertNotIn(("智能分析", self.pc), device_allowed_actions(detail))
        self.assertNotIn("核对应用占用", str(device_card(detail, code="example", revision=4)))
        self.console.handle("查看分析", self.pc)
        self.assertEqual(self.take().selected.explanation, result.selected.explanation)
        self.model.complete_json.assert_called_once()

    def test_mobile_detail_prioritizes_evidence_and_explains_actions(self):
        view = self.select()
        card = device_card(view, code="demo", revision=2)
        blocks = card["elements"]
        cells = next(b["fields"] for b in blocks if len(b.get("fields", [])) == 4)
        self.assertTrue(all(f["is_short"] and f["text"]["tag"] == "plain_text" for f in cells))
        self.assertEqual([f["text"]["content"].split()[0] for f in cells],
                         ["CPU", "内存", "磁盘", "网关"])
        self.assertIn("+20.4", cells[1]["text"]["content"])
        self.assertIn("2 项待核实", str(blocks[0]))
        self.assertLess(str(blocks).index("阈值"), str(blocks).index("CPU"))
        self.assertLess(str(blocks).index("可能计费"), str(blocks).index("'tag': 'button'"))
        groups = [b for b in blocks if b["tag"] == "action"]
        self.assertTrue(all(b["layout"] == "bisected" for b in groups))
        self.assertEqual(device_allowed_actions(view), {
            (b["value"]["command"], b["value"]["device"]) for g in groups for b in g["actions"]})
        self.assertIn("新异常", str(blocks))
        self.assertNotIn("提醒已开", str(blocks))
        enabled = replace(view, selected=replace(view.selected, alerts=True))
        body = str(device_card(enabled, code="demo", revision=3))
        for word in ("本次连接", "5 分钟", "关闭提醒"):
            self.assertIn(word, body)

    def test_history_and_model_are_distinct_from_current_facts(self):
        view = self.select()
        payload = "**模拟内容** <at id=all>"
        for state in ("timeout", "pending", "events"):
            row = replace(view.selected, finding=state, fresh=state == "pending",
                          label=payload, explanation=payload)
            card = device_card(replace(view, selected=row), code="demo", revision=5)
            self.assertIn("上次检查", str(card["elements"][:2]))
            self.assertNotIn("智能分析", str(card))
            self.assertEqual(card["header"]["title"]["tag"], "plain_text")
            text = [b["text"] for b in card["elements"] if "text" in b]
            self.assertNotIn({"tag": "plain_text", "content": payload}, text)
            self.assertFalse(any(payload in t["content"] for t in text if t["tag"] == "lark_md"))
            analysis = device_card(replace(view, kind="analysis", selected=row), code="demo", revision=6)
            self.assertIn({"tag": "plain_text", "content": payload},
                          [b["text"] for b in analysis["elements"] if "text" in b])

    def test_analysis_and_remove_expire_without_extra_model_or_revocation(self):
        self.console._monotonic = lambda: 20
        self.select()
        self.console.handle("智能分析", self.pc)
        self.assertEqual(self.take().kind, "analysis")
        for duration in (180, 60):
            if duration == 60:
                self.console._monotonic = lambda: 20
                self.console.open("om_pc")
                self.take()
                self.console.handle("移除电脑", self.pc)
                self.assertEqual(self.take().kind, "confirm_remove")
            self.console._monotonic = lambda: 20 + duration - 1
            self.console.step()
            self.assertTrue(self.out.empty())
            self.console._monotonic = lambda: 20 + duration
            self.console.step()
            self.assertEqual(self.take().kind, "expired")
            self.assertIsNone(self.console.binding_for_generation(1))
            self.assertEqual(len(self.store.list_devices()), 1)
            self.console.step()
            self.assertTrue(self.out.empty())
        self.model.complete_json.assert_called_once()

    def test_analysis_drops_late_reply_after_disconnect(self):
        entered, release = threading.Event(), threading.Event()
        def delayed(*args):
            entered.set()
            release.wait(2)
            return {}
        self.model.complete_json.side_effect = delayed
        self.select()
        self.console.handle("智能分析", self.pc)
        self.assertTrue(entered.wait(2))
        self.console.disconnect()
        release.set()
        self.console.close()
        self.assertTrue(self.out.empty())

    def test_invalid_analysis_keeps_findings_and_stale_report_disables_button(self):
        self.model.complete_json.return_value = {"actions": ["anything"]}
        self.select()
        self.console.handle("智能分析", self.pc)
        result = self.take()
        self.assertIn("未自动重试", result.selected.explanation)
        self.assertIn("95.4%", result.selected.details)
        self.now += 121000
        self.assertNotIn(("智能分析", self.pc), device_allowed_actions(self.select()))
        self.model.complete_json.assert_called_once()

    def test_alerts_opt_in_and_deduplicate(self):
        self.select()
        self.console.handle("开启提醒", self.pc)
        self.assertTrue(self.take().selected.alerts)
        changed = snapshot(self.root, self.now+1000, 96)
        changed["events"][0]["evidence"]["metric"] = "disk_percent"
        self.store.store_report(self.pc, changed)
        self.console.step()
        self.assertIn("磁盘", self.out.get(timeout=3))
        changed["checked_at_ms"] += 1000
        self.store.store_report(self.pc, changed)
        self.console._enqueue("poll", self.now)
        self.console._jobs.join()
        self.assertTrue(self.out.empty())
        self.console.disconnect()
        self.assertFalse(self.console._alert_rules)
        self.model.complete_json.assert_not_called()

    def test_dual_stack_and_no_address_leak(self):
        ps = Mock()
        ps.net_if_stats.return_value = {}
        ps.net_connections.return_value = [
            SimpleNamespace(status="LISTEN", laddr=SimpleNamespace(ip=ip, port=port))
            for ip, port in (("127.0.0.1", 1000), ("::1", 1001), ("::", 1001))]
        net = NetworkCollector(psutil_module=ps, discover_gateway=lambda: None).collect(1)
        self.assertEqual(net["loopback_only"], [1000])
        self.assertEqual(net["non_loopback"], [1001])
        self.assertNotIn("127.0.0.1", repr(net))
