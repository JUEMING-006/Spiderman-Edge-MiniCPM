"""Connect.cmd entry point. Discover just the Edge Watch service, never scan hosts."""
from __future__ import annotations

from contextlib import ExitStack
import hashlib
import ipaddress
import json
from pathlib import Path
import re
import secrets
import select
import socket
import time
from urllib.parse import urlsplit

from .agent import (AgentRevoked, LanAgent, LanHttpError, STATE_VERSION,
                    _load_state, _unique_object, _write_private_json, normalize_server_url)
from ..cli import run_security_check

ROOT = Path(".spiderman/security")
STATE = ROOT / "connected-pc.json"
PORT = 18770
PIN = re.compile(r"[0-9a-f]{64}")
JOIN = "/api/v2/devices/join"


def destinations():
    import psutil
    for entries in psutil.net_if_addrs().values():
        for item in entries:
            if item.family != socket.AF_INET or not item.netmask:
                continue
            address = ipaddress.IPv4Interface(f"{item.address}/{item.netmask}")
            if (address.ip.is_private and not address.ip.is_loopback
                    and not address.ip.is_link_local and address.network.prefixlen < 31):
                yield item.address, str(address.network.broadcast_address)


def discover(pin=None, *, addresses=None, port=PORT, timeout=1.2):
    """A reply is only a location hint. Never transmit a token before TLS pinning."""
    query = b"edge-find-v2 " + secrets.token_hex(16).encode("ascii")
    found = set()
    with ExitStack() as stack:
        sockets = []
        for host, dest in addresses if addresses is not None else destinations():
            try:
                sock = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                sock.bind((host, 0))
                sock.sendto(query, (dest, port))
                sockets.append(sock)
            except OSError:
                continue
        end = time.monotonic() + timeout
        while sockets and time.monotonic() < end:
            for sock in select.select(sockets, [], [], max(0, end - time.monotonic()))[0]:
                try:
                    data, (address, source_port) = sock.recvfrom(256)
                except OSError:
                    sockets.remove(sock)
                    continue
                if not data.startswith(query + b" ") or source_port != port:
                    continue
                suffix = data[len(query)+1:]
                if not re.fullmatch(rb"[a-f0-9]{64} (open|known)", suffix):
                    continue
                fingerprint, mode = suffix.decode("ascii").split()
                if not (fingerprint == pin if pin else mode == "open"):
                    continue
                try:
                    url = normalize_server_url(f"https://{address}:{port}")
                except ValueError:
                    continue
                found.add((url, fingerprint))
    if len(found) > 1:
        raise ValueError("发现多台正在添加电脑的设备，请仅保留一台。")
    return next(iter(found), None)


class PinnedTransport:
    def __init__(self, server, pin):
        import urllib3
        self.server = normalize_server_url(server)
        url = urlsplit(self.server)
        if url.scheme != "https" or not PIN.fullmatch(pin):
            raise ValueError("无效的板端身份")
        # Explicitly pinned self-signed leaf. No proxy, CA fallback or redirects.
        self.pool = urllib3.HTTPSConnectionPool(
            url.hostname, port=url.port, assert_fingerprint=pin,
            cert_reqs="CERT_NONE", retries=False, timeout=4)

    def post(self, server, path, body, *, token=None):
        from urllib3.exceptions import HTTPError
        if server != self.server or path not in {
                JOIN, "/api/v1/agent/heartbeat", "/api/v1/agent/report", "/api/v1/agent/results"}:
            raise ValueError("请求目标不匹配")
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        try:
            with self.pool.urlopen("POST", path, body=json.dumps(body).encode(),
                                   headers=headers, redirect=False, retries=False,
                                   preload_content=False, decode_content=False) as response:
                if response.status not in (200, 201):
                    raise LanHttpError(response.status, "rejected")
                data = response.read(65537)
        except HTTPError:
            raise OSError("板端证书或连接无法确认") from None
        if len(data) > 65536:
            raise ValueError("响应过大")
        result = json.loads(data.decode(), object_pairs_hook=_unique_object)
        if not isinstance(result, dict):
            raise ValueError("无效响应")
        return result


