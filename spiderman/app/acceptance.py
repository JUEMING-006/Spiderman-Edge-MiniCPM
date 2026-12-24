"""Offline lamp acceptance evidence. Never open field data unless explicitly selected."""
from pathlib import Path
from tempfile import TemporaryDirectory

from .lamp_report import summarize
from .review_report import summarize_reviews
from ..mocks.feishu_replay import replay_message
from ..mocks.lamp_faults import exercise_faults
from ..mocks.lamp_replay import rehearse


_LABELS = {"on": "灯亮", "off": "灯灭", "occluded": "遮挡"}
_FAULTS = {
    "stale_frame": ("旧图", "不凭缓存画面放行"),
    "wrong_source": ("来源不符", "不接受其他机位的画面"),
    "model_timeout": ("模型超时", "保留待核实"),
    "device_offline": ("设备离线", "不沿用上一次正常结论"),
    "duplicate_callback": ("重复回调", "重开数据库后不重复执行"),
}


def _review_trials():
    steps = [
        ("检查", "on", "awaiting_confirmation"),
        ("接手", None, "handling"),
        ("处理完成", None, "awaiting_verification"),
        ("复查", "occluded", "awaiting_verification"),
        ("复查", "off", "resolved"),
    ]
    with TemporaryDirectory() as tmp:
        db = Path(tmp) / "replay.sqlite"
        matched = 0
        for i in range(3):
            states = []
            for j, (command, lamp, _) in enumerate(steps):
                event = replay_message(db, command, case_id=f"trial-{i}", at_ms=1000 * (i + 1) + 100 * j, lamp=lamp)
                states.append(event["response"]["summary"]["state"])
            matched += states == [state for _, _, state in steps]
        reviews = summarize_reviews(db)
        return matched, reviews["synthetic"]["completed"]


def _timing(timing):
    if not timing["count"]:
        return "无计时样本"
    return f"{timing['min']}–{timing['max']} 毫秒（{timing['count']} 次）"


def _field_notes(reports, database):
    lines = ["## 现场记录", ""]
    if reports is None:
        lines.append("未提供现场检查记录。灯亮、灯灭、遮挡各 3 次独立采集仍待核对。")
    else:
        data = summarize(reports)
        samples = data["live"]["samples"]
        pairs = data["live"]["comparisons"]
        lines += [
            "以下统计仅采用标记为 live 的记录。需另核对现场来源、标注和授权。",
            "",
            "| 人工标注 | 尝试 | 有证据 | 符合预期 |",
            "| --- | ---: | ---: | ---: |",
        ]
        for key, label in _LABELS.items():
            row = samples["by_label"][key]
            lines.append(f"| {label} | {row['attempts']} | {row['with_evidence']} | {row['correct']} |")
        lines += [
            "",
            f"- 共 {samples['attempts']} 次独立尝试，未标注 {samples['unlabeled']} 次。"
            f"误报 {samples['false_alerts']} 次，漏报 {samples['missed_alerts']} 次，"
            f"遮挡误通过 {samples['occluded_passes']} 次，待核实 {samples['needs_review']} 次。",
            f"- 模型耗时 {_timing(samples['model_ms'])}，端到端耗时 {_timing(samples['total_ms'])}。",
            f"- 前后对照 {pairs['rounds']} 组，符合预期 {pairs['matched']} 组。对照单独计数。",
            f"- 全部输入中排除无效文件 {data['invalid']} 份、重复任务或证据 {data['duplicates']} 份。",
        ]
        if samples["outcomes"]:
            lines.append("- 独立检查结果分布为 " + "、".join(
                f"`{name}` {n} 次" for name, n in sorted(samples["outcomes"].items())) + "。")
    lines.append("")
    if database is None:
        lines.append("未提供现场工作流数据库。3 轮关灯复查和手机实收仍待核对。")
    else:
        reviews = summarize_reviews(database)
        live = reviews["live"]
        lines.append(f"现场待办 {live['cases']} 条，完成复核 {live['completed']} 轮。"
                     f"亮灯检查和最终复查的两条摘要均获平台接受 {live['platform_accepted']} 轮，"
                     f"均已登记手机实收 {live['phone_confirmed']} 轮。"
                     f"数据库另有模拟待办 {reviews['synthetic']['cases']} 条、排除记录 {reviews['excluded']} 条。")
    return lines


def acceptance_report(*, reports=None, database=None):
    """Return Markdown and an offline regression verdict, never a submission verdict."""
    trials = rehearse()
    samples = trials["synthetic"]["samples"]
    pairs = trials["synthetic"]["comparisons"]
    matched, completed = _review_trials()
    faults = exercise_faults()
    passed = (
        not trials["invalid"] and not trials["duplicates"]
        and samples["attempts"] == 9
        and all(samples["by_label"][key]["correct"] == 3 for key in _LABELS)
        and pairs["matched"] == pairs["rounds"] == 3 and matched == completed == 3
        and faults["passed"] and all(faults["cases"][key]["passed"] for key in _FAULTS)
    )
    lines = [
        "# Spiderman-Edge · 桌灯验收记录", "",
        "**离线回归" + ("通过" if passed else "未通过") + "**。本报告只覆盖指定桌灯。"
        "离线结果不能证明设备实拍、模型识别效果或手机送达。", "",
        "## 合成回放", "",
        "| 项目 | 符合预期 / 尝试 |", "| --- | ---: |",
    ]
    for key, label in _LABELS.items():
        row = samples["by_label"][key]
        lines.append(f"| {label} | {row['correct']} / {row['attempts']} |")
    lines += [
        f"| 电脑端关灯前后对照 | {pairs['matched']} / {pairs['rounds']} |",
        f"| 飞书指令顺序与状态变化 | {matched} / 3 |",
        f"| SQLite 中完整的复核记录 | {completed} / 3 |", "",
        "每轮模拟先发现亮灯，再接手并记录处理完成。首次复查模拟遮挡，待办保持打开，"
        "再次取证模拟灭灯才结案。相同的 3 轮分别核对状态变化和持久化记录。", "",
        "## 注入故障", "",
        "| 场景 | 检查内容 | 结果 |", "| --- | --- | --- |",
    ]
    for key, (name, expectation) in _FAULTS.items():
        verdict = "通过" if faults["cases"][key]["passed"] else "未通过"
        lines.append(f"| {name} | {expectation} | {verdict} |")
    lines += ["", *_field_notes(reports, database), "",
              "## 投稿前人工核对", "",
              "- [ ] 核实借期、机位与时钟、模型权限、费用和实际模型编号。",
              "- [ ] 用真实采集结果和实际失败次数补齐项目说明，区分电脑对照与手机复核。",
              "- [ ] 核实拍摄、图片外发、私聊回图和公开展示的授权，逐帧检查视频和音轨。",
              "- [ ] 检查项目链接和视频播放权限，对照问卷确认赛道、附件与授权项。", ""]
    return "\n".join(lines), passed
