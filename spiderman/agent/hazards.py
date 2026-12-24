"""Optional local fire/smoke candidates. No camera, uploads or automatic installs."""
from hashlib import sha256
from pathlib import Path


WEIGHTS = Path(".spiderman/models/fire-smoke-yolov8n.onnx")
URL = ("https://huggingface.co/tanzfisch/fire-smoke-yolov8n-onnx/resolve/"
       "209a8de93ad707768a2ed86a90fe99593b562ab5/fire-smoke-yolov8n.onnx")
DIGEST = "e0f424ebecedd80ba9be95e06d22a68015098762ceecade0eebfd3029a35f48c"
LABELS = ("smoke", "fire")
SIZE = 640


def checked(data):
    if sha256(data).hexdigest() != DIGEST:
        raise ValueError("unexpected fire/smoke weights")
    return data


def install():
    from urllib.request import urlopen

    if WEIGHTS.exists():
        checked(WEIGHTS.read_bytes())
        return
    with urlopen(URL, timeout=60) as response:
        data = checked(response.read(12_239_249))
    WEIGHTS.parent.mkdir(parents=True, exist_ok=True)
    with WEIGHTS.open("xb") as handle:
        handle.write(data)


class Hazards:
    """D-Fire YOLOv8n export. Centered RGB letterbox, NMS per class."""

    def __init__(self):
        import cv2
        import numpy as np

        data = np.frombuffer(checked(WEIGHTS.read_bytes()), dtype=np.uint8)
        self.model = cv2.dnn.readNetFromONNX(data)

    def detect(self, picture):
        import cv2
        import numpy as np

        w, h = picture.size
        scale = SIZE / max(w, h)
        rw, rh = max(1, round(w*scale)), max(1, round(h*scale))
        x, y = (SIZE-rw)//2, (SIZE-rh)//2
        canvas = np.full((SIZE, SIZE, 3), 114, np.uint8)
        canvas[y:y+rh, x:x+rw] = cv2.resize(np.asarray(picture.convert("RGB")), (rw, rh))
        self.model.setInput(cv2.dnn.blobFromImage(canvas, 1/255))
        return self.decode(self.model.forward(), w, h, x, y, scale)

    @staticmethod
    def decode(output, width, height, dx, dy, scale):
        import cv2
        import numpy as np

        if output.shape != (1, 6, 8400) or not np.isfinite(output).all():
            raise ValueError("unexpected fire/smoke output")
        rows = output[0].T
        result = []
        for i, kind in enumerate(LABELS):
            boxes, scores = [], []
            for row in rows[(rows[:, 4+i] >= .50) & (rows[:, 4+i] <= 1)]:
                cx, cy, w, h = row[:4]
                x1 = max(0, round((cx-dx-w/2)/scale))
                y1 = max(0, round((cy-dy-h/2)/scale))
                x2 = min(width, round((cx-dx+w/2)/scale))
                y2 = min(height, round((cy-dy+h/2)/scale))
                if x1 < x2 and y1 < y2:
                    boxes.append((x1, y1, x2-x1, y2-y1))
                    scores.append(float(row[4+i]))
            for k in cv2.dnn.NMSBoxes(boxes, scores, .499, .45):
                result.append((kind, boxes[k], scores[k]))
        return result


if __name__ == "__main__":
    install()
    print("Fire/smoke weights verified. Enable detection in the watch window.")
