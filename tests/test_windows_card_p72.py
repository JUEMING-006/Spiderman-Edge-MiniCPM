"""Offline P7.2 Windows direct-card UI tests.

All rows and card bindings are synthetic. These tests never read local
configuration, probe a computer, access the network or send a message.
"""

import unittest

from spiderman.notifications.device_card import (
    DEVICE_VERSION,
    DeviceRow,
    DeviceView,
    device_allowed_actions,
    device_card,
)


READINGS = (
    "电脑读数",
    "CPU 12.5%",
    "内存 50.0%",
    "系统盘 40.0%",
    "启动 2027-01-01 08:00",
)


def _text_nodes(value):
    if isinstance(value, dict):
        if value.get("tag") in ("plain_text", "lark_md"):
            yield value
        for child in value.values():
            yield from _text_nodes(child)
    elif isinstance(value, list):
        for child in value:
            yield from _text_nodes(child)


def _text(card):
    return "\n".join(node["content"] for node in _text_nodes(card))


def _buttons(card):
    return [
        button
        for element in card["elements"]
        if element.get("tag") == "action"
        for button in element["actions"]
    ]


def _field_blocks(card):
    return [
        element
        for element in card["elements"]
        if element.get("fields")
    ]


def _field_texts(card):
    return [
        [field["text"]["content"] for field in block["fields"]]
        for block in _field_blocks(card)
    ]


def _note_blocks(card):
    return [
        "\n".join(
            node["content"]
            for node in element.get("elements", [])
            if node.get("tag") == "plain_text"
        )
        for element in card["elements"]
        if element.get("tag") == "note"
    ]


def _action_blocks(card):
    return [
        element
        for element in card["elements"]
        if element.get("tag") == "action"
    ]


def _direct_row(device_id="win-0123abcd", label="工作室主机", **overrides):
    values = dict(
        device_id=device_id,
        label=label,
        status="direct",
        last_check_ms=1766672990000,
        finding="clean",
        readings=READINGS,
        fresh=True,
        direct=True,
    )
    values.update(overrides)
    return DeviceRow(**values)


