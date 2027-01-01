"""Start or read back the autonomous USB trial. This command never reboots Windows."""
import argparse
import json
import re
import subprocess
import time

from .windows_usb_trial import LOCAL, exchange

# Only the private board copy probes Windows. The PC reader never calls check().
BOARD = r"""
import json, os, sys, subprocess, time, re, fcntl, secrets
from pathlib import Path
os.umask(0o077)
trial=Path('/root/.spiderman-edge/windows-usb-trial')
code=trial/'code'
request=json.load(sys.stdin)
device=(trial/'device').read_text()
if not re.fullmatch('win-[a-f0-9]{8}',device) or device!=request['device']:
    raise ValueError()
if request['action']=='start':
    if not request['entered']-5000 <= time.time()*1000 <= request['entered']+260000:
        raise ValueError()
    lock=(trial/'observer.lock').open('a')
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    run=request['run']
    if not re.fullmatch('[a-f0-9]{24}',run): raise ValueError()
    report=trial/(run+'.jsonl')
    with report.open('xb') as out:
        child=subprocess.Popen([sys.executable,'-B',str(code/'windows_reboot_probe.py'),
                                device,'--app-dir',str(code),'--duration','1200','--interval','20'],
                               stdin=subprocess.DEVNULL,stdout=out,stderr=subprocess.DEVNULL,
                               cwd=code,start_new_session=True,pass_fds=(lock.fileno(),))
    for _ in range(120):
        if len(report.read_bytes().splitlines())>=2 or child.poll() is not None: break
        time.sleep(.1)
    lines=report.read_bytes().split(b'\n')[:-1]
    first=json.loads(lines[1]) if len(lines)>1 else {}
    values=first.get('metrics',{})
    if (first.get('error')!='' or not all(values.get(k) is not None for k in
            ('cpu_percent','memory_percent','disk_percent','boot_ms'))
            or abs(values['boot_ms']-request['boot'])>2000
            or first.get('attempt_at_ms',0)<request['entered']-5000):
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=5)
else:
    run=request['run']
    if not re.fullmatch('[a-f0-9]{24}',run): raise ValueError()
    report=trial/(run+'.jsonl')
if report.stat().st_size>65536 or report.is_symlink(): raise ValueError()
lines=report.read_bytes().split(b'\n')[:-1]
print(json.dumps(dict(run=run,epoch=time.time(),events=[json.loads(line) for line in lines])))
"""

LOCAL_STATUS = r"""
$ErrorActionPreference='Stop'
$os=Get-CimInstance -ClassName Win32_OperatingSystem
$agents=@(Get-CimInstance -ClassName Win32_Process | Where-Object {
  $_.Name -match '^python(w)?\.exe$' -and $_.CommandLine -match 'spiderman\.security\.lan|security-connect|security-agent'
})
[pscustomobject]@{
 boot=([DateTimeOffset]$os.LastBootUpTime).ToUnixTimeMilliseconds()
 agents=$agents.Count
 ready=((Get-Service WinRM).Status -eq 'Running')
} | ConvertTo-Json -Compress
"""


def complete(row, boot, start, end):
    if not isinstance(row, dict) or row.get("event") != "check" or row.get("error") != "":
        return False
    metrics = row.get("metrics")
    if not isinstance(metrics, dict):
        return False
    attempt, checked, observed = (row.get("attempt_at_ms"), row.get("checked_at_ms"),
                                  metrics.get("boot_ms"))
    return (all(type(n) is int for n in (attempt, checked, observed))
            and 0 < boot <= start <= attempt <= checked <= end
            and checked - attempt <= 15000 and abs(observed - boot) <= 2000
            and all(type(metrics.get(key)) in (int, float) and 0 <= metrics[key] <= 100
                    for key in ("cpu_percent", "memory_percent", "disk_percent")))


def assess(events, baseline, current_boot, cutoff):
    """Need an older complete sample and two genuinely separate, earlier board queries."""
    if (not isinstance(events, list) or not events or events[0] != {"event": "start"}
            or events.count({"event": "start"}) != 1
            or any(not isinstance(r, dict) or r.get("event") != "check"
                   for r in events[1:] if r != {"event": "expired"})
            or {"event": "expired"} in events[:-1]):
        return "invalid-run"
    first = baseline["first"]
    if not complete(first, baseline["boot"], baseline["started"], current_boot - 1):
        return "no-reboot-or-invalid-baseline"
    if len(events) < 2 or first != events[1]:
        return "different-run"
    samples = [r for r in events[2:] if complete(r, current_boot, current_boot, cutoff)]
    if len(samples) < 2 or samples[-1]["attempt_at_ms"] - samples[0]["checked_at_ms"] < 15000:
        return "insufficient-independent-samples"
    return "boot-change-and-autonomous-samples-confirmed"


def main():
    # Freeze the cutoff before reading any local state or opening SSH.
    entered = time.time_ns() // 1_000_000
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "verify"))
    args = parser.parse_args()
    status = json.loads(subprocess.check_output(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", LOCAL_STATUS],
        timeout=20, stderr=subprocess.DEVNULL))
    if status["agents"] != 0 or not status["ready"]:
        raise SystemExit("WinRM inactive or PC agent running. Trial not accepted.")
    device = json.loads((LOCAL / "device.json").read_text("ascii"))["device_id"]
    if not re.fullmatch("win-[0-9a-f]{8}", device):
        raise SystemExit("invalid binding")
    state = LOCAL / "baseline.json"
    request = dict(action=args.action, device=device)
    if args.action == "start":
        import secrets
        request.update(run=secrets.token_hex(12), entered=entered, boot=status["boot"])
        state.write_text(json.dumps(dict(run=request["run"], pending=True)), encoding="ascii")
    else:
        baseline = json.loads(state.read_text("ascii"))
        if baseline.get("pending"):
            raise SystemExit("Baseline not confirmed. Do not reboot.")
        if baseline["boot"] >= status["boot"]:
            raise SystemExit("Windows boot time has not advanced.")
        request["run"] = baseline["run"]
    response = exchange(request, BOARD)
    if abs(response["epoch"] - time.time()) > 5:
        raise SystemExit("Board and PC clocks out of sync.")
    events = response["events"]
    if args.action == "start":
        if (len(events) < 2 or events[0] != {"event": "start"}
                or not complete(events[1], status["boot"], entered - 5000, int(time.time()*1000)+5000)):
            raise SystemExit("Missing complete first sample. Do not reboot.")
        state.write_text(json.dumps(dict(boot=status["boot"], started=entered-5000,
                                         run=response["run"], first=events[1])), encoding="ascii")
        print("Baseline saved. Observer runs on board for 20 minutes.")
    else:
        if response["run"] != baseline["run"]:
            raise SystemExit("Trial identifier changed.")
        result = assess(events, baseline, status["boot"], entered - 10000)
        if result != "boot-change-and-autonomous-samples-confirmed":
            raise SystemExit(result)
        print(result)
        print("No project PC agent observed at either endpoint. Confirm the reboot procedure separately.")


if __name__ == "__main__":
    main()
