import copy
import json
import unittest

from spiderman.notifications.device_card import (
    DEVICE_ACTIONS,
    DEVICE_PAGE_SIZE,
    DEVICE_VERSION,
    DeviceCallback,
    DeviceRow,
    DeviceView,
    device_allowed_actions,
    device_card,
    private_device_control,
)
from spiderman.notifications.feishu_scope import Scope


def _buttons(card):
    return [
        button
        for element in card["elements"]
        if element["tag"] == "action"
        for button in element["actions"]
    ]


def _text_nodes(value):
    if isinstance(value, dict):
        if value.get("tag") in ("plain_text", "lark_md"):
            yield value
        for child in value.values():
            yield from _text_nodes(child)
    elif isinstance(value, list):
        for child in value:
            yield from _text_nodes(child)


class DeviceCardTests(unittest.TestCase):
    def setUp(self):
        self.rows = (
            DeviceRow("pc-0123abcd", "01 工作室电脑 A", status="online",
                      last_heartbeat_ms=1766673000000,
                      last_check_ms=1766672990000, finding="clean"),
            DeviceRow("pc-89abcdef", "02 剪辑电脑", status="offline",
                      last_heartbeat_ms=1766660000000,
                      last_check_ms=1766660010000, finding="events",
                      finding_count=2, note="两项网络规则待核实"),
            DeviceRow("pc-11112222", "03 测试电脑", status="unknown",
                      finding="unknown"),
            DeviceRow("pc-33334444", "04 值班电脑", status="online",
                      finding="timeout"),
            DeviceRow("pc-55556666", "05 前台电脑", status="online",
                      finding="pending"),
            DeviceRow("pc-77778888", "06 仓库电脑", status="offline",
                      finding="never"),
            DeviceRow("pc-9999aaaa", "07 会议室电脑", status="online",
                      finding="clean"),
        )

    def test_list_card_plain_text_disables_forwarding_and_paginates(self):
        view = DeviceView.list_view(
            self.rows, page=1, updated_ms=1766673080000)
        card = device_card(view, code="fixture_device_code", revision=7)

        self.assertEqual(DEVICE_VERSION, "device-v1")
        self.assertEqual(DEVICE_PAGE_SIZE, 5)
        self.assertEqual(card["config"],
                         {"update_multi": True, "enable_forward": False})
        self.assertEqual(card["header"]["title"]["content"], "工作室电脑安全")
        self.assertTrue(all(node["tag"] == "plain_text"
                            for node in _text_nodes(card)))
        rendered = "\n".join(node["content"] for node in _text_nodes(card))
        self.assertNotIn("更新于", rendered)
        self.assertIn("第 2/2 页", rendered)

        buttons = _buttons(card)
        self.assertEqual(
            [(button["value"]["command"], button["value"]["device"])
             for button in buttons],
            [
                ("选择设备", "pc-77778888"),
                ("移除电脑", "pc-77778888"),
                ("选择设备", "pc-9999aaaa"),
                ("立即检查", "pc-9999aaaa"),
                ("移除电脑", "pc-9999aaaa"),
                ("添加电脑", ""),
                ("刷新状态", ""),
                ("返回菜单", ""),
                ("上一页", ""),
            ],
        )
        for button in buttons:
            self.assertEqual(set(button["value"]),
                             {"version", "code", "revision",
                              "command", "device"})
            self.assertEqual(button["value"]["version"], DEVICE_VERSION)
            self.assertEqual(button["value"]["code"], "fixture_device_code")
            self.assertEqual(button["value"]["revision"], 7)
            self.assertIn(button["value"]["command"], DEVICE_ACTIONS)

        self.assertEqual(
            device_allowed_actions(view),
            frozenset((button["value"]["command"], button["value"]["device"])
                      for button in buttons),
        )

        first = device_card(
            DeviceView.list_view(self.rows, page=0,
                                 updated_ms=1766673080000),
            code="fixture_device_code", revision=1)
        first_actions = [(button["value"]["command"],
                          button["value"]["device"]) for button in _buttons(first)]
        self.assertIn(("下一页", ""), first_actions)
        self.assertNotIn(("上一页", ""), first_actions)
        first_text = "\n".join(
            node["content"] for node in _text_nodes(first)
        )
        self.assertIn("第 1/2 页", first_text)
        self.assertNotIn("更新于", first_text)

    def test_offline_and_pending_never_offer_a_duplicate_check(self):
        for row in (self.rows[1], self.rows[4]):
            for view in (DeviceView.detail_view(row), DeviceView.list_view([row])):
                actions = device_allowed_actions(view)
                self.assertNotIn(("立即检查", row.device_id), actions)
                card = device_card(view, code="fixture", revision=1)
                self.assertEqual(actions, {(b["value"]["command"], b["value"]["device"])
                                           for b in _buttons(card)})
                self.assertIn(("刷新状态", ""), actions)

    def test_status_wording_never_treats_unknown_as_clean(self):
        content = []
        for page in (0, 1):
            view = DeviceView.list_view(
                self.rows, page=page, updated_ms=1766673080000)
            card = device_card(view, code="fixture_device_code", revision=1)
            content.extend(node["content"] for node in _text_nodes(card))
        content = "\n".join(content)

        self.assertIn("规则检查未见异常", content)
        self.assertIn("2 项待核实", content)
        self.assertIn("部分项目未能采集，待核实", content)
        self.assertIn("检查超时，结果未知", content)
        self.assertIn("正在检查，等待电脑回传", content)
        self.assertIn("尚未检查", content)

    def test_all_device_button_captions_use_two_characters_without_changing_commands(self):
        from spiderman.notifications.device_card import _button
        for cmd in DEVICE_ACTIONS:
            item = _button(cmd, "", "demo", 1)
            self.assertEqual(len(item["text"]["content"]), 2, cmd)
            self.assertEqual(item["value"]["command"], cmd)
        for bad in (DeviceView("analysis", selected=self.rows[0]),
                    DeviceView("expired", rows=self.rows), DeviceView("expired", selected=self.rows[0])):
            with self.assertRaises(ValueError):
                device_card(bad, code="demo", revision=1)

    def test_detail_pairing_and_confirm_views(self):
        selected = self.rows[0]
        detail = DeviceView.detail_view(selected, updated_ms=1766673080000)
        detail_card = device_card(detail, code="fixture_device_code", revision=2)
        detail_actions = {(b["value"]["command"], b["value"]["device"])
                          for b in _buttons(detail_card)}
        self.assertEqual(detail_actions, {
            ("立即检查", selected.device_id),
            ("移除电脑", selected.device_id),
            ("刷新状态", ""),
            ("返回列表", ""),
        })
        self.assertTrue(all(node["tag"] == "plain_text"
                            for node in _text_nodes(detail_card)))
        self.assertNotIn(
            selected.device_id,
            "\n".join(node["content"] for node in _text_nodes(detail_card)),
        )

        pairing = DeviceView.pairing_view(1766673500000, updated_ms=1766673080000)
        pairing_card = device_card(pairing, code="fixture_device_code", revision=3)
        self.assertEqual(device_allowed_actions(pairing), {("返回列表", "")})
        rendered = "\n".join(node["content"] for node in _text_nodes(pairing_card))
        self.assertIn("等待电脑连接", rendered)
        self.assertIn("请在电脑上完成接入授权", rendered)
        self.assertNotIn("Connect.cmd", rendered)
        self.assertNotIn("脚本", rendered)
        for old in ("配对码", "--pair", "PowerShell", "http://"):
            self.assertNotIn(old, rendered)
        candidate_id = "电脑-ABCDEF0123"
        candidate = DeviceView.pairing_view(
            1766673500000, candidate=candidate_id
        )
        self.assertIn(("允许接入", ""), device_allowed_actions(candidate))
        candidate_card = device_card(
            candidate, code="fixture_device_code", revision=3
        )
        candidate_text = "\n".join(
            node["content"] for node in _text_nodes(candidate_card)
        )
        self.assertIn(
            {"tag": "plain_text", "content": candidate_id},
            list(_text_nodes(candidate_card)),
        )
        self.assertIn("新电脑请求接入", candidate_text)
        approved = DeviceView.pairing_view(
            1766673500000, candidate=candidate_id, approved=True
        )
        self.assertNotIn(("允许接入", ""), device_allowed_actions(approved))
        approved_card = device_card(
            approved, code="fixture_device_code", revision=3
        )
        approved_text = "\n".join(
            node["content"] for node in _text_nodes(approved_card)
        )
        self.assertIn(
            {"tag": "plain_text", "content": candidate_id},
            list(_text_nodes(approved_card)),
        )
        self.assertIn("新电脑已允许", approved_text)
        self.assertTrue(all(node["tag"] == "plain_text"
                            for node in (
                                *_text_nodes(pairing_card),
                                *_text_nodes(candidate_card),
                                *_text_nodes(approved_card),
                            )))

        confirm = DeviceView.confirm_view(selected)
        confirm_card = device_card(confirm, code="fixture_device_code", revision=4)
        confirm_actions = {(b["value"]["command"], b["value"]["device"])
                           for b in _buttons(confirm_card)}
        self.assertEqual(confirm_actions, {
            ("确认移除", selected.device_id),
            ("取消移除", selected.device_id),
        })
        confirm_text = "\n".join(
            n["content"] for n in _text_nodes(confirm_card)
        )
        self.assertIn("设备令牌立即失效", confirm_text)
        self.assertIn("需要重新配对", confirm_text)
        self.assertNotIn(selected.device_id, confirm_text)
        self.assertNotIn("#" + selected.device_id[-4:], confirm_text)
        self.assertTrue(all(node["tag"] == "plain_text"
                            for node in _text_nodes(confirm_card)))

    def test_builder_rejects_invalid_binding_paging_and_views(self):
        view = DeviceView.list_view(self.rows, page=0)
        for code, revision in (
            ("", 1), ("bad code", 1), ("fixture", -1),
            ("fixture", True), ("fixture", "1"),
        ):
            with self.subTest(code=code, revision=revision), \
                    self.assertRaises(ValueError):
                device_card(view, code=code, revision=revision)

        for bad_view in (
            DeviceView("unknown"),
            DeviceView("list", rows=self.rows, page=2),
            DeviceView("list", rows=(self.rows[0], self.rows[0])),
            DeviceView("list", rows=(DeviceRow("bad", "电脑"),)),
            DeviceView("list", rows=(DeviceRow("pc-0123abcd", "电脑"),),
                       selected=self.rows[0]),
            DeviceView("detail"),
            DeviceView("detail", selected=self.rows[0], page=False),
            DeviceView("confirm_remove", selected=self.rows[0], page=1),
            DeviceView("pairing", candidate="BAD"),
            DeviceView("pairing", candidate="ABCD-2345",
                       pairing_expires_ms=0),
            DeviceView("pairing", candidate="ABCD-2345",
                       pairing_expires_ms=1766673500000,
                       rows=(self.rows[0],)),
            DeviceView("pairing", candidate="ABCD-2345",
                       pairing_expires_ms=1766673500000,
                       approved="yes"),
            DeviceView("list", rows=tuple(
                DeviceRow(f"pc-{i:08x}", f"电脑 {i}") for i in range(201))),
        ):
            with self.subTest(view=bad_view), self.assertRaises(ValueError):
                device_card(bad_view, code="fixture", revision=1)

    def test_labels_and_notes_are_bounded_printable_text(self):
        row = DeviceRow("pc-0123abcd", "  工作室\n电脑\x00  ",
                        note="第一行\n第二行" + "很长" * 200)
        view = DeviceView.detail_view(row)
        card = device_card(view, code="fixture", revision=1)
        content = "\n".join(node["content"] for node in _text_nodes(card))
        self.assertIn("工作室 电脑", content)
        self.assertNotIn("\x00", content)
        self.assertNotIn("\n第二行", content)
        self.assertLessEqual(len(content), 800)

    def test_no_markdown_or_secret_shaped_button_fields(self):
        for view in (
            DeviceView.list_view(self.rows),
            DeviceView.detail_view(self.rows[0]),
            DeviceView.pairing_view(1766673500000),
            DeviceView.confirm_view(self.rows[0]),
        ):
            card = device_card(view, code="fixture_device_code", revision=1)
            self.assertTrue(all(node["tag"] == "plain_text"
                                for node in _text_nodes(card)))
            serialized = json.dumps(card, ensure_ascii=False).lower()
            for forbidden in ("device_token", "device-token", "management_secret",
                              "management-secret", "password", "api_key"):
                self.assertNotIn(forbidden, serialized)


