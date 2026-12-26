"""Bounded, read-only collectors for local host, network, and service state."""
from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time


def _optional_psutil(module="auto"):
    if module != "auto":
        return module
    try:
        import psutil
        return psutil
    except ImportError:
        return None


class HostCollector:
    """Read only bounded resource metrics. Never reads files, commands, or users."""

    def __init__(self, *, psutil_module="auto", now_s=time.time, disk_path=None):
        self._psutil = _optional_psutil(psutil_module)
        self._now_s = now_s
        self._disk_path = Path(disk_path or (Path.home().anchor or os.sep))

    def collect(self, observed_at_ms: int) -> dict:
        if self._psutil is None:
            return {"available": False, "reason": "psutil_unavailable"}
        try:
            cpu = float(self._psutil.cpu_percent(interval=0.1))
            memory = float(self._psutil.virtual_memory().percent)
            disk = float(self._psutil.disk_usage(str(self._disk_path)).percent)
            uptime = max(0, int(self._now_s() - self._psutil.boot_time()))
            values = (cpu, memory, disk)
            if any(value < 0 or value > 100 for value in values):
                raise ValueError
            return {
                "available": True,
                "cpu_percent": round(cpu, 2),
                "memory_percent": round(memory, 2),
                "disk_percent": round(disk, 2),
                "uptime_s": uptime,
            }
        except Exception:
            return {"available": False, "reason": "host_collection_failed"}


def parse_default_gateway(output: str) -> str | None:
    """Parse fixed output formats from ip route, route print, or route -n get."""
    if not isinstance(output, str):
        return None
    for line in output.splitlines():
        text = line.strip()
        match = re.search(r"\bdefault\s+via\s+(\d{1,3}(?:\.\d{1,3}){3})\b", text)
        if not match:
            match = re.search(r"\bgateway:\s*(\d{1,3}(?:\.\d{1,3}){3})\b", text)
        if not match and text.startswith("0.0.0.0"):
            fields = text.split()
            if len(fields) >= 3 and fields[1] == "0.0.0.0":
                match = re.match(r"(\d{1,3}(?:\.\d{1,3}){3})$", fields[2])
        if match:
            try:
                address = str(ipaddress.IPv4Address(match.group(1)))
            except ValueError:
                return None
            if address != "0.0.0.0":
                return address
    return None


