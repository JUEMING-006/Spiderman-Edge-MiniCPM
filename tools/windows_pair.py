"""Owner-side helper for one-time Windows binding over pinned board SSH."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
import ssl
import subprocess

from board.edge.windows_pair import public_cert
from spiderman.device_adapter.camera_ssh import connection


FOLDER = Path(".spiderman/windows")
REMOTE = "cd /maixapp/apps/spiderman_edge && python3 -B windows_pair.py"
ERRORS = {
    "identity": "证书、目标 IP 或系统时间不匹配。",
    "denied": "检查 Windows 客户端证书映射及 WMI 只读权限。",
    "unreachable": "请核对私网、WinRM HTTPS 监听及松果来源限制。",
    "invalid": "未取得可用的 Windows 指标。",
    "missing": "松果找不到这次待配对身份，可能已经绑定或取消。",
}


def exchange(payload):
    _, ssh, env = connection()
    done = subprocess.run([*ssh, REMOTE], env=env, capture_output=True, timeout=100,
                          input=json.dumps(payload).encode("ascii"), check=True)
    result = json.loads(done.stdout)
    if not isinstance(result, dict) or "error" in result:
        reason = result.get("error") if isinstance(result, dict) else None
        raise SystemExit(ERRORS.get(reason, "配对失败，请检查松果版本、OpenSSL 及输入。"))
    return result


def main():
    parser = argparse.ArgumentParser(description="松果 Windows 直查，仅首次授权时使用")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("prepare", help="在松果生成一台电脑专用的身份")
    bind = commands.add_parser("bind", help="通过原生 WinRM HTTPS 试读并保存授权")
    bind.add_argument("token")
    bind.add_argument("--host", required=True, help="目标电脑的固定私网 IPv4")
    bind.add_argument("--label", required=True)
    bind.add_argument("--server", type=Path, required=True, help="Windows 导出的 HTTPS 公钥证书 PEM")
    commands.add_parser("cancel", help="清理待配对密钥").add_argument("token")
    args = parser.parse_args()
    try:
        if args.action == "prepare":
            FOLDER.mkdir(mode=0o700, parents=True, exist_ok=True)
            result = exchange({"action": "prepare"})
            token = result["token"]
            if not re.fullmatch("[0-9a-f]{16}", token):
                raise ValueError
            print("配对编号", token)
            der = ssl.PEM_cert_to_DER_cert(public_cert(result["cert"]))
            path = FOLDER / (token + ".pem")
            with path.open("x", encoding="ascii") as stream:
                stream.write(ssl.DER_cert_to_PEM_cert(der))
            print("客户端公钥证书", path)
            print("SHA256", sha256(der).hexdigest().upper())
        elif args.action == "cancel":
            if exchange(vars(args)).get("cancelled") is not True:
                raise ValueError
            print("已清理待配对身份。电脑端如已授权，请单独撤销。")
        else:
            with args.server.open(encoding="ascii") as stream:
                pem = stream.read(18000)
            device_id = exchange({**vars(args), "server": public_cert(pem)})["device_id"]
            if not re.fullmatch("win-[0-9a-f]{8}", device_id):
                raise ValueError
            print("已绑定电脑。请在飞书「设备安全」中点「检查」。")
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        raise SystemExit("未能确认操作结果。请检查公钥文件、板端安装版本、SSH 绑定及设备列表。") from None


if __name__ == "__main__":
    main()
