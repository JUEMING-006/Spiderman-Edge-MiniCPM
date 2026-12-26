"""Deterministic security rules. Unknown data is never treated as healthy."""
from __future__ import annotations

from .contracts import SECURITY_VERSION, make_event, validate_report

DEFAULT_THRESHOLDS = {
    "cpu_percent": 90.0,
    "memory_percent": 90.0,
    "disk_percent": 90.0,
    "connection_burst": 20,
}


def _port_baseline(baseline):
    if baseline is None:
        return None
    if not isinstance(baseline, dict):
        return None
    ports = baseline.get("listening_ports")
    if not isinstance(ports, list):
        return None
    if any(type(port) is not int or not 1 <= port <= 65535 for port in ports):
        return None
    return set(ports)


def evaluate(snapshot: dict, baseline: dict | None = None, thresholds: dict | None = None) -> dict:
    """Evaluate one collected snapshot and return a report with bounded evidence."""
    if not isinstance(snapshot, dict):
        raise ValueError("snapshot must be an object")
    observed = snapshot.get("observed_at_ms")
    if type(observed) is not int or observed < 0:
        raise ValueError("snapshot time is invalid")
    limits = dict(DEFAULT_THRESHOLDS)
    if thresholds is not None:
        if not isinstance(thresholds, dict):
            raise ValueError("thresholds must be an object")
        for key, value in thresholds.items():
            if key not in limits or not isinstance(value, (int, float)) or isinstance(value, bool):
                raise ValueError("invalid security threshold")
            limits[key] = value

    events = []
    limitations = []
    host = snapshot.get("host") if isinstance(snapshot.get("host"), dict) else {
        "available": False, "reason": "missing_collector"}
    if not host.get("available"):
        events.append(make_event(
            observed_at_ms=observed, source="host", event_type="collector_unavailable",
            status="unknown", severity="warning", summary="电脑状态采集不可用",
            evidence={"collector": "host", "reason": str(host.get("reason", "unavailable"))[:80]},
        ))
    else:
        for metric in ("cpu_percent", "memory_percent", "disk_percent"):
            value = host.get(metric)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= limits[metric]:
                events.append(make_event(
                    observed_at_ms=observed, source="host", event_type="host_resource_high",
                    status="suspected", severity="warning", summary="电脑资源使用率超过阈值",
                    evidence={"metric": metric, "value": round(float(value), 2),
                              "threshold": float(limits[metric])},
                ))

    network = snapshot.get("network") if isinstance(snapshot.get("network"), dict) else {
        "available": False, "reason": "missing_collector"}
    baseline_ports = _port_baseline(baseline)
    if baseline is None or baseline_ports is None:
        limitations.append("baseline_missing")
    if not network.get("available"):
        events.append(make_event(
            observed_at_ms=observed, source="network", event_type="collector_unavailable",
            status="unknown", severity="warning", summary="网络状态采集不可用",
            evidence={"collector": "network", "reason": str(network.get("reason", "unavailable"))[:80]},
        ))
    else:
        total = network.get("interfaces_total")
        up = network.get("interfaces_up")
        if type(total) is int and total > 0 and up == 0:
            events.append(make_event(
                observed_at_ms=observed, source="network", event_type="interface_down",
                status="suspected", severity="warning", summary="未发现在线网络接口",
                evidence={"interfaces_up": 0, "interfaces_total": total},
            ))
        reachable = network.get("gateway_reachable")
        if reachable is False:
            evidence = {
                "failures": network.get("gateway_failures", 0),
                "attempts": network.get("gateway_attempts", 0),
            }
            events.append(make_event(
                observed_at_ms=observed, source="network", event_type="gateway_unreachable",
                status="suspected", severity="warning", summary="默认网关连续不可达",
                evidence=evidence,
                limitations=["ICMP 可能被网络策略阻止，结果仅表示当前无法确认连通性"],
            ))
            limitations.append("ICMP 可能被网络策略阻止")
        elif reachable is None:
            events.append(make_event(
                observed_at_ms=observed, source="network", event_type="gateway_unknown",
                status="unknown", severity="warning", summary="无法确认默认网关状态",
                evidence={"attempts": network.get("gateway_attempts", 0)},
            ))
        ports = network.get("listening_ports")
        if ports is None:
            events.append(make_event(
                observed_at_ms=observed, source="network", event_type="collector_unavailable",
                status="unknown", severity="warning", summary="监听端口状态不可用",
                evidence={"collector": "listening_ports", "reason": "unavailable"},
            ))
        elif baseline_ports is not None:
            current = {port for port in ports if type(port) is int and 1 <= port <= 65535}
            added = sorted(current - baseline_ports)
            if added:
                events.append(make_event(
                    observed_at_ms=observed, source="network",
                    event_type="new_listening_port", status="suspected",
                    severity="warning", summary="发现不在基线中的监听端口",
                    evidence={"ports": added[:20], "count": len(added),
                              "local": len(set(added).intersection(network.get("loopback_only", []))),
                              "nonlocal": len(set(added).intersection(network.get("non_loopback", [])))},
                ))

    services = snapshot.get("services")
    if not isinstance(services, list):
        services = []
    for service in services:
        if not isinstance(service, dict):
            continue
        name = str(service.get("name", "unnamed"))[:60]
        state = service.get("state")
        if state == "unreachable":
            events.append(make_event(
                observed_at_ms=observed, source="service", event_type="service_unreachable",
                status="suspected", severity="warning", summary="配置服务当前不可达",
                evidence={"service": name, "reason": str(service.get("reason", "unavailable"))[:60]},
            ))
        elif state == "unknown":
            events.append(make_event(
                observed_at_ms=observed, source="service", event_type="service_unknown",
                status="unknown", severity="warning", summary="无法确认配置服务状态",
                evidence={"service": name, "reason": str(service.get("reason", "unknown"))[:60]},
            ))

    lab = snapshot.get("lab")
    if isinstance(lab, dict) and lab.get("kind") == "loopback_connection_burst":
        count = lab.get("connections")
        if type(count) is int and count >= limits["connection_burst"]:
            events.append(make_event(
                observed_at_ms=observed, source="security-lab",
                event_type="connection_burst", status="suspected", severity="warning",
                summary="回环测试出现连接突增",
                evidence={"connections": count, "window_s": lab.get("window_s", 0),
                          "source_count": lab.get("source_count", 0), "synthetic": True},
            ))

    warning = sum(1 for event in events if event["severity"] in ("warning", "critical"))
    critical = sum(1 for event in events if event["severity"] == "critical")
    unknown = sum(1 for event in events if event["status"] == "unknown")
    return validate_report({
        "version": SECURITY_VERSION,
        "checked_at_ms": observed,
        "summary": {
            "normal": not events or (warning == 0 and unknown == 0),
            "events": len(events),
            "warning": warning,
            "critical": critical,
            "unknown": unknown,
        },
        "events": events,
        "limitations": sorted(set(limitations)),
    })


def evaluate_lab(lab: dict, observed_at_ms: int) -> dict:
    """Turn one bounded loopback experiment into an explicitly synthetic report."""
    if not isinstance(lab, dict) or lab.get("kind") != "loopback_connection_burst":
        raise ValueError("loopback experiment result required")
    count = lab.get("connections")
    if type(count) is not int or count < 0 or count > 100:
        raise ValueError("invalid loopback connection count")
    events = []
    if count >= DEFAULT_THRESHOLDS["connection_burst"]:
        events.append(make_event(
            observed_at_ms=observed_at_ms, source="security-lab",
            event_type="connection_burst", status="suspected", severity="warning",
            summary="回环测试出现连接突增",
            evidence={"connections": count, "window_s": lab.get("window_s", 0),
                      "source_count": lab.get("source_count", 0), "synthetic": True},
        ))
    return validate_report({
        "version": SECURITY_VERSION,
        "checked_at_ms": observed_at_ms,
        "summary": {
            "normal": not events, "events": len(events), "warning": len(events),
            "critical": 0, "unknown": 0,
        },
        "events": events,
        "limitations": ["本结果来自本机回环实验，不代表真实网络攻击检测"],
    })