class DeviceCallbackTests(unittest.TestCase):
    def setUp(self):
        self.scope = Scope("ou_test", "oc_test", "p2p", "edge", "watch")
        self.binding = dict(
            app_id="cli_example", tenant_key="tenant_test", max_age_ms=60000,
            scope=self.scope,
        )
        self.actions = frozenset({
            ("添加电脑", ""),
            ("刷新状态", ""),
            ("选择设备", "pc-0123abcd"),
            ("立即检查", "pc-0123abcd"),
            ("移除电脑", "pc-0123abcd"),
        })
        self.payload = {
            "schema": "2.0",
            "header": {
                "event_id": "ev_device_1",
                "event_type": "card.action.trigger",
                "app_id": "cli_example",
                "tenant_key": "tenant_test",
                "create_time": "1000",
            },
            "event": {
                "operator": {
                    "open_id": "ou_test",
                    "tenant_key": "tenant_test",
                },
                "context": {
                    "open_chat_id": "oc_test",
                    "open_message_id": "om_device",
                },
                "action": {
                    "tag": "button",
                    "value": {
                        "version": DEVICE_VERSION,
                        "code": "fixture_device_code",
                        "revision": 3,
                        "command": "立即检查",
                        "device": "pc-0123abcd",
                    },
                },
            },
        }

    def _validate(self, payload=None, **overrides):
        binding = {**self.binding, **overrides.pop("binding", {})}
        args = dict(
            now_ms=1100, message_id="om_device",
            code="fixture_device_code", revision=3,
            allowed_actions=self.actions,
        )
        args.update(overrides)
        binding.update({
            key: args.pop(key) for key in ("max_age_ms",)
            if key in args
        })
        return private_device_control(payload or self.payload, **args, **binding)

    def test_callback_returns_exact_bound_action(self):
        result = self._validate()
        self.assertEqual(
            result,
            DeviceCallback(
                message_id="om_device",
                event_id="ev_device_1",
                created_ms=1000,
                command="立即检查",
                device_id="pc-0123abcd",
                code="fixture_device_code",
                revision=3,
            ),
        )

        base_ms = 1_700_000_000_000
        micros = copy.deepcopy(self.payload)
        micros["header"]["create_time"] = str(base_ms * 1000)
        self.assertEqual(
            self._validate(micros, now_ms=base_ms + 500).created_ms,
            base_ms,
        )

        global_action = copy.deepcopy(self.payload)
        global_action["event"]["action"]["value"].update(
            command="添加电脑", device="")
        self.assertEqual(self._validate(global_action).command, "添加电脑")

        direct_action = copy.deepcopy(self.payload)
        direct_action["event"]["action"]["value"].update(
            device="win-0123abcd"
        )
        self.assertEqual(
            self._validate(
                direct_action,
                allowed_actions=frozenset({
                    ("立即检查", "win-0123abcd"),
                }),
            ).device_id,
            "win-0123abcd",
        )

    def test_callback_rejects_invalid_or_stale_values(self):
        mutations = (
            lambda d: d.update(schema="1.0"),
            lambda d: d["header"].update(event_type="im.message.receive_v1"),
            lambda d: d["header"].update(event_id=""),
            lambda d: d["header"].update(create_time="70000"),
            lambda d: d["header"].update(create_time="1500"),
            lambda d: d["event"]["context"].update(open_message_id="om_other"),
            lambda d: d["event"]["action"].update(tag="url"),
            lambda d: d["event"]["action"]["value"].update(command="删除设备"),
            lambda d: d["event"]["action"]["value"].update(version="history-v1"),
            lambda d: d["event"]["action"]["value"].update(code="other"),
            lambda d: d["event"]["action"]["value"].update(revision=2),
            lambda d: d["event"]["action"]["value"].update(revision="3"),
            lambda d: d["event"]["action"]["value"].update(device="pc-ffffffff"),
            lambda d: d["event"]["action"]["value"].update(device=""),
            lambda d: d["event"]["action"]["value"].update(extra=1),
            lambda d: d["event"]["action"]["value"].pop("device"),
        )
        for mutate in mutations:
            data = copy.deepcopy(self.payload)
            mutate(data)
            with self.subTest(data=data), self.assertRaises(ValueError):
                self._validate(data)

    def test_callback_rejects_global_action_with_device_and_device_without_id(self):
        for command, device in (("刷新状态", "pc-0123abcd"),
                                ("立即检查", "")):
            data = copy.deepcopy(self.payload)
            data["event"]["action"]["value"].update(
                command=command, device=device)
            with self.subTest(command=command, device=device), \
                    self.assertRaises(ValueError):
                self._validate(data, allowed_actions=frozenset({
                    ("刷新状态", ""),
                    ("立即检查", "pc-0123abcd"),
                }))

    def test_callback_rejects_other_actor_chat_tenant_or_app(self):
        for path, value in (
            ("header", {"app_id": "cli_other"}),
            ("header", {"tenant_key": "other"}),
            ("event.operator", {"tenant_key": "other"}),
            ("event.operator", {"open_id": "ou_other"}),
            ("event.context", {"open_chat_id": "oc_other"}),
        ):
            data = copy.deepcopy(self.payload)
            target = data
            for key in path.split("."):
                target = target[key]
            target.update(value)
            with self.subTest(path=path, value=value), \
                    self.assertRaises(PermissionError):
                self._validate(data)

        group_scope = Scope("ou_test", "oc_test", "group", "edge", "watch")
        with self.assertRaises(PermissionError):
            self._validate(binding={"scope": group_scope})

    def test_callback_rejects_bad_configuration_and_allowed_actions(self):
        for overrides in (
            {"now_ms": -1},
            {"max_age_ms": 0},
            {"revision": -1},
            {"revision": True},
            {"message_id": ""},
            {"code": "bad code"},
            {"allowed_actions": frozenset()},
            {"allowed_actions": "立即检查"},
            {"allowed_actions": frozenset({("未知动作", "")})},
            {"allowed_actions": frozenset({("刷新状态", "pc-0123abcd")})},
            {"allowed_actions": frozenset({("立即检查", "bad")})},
        ):
            with self.subTest(overrides=overrides), \
                    self.assertRaises(ValueError):
                self._validate(**overrides)

    def test_old_page_or_removed_device_action_is_rejected(self):
        old_page = frozenset({
            ("添加电脑", ""),
            ("刷新状态", ""),
            ("选择设备", "pc-9999aaaa"),
            ("下一页", ""),
        })
        data = copy.deepcopy(self.payload)
        data["event"]["action"]["value"].update(
            command="立即检查", device="pc-9999aaaa")
        with self.assertRaises(ValueError):
            self._validate(data, allowed_actions=old_page)

        removed = copy.deepcopy(self.payload)
        removed["event"]["action"]["value"].update(
            command="移除电脑", device="pc-0123abcd")
        with self.assertRaises(ValueError):
            self._validate(removed, allowed_actions=frozenset({
                ("添加电脑", ""),
                ("刷新状态", ""),
            }))


if __name__ == "__main__":
    unittest.main()
