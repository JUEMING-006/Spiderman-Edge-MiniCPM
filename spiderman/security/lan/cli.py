"""Command-line entry points for the trusted-LAN security demo."""
from __future__ import annotations

import ipaddress
from pathlib import Path
import socket
import time

from ..cli import run_security_check
from .agent import (
    AgentRevoked,
    LanAgent,
    LanHttpError,
    enroll_agent,
)
from .server import create_server


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def discover_lan_addresses() -> list[str]:
    values = set()
    try:
        for item in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            values.add(item[4][0])
    except OSError:
        pass
    try:
        import psutil
        for entries in psutil.net_if_addrs().values():
            for entry in entries:
                if entry.family == socket.AF_INET:
                    values.add(entry.address)
    except (ImportError, OSError):
        pass
    result = []
    for value in values:
        try:
            address = ipaddress.ip_address(value)
        except ValueError:
            continue
        if address.is_private and not address.is_loopback and not address.is_link_local:
            result.append(str(address))
    return sorted(set(result))


def run_control(
    *, host: str, port: int, data_dir: Path, lan: bool = False,
) -> int:
    if not 1 <= port <= 65535:
        raise ValueError("端口必须在 1 到 65535 之间")
    if lan:
        if _is_loopback(host):
            host = "0.0.0.0"
        if host not in ("0.0.0.0", "::") and not _is_loopback(host):
            try:
                if not ipaddress.ip_address(host).is_private:
                    raise ValueError("--lan 只允许私网地址")
            except ValueError:
                raise ValueError("--lan 主机必须是私网数字 IP") from None
    elif not _is_loopback(host):
        raise ValueError("监听非回环地址时必须显式添加 --lan")

    server = create_server(host, port, data_dir=data_dir)
    token = server.context.admin_token
    print("局域网安全主控服务已启动。", flush=True)
    print(f"本机状态页  http://127.0.0.1:{server.server_port}/", flush=True)
    if lan:
        for address in discover_lan_addresses():
            print(f"局域网状态页 http://{address}:{server.server_port}/", flush=True)
    print(f"管理口令    {token}", flush=True)
    if server.admin_token_path:
        print(f"口令文件    {server.admin_token_path}", flush=True)
    print("仅用于可信私网演示。页面和代理数据使用 HTTP 明文，不传输图片或凭据。", flush=True)
    print("按 Ctrl+C 停止服务。", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在停止主控服务。", flush=True)
    finally:
        server.server_close()
    return 0


def _security_runner(baseline_path: Path, save_baseline: bool) -> dict:
    return run_security_check(
        baseline_path=baseline_path,
        save_baseline=save_baseline,
    )


def run_agent(
    *, server_url: str | None, pairing_code: str | None, label: str | None,
    state_path: Path, baseline_path: Path, heartbeat_ms: int,
    check_interval_ms: int,
) -> int:
    if not 1_000 <= heartbeat_ms <= 60_000:
        raise ValueError("心跳间隔必须在 1 到 60 秒之间")
    if not 5_000 <= check_interval_ms <= 30 * 60 * 1000:
        raise ValueError("周期检查间隔必须在 5 秒到 30 分钟之间")
    if pairing_code:
        if not server_url or not label:
            raise ValueError("首次配对需要 --server、--pair 和 --label")
        enrolled = enroll_agent(
            server_url, pairing_code, label, state_path)
        print(
            f"配对成功：{enrolled['label']}（{enrolled['device_id']}）。"
            "设备令牌仅保存在本机状态文件。",
            flush=True,
        )
    elif not state_path.exists():
        raise ValueError("尚未配对，请提供 --server、--pair 和 --label")

    agent = LanAgent(
        state_path,
        baseline_path,
        runner=_security_runner,
        check_interval_ms=check_interval_ms,
    )
    print("电脑代理已启动，正在主动连接主控服务。按 Ctrl+C 停止。", flush=True)
    while True:
        try:
            result = agent.run_once()
            labels = {
                "heartbeat": "心跳正常",
                "reported": "周期检查已上报",
                "command_reported": "立即检查结果已上报",
            }
            print(
                f"{time.strftime('%H:%M:%S')} "
                f"{labels.get(result['status'], result['status'])}",
                flush=True,
            )
        except AgentRevoked:
            print("主控服务已撤销该设备，请移除旧状态文件后重新配对。", flush=True)
            return 2
        except (LanHttpError, OSError, ValueError) as exc:
            print(f"连接暂时不可用，稍后重试：{exc}", flush=True)
        time.sleep(heartbeat_ms / 1000)


def control_command(args) -> int:
    return run_control(
        host=args.host,
        port=args.port,
        data_dir=args.data_dir,
        lan=args.lan,
    )


def agent_command(args) -> int:
    return run_agent(
        server_url=args.server,
        pairing_code=args.pair,
        label=args.label,
        state_path=args.state,
        baseline_path=args.baseline,
        heartbeat_ms=args.heartbeat_ms,
        check_interval_ms=args.check_interval_ms,
    )