def _run_fixed(arguments: list[str], timeout: float = 2.0) -> str | None:
    try:
        result = subprocess.run(
            arguments, capture_output=True, text=True, timeout=timeout,
            check=False, shell=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def discover_default_gateway() -> str | None:
    if sys.platform == "win32":
        command = [
            "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
            "(Get-NetRoute -AddressFamily IPv4 -DestinationPrefix '0.0.0.0/0' "
            "| Sort-Object RouteMetric,InterfaceMetric | Select-Object -First 1 "
            "-ExpandProperty NextHop)",
        ]
        text = _run_fixed(command, timeout=4.0)
        if text:
            try:
                value = str(ipaddress.IPv4Address(text.strip()))
            except ValueError:
                value = ""
            if value and value != "0.0.0.0":
                return value
        return parse_default_gateway(_run_fixed(["route", "print", "-4", "0.0.0.0"]) or "")
    if sys.platform == "darwin":
        return parse_default_gateway(_run_fixed(["route", "-n", "get", "default"]) or "")
    text = _run_fixed(["ip", "route", "show", "default"])
    found = parse_default_gateway(text or "")
    if found:
        return found
    try:
        lines = Path("/proc/net/route").read_text(encoding="ascii").splitlines()[1:]
    except OSError:
        return None
    for line in lines:
        fields = line.split()
        if len(fields) >= 3 and fields[1] == "00000000":
            try:
                raw = int(fields[2], 16)
                value = ".".join(str((raw >> shift) & 0xFF) for shift in (0, 8, 16, 24))
                return str(ipaddress.IPv4Address(value))
            except ValueError:
                return None
    return None


def probe_default_gateway(gateway: str, attempts: int = 3) -> tuple[int, int]:
    """Return failure count and attempts using fixed ping arguments."""
    try:
        address = str(ipaddress.IPv4Address(gateway))
    except ValueError:
        return 0, 0
    if sys.platform == "win32":
        arguments = ["ping", "-n", "1", "-w", "1000", address]
    elif sys.platform == "darwin":
        arguments = ["ping", "-c", "1", "-W", "1000", address]
    else:
        arguments = ["ping", "-c", "1", "-W", "1", address]
    failures = 0
    completed = 0
    for index in range(attempts):
        try:
            result = subprocess.run(
                arguments, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=2.0, check=False, shell=False,
            )
        except FileNotFoundError:
            return 0, 0
        except (OSError, subprocess.SubprocessError):
            continue
        completed += 1
        if result.returncode != 0:
            failures += 1
        if index + 1 < attempts:
            time.sleep(0.2)
    return failures, completed


class NetworkCollector:
    """Collect interface, gateway reachability, listener, and connection counts."""

    def __init__(
        self, *, psutil_module="auto", discover_gateway=discover_default_gateway,
        probe_gateway=probe_default_gateway,
    ):
        self._psutil = _optional_psutil(psutil_module)
        self._discover_gateway = discover_gateway
        self._probe_gateway = probe_gateway

    def collect(self, observed_at_ms: int) -> dict:
        if self._psutil is None:
            return {"available": False, "reason": "psutil_unavailable"}
        try:
            interfaces = self._psutil.net_if_stats()
            total = len(interfaces)
            up = sum(1 for stats in interfaces.values() if stats.isup)
            connections = self._psutil.net_connections(kind="tcp")
            listening = sorted({
                int(item.laddr.port) for item in connections
                if item.status == "LISTEN" and getattr(item, "laddr", None)
                and 1 <= int(item.laddr.port) <= 65535
            })
            # A dual-stack port is local-only only if every listener is loopback.
            exposed, unresolved = set(), set()
            for item in connections:
                if item.status != "LISTEN" or not getattr(item, "laddr", None):
                    continue
                try:
                    address = ipaddress.ip_address(item.laddr.ip)
                    address = getattr(address, "ipv4_mapped", None) or address
                    if not address.is_loopback:
                        exposed.add(item.laddr.port)
                except (AttributeError, ValueError):
                    unresolved.add(item.laddr.port)
            connection_count = sum(1 for item in connections if item.status != "LISTEN")
            gateway = self._discover_gateway()
            failures, attempts = ((0, 0) if not gateway
                                  else self._probe_gateway(gateway, 3))
            reachable = None if attempts == 0 else failures == 0
            return {
                "available": True,
                "interfaces_up": up,
                "interfaces_total": total,
                "gateway_reachable": reachable,
                "gateway_attempts": attempts,
                "gateway_failures": failures,
                "listening_ports": listening,
                "loopback_only": sorted(set(listening) - exposed - unresolved),
                "non_loopback": sorted(exposed),
                "connection_count": connection_count,
            }
        except Exception:
            return {"available": False, "reason": "network_collection_failed"}


@dataclass(frozen=True)
class ServiceTarget:
    name: str
    host: str
    port: int
    allow_remote: bool = False


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _is_numeric_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


class ServiceCollector:
    """TCP reachability only. No application protocol, authentication, or payload."""

    def __init__(self, targets=(), *, timeout_s=1.0, connector=socket.create_connection):
        self._targets = tuple(targets)
        self._timeout = timeout_s
        self._connector = connector

    def collect(self, observed_at_ms: int) -> list[dict]:
        results = []
        for target in self._targets:
            name = str(target.name)[:60]
            if not isinstance(target.name, str) or not target.name or len(target.name) > 60:
                results.append({"name": name, "state": "unknown", "reason": "invalid_name"})
                continue
            if type(target.port) is not int or not 1 <= target.port <= 65535:
                results.append({"name": name, "state": "unknown", "reason": "invalid_port"})
                continue
            if not isinstance(target.host, str) or not _is_numeric_host(target.host):
                results.append({"name": name, "state": "unknown", "reason": "invalid_host"})
                continue
            if not _is_loopback(target.host) and not target.allow_remote:
                results.append({"name": name, "state": "unknown",
                                "reason": "remote_target_not_allowed"})
                continue
            try:
                connection = self._connector(target.host, target.port, self._timeout)
                close = getattr(connection, "close", None)
                if callable(close):
                    close()
                results.append({"name": name, "state": "reachable", "reason": ""})
            except ConnectionRefusedError:
                results.append({"name": name, "state": "unreachable", "reason": "refused"})
            except (socket.timeout, TimeoutError):
                results.append({"name": name, "state": "unknown", "reason": "timeout"})
            except OSError:
                results.append({"name": name, "state": "unknown", "reason": "connect_failed"})
        return results
