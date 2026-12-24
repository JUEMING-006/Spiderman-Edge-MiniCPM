"""Local configuration and one-shot desk-lamp operations. No background requests."""
import json
from hashlib import sha256
import os
from pathlib import Path
import re
import shutil
from uuid import uuid4

from ..agent.minicpm import MiniCPM
from ..device_adapter.pineacam import PineaCAM, SSHCapture
from .controller import now_ms
from .lamp import LampInspector


LOCAL = Path(".spiderman")
EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
_IDS = ("ssh_host", "source_id", "deployment_id", "revision")
_TEMPLATE = {"example-host", "example-camera", "example-deployment",
             "simulated-pineacam", "pineacam-replay", "simulated-minicpm"}


def local_camera(local=LOCAL):
    """Shared desktop binding, with no camera login or external requests."""
    from ..device_adapter.camera_ssh import CameraSession, connection

    source, command, env = connection()
    if (local / "camera.local.json").exists():
        host = validate_config(dict(
            version="1", source_id=source,
            ssh_host="local-" + sha256(command[-1].encode()).hexdigest()[:16],
            deployment_id="local-desk", revision="d1", max_age_ms=30_000,
            model_id="MiniCPM-V-4.7-1B"))
    else:
        host = load_config(local / "lamp.local.json")
    return host, CameraSession(command, env)


def _unique(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate configuration field")
    return fields


def load_config(path):
    try:
        data = json.loads(path.read_text("utf-8-sig"), object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        raise ValueError("invalid lamp configuration JSON") from None
    return validate_config(data)


def validate_config(data):
    if (not isinstance(data, dict) or set(data) != {*_IDS, "model_id", "version", "max_age_ms"}
            or data["version"] != "1"):
        raise ValueError("expected v1 lamp host configuration without additional fields")
    for key in _IDS:
        if not isinstance(data[key], str) or not re.fullmatch("[A-Za-z0-9][A-Za-z0-9_-]{0,79}", data[key]):
            raise ValueError("invalid " + key)
    if not isinstance(data["model_id"], str) or not re.fullmatch("[A-Za-z0-9][A-Za-z0-9._/-]{0,127}", data["model_id"]):
        raise ValueError("invalid model_id")
    if type(data["max_age_ms"]) is not int or data["max_age_ms"] <= 0:
        raise ValueError("max_age_ms must be a positive integer")
    return data


def preflight(config):
    """Return availability flags only. No SSH command or MAP request is made."""
    return {
        "mode": "preflight", "config_valid": True,
        "uses_example_values": any(value in _TEMPLATE for value in config.values()),
        "ssh_installed": shutil.which("ssh") is not None,
        "map_key_present": bool(os.environ.get("MODELBEST_API_KEY", "").strip()),
        "capture_requested": False, "upload_requested": False,
    }


def save_report(folder, report, *, mode, label, phase="sample", round_id=None):
    record = dict(report, version="1", mode=mode, label=label, phase=phase, round_id=round_id)
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / (uuid4().hex + ".json")).open("x", encoding="utf-8") as stream:
        json.dump(record, stream, ensure_ascii=False, indent=2, allow_nan=False)
    return record


def _photo(camera, task_id, max_age_ms):
    started = now_ms()
    frame = camera.capture(task_id)
    if not started <= frame.observed_at_ms <= now_ms() < frame.observed_at_ms + max_age_ms:
        raise ValueError("capture outside the current request time window")
    folder = LOCAL / "captures"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (frame.evidence_id + ".jpg")
    with path.open("xb") as stream:
        stream.write(frame.jpeg)
    return {"mode": "photo", "task_id": task_id, "evidence_id": frame.evidence_id,
            "observed_at_ms": frame.observed_at_ms, "file": str(path), "upload_requested": False}


def run_check(config_path, *, allow_capture=False, allow_map=False,
              label=None, phase="sample", round_id=None):
    config = load_config(config_path)
    if allow_map and not allow_capture:
        raise ValueError("MAP inference requires explicit capture permission")
    if label not in (None, "on", "off", "occluded") or phase not in ("sample", "before", "after"):
        raise ValueError("invalid trial label or phase")
    if ((phase == "sample") != (round_id is None)
            or (round_id is not None and not re.fullmatch("[A-Za-z0-9_-]{1,80}", round_id))):
        raise ValueError("provide a round ID only for before/after comparisons")
    if not allow_map and (label or phase != "sample"):
        raise ValueError("trial labels require an inspection")
    checks = preflight(config)
    if not allow_capture:
        return checks
    if checks["uses_example_values"] or not checks["ssh_installed"]:
        raise ValueError("configure independent live identifiers and install SSH before capture")

    camera = PineaCAM(config["source_id"], SSHCapture(config["ssh_host"]))
    task_id = uuid4().hex
    if not allow_map:
        return _photo(camera, task_id, config["max_age_ms"])

    inspector = build_inspector(config, camera, MiniCPM.from_map(model_id=config["model_id"]))
    folder = LOCAL / "lamp"
    folder.mkdir(parents=True, exist_ok=True)
    report = inspector.inspect(uuid4().hex, task_id)
    return save_report(folder, report, mode="live", label=label, phase=phase, round_id=round_id)


def build_inspector(config, camera, model):
    """Share the exact same source and freshness policy with the private chat."""
    scene = json.loads((EXAMPLES / "checklist/lamp.json").read_text("utf-8"))
    scene["checks"][0]["max_age_ms"] = config["max_age_ms"]
    scene["revision"] = "lamp-" + str(config["max_age_ms"])
    deployment = {"version": "1", "deployment_id": config["deployment_id"], "revision": config["revision"],
                  "sources": {"camera": camera.source_id}, "device_roles": {}}
    return LampInspector(scene, deployment, camera, model)
