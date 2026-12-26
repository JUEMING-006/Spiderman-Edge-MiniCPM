"""Command-line orchestration for the security monitoring MVP."""
from __future__ import annotations

import ipaddress
from pathlib import Path
import re

from .collectors import ServiceCollector, ServiceTarget
from .explain import SecurityExplainer
from .rules import evaluate
from .service import SecurityService, load_baseline, save_baseline as write_baseline


def parse_service_targets(values, *, allow_remote=False) -> list[ServiceTarget]:
    targets = []
    for raw in values or ():
        if not isinstance(raw, str) or "=" not in raw:
            raise ValueError("服务格式应为 name=host:port")
        name, address = raw.split("=", 1)
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,60}", name):
            raise ValueError("服务名称只能包含字母、数字、下划线和连字符")
        if ":" not in address:
            raise ValueError("服务地址缺少端口")
        host, port_text = address.rsplit(":", 1)
        if host.startswith("[") and host.endswith("]"):
            host = host[1:-1]
        if not host or not port_text.isdigit():
            raise ValueError("服务地址或端口无效")
        port = int(port_text)
        if not 1 <= port <= 65535:
            raise ValueError("服务端口必须在 1 到 65535 之间")
        if host != "localhost":
            try:
                ipaddress.ip_address(host)
            except ValueError:
                raise ValueError("服务主机必须使用 localhost 或数字 IP 地址") from None
        targets.append(ServiceTarget(name, host, port, allow_remote=allow_remote))
    return targets


def run_security_check(
    *, host=None, network=None, services=None, service_targets=(),
    baseline_path=Path(".spiderman/security/baseline.json"),
    save_baseline=False, clock=None, explain_model=None, include_metrics=False,
) -> dict:
    baseline_path = Path(baseline_path)
    baseline = load_baseline(baseline_path)
    service_collector = services or ServiceCollector(service_targets)
    kwargs = {"baseline": baseline}
    if clock is not None:
        kwargs["clock"] = clock
    service = SecurityService(
        host or None, network or None, service_collector, **kwargs,
    )
    snapshot = service.snapshot()
    report = evaluate(snapshot, baseline)
    if include_metrics:
        host, net = snapshot["host"], snapshot["network"]
        report["metrics"] = {
            "version": "pc-metrics-v1",
            **{key: host.get(key) if host.get("available") else None
               for key in ("cpu_percent", "memory_percent", "disk_percent")},
            "gateway": net.get("gateway_reachable"),
            "connections": net.get("connection_count"),
            "listeners": len(net["listening_ports"]) if isinstance(net.get("listening_ports"), list) else None,
        }
    if save_baseline:
        saved = write_baseline(baseline_path, snapshot)
        report["baseline_saved"] = {
            "version": saved["version"],
            "listening_port_count": len(saved["listening_ports"]),
        }
    if explain_model is not None:
        report["explanation"] = SecurityExplainer(explain_model).explain(report)
    return report
