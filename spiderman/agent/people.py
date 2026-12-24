"""Computer-side full-body candidates. No recognition, tracking or network."""
from hashlib import sha256
from pathlib import Path


WEIGHTS = Path(".spiderman/models/yolox_tiny.onnx")
URL = "https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_tiny.onnx"
DIGEST = "427cc366d34e27ff7a03e2899b5e3671425c262ea2291f88bb942bc1cc70b0f7"


def checked(data):
    if sha256(data).hexdigest() != DIGEST:
        raise ValueError("unexpected YOLOX weights")
    return data


def install():
    """Explicit setup only. Starting the application never downloads a model."""
    from urllib.request import urlopen

    if WEIGHTS.exists():
        checked(WEIGHTS.read_bytes())
        return
    with urlopen(URL, timeout=60) as response:
        data = checked(response.read(21_000_000))
    WEIGHTS.parent.mkdir(parents=True, exist_ok=True)
    with WEIGHTS.open("xb") as stream:
        stream.write(data)


class YoloX:
    """YOLOX-Tiny COCO, raw heads at strides 8/16/32, top-left letterbox."""
    name = "YOLOX-Tiny"
    size = 416

    def __init__(self, path):
        import cv2
        import numpy as np

        data = np.frombuffer(checked(path.read_bytes()), dtype=np.uint8)
        self.model = cv2.dnn.readNetFromONNX(data)

    def detect(self, picture):
        import cv2
        import numpy as np

        w, h = picture.size
        ratio = self.size / max(w, h)
        rw, rh = int(w * ratio), int(h * ratio)
        canvas = np.full((self.size, self.size, 3), 114, np.uint8)
        canvas[:rh, :rw] = cv2.resize(np.asarray(picture), (rw, rh))
        self.model.setInput(cv2.dnn.blobFromImage(canvas, swapRB=True))
        return self.decode(self.model.forward(), w, h)

    @classmethod
    def decode(cls, output, width, height):
        import cv2
        import numpy as np

        ratio = cls.size / max(width, height)
        if output.shape != (1, 3549, 85) or not np.isfinite(output).all():
            raise ValueError("unexpected YOLOX output")
        boxes, scores = [], []
        offset = 0
        for stride in (8, 16, 32):
            n = cls.size // stride
            head = output[0, offset:offset+n*n]
            offset += n*n
            confidence = head[:, 4] * head[:, 5]
            for i in np.flatnonzero(confidence >= .35):
                row = head[i]
                if row[5:].argmax() != 0:
                    continue
                scale = stride / ratio
                x, y = (i % n + row[0]) * scale, (i // n + row[1]) * scale
                w, h = np.exp(row[2:4]) * scale
                left, top = max(0, round(x-w/2)), max(0, round(y-h/2))
                right, bottom = min(width, round(x+w/2)), min(height, round(y+h/2))
                if left < right and top < bottom:
                    boxes.append([left, top, right-left, bottom-top])
                    scores.append(float(confidence[i]))
        keep = cv2.dnn.NMSBoxes(boxes, scores, .349, .5)
        return tuple(tuple(boxes[i]) for i in keep)


def local_detector():
    import cv2

    if WEIGHTS.is_file():
        try:
            return YoloX(WEIGHTS)
        except (OSError, ValueError, cv2.error):
            pass
    return People()


class People:
    name = "HOG"

    def __init__(self):
        import cv2

        self.hog = cv2.HOGDescriptor()
        self.hog.setSVMDetector(cv2.HOGDescriptor_getDefaultPeopleDetector())

    def detect(self, picture):
        import numpy as np

        w, h = picture.size
        scale = min(480 / w, 1)
        gray = picture.convert("L").resize((round(w * scale), round(h * scale)))
        if gray.width < 64 or gray.height < 128:
            raise ValueError("frame too small")
        boxes, weights = self.hog.detectMultiScale(
            np.asarray(gray), winStride=(8, 8), padding=(8, 8), scale=1.07)
        return tuple(tuple(round(float(n) / scale) for n in box)
                     for box, score in zip(boxes, weights) if score >= 0.35)


if __name__ == "__main__":
    install()
    print("YOLOX-Tiny verified.")