def join(server, pin, state_path, confirm, *, wait=time.sleep):
    if state_path.exists():
        raise ValueError("请先移除旧设备")
    transport = PinnedTransport(server, pin)
    request = secrets.token_hex(32)
    name = "电脑-" + hashlib.sha256((pin + request).encode("ascii")).hexdigest()[:10].upper()
    body = {"version": "lan-join-v2", "request": request, "claim": False}
    response = transport.post(server, JOIN, body)
    if response != {"version": "lan-join-v2", "status": "waiting"}:
        raise ValueError("未收到接入邀请")
    if not confirm(name):
        return False
    body["claim"] = True
    end = time.monotonic() + 300
    while time.monotonic() < end:
        result = transport.post(server, JOIN, body)
        if result == {"version": "lan-join-v2", "status": "waiting"}:
            wait(1)
            continue
        if (result.get("version") != "lan-join-v2" or result.get("status") != "accepted"
                or not re.fullmatch(r"pc-[a-f0-9]{8}", str(result.get("device_id")))
                or not isinstance(result.get("device_token"), str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", result["device_token"])):
            raise ValueError("无效的连接结果")
        _write_private_json(state_path, dict(
            version=STATE_VERSION, server=server, pin=pin,
            label=name, device_id=result["device_id"], device_token=result["device_token"]))
        return True
    raise TimeoutError("接入已超时")


def confirm_pc(label):
    from tkinter import Tk, messagebox
    root = Tk()
    root.withdraw()
    try:
        return messagebox.askokcancel(
            "松果 CAM · 首次连接", f"本次电脑名称  {label}\n\n"
            "请在飞书「添加电脑」里核对名称，完全一致再点「允许接入」和此处的「确定」。\n\n"
            "连接后每 30 秒上报只读检查结果，关闭脚本即停止。", parent=root)
    finally:
        root.destroy()


def _security_runner(baseline, save):
    return run_security_check(baseline_path=baseline, save_baseline=save, include_metrics=True)


def run():
    import psutil, urllib3
    print("请在飞书打开「设备安全」。首次连接请点「添加电脑」。")
    if not STATE.exists():
        for _ in range(60):
            found = discover()
            if found:
                if not join(*found, STATE, confirm_pc):
                    print("已取消，请在飞书点「返回列表」。")
                    return
                break
            time.sleep(1)
        else:
            raise TimeoutError("未发现松果 CAM")
    state = _load_state(STATE)
    pin = state["pin"]
    print(f"{state['label']} · 正在连接，关闭窗口或按 Ctrl+C 停止。")
    agent = LanAgent(STATE, ROOT / "baseline.json", runner=_security_runner,
                     transport=PinnedTransport(state["server"], pin))
    while True:
        try:
            status = agent.run_once()["status"]
            print(time.strftime("%H:%M:%S"), {
                "reported": "在线 · 已更新状态", "command_reported": "已完成飞书检查",
                "heartbeat": "在线"}[status], flush=True)
        except AgentRevoked:
            print("此电脑已移除。如需重新连接，请在飞书再次添加。")
            return
        except (OSError, ValueError):
            print("暂时无法连接，请核对 Wi-Fi 并打开飞书「设备安全」。正在重连…")
            found = discover(pin)
            if found:
                state = _load_state(STATE)
                state["server"] = found[0]
                _write_private_json(STATE, state)
                agent.transport = PinnedTransport(*found)
        time.sleep(5)


if __name__ == "__main__":
    try:
        run()
    except KeyboardInterrupt:
        pass
    except ImportError:
        raise SystemExit("请先安装 requirements-security.txt 和项目基础依赖。")
    except (ValueError, OSError, KeyError):
        raise SystemExit("未能连接。请检查同一 Wi-Fi 是否允许设备互访，重新点「添加电脑」后双击 Connect.cmd。")