class WindowsDirectCardP72Tests(unittest.TestCase):
    def assert_bound_buttons(self, view, card, code, revision):
        buttons = _buttons(card)
        actions = frozenset(
            (button["value"]["command"], button["value"]["device"])
            for button in buttons
        )
        self.assertEqual(device_allowed_actions(view), actions)
        for button in buttons:
            self.assertEqual(
                set(button["value"]),
                {"version", "code", "revision", "command", "device"},
            )
            self.assertEqual(button["value"]["version"], DEVICE_VERSION)
            self.assertEqual(button["value"]["code"], code)
            self.assertEqual(button["value"]["revision"], revision)
        return actions

    def assert_safe_text(self, card):
        self.assertEqual(card["config"]["enable_forward"], False)
        self.assertEqual(card["header"]["title"]["tag"], "plain_text")
        for node in _text_nodes(card):
            if node["tag"] == "lark_md":
                self.assertEqual(node["content"], "**检查状态**")

    def assert_no_identifiers(self, card, *device_ids):
        text = _text(card)
        for device_id in device_ids:
            self.assertNotIn(device_id, text)
            self.assertNotIn("#" + device_id[-4:], text)
        for forbidden in (
            "直查",
            "Connect.cmd",
            "电脑代理",
            "旧版添加",
            "刷新只看缓存",
            "北京时间",
            "WinRM",
        ):
            self.assertNotIn(forbidden, text)

    def assert_compact_lines(self, card, limit=60):
        for node in _text_nodes(card):
            for line in node["content"].splitlines():
                self.assertLessEqual(len(line), limit, line)

    def test_direct_list_shows_friendly_name_and_keeps_bound_actions(self):
        row = _direct_row()
        view = DeviceView.list_view((row,), updated_ms=1766673080000)
        card = device_card(view, code="card_code_1", revision=4)

        self.assertEqual(
            card["config"],
            {"update_multi": True, "enable_forward": False},
        )
        self.assertEqual(card["header"]["template"], "blue")
        self.assertTrue(
            all(node["tag"] == "plain_text" for node in _text_nodes(card))
        )
        self.assertEqual(_field_blocks(card), [])

        text = _text(card)
        self.assertIn("1 台电脑", text)
        self.assertNotIn("台需关注", text)
        self.assertIn("工作室主机", text)
        self.assertIn("最近检查 ", text)
        self.assertIn(
            "CPU 12.5% · 内存 50.0% · 系统盘 40.0%",
            text,
        )
        self.assertNotIn("上次 · ", text)
        self.assertNotIn("启动 2027", text)
        self.assertNotIn("在线 ", text)
        self.assertNotIn("离线 ", text)
        self.assertNotIn("直查", text)
        self.assert_no_identifiers(card, row.device_id)

        notes = _note_blocks(card)
        self.assertEqual(notes, [])
        self.assertNotIn("更新于", text)
        self.assert_compact_lines(card)

        action_blocks = _action_blocks(card)
        self.assertGreaterEqual(len(action_blocks), 2)
        row_actions = action_blocks[0]
        self.assertEqual(row_actions["layout"], "trisection")
        self.assertEqual(
            [button["value"]["command"] for button in row_actions["actions"]],
            ["选择设备", "立即检查", "移除电脑"],
        )
        self.assertEqual(row_actions["actions"][1].get("type"), "primary")
        self.assertNotIn("type", row_actions["actions"][0])
        self.assertNotIn("type", row_actions["actions"][2])
        global_actions = action_blocks[-1]
        self.assertEqual(global_actions["layout"], "trisection")
        self.assertEqual(
            [
                button["value"]["command"]
                for button in global_actions["actions"]
            ],
            ["添加电脑", "刷新状态", "返回菜单"],
        )
        for button in global_actions["actions"]:
            self.assertNotIn("type", button)

        actions = self.assert_bound_buttons(
            view, card, "card_code_1", 4
        )
        self.assertEqual(
            actions,
            {
                ("选择设备", row.device_id),
                ("立即检查", row.device_id),
                ("移除电脑", row.device_id),
                ("添加电脑", ""),
                ("刷新状态", ""),
                ("返回菜单", ""),
            },
        )
        for forbidden in (
            ("智能分析", row.device_id),
            ("查看分析", row.device_id),
            ("开启提醒", row.device_id),
            ("关闭提醒", row.device_id),
        ):
            self.assertNotIn(forbidden, actions)
        for button in _buttons(card):
            if button["value"]["command"] == "立即检查":
                self.assertEqual(button.get("type"), "primary")
            else:
                self.assertNotIn("type", button)

    def test_expired_and_failed_cache_show_concise_status_and_previous_readings(self):
        cases = (
            (
                _direct_row(
                    device_id="win-1111aaaa",
                    label="过期电脑",
                    fresh=False,
                    expired=True,
                    note="上次结果已过期，请重新检查",
                ),
                ("上次检查已过期", "检查于 "),
            ),
            (
                _direct_row(
                    device_id="win-2222bbbb",
                    label="失败电脑",
                    fresh=False,
                    error="unreachable",
                ),
                (
                    "检查失败",
                    "无法连接电脑，结果未知",
                    "上次成功",
                ),
            ),
        )
        for row, expected in cases:
            with self.subTest(row=row.device_id):
                list_view = DeviceView.list_view((row,))
                list_card = device_card(
                    list_view, code="card_code_2", revision=5
                )
                list_text = _text(list_card)
                self.assertEqual(list_card["header"]["template"], "orange")
                self.assertEqual(_field_blocks(list_card), [])
                self.assertIn("1 台电脑 · 1 台需关注", list_text)
                self.assertIn(row.label, list_text)
                self.assertIn(
                    "CPU 12.5% · 内存 50.0% · 系统盘 40.0%",
                    list_text,
                )
                self.assertNotIn("上次 · ", list_text)
                self.assertNotIn("最近检查成功", list_text)
                for value in expected:
                    self.assertIn(value, list_text)
                self.assert_no_identifiers(list_card, row.device_id)
                self.assert_safe_text(list_card)
                self.assert_compact_lines(list_card)

                detail_view = DeviceView.detail_view(row)
                detail_card = device_card(
                    detail_view, code="card_code_2", revision=6
                )
                detail_text = _text(detail_card)
                self.assertEqual(detail_card["header"]["template"], "orange")
                self.assertEqual(
                    detail_card["header"]["title"]["content"], row.label
                )
                self.assertIn("上次读数", detail_text)
                self.assertNotIn("直查只读指标", detail_text)
                self.assertNotIn("上次数据", detail_text)
                self.assertEqual(
                    _field_texts(detail_card),
                    [[
                        "CPU 12.5%",
                        "内存 50.0%",
                        "系统盘 40.0%",
                        "启动 2027-01-01 08:00",
                    ]],
                )
                self.assertNotIn("最近检查成功", detail_text)
                for value in expected:
                    self.assertIn(value, detail_text)
                if row.error:
                    self.assertIn(
                        "连接失败可点「检查」重试",
                        detail_text,
                    )
                else:
                    self.assertNotIn("上次结果已过期", detail_text)
                self.assert_no_identifiers(detail_card, row.device_id)
                self.assert_safe_text(detail_card)
                self.assert_compact_lines(detail_card)

                self.assertEqual(
                    device_allowed_actions(detail_view),
                    {
                        ("立即检查", row.device_id),
                        ("刷新状态", ""),
                        ("返回列表", ""),
                        ("移除电脑", row.device_id),
                    },
                )

    def test_missing_metrics_are_unknown_and_never_fabricated(self):
        partial = _direct_row(
            device_id="win-3333cccc",
            label="部分缺失",
            finding="unknown",
            readings=(
                "电脑读数",
                "CPU 10.0%",
                "内存 未知",
                "系统盘 未知",
                "启动 未知",
            ),
        )
        list_card = device_card(
            DeviceView.list_view((partial,)),
            code="card_code_3",
            revision=7,
        )
        list_text = _text(list_card)
        self.assertEqual(list_card["header"]["template"], "orange")
        self.assertEqual(_field_blocks(list_card), [])
        self.assertIn("1 台电脑 · 1 台需关注", list_text)
        self.assertIn(
            "CPU 10.0% · 内存 未知 · 系统盘 未知",
            list_text,
        )
        self.assertIn("部分指标未获取，待核实", list_text)
        self.assertNotIn("内存 0", list_text)
        self.assertNotIn("系统盘 0", list_text)
        self.assertNotIn("上次 · ", list_text)
        self.assert_no_identifiers(list_card, partial.device_id)
        self.assert_safe_text(list_card)
        self.assert_compact_lines(list_card)

        detail_card = device_card(
            DeviceView.detail_view(partial),
            code="card_code_3",
            revision=8,
        )
        detail_text = _text(detail_card)
        self.assertEqual(detail_card["header"]["template"], "orange")
        self.assertEqual(
            detail_card["header"]["title"]["content"], partial.label
        )
        self.assertEqual(
            _field_texts(detail_card),
            [[
                "CPU 10.0%",
                "内存 未知",
                "系统盘 未知",
                "启动 未知",
            ]],
        )
        for value in (
            "电脑读数",
            "CPU 10.0%",
            "内存 未知",
            "系统盘 未知",
            "启动 未知",
            "部分指标未获取，待核实",
        ):
            self.assertIn(value, detail_text)
        self.assertNotIn("内存 0", detail_text)
        self.assertNotIn("系统盘 0", detail_text)
        self.assert_no_identifiers(detail_card, partial.device_id)
        self.assert_safe_text(detail_card)
        self.assert_compact_lines(detail_card)

        never = _direct_row(
            device_id="win-4444dddd",
            label="新电脑",
            last_check_ms=0,
            finding="never",
            readings=(),
            fresh=False,
        )
        never_list_card = device_card(
            DeviceView.list_view((never,)),
            code="card_code_3",
            revision=9,
        )
        self.assertEqual(never_list_card["header"]["template"], "blue")
        never_list = _text(never_list_card)
        self.assertEqual(_field_blocks(never_list_card), [])
        self.assertIn("尚未检查", never_list)
        self.assertNotIn("CPU ", never_list)
        self.assertNotIn("%", never_list)
        self.assertEqual(_note_blocks(never_list_card), [])
        self.assert_no_identifiers(never_list_card, never.device_id)
        self.assert_safe_text(never_list_card)
        self.assert_compact_lines(never_list_card)

        never_detail_card = device_card(
            DeviceView.detail_view(never),
            code="card_code_3",
            revision=10,
        )
        self.assertEqual(never_detail_card["header"]["template"], "blue")
        self.assertEqual(
            never_detail_card["header"]["title"]["content"], never.label
        )
        never_detail = _text(never_detail_card)
        self.assertIn("尚未检查", never_detail)
        self.assertIn("点「检查」获取电脑读数", never_detail)
        self.assertEqual(_field_blocks(never_detail_card), [])
        self.assertNotIn("直查只读指标", never_detail)
        self.assertNotIn("暂无缓存指标", never_detail)
        self.assert_no_identifiers(never_detail_card, never.device_id)
        self.assert_safe_text(never_detail_card)
        self.assert_compact_lines(never_detail_card)

    def test_empty_state_is_short_and_keeps_global_actions(self):
        empty_view = DeviceView.list_view(())
        empty_card = device_card(
            empty_view, code="card_code_4", revision=11
        )
        empty_text = _text(empty_card)
        for value in (
            "还没有电脑",
            "完成授权后，这里会显示电脑状态。",
        ):
            self.assertIn(value, empty_text)
        for forbidden in (
            "直查",
            "Connect.cmd",
            "电脑代理",
            "旧版",
            "刷新只看缓存",
            "只向绑定私聊",
            "安全说明",
        ):
            self.assertNotIn(forbidden, empty_text)
        empty_actions = self.assert_bound_buttons(
            empty_view, empty_card, "card_code_4", 11
        )
        self.assertEqual(empty_card["header"]["template"], "blue")
        self.assertEqual(_field_blocks(empty_card), [])
        self.assertEqual(_note_blocks(empty_card), [])
        self.assertEqual(
            empty_actions,
            {
                ("添加电脑", ""),
                ("刷新状态", ""),
                ("返回菜单", ""),
            },
        )
        self.assert_safe_text(empty_card)
        self.assert_compact_lines(empty_card)

    def test_mixed_list_hides_identifiers_and_names_raw_devices_simply(self):
        legacy = DeviceRow(
            "pc-0000aaaa",
            "电脑 1",
            status="offline",
            last_heartbeat_ms=1766673000000,
            last_check_ms=1766672990000,
            finding="events",
            finding_count=2,
        )
        direct = _direct_row(
            device_id="win-0000bbbb",
            label="工作室主机",
        )
        view = DeviceView.list_view((legacy, direct))
        card = device_card(view, code="card_code_5", revision=13)
        text = _text(card)
        self.assertIn("2 台电脑 · 1 台需关注", text)
        self.assertIn("电脑 1", text)
        self.assertIn("工作室主机", text)
        self.assertIn("离线", text)
        self.assertIn("上次检查：2 项待核实", text)
        self.assertIn(
            "CPU 12.5% · 内存 50.0% · 系统盘 40.0%",
            text,
        )
        for forbidden in (
            "ABCDEF0123",
            "#aaaa",
            "#bbbb",
            "pc-0000aaaa",
            "win-0000bbbb",
            "在线 1 台",
            "离线 1 台",
            "直查 1 台",
            "Connect.cmd",
            "旧版添加",
        ):
            self.assertNotIn(forbidden, text)
        self.assertEqual(_field_blocks(card), [])
        self.assertEqual(_note_blocks(card), [])
        self.assertEqual(card["header"]["template"], "orange")
        self.assert_safe_text(card)
        self.assert_compact_lines(card)

        actions = self.assert_bound_buttons(
            view, card, "card_code_5", 13
        )
        self.assertIn(("添加电脑", ""), actions)
        self.assertNotIn(("立即检查", legacy.device_id), actions)
        self.assertIn(("立即检查", direct.device_id), actions)
        self.assertIn(("移除电脑", legacy.device_id), actions)
        self.assertIn(("移除电脑", direct.device_id), actions)

    def test_card_uses_controller_labels_without_guessing_or_renaming(self):
        for label in (
            "win-0123abcd",
            "pc-12345678",
            "#abcd",
            "Windows USB",
            "电脑-ABCDEF0123",
            "电脑 1（工作室）",
        ):
            with self.subTest(label=label):
                row = _direct_row(
                    device_id="win-00000001",
                    label=f"  {label}\n",
                )
                view = DeviceView.list_view((row,))
                card = device_card(
                    view,
                    code="card_code_5",
                    revision=15,
                )
                text = _text(card)
                self.assertIn(label, text)
                self.assert_no_identifiers(card, row.device_id)
                self.assert_safe_text(card)

                detail = device_card(
                    DeviceView.detail_view(row),
                    code="card_code_5",
                    revision=16,
                )
                self.assertEqual(detail["header"]["title"]["content"], label)
                self.assertIn(label, _text(detail))
                self.assert_no_identifiers(detail, row.device_id)
                self.assert_safe_text(detail)

                confirm = device_card(
                    DeviceView.confirm_view(row),
                    code="card_code_5",
                    revision=17,
                )
                self.assertIn(f"确认移除 {label}？", _text(confirm))
                self.assert_no_identifiers(confirm, row.device_id)
                self.assert_safe_text(confirm)

        first = _direct_row(device_id="win-00000011", label="同名电脑")
        second = _direct_row(device_id="win-00000022", label="同名电脑")
        duplicate_text = _text(device_card(
            DeviceView.list_view((first, second)),
            code="card_code_5",
            revision=18,
        ))
        self.assertEqual(duplicate_text.count("同名电脑"), 2)
        self.assertNotIn("同名电脑 2", duplicate_text)

    def test_controller_label_is_shared_across_all_device_pages(self):
        label = "工作室电脑（2）"
        row = DeviceRow(
            "pc-0000aaaa",
            label,
            status="online",
            last_heartbeat_ms=1766673000000,
            last_check_ms=1766672990000,
            finding="clean",
            readings=(
                "资源与网络",
                "CPU 20.0%",
                "内存 50.0%",
                "系统盘 60.0%",
                "网关 可达",
            ),
            level="未见规则异常",
            fresh=True,
            explanation="分析摘要\n可能原因 · 测试",
        )
        list_card = device_card(
            DeviceView.list_view((row,)),
            code="card_code_5",
            revision=19,
        )
        detail_card = device_card(
            DeviceView.detail_view(row),
            code="card_code_5",
            revision=20,
        )
        analysis_card = device_card(
            DeviceView("analysis", selected=row),
            code="card_code_5",
            revision=21,
        )
        confirm_card = device_card(
            DeviceView.confirm_view(row),
            code="card_code_5",
            revision=22,
        )
        self.assertIn(label, _text(list_card))
        self.assertEqual(
            detail_card["header"]["title"]["content"], label
        )
        self.assertIn(f"{label} · ", _text(analysis_card))
        self.assertIn(f"确认移除 {label}？", _text(confirm_card))

    def test_attempt_timestamp_is_not_part_of_device_row(self):
        with self.assertRaises(TypeError):
            _direct_row(attempt_ms=1766672990000)

    def test_direct_detail_uses_friendly_title_clean_caption_and_button_hierarchy(self):
        row = _direct_row()
        detail_view = DeviceView.detail_view(row)
        card = device_card(detail_view, code="card_code_6", revision=14)

        self.assertEqual(card["header"]["template"], "blue")
        self.assertEqual(card["header"]["title"]["content"], "工作室主机")
        elements = card["elements"]
        self.assertEqual(
            elements[0],
            {
                "tag": "div",
                "text": {"tag": "lark_md", "content": "**检查状态**"},
            },
        )
        status = elements[1]["text"]
        self.assertEqual(status["tag"], "plain_text")
        self.assertIn("最近检查成功", status["content"])
        self.assertIn("检查于 ", status["content"])
        self.assertEqual(elements[2], {"tag": "hr"})
        self.assertEqual(elements[3]["tag"], "div")
        self.assertTrue(elements[3].get("fields"))

        blocks = _field_blocks(card)
        self.assertEqual(len(blocks), 1)
        self.assertEqual(
            blocks[0]["text"],
            {"tag": "plain_text", "content": "电脑读数"},
        )
        self.assertEqual(
            _field_texts(card),
            [[
                "CPU 12.5%",
                "内存 50.0%",
                "系统盘 40.0%",
                "启动 2027-01-01 08:00",
            ]],
        )
        self.assertEqual(len(blocks[0]["fields"]), 4)
        self.assertTrue(all(field["is_short"] for field in blocks[0]["fields"]))
        self.assertTrue(
            all(
                field["text"]["tag"] == "plain_text"
                for field in blocks[0]["fields"]
            )
        )
        self.assertEqual(
            [
                node["content"]
                for node in _text_nodes(card)
                if node["tag"] == "lark_md"
            ],
            ["**检查状态**"],
        )
        self.assert_no_identifiers(card, row.device_id)
        self.assert_safe_text(card)
        self.assert_compact_lines(card)

        action_blocks = _action_blocks(card)
        self.assertEqual(len(action_blocks), 2)
        primary_group, other_group = action_blocks
        self.assertEqual(
            [
                button["value"]["command"]
                for button in primary_group["actions"]
            ],
            ["立即检查"],
        )
        self.assertEqual(
            primary_group["actions"][0].get("type"),
            "primary",
        )
        self.assertNotIn("layout", primary_group)
        self.assertEqual(other_group["layout"], "trisection")
        self.assertEqual(
            [
                button["value"]["command"]
                for button in other_group["actions"]
            ],
            ["刷新状态", "返回列表", "移除电脑"],
        )
        for button in other_group["actions"]:
            self.assertNotIn("type", button)

        self.assertEqual(elements[-1], other_group)
        actions = self.assert_bound_buttons(
            detail_view, card, "card_code_6", 14
        )
        self.assertEqual(
            actions,
            {
                ("立即检查", row.device_id),
                ("刷新状态", ""),
                ("返回列表", ""),
                ("移除电脑", row.device_id),
            },
        )
        for button in _buttons(card):
            if button["value"]["command"] == "立即检查":
                self.assertEqual(button.get("type"), "primary")
            else:
                self.assertNotIn("type", button)

        confirm_view = DeviceView.confirm_view(row)
        confirm_card = device_card(
            confirm_view, code="card_code_6", revision=15
        )
        self.assertEqual(confirm_card["header"]["template"], "red")
        self.assertEqual(
            confirm_card["header"]["title"]["content"], "确认移除电脑"
        )
        confirm_text = _text(confirm_card)
        self.assertIn("确认移除 工作室主机？", confirm_text)
        self.assertIn("需要重新授权", confirm_text)
        self.assertIn("电脑端授权需另行撤销", confirm_text)
        for forbidden in ("WinRM", "Connect.cmd", "证书", "防火墙", "远程命令"):
            self.assertNotIn(forbidden, confirm_text)
        self.assert_no_identifiers(confirm_card, row.device_id)
        self.assertEqual(
            self.assert_bound_buttons(
                confirm_view, confirm_card, "card_code_6", 15
            ),
            {
                ("确认移除", row.device_id),
                ("取消移除", row.device_id),
            },
        )
        confirm_buttons = {
            button["value"]["command"]: button
            for button in _buttons(confirm_card)
        }
        self.assertEqual(confirm_buttons["确认移除"].get("type"), "danger")
        self.assertNotIn("type", confirm_buttons["取消移除"])

    def test_legacy_detail_pairing_and_confirm_remove_are_concise(self):
        legacy = DeviceRow(
            "pc-1234abcd",
            "剪辑电脑",
            status="online",
            last_heartbeat_ms=1766673000000,
            last_check_ms=1766672990000,
            finding="clean",
            readings=(
                "资源与网络",
                "CPU 20.0%",
                "内存 50.0%",
                "系统盘 60.0%",
                "网关 可达\nTCP 连接 3",
            ),
            level="未见规则异常",
            fresh=True,
        )
        detail_view = DeviceView.detail_view(legacy)
        detail_card = device_card(
            detail_view, code="card_code_7", revision=16
        )
        detail_text = _text(detail_card)
        self.assertEqual(
            detail_card["header"]["title"]["content"], "剪辑电脑"
        )
        for value in (
            "未见规则异常",
            "检查于 ",
            "资源与网络",
            "CPU 20.0%",
            "最近在线 ",
        ):
            self.assertIn(value, detail_text)
        for forbidden in (
            legacy.device_id,
            "#abcd",
            "心跳",
            "北京时间",
            "Connect.cmd",
            "电脑代理",
            "旧版",
            "刷新只看缓存",
        ):
            self.assertNotIn(forbidden, detail_text)
        self.assert_safe_text(detail_card)
        self.assert_compact_lines(detail_card)
        self.assert_bound_buttons(
            detail_view, detail_card, "card_code_7", 16
        )

        missing = DeviceRow(
            "pc-1234abcd",
            "信息不完整的电脑",
            status="online",
            last_check_ms=1766672990000,
            finding="unknown",
            readings=("信息不完整，请重新检查",),
            level="信息不足",
            advice="确认电脑在线后重新检查。",
        )
        missing_text = _text(device_card(
            DeviceView.detail_view(missing),
            code="card_code_7",
            revision=16,
        ))
        self.assertIn("信息不完整，请重新检查", missing_text)
        self.assertIn("确认电脑在线后重新检查。", missing_text)

        candidate = "电脑-ABCDEF0123"
        for view, expected, shows_candidate in (
            (
                DeviceView.pairing_view(
                    1766673500000, candidate=candidate
                ),
                ("新电脑请求接入", "核对电脑窗口的名称"),
                True,
            ),
            (
                DeviceView.pairing_view(
                    1766673500000, candidate=candidate, approved=True
                ),
                ("新电脑已允许", "等待电脑完成连接"),
                True,
            ),
            (
                DeviceView.pairing_view(1766673500000),
                ("等待电脑连接", "请在电脑上完成接入授权"),
                False,
            ),
        ):
            with self.subTest(view=view):
                pairing_card = device_card(
                    view, code="card_code_7", revision=17
                )
                pairing_text = _text(pairing_card)
                for value in expected:
                    self.assertIn(value, pairing_text)
                if shows_candidate:
                    self.assertIn(
                        {"tag": "plain_text", "content": candidate},
                        list(_text_nodes(pairing_card)),
                    )
                    self.assertIn(candidate, pairing_text)
                else:
                    self.assertNotIn(candidate, pairing_text)
                self.assertNotIn("Connect.cmd", pairing_text)
                self.assertNotIn("脚本", pairing_text)
                self.assertNotIn("旧版", pairing_text)
                self.assert_safe_text(pairing_card)
                self.assert_compact_lines(pairing_card)
                self.assert_bound_buttons(
                    view, pairing_card, "card_code_7", 17
                )
        self.assertNotIn(candidate, detail_text)
        self.assertNotIn(candidate, missing_text)

        confirm_view = DeviceView.confirm_view(legacy)
        confirm_card = device_card(
            confirm_view, code="card_code_7", revision=18
        )
        confirm_text = _text(confirm_card)
        self.assertEqual(
            confirm_card["header"]["title"]["content"], "确认移除电脑"
        )
        self.assertIn("确认移除 剪辑电脑？", confirm_text)
        self.assertIn("设备令牌立即失效", confirm_text)
        self.assertIn("需要重新配对", confirm_text)
        for forbidden in (
            legacy.device_id,
            "#abcd",
            "摄像头",
            "防火墙",
            "设备命令",
        ):
            self.assertNotIn(forbidden, confirm_text)
        self.assert_safe_text(confirm_card)
        self.assertEqual(
            self.assert_bound_buttons(
                confirm_view, confirm_card, "card_code_7", 18
            ),
            {
                ("确认移除", legacy.device_id),
                ("取消移除", legacy.device_id),
            },
        )
        confirm_buttons = {
            button["value"]["command"]: button
            for button in _buttons(confirm_card)
        }
        self.assertEqual(confirm_buttons["确认移除"].get("type"), "danger")
        self.assertNotIn("type", confirm_buttons["取消移除"])
        self.assertNotIn(candidate, confirm_text)

    def test_attention_summary_counts_devices_without_technical_statistics(self):
        fresh = _direct_row(
            device_id="win-5555eeee",
            label="电脑甲",
        )
        expired = _direct_row(
            device_id="win-6666ffff",
            label="电脑乙",
            fresh=False,
            expired=True,
        )
        card = device_card(
            DeviceView.list_view((fresh, expired)),
            code="card_code_8",
            revision=19,
        )
        text = _text(card)
        self.assertIn("2 台电脑 · 1 台需关注", text)
        for forbidden in ("在线 ", "离线 ", "直查 ", "台需关注 2"):
            self.assertNotIn(forbidden, text)
        self.assertEqual(card["header"]["template"], "orange")
        self.assert_no_identifiers(card, fresh.device_id, expired.device_id)
        self.assert_safe_text(card)

    def test_pagination_summary_color_and_page_note_use_the_same_scope(self):
        rows = tuple(
            _direct_row(
                device_id=f"win-0000000{index}",
                label=f"电脑 {index}",
            )
            for index in range(1, 7)
        )
        rows = rows[:-1] + (
            _direct_row(
                device_id="win-00000006",
                label="电脑 6",
                fresh=False,
                expired=True,
            ),
        )
        for page in (0, 1):
            with self.subTest(page=page):
                card = device_card(
                    DeviceView.list_view(
                        rows,
                        page=page,
                        updated_ms=1766673080000,
                    ),
                    code="card_code_8",
                    revision=23,
                )
                text = _text(card)
                self.assertEqual(card["header"]["template"], "orange")
                self.assertIn("6 台电脑 · 1 台需关注", text)
                self.assertIn(f"第 {page + 1}/2 页", text)
                self.assertNotIn("更新于", text)
                self.assertEqual(
                    _note_blocks(card),
                    [f"第 {page + 1}/2 页"],
                )

        single = device_card(
            DeviceView.list_view(
                rows[:-1],
                updated_ms=1766673080000,
            ),
            code="card_code_8",
            revision=24,
        )
        self.assertEqual(single["header"]["template"], "blue")
        self.assertEqual(_note_blocks(single), [])
        self.assertNotIn("更新于", _text(single))

    def test_failure_and_expiry_keep_historical_markers_clear(self):
        row = _direct_row(
            device_id="win-7777dddd",
            label="历史失败",
            fresh=False,
            expired=True,
            error="denied",
        )
        list_text = _text(device_card(
            DeviceView.list_view((row,)),
            code="card_code_8",
            revision=25,
        ))
        detail_text = _text(device_card(
            DeviceView.detail_view(row),
            code="card_code_8",
            revision=26,
        ))
        for text in (list_text, detail_text):
            self.assertIn("检查失败：权限不足或未获授权", text)
            self.assertIn("上次成功 ", text)
            self.assertIn("已过期", text)
            self.assertNotIn("最近检查成功", text)
        self.assertIn("上次读数", detail_text)

    def test_user_controlled_text_stays_plain_and_long_notes_wrap(self):
        label = "**<at id=all>电脑**"
        note = "**请勿执行** <at id=all> " + "长说明" * 70
        readings = (
            "电脑读数",
            "CPU **<at id=all> 12%**",
            "内存 50%",
            "系统盘 40%",
            "启动 2027-01-01 08:00",
        )
        row = _direct_row(label=label, note=note, readings=readings)
        detail_card = device_card(
            DeviceView.detail_view(row),
            code="card_code_9",
            revision=20,
        )
        list_card = device_card(
            DeviceView.list_view((row,)),
            code="card_code_9",
            revision=21,
        )

        self.assertEqual(
            [
                node["content"]
                for node in _text_nodes(detail_card)
                if node["tag"] == "lark_md"
            ],
            ["**检查状态**"],
        )
        self.assertEqual(
            [
                node["content"]
                for node in _text_nodes(list_card)
                if node["tag"] == "lark_md"
            ],
            [],
        )
        self.assertEqual(_field_blocks(list_card), [])
        self.assertEqual(len(_field_blocks(detail_card)), 1)
        self.assertEqual(len(_field_blocks(detail_card)[0]["fields"]), 4)

        for card in (detail_card, list_card):
            self.assertFalse(card["config"]["enable_forward"])
            self.assertEqual(card["header"]["title"]["tag"], "plain_text")
            for node in _text_nodes(card):
                if node["tag"] == "lark_md":
                    self.assertEqual(node["content"], "**检查状态**")
                    self.assertNotIn("**<at", node["content"])
                    self.assertNotIn("<at id=all>", node["content"])
                    self.assertNotIn("长说明", node["content"])
            plain = "\n".join(
                node["content"]
                for node in _text_nodes(card)
                if node["tag"] == "plain_text"
            )
            self.assertIn("**<at id=all>电脑**", plain)
            self.assertIn("CPU **<at id=all> 12%**", plain)
            self.assert_safe_text(card)

        wrapped = [
            block
            for block in _note_blocks(detail_card)
            if "请勿执行" in block
        ]
        self.assertEqual(len(wrapped), 1)
        self.assertGreaterEqual(len(wrapped[0].splitlines()), 2)
        elements = detail_card["elements"]
        metric_index = next(
            index for index, element in enumerate(elements)
            if element.get("fields")
        )
        note_index = next(
            index for index, element in enumerate(elements)
            if element.get("tag") == "note"
            and "请勿执行" in element["elements"][0]["content"]
        )
        action_index = next(
            index for index, element in enumerate(elements)
            if element.get("tag") == "action"
        )
        self.assertLess(metric_index, note_index)
        self.assertLess(note_index, action_index)
        self.assert_compact_lines(detail_card)
        self.assert_compact_lines(list_card)


if __name__ == "__main__":
    unittest.main()
