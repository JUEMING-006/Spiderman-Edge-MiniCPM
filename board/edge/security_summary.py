"""Present bounded rule evidence, independently from any model suggestions."""
from datetime import datetime, timedelta, timezone

if __package__:
    from spiderman.security.agent import SecurityAgent
    from spiderman.security.explain import SecurityExplainer
else:
    from security_agent import SecurityAgent
    from security_explain import SecurityExplainer

RESOURCES = {"cpu_percent": "CPU", "memory_percent": "内存", "disk_percent": "磁盘"}
LABELS = {
    "collector_unavailable": "电脑状态采集不可用",
    "gateway_unreachable": "网关探测未全部成功",
    "gateway_unknown": "网关状态待核实",
    "interface_down": "未发现在线网卡",
    "service_unreachable": "配置服务不可达",
    "service_unknown": "服务状态待核实",
    "connection_burst": "模拟连接突增",
}
BJ = timezone(timedelta(hours=8))


def short_time(report):
    return datetime.fromtimestamp(report["checked_at_ms"]/1000, BJ).strftime("%H:%M:%S")


def percent(value):
    if type(value) in (float, int) and 0 <= value <= 100:
        return f"{value:.1f}%"
    return "未知"


def event_label(event):
    kind, evidence = event["event_type"], event["evidence"]
    if kind == "host_resource_high":
        resource = RESOURCES.get(str(evidence.get("metric")), "资源")
        return f"{resource} {percent(evidence.get('value'))} · 阈值 {percent(evidence.get('threshold'))}"
    if kind == "new_listening_port":
        count = evidence.get("count")
        if type(count) is not int or not 0 < count <= 65535:
            return "监听端口发生变化"
        text = f"较基线新增 {count} 个监听端口"
        local, other = evidence.get("local"), evidence.get("nonlocal")
        if (type(local) is int and type(other) is int and min(local, other) >= 0
                and local + other == count):
            text += f"\n仅本机 {local} 个 · 非回环 {other} 个"
        return text
    return LABELS.get(kind, "其他状态待核实")


def risks(report):
    """Group recurring findings by rule and metric, not fluctuating readings."""
    return {(e["event_type"], str(e["evidence"].get("metric", "")), e["severity"])
            for e in report["events"] if e["severity"] in ("warning", "critical")
            and e["source"] != "security-lab"}


def sections(report, previous):
    observation = SecurityAgent.observe_report({"task_id": "pc-status"}, report)
    metrics = report.get("metrics", {})
    lines = []
    if metrics:
        old = {}
        if previous and 0 < report["checked_at_ms"] - previous["checked_at_ms"] <= 86400000:
            old = previous.get("metrics", {})
        lines.append(f"与 {short_time(previous)} 相比" if old else "资源与网络")
        for key, label in RESOURCES.items():
            value, before = metrics.get(key), old.get(key)
            delta = ""
            if value is not None and before is not None:
                diff = round(value-before, 1)
                delta = f"\n{diff:+.1f} 个百分点" if diff else "\n持平"
            lines.append(f"{label}  {percent(value)}{delta}")
        gateway = {True: "可达", False: "探测异常", None: "未知"}[metrics.get("gateway")]
        count = metrics.get("connections")
        lines.append(f"网关  {gateway}\nTCP 连接 {count if count is not None else '未知'}")
    else:
        lines.append("旧版报告缺少资源快照，请重启 Connect.cmd 后检查")
    events = sorted(report["events"], key=lambda e: e["severity"] != "critical")
    if any(e["severity"] == "critical" for e in events):
        level = "高优先级"
    elif observation["finding"] == "present":
        level = "需关注"
    elif observation["finding"] == "uncertain":
        level = "信息不足"
    else:
        level = "未见规则异常"
    details = [event_label(e) for e in events[:5]]
    if len(events) > 5:
        details.append(f"另有 {len(events)-5} 项")
    if "baseline_missing" in report["limitations"]:
        details.append("缺少基线，无法比较监听端口")
    hints = []
    if any(e["event_type"] == "host_resource_high" for e in events):
        hints.append("在任务管理器查看高占用应用。")
    if any(e["event_type"] == "new_listening_port" for e in events):
        hints.append("核对新服务。非回环不代表公网可达。")
    if any(e["event_type"].startswith(("gateway", "interface", "service")) for e in events):
        hints.append("检查网络和服务，留意访问限制。")
    if not hints and level == "信息不足":
        hints.append("确认电脑代理运行后重新检查。")
    # One caption followed by four short cells, or a single legacy notice.
    return (tuple(lines), level, "\n".join(details), "\n".join(hints))


def explain(model, report):
    result = SecurityExplainer(model).explain(report)
    if not result["available"]:
        return "分析未完成，请核对 MAP 配置与网络。已保留本地结果，未自动重试。"
    parts = [result["summary"][:120]]
    for key, label in (("possible_causes", "可能原因"), ("checks", "建议核对"), ("uncertainty", "仍需确认")):
        if result[key]:
            parts.append(label + " · " + result[key][0][:84])
    return "\n".join(parts)
