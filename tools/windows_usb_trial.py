"""Stage a private P7.1 probe over pinned board SSH. No changes to the installed app."""
import argparse
import base64
from hashlib import sha256
import ipaddress
import json
from pathlib import Path
import re
import socket
import ssl
import subprocess
import time

from board.edge.windows_pair import public_cert
from spiderman.device_adapter.camera_ssh import connection

LOCAL = Path(".spiderman/windows/usb-trial")
SOURCES = ("board/edge/windows_devices.py", "board/edge/windows_probe.py",
           "board/edge/windows_pair.py", "tools/windows_reboot_probe.py")
REMOTE = r"""
from pathlib import Path
import os, json, sys, ssl, shutil, time, fcntl, re, tempfile
os.umask(0o077)
home=Path('/root/.spiderman-edge')
trial=home/'windows-usb-trial'
root=home/'security-lan'
request=json.load(sys.stdin)
action=request["action"]
if not (home/'settings.json').is_file() or trial.is_symlink():
    raise ValueError()
trial.mkdir(mode=0o700,exist_ok=True)
if trial.stat().st_mode & 0o077: raise ValueError()
lock=(trial/'trial.lock').open('a')
fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
root.mkdir(mode=0o700,exist_ok=True)
pair_lock=(root/'windows-pair.lock').open('a')
fcntl.flock(pair_lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
target=trial/'code'
if action=='prepare':
    if not shutil.which('openssl') or not hasattr(ssl,'VERIFY_X509_PARTIAL_CHAIN'):
        raise ValueError()
    if not -5 <= time.time()-request['time'] <= 260: raise ValueError()
    if target.exists(): raise FileExistsError()
    files=request['files']
    if set(files)!={'windows_devices.py','windows_pair.py','windows_probe.py','windows_reboot_probe.py'}:
        raise ValueError()
    with tempfile.TemporaryDirectory(dir=trial) as temp:
        stage=Path(temp)/'code'
        stage.mkdir()
        for name,data in files.items():
            compile(data,name,'exec')
            path=stage/name
            path.write_bytes(data.encode())
            if path.read_bytes()!=data.encode(): raise ValueError()
        sys.path.insert(0,str(stage))
        from windows_pair import pair
        import windows_reboot_probe
        result=pair(root,{'action':'prepare'})
        (stage/'pending').write_text(result['token'])
        stage.rename(target)
    result.update(epoch=time.time(),count=len(files))
elif action=='identity':
    token=(target/'pending').read_text()
    if not re.fullmatch('[0-9a-f]{16}',token): raise ValueError()
    result={'token':token,'cert':(root/'windows-pending'/token/'client.pem').read_text(),
            'epoch':time.time(),'count':4}
elif action=='bind':
    sys.path.insert(0,str(target))
    from windows_pair import pair
    if request['host']!=os.environ['SSH_CONNECTION'].split()[0]: raise ValueError()
    if (trial/'device').is_file():
        from windows_devices import WindowsDevices
        device=(trial/'device').read_text()
        if not any(r['device_id']==device for r in WindowsDevices(root/'windows').list_devices()):
            raise ValueError()
        result={'device_id': device}
    else:
        if request['token']!=(target/'pending').read_text(): raise ValueError()
        result=pair(root,request)
        if 'device_id' in result:
            (trial/'device').write_text(result['device_id'])
            (target/'pending').unlink()
else:
    raise ValueError()
print(json.dumps(result))
"""


def usb():
    path = Path(".spiderman/camera.local.json")
    if not path.exists():
        path = Path(".spiderman/lamp.local.json")
    config = json.loads(path.read_text("utf-8-sig"))
    board = str(ipaddress.IPv4Address(config["usb_host"]))
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
        route.connect((board, 22))
        local = route.getsockname()[0]
    # A DHCP change or an unplugged cable must not route trial SSH over Wi-Fi.
    check = f"""
    $ErrorActionPreference='Stop'
    $addr=@(Get-NetIPAddress -AddressFamily IPv4 -IPAddress '{local}')
    if ($addr.Count -ne 1) {{exit 1}}
    $device=Get-NetAdapter -InterfaceIndex $addr[0].InterfaceIndex
    if ($device.Status -ne 'Up' -or $device.InterfaceDescription -notmatch 'RNDIS|NCM|USB|Remote NDIS') {{exit 1}}
    """
    proc = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", check],
                          capture_output=True, timeout=15)
    if proc.returncode:
        raise SystemExit("USB route unavailable")
    return board, local


def exchange(request, program=REMOTE):
    _, ssh, env = connection()
    board, local = usb()
    if ssh[-1] != "root@" + board:
        raise ValueError("pinned USB required")
    if request.get("action") == "bind":
        request = dict(request, host=local)
    program64 = base64.b64encode(program.encode()).decode()
    cmd = 'python3 -B -c "import base64;exec(base64.b64decode(\'' + program64 + '\'))"'
    try:
        proc = subprocess.run([*ssh[:-1], "-b", local, ssh[-1], cmd], input=json.dumps(request).encode(),
                              env=env, capture_output=True, timeout=240)
    except (OSError, subprocess.TimeoutExpired):
        raise SystemExit("USB SSH failed or timed out. Verify board state before retrying.") from None
    if proc.returncode:
        category = next((msg for msg in ("Permission denied", "timed out", "FileExistsError",
                                        "FileNotFoundError", "ValueError", "ImportError",
                                        "BlockingIOError", "CalledProcessError")
                         if msg.encode() in proc.stderr), "failed")
        raise SystemExit("SSH / board operation: " + category)
    return json.loads(proc.stdout)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "identity", "bind"))
    action = parser.parse_args().action
    LOCAL.mkdir(mode=0o700, parents=True, exist_ok=True)
    if action in ("prepare", "identity"):
        request = {"action": action}
        if action == "prepare":
            request.update(files={Path(p).name: Path(p).read_text("utf8") for p in SOURCES}, time=time.time())
        result = exchange(request)
        token = result["token"]
        if not re.fullmatch("[0-9a-f]{16}", token):
            raise ValueError()
        cert = public_cert(result["cert"])
        (LOCAL / "client.pem").write_text(cert, encoding="ascii")
        (LOCAL / "pending.json").write_text(json.dumps({
            "token": token, "fingerprint": sha256(ssl.PEM_cert_to_DER_cert(cert)).hexdigest(),
        }), encoding="ascii")
        print("Board private modules:", int(result["count"]), "clock delta (s):",
              round(time.time()-result["epoch"]), "public certificate saved")
    else:
        pending = json.loads((LOCAL / "pending.json").read_text("ascii"))
        result = exchange(dict(action="bind", token=pending["token"],
                               server=public_cert((LOCAL / "server.pem").read_text("ascii")),
                               label="Windows USB"))
        if not re.fullmatch("win-[0-9a-f]{8}", result.get("device_id", "")):
            error = result.get("error")
            raise SystemExit(error if error in ("denied","unreachable","identity","invalid","missing")
                             else "binding failed")
        (LOCAL / "device.json").write_text(json.dumps(result), encoding="ascii")
        print("Board HTTPS trial read and binding succeeded")


if __name__ == "__main__":
    main()
