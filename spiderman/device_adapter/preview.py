"""Local camera tuning. No model, workflow, or messaging dependencies."""
from dataclasses import dataclass
from io import BytesIO
import json
from pathlib import Path
import subprocess
import threading
import time
from uuid import uuid4

from board.pineacam.preview import validate
from .pineacam import Frame, PineaCAM, _unique_fields
from .camera_ssh import connection


DEFAULTS = dict(width=640, warmup=12, auto=True, exposure=5000, gain=2048, luma=6, awb=True)
LOCAL = Path(".spiderman")
SETTINGS = LOCAL / "camera-settings.json"


@dataclass(frozen=True)
class Sample:
    frame: Frame
    picture: object
    settings: dict
    measured: dict
    mean: float
    bright: float
    dark: float
    histogram: list
    received: float


def decode(raw, task, source, settings):
    from PIL import Image

    packet = json.loads(raw, object_pairs_hook=_unique_fields)
    keys = ("exposure", "gain", "luma")
    if (not isinstance(packet, dict) or set(packet) != {"version", "frame", *keys}
            or packet["version"] != "preview-v1"
            or any(type(packet[k]) is not int for k in keys)):
        raise ValueError("bad preview packet")
    frame = PineaCAM(source, lambda _: json.dumps(packet["frame"]).encode()).capture(task)
    size = (settings["width"], 480 if settings["width"] == 640 else 720)
    with Image.open(BytesIO(frame.jpeg), formats=["JPEG"]) as im:
        if im.size != size:
            raise ValueError("unexpected image size")
        picture = im.convert("RGB")
    hist = picture.convert("L").histogram()
    total = sum(hist)
    return Sample(frame, picture, settings.copy(), {k: packet[k] for k in keys},
                  sum(i * n for i, n in enumerate(hist)) / total,
                  sum(hist[230:]) * 100 / total, sum(hist[:26]) * 100 / total,
                  hist, time.monotonic())


def manual_exposure(sample, factor=1.0):
    """Keep the requested analog gain. The MaixCAM2 getter reports total gain."""
    settings = DEFAULTS | sample.settings
    if settings["auto"]:
        base = sample.measured["exposure"]
        if base <= 0:
            raise ValueError("cannot determine exposure")
    else:
        # A delayed readback must not undo the last manual step on arming.
        base = settings["exposure"]
    return validate(dict(settings, auto=False,
                         exposure=max(100, min(30000, round(base * factor)))))


def suggest(sample):
    """One conservative step, to be evaluated by the operator. No feedback loop."""
    factor = 0.6 if sample.bright >= 35 or sample.mean > 195 else (
        1.5 if sample.dark >= 40 or sample.mean < 55 else 1)
    if factor == 1:
        return sample.settings.copy()
    return manual_exposure(sample, factor)


def save_sample(sample, directory):
    directory.mkdir(parents=True, exist_ok=True)
    base = directory / sample.frame.evidence_id
    with base.with_suffix(".jpg").open("xb") as f:
        f.write(sample.frame.jpeg)
    with base.with_suffix(".json").open("x", encoding="utf8") as f:
        json.dump(dict(mode="preview-only", settings=sample.settings, measured=sample.measured,
                       task_id=sample.frame.task_id, source_id=sample.frame.source_id,
                       evidence_id=sample.frame.evidence_id, observed_at_ms=sample.frame.observed_at_ms,
                       mean=sample.mean, bright_pct=sample.bright, dark_pct=sample.dark), f, indent=2)
    return base.with_suffix(".jpg")


def read_frame(process, source, settings):
    task = uuid4().hex
    request = dict(version="preview-v1", task_id=task, settings=validate(settings))
    process.stdin.write(json.dumps(request).encode() + b"\n")
    process.stdin.flush()
    raw = process.stdout.readline(3_000_000)
    if not raw or not raw.endswith(b"\n"):
        raise OSError("no complete response")
    return decode(raw, task, source, settings)


def _read_errors(stream, problems):
    """Drain SSH output without keeping raw addresses, paths or device logs."""
    with stream:
        for line in iter(lambda: stream.readline(4096), b""):
            if problems:
                continue
            line = line.lower()
            if line.startswith(b"ssh: connect to host "):
                if b"refused" in line:
                    problems.append("开发板拒绝 SSH 连接。请等开机完成后重试。")
                else:
                    problems.append("无法连接开发板。请检查供电、USB 数据线和板端地址，再重试。")
            elif b"host key verification failed" in line:
                problems.append("开发板身份校验失败。请核对设备和本机绑定。")
            elif b"permission denied (" in line:
                problems.append("SSH 登录未成功。请重试并在本机密码框完成登录。")
            elif b"can't open file" in line and b"spiderman-pineacam/preview.py" in line:
                problems.append("板端缺少预览脚本。请按相机调试说明部署。")


def start():
    source, command, env = connection()
    command += ["python3", "-B", "spiderman-pineacam/preview.py"]
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, env=env,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return source, process


def monitor_errors(process, problems):
    reader = threading.Thread(target=_read_errors, args=(process.stderr, problems), daemon=True)
    reader.start()
    return reader


def close(process):
    try:
        try:
            process.stdin.close()
        except OSError:
            pass
        return process.wait(timeout=5) == 0
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
        return False
    finally:
        process.stdout.close()
