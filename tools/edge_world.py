"""Prepare the four labels used by the firmware's YOLO-World detector."""
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
LABELS = "fire on screen or fire in room\nsmoke\nperson\nlamp\n"


def prepare():
    path = ROOT / ".spiderman/world-labels.txt"
    out = ROOT / ".spiderman/edge-models"
    out.mkdir(exist_ok=True, parents=True)
    path.write_text(LABELS, encoding="ascii", newline="\n")
    subprocess.run([sys.executable, "-m", "yolo_world_utils", "gen_text_feature",
                    "--labels_path", str(path), "--out_dir", str(out),
                    "--out_feature_path", "world.bin"], check=True)
    if (out / "world.bin").stat().st_size != 8192:
        raise ValueError("expected four 512-dimensional float32 vectors")


if __name__ == "__main__":
    prepare()
