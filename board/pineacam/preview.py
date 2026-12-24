"""PineaCAM tuning session over a private SSH pipe. Never used for inspections."""
import base64
import json
import os
import re
import signal
import sys
import time
from uuid import uuid4

if __package__:
    from . import main as single
else:
    import main as single


def validate(settings):
    limits = {"width": (640, 1280), "warmup": (5, 30), "exposure": (100, 30000),
              "gain": (1024, 16384), "luma": (1, 12)}
    if not isinstance(settings, dict) or set(settings) != set(limits) | {"auto", "awb"}:
        raise ValueError("invalid settings")
    for key, (low, high) in limits.items():
        if type(settings[key]) is not int or not low <= settings[key] <= high:
            raise ValueError("invalid range")
    if settings["width"] not in (640, 1280) or any(type(settings[k]) is not bool for k in ("auto", "awb")):
        raise ValueError("invalid mode")
    return settings


def unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("duplicate field")
    return dict(pairs)


def configure(cam, api, old, new):
    # Warm up before switching to manual control. Keep automatic defaults on first open.
    if not old or old["warmup"] != new["warmup"]:
        cam.skip_frames(new["warmup"])
    if new["auto"]:
        if old and not old["auto"]:
            cam.exp_mode(api.AeMode.Auto)
    elif not old or old["auto"] or any(old[k] != new[k] for k in ("exposure", "gain")):
        cam.exposure(new["exposure"])
        cam.gain(new["gain"])
    if new["luma"] != (old["luma"] if old else cam.luma()):
        cam.luma(new["luma"])
    if new["awb"] != (old["awb"] if old else True):
        cam.awb_mode(api.AwbMode.Auto if new["awb"] else api.AwbMode.Manual)
    if old or not new["auto"] or not new["awb"]:
        cam.skip_frames(5)


def close_camera(cam):
    cam.close()
    if not cam.is_closed():
        raise OSError("camera did not close")


def serve(stream, output, api, source):
    cam = None
    old = None
    try:
        while True:
            line = stream.readline(1025)
            if not line:
                return
            if len(line) > 1024 or not line.endswith(b"\n"):
                raise ValueError("bad request length")
            req = json.loads(line, object_pairs_hook=unique)
            if (not isinstance(req, dict) or set(req) != {"version", "task_id", "settings"}
                    or req["version"] != "preview-v1" or not isinstance(req["task_id"], str)
                    or not re.fullmatch("[0-9a-f]{32}", req["task_id"])):
                raise ValueError("bad request")
            new = validate(req["settings"])
            if old and old["width"] != new["width"]:
                previous, cam = cam, None
                close_camera(previous)
                old = None
            if cam is None:
                cam = api.Camera(new["width"], 480 if new["width"] == 640 else 720)
            if old != new:
                configure(cam, api, old, new)
                old = new
            cam.clear_buff()
            at = time.time_ns() // 1_000_000
            image = cam.read(block_ms=2000)
            if image is None:
                raise TimeoutError("read timeout")
            try:
                data = bytes(image.to_jpeg(85).to_bytes(copy=True))
            finally:
                del image
            frame = dict(version="1", task_id=req["task_id"], source_id=source,
                         evidence_id=uuid4().hex, observed_at_ms=at,
                         jpeg_base64=base64.b64encode(data).decode("ascii"))
            packet = dict(version="preview-v1", frame=frame, exposure=cam.exposure(),
                          gain=cam.gain(), luma=cam.luma())
            print(json.dumps(packet, separators=(",", ":")), file=output, flush=True)
    finally:
        if cam is not None:
            close_camera(cam)


def main():
    with os.fdopen(os.dup(1), "w", encoding="ascii") as output:
        os.dup2(2, 1)
        source = single.SOURCE.read_text("ascii").strip()
        with single.busy(single.BUSY):
            from maix import camera

            # The host has at most one frame in flight. Abort an abandoned pipe.
            class Input:
                def readline(self, size):
                    signal.alarm(15)
                    return sys.stdin.buffer.readline(size)

            try:
                serve(Input(), output, camera, source)
            finally:
                signal.alarm(0)


if __name__ == "__main__":
    for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGALRM):
        signal.signal(sig, single.stop)
    main()
