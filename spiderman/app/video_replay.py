"""Bounded, local-only playback. All timestamps are on the simulation clock."""
from io import BytesIO
from math import isfinite
from pathlib import Path
from queue import Full, Queue
from threading import Event, Thread
import time
from uuid import uuid4

from .controller import now_ms
from ..device_adapter.pineacam import Frame
from ..device_adapter.preview import Sample


def frames(path):
    if path is None:
        from ..mocks.watch_clip import room
        for i in range(360):
            yield i / 6, room(i / 6)
        return
    import cv2
    from PIL import Image

    path = Path(path)
    if path.suffix.lower() not in {".mp4", ".mov", ".avi", ".mkv"} or not path.is_file():
        raise ValueError("expected a local video")
    cap = cv2.VideoCapture(str(path.resolve()), cv2.CAP_FFMPEG)
    try:
        fps = cap.get(cv2.CAP_PROP_FPS)
        if not cap.isOpened() or not isfinite(fps) or not 1 <= fps <= 240:
            raise ValueError("invalid frame rate")
        index = 0
        stride = max(1, round(fps / 6))
        while cap.grab():
            current = index
            index += 1
            if current % stride:
                continue
            ok, bgr = cap.retrieve()
            if not ok or bgr is None:
                raise ValueError("cannot decode video")
            h, w = bgr.shape[:2]
            scale = min(640/w, 480/h)
            bgr = cv2.resize(bgr, (round(w*scale), round(h*scale)))
            yield current / fps, Image.fromarray(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB))
        if not index:
            raise ValueError("empty video")
    finally:
        cap.release()


class ReplaySession:
    """Back pressure slows playback on busy hosts, never labels a clip as live."""
    def __init__(self, path):
        self.path = path
        self.source = "replay-" + uuid4().hex
        self.settings = {}
        self.stop, self.done = Event(), Event()
        self.started = time.monotonic()
        self.last = self.process = None
        self.frames = Queue(maxsize=1)
        self.problem = ""
        self.thread = Thread(target=self.run, daemon=True)

    def run(self):
        video = frames(self.path)
        try:
            previous, due = 0, self.started
            for offset, picture in video:
                due += offset - previous
                previous = offset
                if self.stop.wait(max(0, due - time.monotonic())):
                    return
                requested = due = time.monotonic()
                at = now_ms()
                buffer = BytesIO()
                picture.save(buffer, "JPEG", quality=88)
                f = Frame(uuid4().hex, self.source, uuid4().hex, at, buffer.getvalue())
                hist = picture.convert("L").histogram()
                total = sum(hist)
                item = Sample(f, picture, {}, {"video_ms": round(offset*1000)},
                              sum(i*n for i, n in enumerate(hist))/total,
                              100*sum(hist[230:])/total, 100*sum(hist[:26])/total,
                              hist, time.monotonic())
                self.last = item
                while not self.stop.is_set():
                    try:
                        self.frames.put((requested, item), timeout=.1)
                        break
                    except Full:
                        continue
                if self.stop.is_set():
                    return
            while not self.frames.empty() and not self.stop.wait(.05):
                pass
        except Exception:
            self.problem = "无法播放，请选择本机可解码的 MP4、MOV、AVI 或 MKV 视频。"
        finally:
            video.close()
            self.done.set()
