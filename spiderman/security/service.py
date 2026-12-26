"""Security monitoring orchestration without device commands or automatic defense."""
from __future__ import annotations

import json
import os
from pathlib import Path

from ..app.controller import now_ms
from .collectors import HostCollector, NetworkCollector, ServiceCollector
from .rules import evaluate


class SecurityService:
    def __init__(
        self, host_collector=None, network_collector=None, service_collector=None,
        *, clock=now_ms, baseline=None,
    ):
        self.host = host_collector or HostCollector()
        self.network = network_collector or NetworkCollector()
        self.services = service_collector or ServiceCollector()
        self.clock = clock
        self.baseline = baseline

    def snapshot(self) -> dict:
        observed = self.clock()
        return {
            "observed_at_ms": observed,
            "host": self.host.collect(observed),
            "network": self.network.collect(observed),
            "services": self.services.collect(observed),
        }

    def check(self) -> dict:
        return evaluate(self.snapshot(), self.baseline)


def load_baseline(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    ports = data.get("listening_ports") if isinstance(data, dict) else None
    if data.get("version") != "security-baseline-v1" or not isinstance(ports, list):
        return None
    if any(type(port) is not int or not 1 <= port <= 65535 for port in ports):
        return None
    return {"listening_ports": sorted(set(ports))}


def save_baseline(path: Path, snapshot: dict) -> dict:
    network = snapshot.get("network") if isinstance(snapshot, dict) else None
    ports = network.get("listening_ports") if isinstance(network, dict) else None
    if not isinstance(ports, list):
        raise ValueError("监听端口状态不可用，不能保存安全基线")
    value = {
        "version": "security-baseline-v1",
        "saved_at_ms": snapshot.get("observed_at_ms"),
        "listening_ports": sorted({port for port in ports
                                   if type(port) is int and 1 <= port <= 65535}),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(temporary, 0o600)
    except OSError:
        pass
    temporary.replace(path)
    return value
